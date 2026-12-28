"""Run one reviewed ERP correction, journaling each external commit."""
from contextlib import closing
from datetime import date
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

from backend.adapters.lock import WorkspaceLock
from backend.application.erp_transfer_plan import check_lot_day


STAGES = ("order", "delivery", "receipt", "return")


class SaveRejected(RuntimeError):
    """ERP positively rejected the save and no document was created."""


def _hash(values):
    return sha256(json.dumps(values, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _counts(counts):
    return {key: value for key, value in counts.items() if value}


class TransferJournal:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS erp_transfer_run (
                id TEXT PRIMARY KEY, baseline TEXT NOT NULL, target TEXT NOT NULL
            )""")
            conn.execute("""CREATE TABLE IF NOT EXISTS erp_transfer_step (
                run_id TEXT NOT NULL, lot_index INTEGER NOT NULL, stage TEXT NOT NULL,
                document TEXT, PRIMARY KEY (run_id, lot_index, stage)
            )""")

            conn.execute("""CREATE TABLE IF NOT EXISTS approved_erp_work (
                id TEXT PRIMARY KEY, month TEXT NOT NULL, part TEXT NOT NULL,
                payload TEXT NOT NULL, status TEXT NOT NULL, result TEXT
            )""")
            conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS active_erp_work
                ON approved_erp_work(month, part) WHERE status NOT IN ('complete', 'stale')""")

    def approve(self, work_id, month, part, payload):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("""INSERT INTO approved_erp_work VALUES (?, ?, ?, ?, 'approved', NULL)
                ON CONFLICT(id) DO UPDATE SET status='approved', result=NULL, payload=excluded.payload WHERE approved_erp_work.status='stale'""", (work_id, month, part, json.dumps(payload, ensure_ascii=False)))

    def cancel_work(self,work_id,key,result):
        # Keep the canceled run and all step evidence under an archived key.
        from uuid import uuid4
        archived='canceled-'+uuid4().hex
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("UPDATE erp_transfer_run SET id=? WHERE id=?", (archived,key))
            conn.execute("UPDATE erp_transfer_step SET run_id=? WHERE run_id=?", (archived,key))
            conn.execute("UPDATE approved_erp_work SET id=?,status='stale',result=? WHERE id=?",
                         (archived,json.dumps(result,ensure_ascii=False),work_id))

    def work_status(self, month, work_id):
        with closing(sqlite3.connect(self.path)) as conn:
            row = conn.execute("SELECT status FROM approved_erp_work WHERE month=? AND id=?", (month,work_id)).fetchone()
            return row[0] if row else None

    def work(self, month, work_id):
        with closing(sqlite3.connect(self.path)) as conn:
            row = conn.execute("SELECT payload FROM approved_erp_work WHERE month=? AND id=?", (month, work_id)).fetchone()
            return json.loads(row[0]) if row else None

    def work_history(self, month):
        with closing(sqlite3.connect(self.path)) as conn:
            return [dict(id=key, part=part, status=status, result=json.loads(result) if result else None)
                    for key, part, status, result in conn.execute(
                        "SELECT id, part, status, result FROM approved_erp_work WHERE month=? ORDER BY rowid DESC", (month,))]

    def finish_work(self, work_id, result):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            status = result["status"]
            if status == "stale" and result.get("documents"):
                status = "needs_check"
            conn.execute("UPDATE approved_erp_work SET status=?, result=? WHERE id=?",
                         (status, json.dumps(result, ensure_ascii=False), work_id))

    def lock(self):
        return WorkspaceLock(self.path.parent / (self.path.name + ".lock"))

    def baseline(self, run_id, before, after):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            row = conn.execute("SELECT baseline, target FROM erp_transfer_run WHERE id=?", (run_id,)).fetchone()
            if row:
                return tuple(json.loads(value) for value in row)
            conn.execute("INSERT INTO erp_transfer_run VALUES (?, ?, ?)",
                         (run_id, json.dumps(before), json.dumps(after)))
            return before, after

    def steps(self, run_id):
        with closing(sqlite3.connect(self.path)) as conn:
            return {(index, stage): number for index, stage, number in conn.execute(
                "SELECT lot_index, stage, document FROM erp_transfer_step WHERE run_id=? ORDER BY lot_index, CASE stage WHEN 'order' THEN 1 WHEN 'delivery' THEN 2 WHEN 'receipt' THEN 3 ELSE 4 END", (run_id,))}

    def pending(self, run_id, index, stage):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("INSERT INTO erp_transfer_step VALUES (?, ?, ?, NULL)", (run_id, index, stage))

    def recorded(self, run_id, index, stage, number):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("UPDATE erp_transfer_step SET document=? WHERE run_id=? AND lot_index=? AND stage=?",
                         (number, run_id, index, stage))

    def rejected(self, run_id, index, stage):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("DELETE FROM erp_transfer_step WHERE run_id=? AND lot_index=? AND stage=? AND document IS NULL",
                         (run_id, index, stage))


def _validate(plan):
    if plan.get("status") != "review" or not plan.get("jobs"):
        raise ValueError("검토 가능한 마감처 변경 작업이 필요합니다.")
    source, destination = plan["source"], plan["destination"]
    quantity = plan["quantity"]
    if source == destination or type(quantity) is not int or quantity < 1:
        raise ValueError("변경 전후 마감처와 수량을 확인해 주세요.")
    if plan["differences"] != {source: -quantity, destination: quantity}:
        raise ValueError("변경 수량이 마감 차이와 일치해야 합니다.")
    identities = set()
    for job in plan["jobs"]:
        day = job["lot_date"]
        if (
            date.fromisoformat(day).isoformat() != day or day[:7] != plan["month"]
            or job["dates"] != dict.fromkeys(STAGES, day)
            or (job["part"], job["source"], job["destination"]) != (plan["part"], source, destination)
            or type(job["quantity"]) is not int or job["quantity"] <= 0
            or not all(isinstance(job.get(key), str) and job[key].strip() for key in ("receipt", "line", "lot"))
        ):
            raise ValueError("원입고 전표, 로트와 네 날짜를 확인해 주세요.")
        check_lot_day(job['lot'], day)
        identity = (job["receipt"], job["lot"])
        if identity in identities:
            raise ValueError("한 실행에서 같은 원입고 로트를 여러 번 처리할 수 없습니다.")
        identities.add(identity)
    if sum(job["quantity"] for job in plan["jobs"]) != quantity:
        raise ValueError("로트별 수량과 전체 변경 수량이 다릅니다.")


def _after_documents(baseline, jobs, states):
    counts = dict(baseline)
    for index, job in enumerate(jobs):
        for stage, side, direction in (("receipt", "destination", 1), ("return", "source", -1)):
            if states.get((index, stage)):
                name = job[side]
                counts[name] = counts.get(name, 0) + direction * job["quantity"]
    return _counts(counts)


def run_key(plan):
    return _hash([plan["month"], plan["part"], _counts(plan["expected_erp"]), _counts(plan["expected_target"]), [
        [job[key] for key in ("receipt", "line", "lot", "quantity")] for job in plan["jobs"]
    ]])


def run_transfer(plan, journal, erp, progress=None):
    """A positive save rejection is retryable. An unknown save must be found first."""
    _validate(plan)
    month, part, jobs = plan["month"], plan["part"], plan["jobs"]
    expected = _counts(plan["expected_erp"])
    target = _counts(plan["expected_target"])
    run_id = run_key(plan)
    def notify(index, stage):
        if progress:
            progress(index, stage, journal.steps(run_id))

    def result(status, **extra):
        documents = [
            dict(lot=jobs[index]["lot"], original=jobs[index]["receipt"], stage=stage, number=number)
            for (index, stage), number in journal.steps(run_id).items() if number
        ]
        return dict(run_id=run_id, status=status, documents=documents, **extra)

    with journal.lock():
        states = journal.steps(run_id)
        if not states:
            observed = _counts(erp.totals(month, part))
            if observed != expected:
                return result("stale", actual=observed)
            for index, job in enumerate(jobs):
                notify(index, "preflight")
                try:
                    erp.preflight(job)
                except Exception as exc:
                    return result("stale", stage="preflight", lot=job["lot"], message=str(exc))
        expected, target = journal.baseline(run_id, expected, target)
        resume_checked = not states

        for index, job in enumerate(jobs):
            previous = {}
            for stage in STAGES:
                notify(index, stage)
                key = (index, stage)
                marker = "CM-" + _hash([run_id, index, stage])[:24]
                known = states.get(key)
                try:
                    if key in states:
                        number = erp.find(job, stage, marker, previous, known)
                        if not number or (known and number != known):
                            return result("needs_check", stage=stage, lot=job["lot"], marker=marker)
                    else:
                        if not resume_checked:
                            actual = _counts(erp.totals(month, part))
                            resume_expected = _after_documents(expected, jobs, journal.steps(run_id))
                            if actual != resume_expected:
                                return result("stale", actual=actual, expected=resume_expected)
                            resume_checked = True
                        if stage == "receipt":
                            erp.preflight(job)
                        if stage in ('receipt','return','order'):
                            actual = _counts(erp.totals(month, part))
                            check = _after_documents(expected, jobs, journal.steps(run_id))
                            if actual != check:
                                return result("totals_mismatch", stage=stage, lot=job["lot"], actual=actual,
                                              expected=check, message="거래처 수량 변동으로 다음 저장 전에 중단했습니다.")
                        # Prepare and verify the form before marking the save as uncertain.
                        if hasattr(erp, "prepare"):
                            erp.prepare(job, stage, marker, previous)
                        journal.pending(run_id, index, stage)
                        try:
                            number = erp.save(job, stage, marker, previous)
                        except SaveRejected as exc:
                            journal.rejected(run_id, index, stage)
                            return result("rejected", stage=stage, lot=job["lot"], message=str(exc))
                        if not number:
                            return result("needs_check", stage=stage, lot=job["lot"], marker=marker)
                    journal.recorded(run_id, index, stage, number)
                except Exception as exc:
                    status = "needs_check" if key in journal.steps(run_id) else "blocked"
                    return result(status, stage=stage, lot=job["lot"], marker=marker, message=str(exc))
                previous[stage] = number
            if any(i > index for i,_ in states):
                continue
            notify(index, "verify")
            try:
                actual = _counts(erp.totals(month, part))
            except Exception as exc:
                return result("needs_check", stage="verify", lot=job["lot"], message=str(exc))
            check = _after_documents(expected, jobs, journal.steps(run_id))
            if actual != check:
                return result("totals_mismatch", actual=actual, expected=check, lot=job["lot"], stage="verify",
                              message="로트 처리 후 거래처별 수량이 달라 중단했습니다.")
        return result("complete" if actual == target else "totals_mismatch", actual=actual, expected=target)
