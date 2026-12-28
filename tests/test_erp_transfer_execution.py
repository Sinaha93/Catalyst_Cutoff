import sqlite3

import pytest

from backend.application.erp_transfer_execution import SaveRejected, TransferJournal, run_transfer
from backend.application.erp_transfer_plan import plan_transfer


def plan():
    return plan_transfer("2026-11", "PART", {"OLD": 100}, {"NEW": 100}, [
        {"part": "PART", "destination": "OLD", "returnable": 60,
         "receipt": "R1", "line": "1", "lot": "261118", "lot_date": "2026-11-18"},
        {"part": "PART", "destination": "OLD", "returnable": 40,
         "receipt": "R2", "line": "1", "lot": "261120", "lot_date": "2026-11-20"},
    ])


class FakeERP:
    def __init__(self):
        self.calls = []
        self.docs = {}
        self.fail = None
        self.counts = {"OLD": 100}
        self.lose_confirmation = False

    def preflight(self, job):
        pass

    def find(self, job, stage, marker, previous, document):
        return self.docs.get(marker)

    def save(self, job, stage, marker, previous):
        self.calls.append((job["lot"], stage))
        if self.fail == (job["lot"], stage):
            raise OSError("ERP 연결 끊김")
        number = f"T{len(self.calls)}"
        self.docs[marker] = number
        if stage in ("receipt", "return"):
            key = job["destination"] if stage == "receipt" else job["source"]
            delta = job["quantity"] if stage == "receipt" else -job["quantity"]
            self.counts[key] = self.counts.get(key, 0) + delta
        if self.lose_confirmation:
            self.lose_confirmation = False
            raise OSError("응답 끊김")
        return number

    def totals(self, month, part):
        return self.counts.copy()


def test_two_lots_in_receipt_first_order(tmp_path):
    erp = FakeERP()
    db = TransferJournal(tmp_path / "erp.sqlite")
    result = run_transfer(plan(), db, erp)
    assert result["status"] == "complete"
    assert len(result["documents"]) == 8
    assert erp.calls == [(lot, stage) for lot in ("261118", "261120")
                         for stage in ("order", "delivery", "receipt", "return")]
    assert erp.counts == {"OLD": 0, "NEW": 100}
    assert run_transfer(plan(), db, erp)["status"] == "complete"
    assert len(erp.calls) == 8


def test_lost_save_response_recovers_without_repeating_save(tmp_path):
    db = TransferJournal(tmp_path / "erp.sqlite")
    erp = FakeERP()
    erp.lose_confirmation = True
    assert run_transfer(plan(), db, erp)["status"] == "needs_check"
    assert run_transfer(plan(), db, erp)["status"] == "complete"
    assert erp.calls.count(("261118", "order")) == 1


def test_uncertain_save_cannot_be_repeated_on_missing_result(tmp_path):
    db = TransferJournal(tmp_path / "erp.sqlite")
    erp = FakeERP()
    erp.fail = ("261118", "return")
    assert run_transfer(plan(), db, erp)["status"] == "needs_check"
    assert run_transfer(plan(), db, erp)["status"] == "needs_check"
    assert erp.calls == [("261118", stage) for stage in ("order", "delivery", "receipt", "return")]
    assert erp.counts == {"OLD": 100, "NEW": 60}


def test_stale_erp_counts_prevent_first_save(tmp_path):
    db = TransferJournal(tmp_path / "erp.sqlite")
    erp = FakeERP()
    erp.counts["NEW"] = 20
    assert run_transfer(plan(), db, erp)["status"] == "stale"
    assert not erp.calls


def test_insufficient_returnable_quantity_blocks_all_saves_and_allows_new_lot(tmp_path):
    class DepletedOriginal(FakeERP):
        def preflight(self, job):
            if job["receipt"] == "R2":
                raise ValueError("반품 가능 수량 0개")

    erp = DepletedOriginal()
    journal = TransferJournal(tmp_path / "erp.sqlite")
    result = run_transfer(plan(), journal, erp)
    assert result["status"] == "stale"
    assert result["stage"] == "preflight"
    assert result["lot"] == "261120"
    assert "반품 가능 수량 0개" in result["message"]
    assert not erp.calls



def test_erp_rejection_resumes_from_return_without_duplicate_receipt(tmp_path):
    class RejectReturnOnce(FakeERP):
        def save(self, job, stage, marker, previous):
            if stage == "return" and self.fail:
                self.fail = None
                raise SaveRejected("현재고 부족")
            return super().save(job, stage, marker, previous)

    erp = RejectReturnOnce()
    erp.fail = True
    path = tmp_path / "erp.sqlite"
    assert run_transfer(plan(), TransferJournal(path), erp)["status"] == "rejected"
    assert erp.counts == {"OLD": 100, "NEW": 60}
    assert run_transfer(plan(), TransferJournal(path), erp)["status"] == "complete"
    assert erp.calls.count(("261118", "receipt")) == 1


def test_approved_work_is_found_after_reopen_and_conflicts_are_blocked(tmp_path):
    path = tmp_path / "erp.sqlite"
    journal = TransferJournal(path)
    journal.approve("a", "2026-11", "PART", {"plan": plan()})
    with pytest.raises(sqlite3.IntegrityError):
        journal.approve("b", "2026-11", "PART", {"plan": plan()})
    reopened = TransferJournal(path)
    assert reopened.work("2026-11", "a")["plan"]["quantity"] == 100
    assert reopened.work_history("2026-11")[0]["status"] == "approved"
