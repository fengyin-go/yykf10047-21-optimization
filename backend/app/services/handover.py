"""交接记录领域服务。

历史交接可以只写废液类型、没有原登记号。这类记录必须保持「待核」：同类废液可能对应两份
甚至更多登记，不能按类型自动归入任何一份，也不能替任何一份废液计一次领取或签收。

可追溯的路径是：先登记核对来源，再补录原登记号（补证）。补录时会校验原登记确实存在且
废液类型一致；补齐后回到原废液登记按实际受理班次办理，办结后再在本记录核销。这样历史
交接、废液筛选清单和偏差处置台账才能对得上。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store

WASTE_MODULE = "waste"
HANDOVER_MODULE = "handover"

STATE_UNVERIFIED = "待核"
STATE_VERIFIED = "已核实"
STATE_WRITTEN_OFF = "已核销"

SUPPLEMENT_ACTIONS = {"补证", "补录原登记号", "补齐原登记号", "补录登记号"}
VERIFY_ACTIONS = {"核对来源", "核对", "来源核对"}
WRITE_OFF_ACTIONS = {"核销", "交接核销"}

_OWN_FIELDS = (
    "交接单号",
    "废液类型",
    "原登记号",
    "领取班次",
    "签收班次",
    "领取依据",
    "签收回执",
    "核对来源",
    "附注",
)


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _pick(context: dict[str, Any] | None, *names: str) -> str:
    for name in names:
        value = _clean((context or {}).get(name))
        if value:
            return value
    return ""


class HandoverService(BaseModuleService):
    MODULE = HANDOVER_MODULE
    ENTITY = "交接记录"
    OPERATION_TERM = "补证"
    ACTION_HOLD = None
    LIST_FIELDS = list(_OWN_FIELDS)
    REQUIRED_FIELDS = ["废液类型"]
    STATUS_ORDER = [STATE_UNVERIFIED, STATE_VERIFIED, STATE_WRITTEN_OFF, "已撤回"]
    ACTION_RULES = {
        "补证": STATE_VERIFIED,
        "补录原登记号": STATE_VERIFIED,
        "核对来源": STATE_UNVERIFIED,
        "核销": STATE_WRITTEN_OFF,
        "撤回记录": "已撤回",
    }
    NEGATIVE_ACTIONS = ["撤回记录"]

    def decorate(self, row: dict[str, Any]) -> dict[str, Any]:
        item = dict(row)
        for field in _OWN_FIELDS:
            item.setdefault(field, "")
        registration = _clean(item.get("原登记号"))
        item["可追溯"] = bool(registration)
        if registration:
            waste = self._waste_for(registration)
            item["关联废液"] = waste.get("id") if waste else None
            item["关联处置状态"] = _clean(waste.get("领取状态")) if waste else "登记不存在"
        else:
            # 只提供候选供人工核对，绝不回填原登记号。
            item["关联废液"] = None
            item["候选登记号"] = self._candidates(item)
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
            rows = [
                row for row in rows
                if keyword.casefold() in str(row.get(self.LIST_FIELDS[0], "")).casefold()
            ]
        if status:
            rows = [row for row in rows if row.get("status") == status]
        total = len(rows)
        start = (page - 1) * size
        return rows[start:start + size], total

    def get_entry(self, entry_id: int):
        entry = store.find(self.MODULE, entry_id)
        return self.decorate(entry) if entry is not None else None

    def create_entry(self, values):
        with store.edit_many(self.MODULE):
            return self._create_entry(values)

    def _create_entry(self, values):
        values = dict(values)
        # 只写分类的历史材料默认没有登记号；即使技术字段被塞了空串也保持待核。
        values.pop("status", None)
        values.pop("pending", None)
        entry, missing = BaseModuleService._create_entry(self, values)
        if entry is None:
            return entry, missing
        registration = _clean(entry.get("原登记号"))
        if registration and not self._matches(registration, _clean(entry.get("废液类型"))):
            entry["原登记号"] = ""
            entry["附注"] = (entry.get("附注", "") + " [原登记号无法核实，留待核]").strip()
        entry["status"] = STATE_VERIFIED if _clean(entry.get("原登记号")) else STATE_UNVERIFIED
        entry["pending"] = entry["status"] == STATE_UNVERIFIED
        entry["受理班次"] = _clean(entry.get("受理班次"))
        return entry, []

    def run_action(self, entry_id: int, action: str, context=None):
        with store.edit_many(self.MODULE, WASTE_MODULE):
            return self._run_action(entry_id, action, context)

    def _run_action(self, entry_id: int, action: str, context=None):
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if action in VERIFY_ACTIONS:
            return self._verify_source(entry, context or {})
        if action in SUPPLEMENT_ACTIONS:
            return self._supplement(entry, context or {})
        if action in WRITE_OFF_ACTIONS:
            return self._write_off(entry, context or {})
        return BaseModuleService._run_action(self, entry_id, action, context)

    def _verify_source(self, entry, context):
        source = _pick(context, "核对来源", "来源", "交接来源", "source")
        if not source:
            return None, "请填写核对来源，只有废液类型无法核实原登记"
        registration = _clean(entry.get("原登记号"))
        if registration and not self._matches(registration, source):
            return None, f"核对来源与已登记的原登记 {registration} 不符，不能留用该登记号"
        entry["核对来源"] = source
        entry["附注"] = (entry.get("附注", "") + " [来源已核对，待补原登记号]").strip()
        # 有来源但没有可追溯的原登记号时，记录仍留在待核，不得自动归入同类登记。
        entry["status"] = STATE_VERIFIED if registration else STATE_UNVERIFIED
        entry["pending"] = entry["status"] == STATE_UNVERIFIED
        return entry, (
            f"来源已核对（{source}），仍需补录可追溯的原登记号"
            if not registration else f"来源与原登记 {registration} 核对一致"
        )

    def _supplement(self, entry, context):
        registration = _pick(
            context, "原登记号", "废液登记号", "登记号", "registration", "waste_no"
        )
        source = _pick(context, "核对来源", "来源", "交接来源", "source")
        if not registration:
            candidates = self._candidates(entry)
            hint = "、".join(candidates) if candidates else "无"
            return None, (
                f"只凭废液类型无法确定原登记（同类候选：{hint}），请补录可追溯的原登记号"
            )
        if not source:
            source = _clean(entry.get("核对来源"))
        if not source:
            return None, "补录原登记号前须先核对来源，避免把同类废液归错"
        if not self._matches(registration, source):
            return None, f"原登记 {registration} 不存在或与核对来源的类型不符，不能补证"
        entry["原登记号"] = registration
        entry["核对来源"] = source
        entry["status"] = STATE_VERIFIED
        entry["pending"] = False
        entry["附注"] = (entry.get("附注", "") + f" [已补证 {registration}]").strip()
        return entry, f"交接记录已补录原登记 {registration}，可回原登记核销"

    def _write_off(self, entry, context):
        registration = _clean(entry.get("原登记号"))
        if not registration:
            return None, "缺少可追溯的原登记号，不能回原登记核销"
        source = _clean(entry.get("核对来源"))
        if source and not self._matches(registration, source):
            return None, f"原登记 {registration} 无法核实，不能核销"
        waste = self._waste_for(registration)
        if waste is None:
            return None, f"原登记 {registration} 不存在，不能核销"
        if _clean(waste.get("status")) == "已撤回":
            return None, f"原登记 {registration} 已撤回，不能核销"
        if _clean(waste.get("status")) != "已确认":
            return None, (
                f"原登记 {registration} 尚未完成偏差处置，请先回废液登记按实际受理班次续办"
            )
        entry["status"] = STATE_WRITTEN_OFF
        entry["pending"] = False
        if _clean(waste.get("受理班次")):
            entry["受理班次"] = _clean(waste.get("受理班次"))
        return entry, f"交接记录已按原登记 {registration} 核销"

    # ------------------------------------------------------------- 辅助校验
    def _waste_for(self, registration: str):
        return next(
            (w for w in store.rows(WASTE_MODULE) if _clean(w.get("废液登记号")) == registration),
            None,
        )

    def _candidates(self, entry):
        waste_type = _clean(entry.get("废液类型"))
        return [
            _clean(w.get("废液登记号"))
            for w in store.rows(WASTE_MODULE)
            if _clean(w.get("废液登记号")) and _clean(w.get("废液类型")) == waste_type
        ]

    def _matches(self, registration: str, waste_type: str) -> bool:
        """原登记须真实存在，且与给定废液类型一致。"""
        waste = self._waste_for(registration)
        return waste is not None and _clean(waste.get("废液类型")) == _clean(waste_type)
