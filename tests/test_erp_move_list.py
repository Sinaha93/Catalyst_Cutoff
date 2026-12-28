from types import SimpleNamespace

from backend.application.erp_move_list import ERPMoveList, next_move, quantities


def test_move_list_preserves_direct_quantity_and_splits_sources():
    before = quantities("광주 900 / 울산 971 / 직거래 5")
    target = quantities("광주 161 / 울산 630 / 글로비스 1,080 / 직거래 5")
    first = next_move(before, target)
    second = next_move(first["target"], target)
    assert first["quantity"] + second["quantity"] == 1080
    assert next_move(second["target"], target)["status"] == "complete"


def test_move_list_does_not_guess_two_way_pairing():
    before = quantities("광주 540 / 울산 2,622")
    target = quantities("글로비스 1,008 / 화성 2,154")
    assert next_move(before, target)["status"] == "mapping_required"


def test_completed_step_updates_next_baseline_without_a_closing_workspace(tmp_path):
    service = ERPMoveList(SimpleNamespace(root=tmp_path))
    month, part = "2026-11", "R60028957-2JAF0"
    before = quantities("광주 540 / 울산 2,622")
    target = quantities("글로비스 1,008 / 화성 2,154")
    service._save(month, {"id": "test", "filename": "move.xlsx", "routes": {},
                          "parts": {part: {"before": before, "target": target}}})
    route = ("기아(주)-광주", "현대글로비스(주)", 540)
    first, = service.set_route(month, part, route)["rows"]
    job = {"receipt": "20261101001", "line": "1", "lot": "TEST1", "lot_date": "2026-11-01",
           "production_date": "2026-10-20", "returnable": 540}
    reviewed = {"source_name": first["source"], "destination_name": first["destination"], "selection_id": first["selection_id"],
                "source_code": "1", "destination_code": "2", "operator": "시험", "lots": [job]}
    plan = service.preview(month, part, reviewed)
    assert plan["status"] == "review"
    assert plan["jobs"][0]["dates"] == dict.fromkeys(("order", "delivery", "receipt", "return"), "2026-11-01")
    journal = service.journal()
    journal.approve("test", month, part, {"plan": plan})
    journal.finish_work("test", {"status": "complete", "actual": plan["expected_target"]})
    second, = service.compare(month)["rows"]
    assert second["erp"] == first["target"]
    assert second["source"] == "현대자동차(주)울산"
    assert second["quantity"] in (468, 2154)
