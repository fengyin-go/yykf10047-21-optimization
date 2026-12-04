"""废液处置交接场景：同类型不同登记号、迟到签收、历史交接补证与台账一致。"""
import json
import threading

import pytest

from app.seed import SEED_ROWS
from app.services import service_for
from app.store import store


@pytest.fixture(autouse=True)
def reset_store():
    """每个用例都从示例数据重新开始，避免用例之间共享可变台账。"""
    with store.connect() as db:
        db.execute("DELETE FROM modules")
        db.executemany(
            "INSERT INTO modules VALUES (?,?)",
            [(name, json.dumps(rows, ensure_ascii=False)) for name, rows in SEED_ROWS.items()],
        )
    yield


WASTE = "waste"
DEVIATION = "deviation"
HANDOVER = "handover"


def _by_registration(module, registration, svc=None):
    svc = svc or service_for(module)
    items, _ = svc.list_entries(page=1, size=200)
    return next((row for row in items if row.get("废液登记号") == registration), None)


def _waste_id(registration):
    row = _by_registration(WASTE, registration)
    assert row is not None, f"示例废液 {registration} 应存在"
    return int(row["id"])


class TestWasteHandover:
    def test_filter_unsigned_returns_both_same_type(self):
        svc = service_for(WASTE)
        items, total = svc.list_entries(filters={"领取状态": "未签收"}, page=1, size=200)
        registrations = {row.get("废液登记号") for row in items}
        assert {"W5", "W6"} <= registrations
        assert total >= 2
        # 同类型但各自登记，筛选到位却仍是两条独立记录。
        types = {row.get("废液类型") for row in items if row.get("废液登记号") in {"W5", "W6"}}
        assert len(types) == 1

    def test_late_signature_transfers_and_original_shift_blocked(self):
        w = service_for(WASTE)
        d = service_for(DEVIATION)
        w5 = _waste_id("W5")

        assert w.run_action(w5, "领取", {"领取班次": "甲班", "领取依据": "HJ-0001"})[0] is not None
        claim = w.get_entry(w5)
        assert claim["领取状态"] == "待签收"
        assert claim["领取班次"] == "甲班"
        # 领取结果同步到偏差台账，并按登记号绑定。
        dev = _by_registration(DEVIATION, "W5", d)
        assert dev["处置状态"] == "待签收"
        assert dev["领取结果"] == "甲班领取"

        # 乙班签收迟到但班次不同，登记转交乙班受理。
        assert w.run_action(w5, "偏差签收", {"签收班次": "乙班", "签收回执": "RC-W5-乙"})[0] is not None
        assert w.get_entry(w5)["领取状态"] == "已转交"

        # 甲班回到原范围续办：只能按这笔 W5 回执判断，办理权已转给乙班。
        blocked, message = w.run_action(w5, "处理确认", {"受理班次": "甲班"})
        assert blocked is None
        assert "乙班" in message

        done, _ = w.run_action(w5, "处理确认", {"受理班次": "乙班"})
        assert done is not None and done["status"] == "已确认"
        dev = _by_registration(DEVIATION, "W5", d)
        assert dev["status"] == "已确认"
        assert dev["受理班次"] == "乙班"

    def test_same_type_deviation_not_cross_bound(self):
        w = service_for(WASTE)
        d = service_for(DEVIATION)
        w5 = _waste_id("W5")
        w6 = _waste_id("W6")
        assert w.run_action(w6, "领取", {"领取班次": "甲班", "领取依据": "HJ-W6"})[0] is not None
        dev5 = _by_registration(DEVIATION, "W5", d)
        dev6 = _by_registration(DEVIATION, "W6", d)
        assert dev5["处置状态"] != dev6["处置状态"]
        assert dev6["领取结果"] == "甲班领取"
        assert dev5["领取结果"] == ""

    def test_concurrent_confirm_single_winner(self):
        w = service_for(WASTE)
        w6 = _waste_id("W6")
        assert w.run_action(w6, "领取", {"领取班次": "甲班", "领取依据": "HJ-W6"})[0] is not None
        assert w.run_action(w6, "偏差签收", {"签收班次": "甲班", "签收回执": "RC-W6"})[0] is not None
        barrier = threading.Barrier(2)
        results = []

        def attempt():
            barrier.wait()
            results.append(w.run_action(w6, "处理确认", {"受理班次": "甲班"})[0] is not None)

        threads = [threading.Thread(target=attempt) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert sorted(results) == [False, True]
        assert w.get_entry(w6)["status"] == "已确认"

    def test_type_only_handover_stays_unverified(self):
        h = service_for(HANDOVER)
        items, _ = h.list_entries(page=1, size=200)
        record = next(row for row in items if row.get("交接单号") == "HJ-0002")
        assert record["原登记号"] == ""
        assert record["status"] == "待核"
        assert set(record["候选登记号"]) == {"W5", "W6"}
        # 只写分类时不能凭补证动作自动归入任何登记。
        outcome, message = h.run_action(
            int(record["id"]), "补证", {"核对来源": "含卤废液"}
        )
        assert outcome is None
        assert "W5" in message and "W6" in message

    def test_handover_with_registration_returns_to_original(self):
        h = service_for(HANDOVER)
        items, _ = h.list_entries(page=1, size=200)
        record = next(row for row in items if row.get("交接单号") == "HJ-0001")
        assert record["原登记号"] == "W5"
        waste = _by_registration(WASTE, "W5")
        assert record["关联废液"] == waste["id"]

    def test_unverified_handover_cannot_write_off(self):
        h = service_for(HANDOVER)
        items, _ = h.list_entries(page=1, size=200)
        record = next(row for row in items if row.get("交接单号") == "HJ-0002")
        outcome, message = h.run_action(int(record["id"]), "核销", {})
        assert outcome is None
        assert "原登记号" in message

    def test_supplement_then_write_off_after_actual_disposal(self):
        h = service_for(HANDOVER)
        w = service_for(WASTE)
        items, _ = h.list_entries(page=1, size=200)
        record = next(row for row in items if row.get("交接单号") == "HJ-0002")
        record_id = int(record["id"])

        # 补录原登记号前必须核对来源。
        missing_source, message = h.run_action(record_id, "补证", {"原登记号": "W6"})
        assert missing_source is None and "核对来源" in message

        # 只写分类时不能核销：先被要求补原登记号。
        before, message = h.run_action(record_id, "核销", {})
        assert before is None and "原登记号" in message

        # 补齐可追溯的原登记号后，原事项未完成偏差处置仍不能核销。
        assert h.run_action(record_id, "补证", {"原登记号": "W6", "核对来源": "含卤废液"})[0] is not None
        before, message = h.run_action(record_id, "核销", {})
        assert before is None and "尚未完成" in message

        # 回原事项按实际受理班次完成偏差处置后才能核销。
        w6 = _waste_id("W6")
        assert w.run_action(w6, "领取", {"领取班次": "甲班", "领取依据": "HJ-0002"})[0] is not None
        assert w.run_action(w6, "偏差签收", {"签收班次": "甲班", "签收回执": "RC-W6"})[0] is not None
        assert w.run_action(w6, "处理确认", {"受理班次": "甲班"})[0] is not None
        written_off, _ = h.run_action(record_id, "核销", {})
        assert written_off is not None and written_off["status"] == "已核销"

    def test_ledger_matches_filter_list(self):
        w = service_for(WASTE)
        d = service_for(DEVIATION)
        items, _ = w.list_entries(page=1, size=200)
        for row in items:
            registration = row.get("废液登记号")
            if not registration:
                continue
            dev = _by_registration(DEVIATION, registration, d)
            assert dev is not None, f"废液 {registration} 应在偏差台账中可查"
            assert dev["处置状态"] == row["领取状态"], f"{registration} 两边处置状态应对得上"
