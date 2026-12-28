from types import SimpleNamespace

from backend.application import erp_corrections as corrections


def test_compare_uses_current_erp_and_excludes_carryover(monkeypatch, tmp_path):
    active = {"active": True, "part": "28957-2JBB0", "destinations": [
        {"destination": "현대 아산", "quantity": "80"}], "prior": "0",
        "pending": [{"opening": "0", "new_hold": "0", "released": "0", "remaining": "0"}]}
    hold = {**active, "part": "28957-2JAB0", "prior": "5"}
    rows = [active, hold]
    records = [{"part": row["part"], "evidence": {"_normalized": {"value": {
        "raw_part": "R600" + row["part"], "included": True,
        "by_customer": {"현대모비스(주)": "80", "현대자동차(주)아산": "0"}}}}} for row in rows]
    source = {"result": {"status": "ready"}, "id": "latest", "records": records, "filename": "ERP.xlsx"}
    class Store:
        root = tmp_path
        def get(self, month):
            return {"id": "draft", "finalized": True}

        def connect(self):
            class Connection:
                def __enter__(self):
                    return self

                def __exit__(self, *_):
                    pass

                def execute(self, *_):
                    return SimpleNamespace(fetchone=lambda: ("snapshot",))
            return Connection()

    monkeypatch.setattr(corrections.Closing, "snapshot", lambda *_: {"id": "snapshot", "payload": {"rows": rows}})
    monkeypatch.setattr(corrections.Imports, "effective_sources", lambda *_: {"erp_receipts": source})
    service = corrections.ERPCorrections(Store())
    comparison = service.compare("2026-11")
    assert [(r["part"], r["status"]) for r in comparison["rows"]] == [
        ("28957-2JBB0", "transfer"), ("28957-2JAB0", "carryover")]
    request = dict(source_name="현대모비스(주)", destination_name="현대자동차(주)아산",
                   source_code="10008", destination_code="11028", operator="담당자",
                   lots=[dict(receipt="202611180036", line="3", lot="261118", lot_date="2026-11-18",
                              production_date="2026-11-16", returnable=80)])
    plan = service.preview("2026-11", "28957-2JBB0", request)
    assert plan["quantity"] == 80
    assert plan["jobs"][0]["production_date"] == "2026-11-16"
    assert len(plan["fingerprint"]) == 64
