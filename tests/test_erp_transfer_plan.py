from datetime import date

import pytest

from backend.application.erp_transfer_plan import plan_transfer


def lot(number, date_string, available):
    return {
        "receipt": number, "line": "1", "lot": number,
        "lot_date": date_string, "part": "CAT", "destination": "모비스",
        "returnable": available,
    }


def test_uses_two_lots_and_applies_lot_date_to_all_documents():
    result = plan_transfer("2026-11", "CAT", {"모비스": 120}, {"아산": 120},
                           [lot("B", "2026-11-18", 65), lot("A", "2026-11-11", 80)])
    assert result["status"] == "review"
    assert [(x["quantity"], x["receipt"]) for x in result["jobs"]] == [(80, "A"), (40, "B")]
    for row in result["jobs"]:
        assert set(row["dates"]) == {"order", "delivery", "receipt", "return"}
        assert set(row["dates"].values()) == {row["lot_date"]}
        assert date.fromisoformat(row["lot_date"]).month == 11


def test_shortage_produces_no_partial_jobs_and_does_not_use_prior_month():
    result = plan_transfer("2026-11", "CAT", {"모비스": 120}, {"아산": 120},
                           [lot("A", "2026-11-11", 80), lot("B", "2026-10-30", 65)])
    assert (result["status"], result["shortage"], result["jobs"]) == ("blocked", 40, [])


def test_duplicate_receipt_lot_cannot_be_counted_twice():
    row = lot("A", "2026-11-11", 80)
    with pytest.raises(ValueError, match="중복"):
        plan_transfer("2026-11", "CAT", {"모비스": 120}, {"아산": 120}, [row, row])


def test_quantity_difference_does_not_become_a_transfer():
    result = plan_transfer("2026-11", "CAT", {"모비스": 80}, {"아산": 120}, [])
    assert result["status"] == "quantity_difference"
    assert result["jobs"] == []


def test_multiple_possible_destinations_requires_review():
    result = plan_transfer("2026-11", "CAT", {"모비스": 80}, {"아산": 50, "울산": 30}, [])
    assert result["status"] == "mapping_required"
    assert result["jobs"] == []
