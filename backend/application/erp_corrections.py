"""Connect finalized cutoff rows and registered ERP balances to a reviewed transfer."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Lock
from contextlib import contextmanager
from backend.application.erp_transfer_execution import run_key, _after_documents, _counts
from hashlib import sha256
import json
import logging
import os
import re
import sqlite3
from uuid import uuid4
from urllib.parse import urlsplit

from backend.adapters.erp import read_erp
from backend.adapters.erp_playwright import ERPBrowser, ERPFormError, integer
from backend.adapters.lock import AlreadyRunning
from backend.application.basis import normalized
from backend.application.closing import Closing
from backend.application.erp_transfer_execution import TransferJournal, run_transfer
from backend.application.erp_transfer_plan import plan_transfer
from backend.application.imports import Imports
from backend.domain.destinations import canonical_destination
from backend.domain.errors import WorkflowError


def fingerprint(payload):
    return sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def destination(value):
    if value == "현대자동차(주)아산":
        return "현대 아산"
    return canonical_destination(value)


def parse_erp_url(value):
    url = value.strip()
    try:
        fields = urlsplit(url)
        fields.port
    except ValueError:
        return None
    if (fields.scheme not in ("http", "https") or not fields.hostname or fields.username is not None
            or fields.query or fields.fragment):
        return None
    return url


class ERPCorrections:
    def __init__(self, store):
        self.store = store
        self.edit_lock=Lock()
        self.operation_lock=Lock()
        self.progress={}
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="erp-chrome")
        self.driver = self.context = self.page = None

    def connection_url(self):
        path = self.store.root / "erp-connection.json"
        if os.environ.get("CATALYST_ERP_URL"):
            return parse_erp_url(os.environ["CATALYST_ERP_URL"])
        if not path.is_file():
            return None
        return parse_erp_url(json.loads(path.read_text(encoding="utf-8"))["url"])

    def set_connection(self, value):
        url = parse_erp_url(value)
        if not url:
            raise WorkflowError("ERP_INVALID_URL", "http:// 또는 https://로 시작하는 ERP 접속 주소를 입력해 주세요.")
        path = self.store.root / "erp-connection.json"
        temporary = path.with_name(f".erp-connection-{uuid4().hex}.tmp")
        try:
            temporary.write_text(json.dumps({"url": url}), encoding="utf-8")
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
        return {"configured": True}

    def journal(self):
        return TransferJournal(self.store.root / "erp-transfer.sqlite")

    def history(self, month):
        self.store.get(month)
        return self.journal().work_history(month)

    def options(self, month, part):
        return {'price':None, 'stock':{}}

    @contextmanager
    def operation(self, month='', part='', stage='loading'):
        if not self.operation_lock.acquire(blocking=False):
            raise WorkflowError('ERP_BUSY','진행 중인 ERP 작업을 먼저 확인해 주세요.',409)
        try:
            self.progress=dict(month=month,part=part,stage=stage)
            yield
        finally:
            self.progress={}
            self.operation_lock.release()

    def active_work(self,month,work_id):
        db=self.journal()
        work=db.work(month,work_id)
        if not work or db.work_status(month,work_id) in ('complete','stale'):
            raise WorkflowError("ERP_WORK_MISSING","이미 종료되었거나 없는 작업입니다.",409)
        if not self.connection_url() or work.get('url')!=self.connection_url():
            raise WorkflowError("ERP_CONNECTION_CHANGED","작업을 시작한 ERP 주소를 확인해 주세요.",409)
        return work

    def resume(self, month, work_id):
        work=self.active_work(month,work_id)
        return self._submit(work_id, work)

    def recover(self, month, work_id, action='inspect', document=''):
        """Read-only diagnosis by default. Never issue a new ERP document here."""
        work=self.active_work(month,work_id)
        plan,request=work['plan'],work['request']
        db=self.journal()
        key=run_key(plan)
        jobs=plan['jobs']
        def check():
            with db.lock():
                b=self._browser(work['url'],plan['part'],request['source_code'],request['destination_code'],request['operator'])
                states=db.steps(key)
                pending=next(((i,s) for (i,s),v in states.items() if not v),None)
                if action=='link':
                    if not pending or not re.fullmatch(r'\d{8}\w{1,12}',document):
                        raise WorkflowError('ERP_RECOVERY','확인할 저장 단계와 전표번호를 확인해 주세요.')
                    i,stage=pending
                    previous={s:v for (idx,s),v in states.items() if idx==i and v}
                    if document in previous.values() or any(s == stage and v == document for (_, s), v in states.items()):
                        raise WorkflowError('ERP_RECOVERY','이미 사용한 전표번호입니다.')
                    b.confirm_open_document(jobs[i],stage,previous,document)
                    states[i,stage]=document
                actual=_counts(b.totals(month,plan['part']))
                expected=_after_documents(plan['expected_erp'],jobs,states)
                if action=='link':
                    if expected!=actual:raise WorkflowError('ERP_RECOVERY','저장 전표와 ERP 순입고가 다릅니다. 연결을 보류합니다.')
                    db.recorded(key,i,stage,document)
                    pending=None
                docs=[dict(lot=jobs[i]['lot'], original=jobs[i]['receipt'],stage=s,number=v)
                      for (i,s),v in states.items() if v]
                waiting=sum(j['quantity'] for i,j in enumerate(jobs) if states.get((i,'receipt')) and not states.get((i,'return')))
                done=sum(j['quantity'] for i,j in enumerate(jobs) if states.get((i,'return')))
                result=dict(part=plan['part'],source=plan['source'],destination=plan['destination'],quantity=plan['quantity'],
                            actual=actual,expected=expected,documents=docs,waiting=waiting,done=done,
                            pending=pending[1] if pending else None,can_resume=not pending and actual==expected,
                            checked_at=datetime.now().isoformat(timespec='seconds'),status='needs_check')
                if action=='close':
                    if not document.strip() or actual!=_counts(plan['expected_target']):
                        raise WorkflowError('ERP_RECOVERY','수동 완료 근거와 최종 거래처별 수량이 모두 필요합니다.')
                    result.update(status='complete',message='수동 처리 대조 완료 · '+document,can_resume=False,waiting=0)
                elif not pending and done==plan['quantity'] and actual==_counts(plan['expected_target']):
                    result.update(status='complete',can_resume=False)
                elif action=='cancel':
                    if pending:
                        raise WorkflowError('ERP_RECOVERY','저장 결과가 불분명해 취소할 수 없습니다. 기존 전표를 연결하거나 ERP에서 이동을 마친 뒤 수동 완료를 확인해 주세요.')
                    if not document.strip() or actual!=_counts(plan['expected_erp']):
                        raise WorkflowError('ERP_RECOVERY','취소 확인 근거 및 원래 수량으로 복구된 ERP 자료가 필요합니다.')
                    # Orders and deliveries don't affect receipt totals. They must be
                    # positively identified as cancelled, even if totals match.
                    verify = getattr(b, 'is_cancelled', None)
                    for (index, stage), number in states.items():
                        if stage in ('order', 'delivery'):
                            if not verify or verify(jobs[index], stage, number) is not True:
                                raise WorkflowError('ERP_RECOVERY', f'발주·납품 전표 {number}의 취소 상태가 확인되지 않아 보류했습니다. ERP에서 확인해 주세요.')
                    if states and _counts(b.totals(month, plan['part'])) != actual:
                        raise WorkflowError('ERP_RECOVERY', '취소 확인 중 ERP 수량이 바뀌어 보류했습니다. 다시 조회해 주세요.')
                    result.update(status='stale',message='취소·원상복구 확인 · '+document,can_resume=False)
                    db.cancel_work(work_id,key,result)
                    return result
                if action!='inspect' or result['status']=='complete':
                    db.finish_work(work_id,result)
                return result
        return self._run_browser(check)

    def saved_code(self, url, site):
        # Only use verified, unambiguous codes from this same ERP environment.
        with sqlite3.connect(self.journal().path) as conn:
            records=conn.execute("SELECT payload FROM approved_erp_work WHERE status='complete' ORDER BY rowid DESC LIMIT 500").fetchall()
        codes=set()
        for payload, in records:
            saved=json.loads(payload)
            if saved.get('url')!=url:continue
            for side in ('source','destination'):
                if saved['plan'].get(side)==site:
                    code=saved.get('request',{}).get(side+'_code')
                    if code:codes.add(code)
        return next(iter(codes)) if len(codes)==1 else ''

    def recommend(self,month,part,source_id):
        comparison=self.compare(month)
        row=next((r for r in comparison['rows'] if r['part']==part and r['status']=='transfer'),None)
        url=self.connection_url()
        if not row or not url or comparison['source_id']!=source_id:
            raise WorkflowError('ERP_CHANGED','이동 대상과 접속 주소를 다시 확인해 주세요.')
        opts=self.options(month,part)
        def lookup():
            browser=self._browser(url,row['raw_part'])
            browser.stock=opts['stock']
            browser.registered_price=opts['price']
            actual=_counts(browser.totals(month,row['raw_part']))
            if actual!=_counts(row['erp']):
                raise WorkflowError('ERP_STALE','목록과 ERP가 다릅니다. 현재 수량 다시 조회를 눌러 주세요.',409)
            lots,code=browser.source_lots(month,row['source'],destination=row['destination'])
            previous_code=self.saved_code(url,row['destination'])
            if not code and not getattr(browser,'ambiguous_destination',False):code=previous_code
            codes={x['source_code'] for x in lots}
            if len(codes)!=1 or not all(codes):
                raise WorkflowError('ERP_SOURCE','원입고 거래처 번호를 하나로 확인할 수 없습니다.')
            browser.source_code=next(iter(codes))
            needed=row['quantity']
            chosen=[]
            omitted=[]
            used={}
            for candidate in sorted(lots,key=lambda l:(l['received']!=row['quantity'],l['lot_date'],l['receipt'])):
                if not needed or len(chosen)>=30:break
                lot={k:candidate[k] for k in ('receipt','line','lot','lot_date')}
                self.progress=dict(month=month,part=part,stage='preflight',lot=lot['lot'])
                try:
                    details=browser.check_lot({**lot,'source':row['source']})
                except ERPFormError as exc:
                    if any(t in str(exc) for t in ('LOT 수불에','로트일','와 입고일')):
                        omitted.append(str(exc));continue
                    raise
                qty=details['returnable']
                if not qty or not details['production_date']:
                    omitted.append(f"{lot['lot']} · 반품 가능량 또는 생산일자 확인")
                    continue
                key=details['warehouse']+'|'+lot['lot']
                if key in opts['stock']:qty=min(qty,opts['stock'][key]-used.get(key,0))
                if qty<=0:continue
                qty=min(needed,qty)
                used[key]=used.get(key,0)+qty
                chosen.append(dict(lot,**{**details,'returnable':qty}))
                needed-=qty
            if not chosen and omitted:
                raise WorkflowError('ERP_LOTS',omitted[0])
            return dict(source_code=browser.source_code,destination_code=code,lots=chosen,shortage=needed,
                        omitted=omitted,price=opts['price'],stock=bool(opts['stock']))
        return self._run_browser(lookup)

    def stop(self):
        def close_browser():
            try:
                if self.context:
                    self.context.close()
            finally:
                if self.driver:
                    self.driver.stop()
        if self.driver or self.context:
            self.executor.submit(close_browser)
        self.executor.shutdown(wait=False)

    def _import_path(self, month):
        return self.store.root / "erp-sources" / (month + ".json")

    def import_latest(self, month, filename, content):
        self.store.get(month)
        if not filename or not filename.lower().endswith(".xlsx"):
            raise WorkflowError("ERP_XLSX_REQUIRED", "ERP 기간별구매거래처입고현황 엑셀 파일을 선택해 주세요.")
        parsed = read_erp(content, month, "erp_receipts")
        if parsed["status"] != "ready":
            message = parsed["issues"][0]["message"] if parsed["issues"] else "ERP 엑셀 구조를 확인해 주세요."
            raise WorkflowError("ERP_SOURCE_REVIEW", message)
        path = self._import_path(month)
        path.parent.mkdir(parents=True, exist_ok=True)
        source_id = sha256(content).hexdigest()
        original = path.parent / (source_id + ".xlsx")
        temporary = path.parent / (uuid4().hex + ".tmp")
        source = {"id": source_id, "filename": filename, "result": {"status": "ready"}, "records": parsed["records"]}
        try:
            if not original.exists():
                temporary.write_bytes(content)
                temporary.replace(original)
            temporary.write_text(json.dumps(source, ensure_ascii=False), encoding="utf-8")
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
        return self.compare(month)

    def compare(self, month):
        draft = self.store.get(month)
        if not draft["finalized"]:
            return {"rows": [], "ready": False, "message": "먼저 이 달 마감을 확정해 주세요."}
        with self.store.connect() as conn:
            ref = conn.execute("SELECT snapshot_id FROM draft_lock WHERE draft_id=?", (draft["id"],)).fetchone()
        if not ref:
            raise WorkflowError("ERP_SNAPSHOT_REQUIRED", "현재 마감 확정본을 찾을 수 없습니다.", 409)
        snapshot = Closing(self.store).snapshot(ref[0])
        local = self._import_path(month)
        source = (json.loads(local.read_text(encoding="utf-8")) if local.is_file()
                  else Imports(self.store).effective_sources(month, ("erp_receipts",)).get("erp_receipts"))
        if not source or source["result"]["status"] != "ready":
            return {"rows": [], "ready": False, "message": "최신 ERP 입고 현황을 자료 등록 메뉴에서 채택해 주세요."}
        ledger = {record["part"]: normalized(record) for record in source["records"]
                  if normalized(record)["included"]}
        rows = []
        for row in snapshot["payload"]["rows"]:
            part = row["part"]
            if part not in ledger or not row["active"]:
                continue
            evidence = ledger[part]
            expected_erp = {label: integer(qty) for label, qty in evidence["by_customer"].items()}
            labels = {}
            for label in expected_erp:
                site = destination(label)
                if site in labels:
                    labels[site] = None
                else:
                    labels[site] = label
            expected_target = {}
            for item in row["destinations"]:
                site, qty = destination(item["destination"]), integer(item["quantity"])
                if qty:
                    label = labels.get(site) or site
                    expected_target[label] = expected_target.get(label, 0) + qty
            current = {label: n for label, n in expected_erp.items() if n}
            hold_activity = bool(row.get("opening_lots") or integer(row.get("prior") or 0)) or any(
                integer(line.get(key) or 0)
                for line in row.get("pending", [])
                for key in ("opening", "new_hold", "released", "remaining")
            )
            if current == expected_target and not hold_activity:
                continue
            data = {"erp": expected_erp, "target": expected_target}
            base = {"part": part, "raw_part": evidence["raw_part"], **data}
            if hold_activity:
                rows.append({**base, "status": "carryover",
                             "message": "이월 또는 미마감 수량이 있어 변경분 확인이 필요합니다."})
                continue
            if any(value < 0 for value in expected_erp.values()):
                rows.append({**base, "status": "review", "message": "ERP에 음수 순입고가 있어 원전표 확인이 필요합니다."})
                continue
            plan = plan_transfer(month, part, expected_erp, expected_target, [])
            status = "transfer" if plan["status"] == "blocked" else plan["status"]
            if status == "matched":
                continue
            if status == "transfer" and destination(plan["source"]) == destination(plan["destination"]):
                status = "mapping_required"
            rows.append({**base, "status": status, "source": plan.get("source"),
                         "destination": plan.get("destination"), "quantity": plan.get("quantity")})
        return {"rows": rows, "ready": True, "snapshot": snapshot["id"], "source_id": source["id"],
                "filename": source["filename"], "configured": bool(self.connection_url())}

    def preview(self, month, part, request):
        comparison = self.compare(month)
        entry = next((r for r in comparison["rows"] if r["part"] == part and r["status"] == "transfer"), None)
        if not entry:
            raise WorkflowError("ERP_NOT_TRANSFER", "마감처만 변경하는 대상의 품번을 선택해 주세요.", 409)
        if entry.get("selection_id") != request.get("selection_id"):
            raise WorkflowError("ERP_PLAN_CHANGED", "이동 자료나 수량이 바뀌었습니다. 최신 목록에서 품번을 다시 선택해 주세요.", 409)
        if (entry["source"] != request["source_name"]
                or destination(entry["destination"]) != destination(request["destination_name"])):
            raise WorkflowError("ERP_CUSTOMER_CHANGED", "비교한 변경 전후 거래처를 다시 확인해 주세요.")
        if not re.fullmatch(r"R600[A-Z0-9]{5}-[A-Z0-9]{5}", entry["raw_part"]):
            raise WorkflowError("ERP_PART_REQUIRED", "원본 ERP의 R600 품번을 확인해 주세요.")
        source, target = entry["source"], entry["destination"]
        target_counts = dict(entry["target"])
        target_counts[request["destination_name"]] = target_counts.pop(target)
        receipts = [dict(part=entry["raw_part"], destination=source, **x) for x in request["lots"]]
        plan = plan_transfer(month, entry["raw_part"], entry["erp"], target_counts, receipts)
        original = {(x["receipt"], x["line"], x["lot"]): x for x in receipts}
        for job in plan["jobs"]:
            job["production_date"] = original[job["receipt"], job["line"], job["lot"]]["production_date"]
        plan['source_id']=comparison['source_id']
        if 'checked' in entry:plan['checked']=entry['checked']
        plan['options']=self.options(month,part)
        revision = fingerprint([self.connection_url(), comparison["snapshot"], comparison["source_id"], plan, request])
        return {**plan, "fingerprint": revision}

    def execute(self, month, part, request, expected_fingerprint):
        try:
            plan = self.preview(month, part, request)
        except (ValueError, ERPFormError) as exc:
            raise WorkflowError("ERP_INPUT_INVALID", str(exc)) from exc
        if plan["status"] != "review" or plan["fingerprint"] != expected_fingerprint:
            raise WorkflowError("ERP_PLAN_CHANGED", "ERP 변경 대상이나 원입고가 바뀌었습니다. 다시 검토해 주세요.", 409)
        url = self.connection_url()
        if not url:
            raise WorkflowError("ERP_NOT_CONFIGURED", "ERP 반영 화면에서 ERP 주소를 저장해 주세요.", 503)
        work = {"plan": plan, "request": request, "url": url}
        try:
            db=self.journal()
            if db.work_status(month, expected_fingerprint) not in (None,'stale'):
                raise WorkflowError('ERP_EXISTS','이미 요청한 작업입니다. 처리 이력을 확인해 주세요.',409)
            db.approve(expected_fingerprint, month, part, work)
        except sqlite3.IntegrityError as exc:
            raise WorkflowError("ERP_ACTIVE_WORK", "이 품번에 이어서 처리할 ERP 작업이 있습니다. 이력에서 기존 작업을 확인해 주세요.", 409) from exc
        return self._submit(expected_fingerprint, work)

    def _submit(self, work_id, work):
        url = self.connection_url()
        if not url:
            raise WorkflowError("ERP_NOT_CONFIGURED", "ERP 반영 화면에서 ERP 주소를 저장해 주세요.", 503)
        if work.get("url") != url:
            raise WorkflowError("ERP_CONNECTION_CHANGED", "이 작업을 시작한 ERP 주소가 바뀌었습니다. 원래 주소에서 이어서 처리해 주세요.", 409)
        def run():
            result = self._execute(url, work["plan"], work["request"])
            result['checked_at']=datetime.now().isoformat(timespec='seconds')
            self.journal().finish_work(work_id, result)
            return result
        return self._run_browser(run)

    def source_lots(self, month, part, with_details=False):
        comparison = self.compare(month)
        entry = next((row for row in comparison["rows"] if row["part"] == part and row["status"] == "transfer"), None)
        url = self.connection_url()
        if not entry or not url:
            raise WorkflowError("ERP_LOOKUP_NOT_READY", "ERP 연결 주소와 마감처 변경 대상 품번을 확인해 주세요.", 409)
        def lookup():
            browser = self._browser(url, entry["raw_part"])
            if with_details:
                lots, destination_code = browser.source_lots(month, entry["source"],
                    destination=entry["destination"], quantity=entry["quantity"])
            else:
                lots, destination_code = browser.source_lots(month, entry["source"]), ""
            codes = {lot.pop("source_code") for lot in lots}
            return {"lots": lots, "source_code": next(iter(codes)) if len(codes) == 1 else "",
                    **({"destination_code": destination_code} if with_details else {})}
        return self._run_browser(lookup)

    def check_lot(self, month, part, lot):
        entry = next((row for row in self.compare(month)["rows"]
                      if row["part"] == part and row["status"] == "transfer"), None)
        url = self.connection_url()
        if not entry or not url or lot["lot_date"][:7] != month:
            raise WorkflowError("ERP_LOOKUP_NOT_READY", "마감월, 이동 대상 품번과 ERP 연결을 확인해 주세요.", 409)

        def lookup():
            browser = self._browser(url, entry["raw_part"], lot["source_code"])
            opts=self.options(month,part)
            browser.stock=opts['stock']
            browser.registered_price=opts['price']
            return browser.check_lot({**lot, "source": entry["source"]})

        return self._run_browser(lookup)

    def _browser(self, url, part, source_code="", destination_code="", operator=""):
        if not self.context or not self.context.pages:
            from playwright.sync_api import sync_playwright
            if not self.driver:
                self.driver = sync_playwright().start()
            self.context = self.driver.chromium.launch_persistent_context(
                str(self.store.root / "erp-browser"), channel="chrome", headless=False,
                no_viewport=True, args=["--start-maximized"], timeout=15000)
        if not self.page or self.page.is_closed():
            self.page = self.context.pages[0]
        self.page.set_default_timeout(6000)
        current, expected = urlsplit(self.page.url), urlsplit(url)
        if (current.scheme, current.netloc) != (expected.scheme, expected.netloc):
            self.page.goto(url, wait_until="domcontentloaded", timeout=15000)
        browser = ERPBrowser(self.page, url, part, source_code, destination_code, operator)
        browser.ready()
        return browser

    def _run_browser(self, task):
        try:
            return self.executor.submit(task).result()
        except WorkflowError:
            raise
        except ImportError as exc:
            raise WorkflowError("ERP_PLAYWRIGHT_REQUIRED", "setup.ps1로 Python Playwright를 설치해 주세요.", 503) from exc
        except (ERPFormError, AlreadyRunning) as exc:
            raise WorkflowError("ERP_BLOCKED", str(exc), 409) from exc
        except Exception as exc:
            logging.getLogger(__name__).exception("ERP browser operation failed")
            raise WorkflowError("ERP_BROWSER", "ERP 브라우저 상태를 확인해 주세요. 저장을 다시 시도하기 전에 전표와 처리 이력을 확인해 주세요.", 503) from exc

    def _execute(self, url, plan, request):
        browser = self._browser(url, plan["part"], request["source_code"],
                                request["destination_code"], request["operator"])
        opts=plan.get('options',{})
        browser.stock=opts.get('stock',{})
        browser.registered_price=opts.get('price')
        def progress(index,stage,steps):
            jobs=plan['jobs']
            self.progress=dict(stage=stage,month=plan['month'],part=plan['part'],lot=jobs[index]['lot'],
                index=index+1,total=len(jobs),last=next((v for v in reversed(list(steps.values())) if v),None),
                waiting=sum(j['quantity'] for i,j in enumerate(jobs) if steps.get((i,'receipt')) and not steps.get((i,'return'))))
        return run_transfer(plan, self.journal(), browser,progress)
