"""废液处理领域服务。

废液登记以「废液登记号」作为唯一身份：同类废液（例如同为含卤废液）仍然各自绑定自己的
偏差记录，不能按类型合并。交接班次通过领取、偏差签收、续办三个动作流转：

* 领取：从筛选清单中选中一份未签收的登记，登记领取班次与领取依据，并把领取结果同步
  写入偏差台账；
* 偏差签收：另一班次随后拿到回执，签收后若签收班次不是领取班次，该登记即转交；
* 处理确认（续办）：只能由实际受理班次凭本登记号的领取依据与有效回执办理，办理完成
  后偏差台账同步为已确认。两个班次同时办理时只有一次能落库。
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any

from app.services.base import BaseModuleService
from app.store import store

WASTE_MODULE = "waste"
DEVIATION_MODULE = "deviation"
HANDOVER_MODULE = "handover"

# 同一登记在交接过程中会出现的领取状态。
CLAIM_UNSIGNED = "未签收"
CLAIM_PENDING = "待签收"
CLAIM_SIGNED = "已签收"
CLAIM_TRANSFERRED = "已转交"
CLAIM_WRITTEN_OFF = "已核销"
CLAIM_CLOSED = "已办结"
CLAIM_UNVERIFIED = "待核"

CLAIM_ACTIONS = {"领取", "领取登记", "领取确认", "甲班领取"}
ACKNOWLEDGE_ACTIONS = {"签收", "偏差签收", "签收回执", "乙班签收", "签收确认"}
CONFIRM_ACTIONS = {"处理确认", "续办", "处理完成", "办结", "核销"}

_ENTRY_FIELDS = (
    "领取班次",
    "签收班次",
    "领取依据",
    "签收凭证",
    "偏差领取结果",
    "偏差记录号",
    "受理班次",
)


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _context(context: dict[str, Any] | None, *names: str) -> str:
    """从动作附带上文中取第一个非空字段，兼容前后端不同命名。"""
    for source in (context or {},):
        for name in names:
            value = _clean(source.get(name))
            if value:
                return value
    return ""


class WasteService(BaseModuleService):
    MODULE = WASTE_MODULE
    ENTITY = "废液处理"
    OPERATION_TERM = "处理确认"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "废液类型",
        "废液登记号",
        "产生日期",
        "处理方式",
        "处理结果",
        "领取状态",
        "领取班次",
        "签收班次",
        "领取依据",
        "签收凭证",
        "偏差领取结果",
        "负责人",
        "附注",
    ]
    REQUIRED_FIELDS = ["废液类型", "产生日期", "处理方式"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {
        "处理确认": "已确认",
        "续办": "已确认",
        "提交确认": "待确认",
        "撤回记录": "已撤回",
    }
    NEGATIVE_ACTIONS = ["撤回记录"]

    # ------------------------------------------------------------------ 查询
    def decorate(self, row: dict[str, Any]) -> dict[str, Any]:
        """补齐领取状态等派生字段，缺失的旧登记按登记身份判定是否可领取。"""
        item = dict(row)
        registration = _clean(item.get("废液登记号"))
        state = _clean(item.get("领取状态"))
        if not state:
            if _clean(item.get("status")) in ("已确认", "已撤回"):
                state = CLAIM_CLOSED
            elif registration:
                state = CLAIM_UNSIGNED
            else:
                state = CLAIM_UNVERIFIED
        item["领取状态"] = state
        for field in _ENTRY_FIELDS:
            item.setdefault(field, "")
        item.setdefault("废液登记号", "")
        return item

    def list_entries(self, *, filters=None, keyword=None, status=None, page=1, size=20):
        rows = [self.decorate(row) for row in store.rows(self.MODULE)]
        for field, expected in (filters or {}).items():
            if field in self.LIST_FIELDS:
                rows = [
                    row for row in rows
                    if expected.casefold() in str(row.get(field, "")).casefold()
                ]
        if keyword and self.LIST_FIELDS:
            first = self.LIST_FIELDS[0]
            rows = [row for row in rows if keyword.casefold() in str(row.get(first, "")).casefold()]
        if status:
            rows = [row for row in rows if row.get("status") == status]
        total = len(rows)
        start = (page - 1) * size
        return rows[start:start + size], total

    def get_entry(self, entry_id: int):
        entry = store.find(self.MODULE, entry_id)
        return self.decorate(entry) if entry is not None else None

    # ------------------------------------------------------------ 登记与落账
    def create_entry(self, values):
        # 登记废液时可能同时自动生成偏差记录，两条记录必须同一事务落库。
        with store.edit_many(self.MODULE, DEVIATION_MODULE):
            return self._create_entry(values)

    def after_create(self, entry):
        for field in _ENTRY_FIELDS:
            if not _clean(entry.get(field)):
                entry[field] = ""
        registration = _clean(entry.get("废液登记号"))
        entry["废液登记号"] = registration
        if not _clean(entry.get("领取状态")):
            entry["领取状态"] = CLAIM_UNSIGNED if registration else CLAIM_UNVERIFIED
        try:
            produced = datetime.strptime(_clean(entry.get("产生日期")), "%Y-%m-%d").date()
        except (TypeError, ValueError):
            return
        if (date.today() - produced).days <= 30:
            return
        entry["abnormal"] = True
        dev = self._ensure_deviation(
            registration,
            entry,
            description=f"废液{_clean(entry.get('废液类型'))}超30天未处理",
        )
        dev.setdefault("发现时间", str(date.today()))
        dev.setdefault("影响评估", "环境污染风险")
        dev.setdefault("纠正措施", "立即安排处理")
        dev.setdefault("处置状态", "待领取")

    # ---------------------------------------------------------------- 动作
    def run_action(self, entry_id: int, action: str, context=None):
        # 领取/签收/续办都会同时改动废液清单、交接记录和偏差台账，必须原子提交。
        with store.edit_many(self.MODULE, DEVIATION_MODULE, HANDOVER_MODULE):
            return self._run_action(entry_id, action, context)

    def _run_action(self, entry_id: int, action: str, context=None):
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if action in CLAIM_ACTIONS:
            return self._claim(entry, context or {})
        if action in ACKNOWLEDGE_ACTIONS:
            return self._acknowledge(entry, context or {})
        if action in CONFIRM_ACTIONS:
            return self._confirm(entry, context or {})
        return BaseModuleService._run_action(self, entry_id, action, context)

    def _claim(self, entry, context):
        registration = _clean(entry.get("废液登记号"))
        if not registration:
            return None, "缺少废液登记号，无法核验原登记，不能领取"
        if _clean(entry.get("status")) in ("已确认", "已撤回"):
            return None, f"废液 {registration} 已办结，不在可领取范围"
        state = _clean(entry.get("领取状态")) or CLAIM_UNSIGNED
        if state != CLAIM_UNSIGNED:
            holder = _clean(entry.get("领取班次")) or _clean(entry.get("签收班次"))
            return None, f"废液 {registration} 当前为{state}，已由{holder or '其他班次'}办理，不能重复领取"
        shift = _context(context, "领取班次", "班次", "shift", "actor", "经手班次") or "甲班"
        basis = _context(context, "领取依据", "依据", "basis", "交接单号")
        if not basis:
            prior = self._latest_handover(registration)
            basis = _clean(prior.get("交接单号")) if prior else ""
        if not basis:
            basis = f"原登记 {registration}"
        entry["领取状态"] = CLAIM_PENDING
        entry["领取班次"] = shift
        entry["领取依据"] = basis
        entry.setdefault("签收班次", "")
        entry.setdefault("签收凭证", "")
        entry["偏差领取结果"] = f"{shift}领取"
        dev = self._ensure_deviation(registration, entry)
        self._sync_deviation(dev, entry, state=CLAIM_PENDING, result=entry["偏差领取结果"], shift=shift)
        handover = self._open_handover(entry, shift, basis)
        entry["偏差记录号"] = str(dev["id"])
        return entry, f"废液 {registration} 已由{shift}领取，等待签收"

    def _acknowledge(self, entry, context):
        registration = _clean(entry.get("废液登记号"))
        if not registration:
            return None, "缺少废液登记号，无法核验回执，不能签收"
        if _clean(entry.get("status")) in ("已确认", "已撤回") or _clean(entry.get("领取状态")) == CLAIM_WRITTEN_OFF:
            return None, f"废液 {registration} 已办结，签收回执不再生效"
        claim_shift = _clean(entry.get("领取班次"))
        state = _clean(entry.get("领取状态"))
        if not claim_shift or state not in (CLAIM_PENDING, CLAIM_SIGNED, CLAIM_TRANSFERRED):
            return None, f"废液 {registration} 尚无有效领取记录，不能签收"
        shift = _context(context, "签收班次", "班次", "shift", "actor", "经手班次") or "乙班"
        receipt = _context(context, "签收回执", "回执", "receipt", "凭证")
        if not receipt:
            receipt = f"{shift}签收回执"
        if _clean(entry.get("签收班次")) and state in (CLAIM_SIGNED, CLAIM_TRANSFERRED):
            return None, f"废液 {registration} 已由{entry['签收班次']}签收，不能重复签收"
        if shift == claim_shift:
            entry["领取状态"] = CLAIM_SIGNED
            result = f"{shift}签收"
        else:
            entry["领取状态"] = CLAIM_TRANSFERRED
            result = f"{shift}签收，转交"
            entry["受理班次"] = shift
        entry["签收班次"] = shift
        entry["签收凭证"] = receipt
        entry["偏差领取结果"] = result
        dev = self._ensure_deviation(registration, entry)
        self._sync_deviation(dev, entry, state=entry["领取状态"], result=result,
                             shift=shift, receipt=receipt)
        handover = self._latest_handover(registration)
        if handover is not None:
            handover["签收班次"] = shift
            handover["签收回执"] = receipt
            if _clean(handover.get("原登记号")):
                handover["status"] = "已核实"
        return entry, f"废液 {registration} 已由{shift}签收"

    def _confirm(self, entry, context):
        registration = _clean(entry.get("废液登记号"))
        if not registration:
            return None, "缺少废液登记号，无法核验原领取依据，不能处理确认"
        if _clean(entry.get("status")) == "已确认" or _clean(entry.get("领取状态")) == CLAIM_WRITTEN_OFF:
            return None, f"废液 {registration} 已处理确认，不能重复办理"
        if _clean(entry.get("status")) == "已撤回":
            return None, f"废液 {registration} 已撤回，不能办理"
        state = _clean(entry.get("领取状态"))
        claim_shift = _clean(entry.get("领取班次"))
        sign_shift = _clean(entry.get("签收班次"))
        if state == CLAIM_TRANSFERRED:
            if not sign_shift:
                return None, f"废液 {registration} 尚未签收转交，不能续办"
            actual_shift = sign_shift
        elif state == CLAIM_SIGNED:
            actual_shift = sign_shift or claim_shift
        elif state == CLAIM_PENDING:
            actual_shift = claim_shift
        else:
            return None, f"废液 {registration} 尚无领取记录，不能凭回执续办"
        basis = _clean(entry.get("领取依据"))
        if not basis:
            prior = self._latest_handover(registration)
            basis = _clean(prior.get("交接单号")) if prior else ""
        if not basis:
            return None, f"缺少废液 {registration} 的原领取依据，无法核验能否续办"
        actor = _context(context, "受理班次", "办理班次", "班次", "shift", "actor", "经手班次")
        if actor and actor != actual_shift:
            if state == CLAIM_TRANSFERRED and actor == claim_shift:
                return None, (
                    f"废液 {registration} 的偏差回执已由{sign_shift}签收并转交，"
                    f"{sign_shift}办理，原领取班次{claim_shift}不能续办"
                )
            return None, f"废液 {registration} 由{actual_shift}实际受理，{actor}不能办理"
        entry["status"] = "已确认"
        entry["pending"] = False
        entry["abnormal"] = False
        entry["领取状态"] = CLAIM_WRITTEN_OFF
        entry["受理班次"] = actual_shift
        result = _context(context, "处理结果", "result")
        if result:
            entry["处理结果"] = result
        entry["偏差领取结果"] = f"{actual_shift}办理"
        dev = self._ensure_deviation(registration, entry)
        self._sync_deviation(dev, entry, state="已确认", result=entry["偏差领取结果"],
                             shift=actual_shift, receipt=_clean(entry.get("签收凭证")))
        dev["status"] = "已确认"
        dev["pending"] = False
        for handover in store.rows(HANDOVER_MODULE):
            if _clean(handover.get("原登记号")) == registration and _clean(handover.get("status")) != "已撤回":
                handover["status"] = "已核销"
        return entry, f"废液 {registration} 已由{actual_shift}完成偏差处置"

    # ------------------------------------------------------------ 台账同步
    def _ensure_deviation(self, registration: str, waste: dict[str, Any], description: str | None = None):
        rows = store.rows(DEVIATION_MODULE)
        if registration:
            for row in rows:
                if _clean(row.get("废液登记号")) == registration:
                    return row
        dev = {
            "id": max((int(row.get("id", 0)) for row in rows), default=0) + 1,
            "偏差描述": description or (
                f"废液{_clean(waste.get('废液类型'))}（{registration}）偏差处置"
                if registration else f"废液{_clean(waste.get('废液类型'))}偏差处置"
            ),
            "发现时间": _clean(waste.get("产生日期")) or str(date.today()),
            "影响评估": "废液处置偏差待核",
            "纠正措施": "",
            "废液登记号": registration,
            "领取结果": "",
            "处置状态": "待领取",
            "领取班次": "",
            "受理班次": "",
            "负责人": _clean(waste.get("负责人")),
            "附注": "",
            "status": "草稿",
            "pending": True,
            "abnormal": False,
        }
        rows.append(dev)
        return dev

    @staticmethod
    def _sync_deviation(dev, waste, *, state, result, shift, receipt=""):
        dev["废液登记号"] = _clean(waste.get("废液登记号"))
        dev["领取结果"] = result
        dev["处置状态"] = state
        if shift:
            dev["领取班次"] = _clean(waste.get("领取班次")) or shift
        dev["受理班次"] = _clean(waste.get("受理班次")) or (
            shift if state in (CLAIM_SIGNED, CLAIM_TRANSFERRED) else ""
        )
        if receipt:
            dev["附注"] = f"回执：{receipt}"
        waste["偏差领取结果"] = result

    # ------------------------------------------------------------ 交接记录
    def _latest_handover(self, registration: str):
        if not registration:
            return None
        candidates = [
            row for row in store.rows(HANDOVER_MODULE)
            if _clean(row.get("原登记号")) == registration
            and _clean(row.get("status")) != "已撤回"
        ]
        return max(candidates, key=lambda row: int(row.get("id", 0)), default=None)

    def _open_handover(self, entry, shift, basis):
        rows = store.rows(HANDOVER_MODULE)
        handover = {
            "id": max((int(row.get("id", 0)) for row in rows), default=0) + 1,
            "交接单号": self._next_handover_number(rows),
            "废液类型": _clean(entry.get("废液类型")),
            "原登记号": _clean(entry.get("废液登记号")),
            "领取班次": shift,
            "签收班次": "",
            "领取依据": basis,
            "签收回执": "",
            "核对来源": "",
            "附注": "领取时登记",
            "status": "已核实",
            "pending": False,
            "abnormal": False,
        }
        rows.append(handover)
        return handover

    @staticmethod
    def _next_handover_number(rows) -> str:
        highest = 0
        for row in rows:
            number = _clean(row.get("交接单号"))
            if number.startswith("HJ-") and number[3:].isdigit():
                highest = max(highest, int(number[3:]))
        return f"HJ-{highest + 1:04d}"
