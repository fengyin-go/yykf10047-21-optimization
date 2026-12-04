"""偏差记录领域服务。

废液处置产生的偏差以「废液登记号」为业务主键，与废液登记一一对应。领取结果、签收班次和
实际受理班次由废液服务写入本台账；在废液尚未完成偏差处置前，台账不能脱离原登记单独确认，
以免筛选清单和处置台账对不上。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store

LINK_FIELD = "废液登记号"
DISPOSAL_FIELD = "处置状态"


def _clean(value: Any) -> str:
    return str(value or "").strip()


class DeviationService(BaseModuleService):
    MODULE = "deviation"
    ENTITY = "偏差记录"
    OPERATION_TERM = "偏差确认"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "偏差描述",
        "发现时间",
        "影响评估",
        "消除措施",
        "废液登记号",
        "领取结果",
        "处置状态",
        "领取班次",
        "受理班次",
        "附注",
    ]
    REQUIRED_FIELDS = ["偏差描述", "发现时间", "影响评估"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"偏差确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def decorate(self, row: dict[str, Any]) -> dict[str, Any]:
        item = dict(row)
        for field in ("废液登记号", "领取结果", "处置状态", "领取班次", "受理班次"):
            item.setdefault(field, "")
        registration = _clean(item.get("废液登记号"))
        if registration:
            waste = next(
                (row for row in store.rows("waste") if _clean(row.get("废液登记号")) == registration),
                None,
            )
            if waste is not None:
                # 台账以废液登记的当前处置身份为准，避免两边显示不一致。
                current = _clean(waste.get("领取状态"))
                if current:
                    item["处置状态"] = current
                if not _clean(item.get("领取班次")):
                    item["领取班次"] = _clean(waste.get("领取班次"))
                if not _clean(item.get("受理班次")):
                    item["受理班次"] = _clean(waste.get("受理班次"))
                if not _clean(item.get("领取结果")):
                    item["领取结果"] = _clean(waste.get("偏差领取结果"))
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

    def run_action(self, entry_id: int, action: str, context=None):
        with store.edit_many(self.MODULE, "waste"):
            return self._run_action(entry_id, action, context)

    def _run_action(self, entry_id: int, action: str, context=None):
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        registration = _clean(entry.get(LINK_FIELD))
        if registration and action == self.OPERATION_TERM:
            waste = next(
                (row for row in store.rows("waste")
                 if _clean(row.get("废液登记号")) == registration),
                None,
            )
            if waste is None:
                return None, f"废液 {registration} 已不存在，不能确认偏差"
            if _clean(waste.get("status")) != "已确认":
                return None, (
                    f"废液 {registration} 尚未完成偏差处置，请回到废液登记按实际受理班次续办，"
                    "不能单独确认台账"
                )
        return BaseModuleService._run_action(self, entry_id, action, context)
