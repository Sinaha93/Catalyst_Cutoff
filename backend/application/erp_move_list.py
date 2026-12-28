"""Run ERP corrections from a reviewed move sheet without a monthly closing."""
from datetime import date, datetime
from hashlib import sha256
from io import BytesIO
import json
import re
from uuid import uuid4

from openpyxl import load_workbook

from backend.adapters.heesung import validate_xlsx
from backend.application.erp_corrections import ERPCorrections, fingerprint
from backend.domain.errors import WorkflowError


HEADERS = ("ERP 품번", "현재 ERP 수량", "변경 후 11월 ERP 수량", "줄일 마감처 / 수량",
           "늘릴 마감처 / 수량", "이동 수량")
CUSTOMERS = {
    "전주": "현대자동차(주)전주", "모비스": "현대모비스(주)", "광명": "기아(주)-광명", "광주": "기아(주)-광주",
    "화성": "기아(주)-화성", "세종": "에스제이지세종(주)", "위아": "현대위아(주)",
    "울산": "현대자동차(주)울산", "아산": "현대자동차(주)아산",
    "직거래": "희성촉매(주)", "글로비스": "현대글로비스(주)",
}


def clean(counts):
    return {k:v for k,v in counts.items() if v}


def stock_parts(source):
    """None means no file was supplied. An empty file covers no parts."""
    if not source.get('stock') and 'stock' not in source.get('inputs', {}):
        return None
    return {k.split('|', 1)[0] for k in source.get('stock', {})}


def direct_issue(before, target, current):
    direct = CUSTOMERS['직거래']
    if current.get(direct, 0) != before.get(direct, 0) or current.get(direct, 0) != target.get(direct, 0):
        return '희성 직거래 수량이 달라 이동을 보류했습니다. 최신 입고현황과 마감자료를 다시 대조해 주세요.'


def can_reassign(source, part, history):
    # Only work from this import can commit this particular allocation.
    old = set(source.get('prior_work', []))
    return not any(w['part'] == part and w['status'] != 'stale' and w['id'] not in old for w in history)


def stamp():
    return datetime.now().isoformat(timespec='seconds')


def suggest(sources, destinations):
    # Prefer exact pairs, then consume the largest available bucket.
    a,b=dict(sources),dict(destinations)
    actions=[]
    while a and b:
        src,dst=max(((s,d) for s in a for d in b),key=lambda pair:(
            a[pair[0]]==b[pair[1]], min(a[pair[0]],b[pair[1]])))
        q=min(a[src],b[dst])
        actions.append(dict(source=src,destination=dst,quantity=q))
        a[src]-=q
        b[dst]-=q
        a,b=clean(a),clean(b)
    return actions


def quantities(value):
    if not isinstance(value, str):
        raise ValueError("마감처별 수량이 비어 있습니다.")
    counts = {}
    for cell in value.split("/"):
        match = re.fullmatch(r"(.+?)\s+(\d{1,3}(?:,\d{3})+|\d+)", cell.strip())
        if not match:
            raise ValueError("마감처와 수량을 ‘울산 100 / 광주 20’ 형식으로 확인해 주세요.")
        label, quantity = match.groups()
        customer = CUSTOMERS.get(label, label)
        if customer not in CUSTOMERS.values() or customer in counts:
            raise ValueError(f"마감처를 식별할 수 없거나 중복되었습니다. ({label})")
        counts[customer] = int(quantity.replace(",", ""))
    return counts


def differences(before, target):
    changes = {name: target.get(name, 0) - before.get(name, 0) for name in before.keys() | target.keys()}
    return ({k: -v for k, v in sorted(changes.items()) if v < 0},
            {k: v for k, v in sorted(changes.items()) if v > 0})


def next_move(before, target, route=None):
    sources, destinations = differences(before, target)
    row = {"erp": before, "target": target}
    if sum(sources.values()) != sum(destinations.values()):
        return {**row, "status": "quantity_difference", "message": "변경 전후 총수량이 다릅니다."}
    if not sources and not destinations:
        return {**row, "status": "complete", "message": "ERP 반영 완료"}
    if not route and len(sources) > 1 and len(destinations) > 1:
        return {**row, "status": "mapping_required", "sources": sources, "destinations": destinations,
                "message": "출발·도착 마감처와 이번에 이동할 수량을 지정해 주세요."}
    if route:
        source, destination, quantity = route
        if not 0 < quantity <= min(sources.get(source, 0), destinations.get(destination, 0)):
            raise ValueError("출발지 잔여 수량과 도착지 필요 수량 이내로 입력해 주세요.")
    else:
        source, destination = next(iter(sources)), next(iter(destinations))
        quantity = min(sources[source], destinations[destination])
    after = dict(before)
    after[source] -= quantity
    after[destination] = after.get(destination, 0) + quantity
    return {**row, "target": after, "status": "transfer", "source": source,
            "destination": destination, "quantity": quantity, "final_target": target}


def read_moves(content, month):
    validate_xlsx(content)
    with BytesIO(content) as stream:
        book = load_workbook(stream, read_only=True, data_only=True, keep_links=False)
        try:
            if "ERP 이동" not in book.sheetnames:
                raise ValueError("‘ERP 이동’ 시트가 있는 마감처 이동 목록을 선택해 주세요.")
            sheet = book["ERP 이동"]
            if (sheet.max_row or 0) > 20000:
                raise ValueError("이동 목록은 20,000행까지 읽을 수 있습니다.")
            year, month_number = map(int, month.split("-"))
            if not str(sheet["A1"].value).startswith(f"{year}년 {month_number}월 "):
                raise ValueError("선택한 마감월과 엑셀 첫 줄의 연월이 다릅니다.")
            rows = sheet.iter_rows(min_row=5, max_col=6, values_only=True)
            header = next(rows, ())
            expected = (*HEADERS[:2], f"변경 후 {month_number}월 ERP 수량", *HEADERS[3:])
            if header != expected:
                raise ValueError("‘ERP 이동’ 시트의 5행 머리글을 확인해 주세요.")
            parts = {}
            for number, (part, before, target, outgoing, incoming, qty) in enumerate(rows, 6):
                if all(value is None for value in (part, before, target, outgoing, incoming, qty)):
                    continue
                try:
                    if not isinstance(part, str) or not re.fullmatch(r"R600[A-Z0-9]{5}-[A-Z0-9]{5}", part) or part in parts:
                        raise ValueError("ERP 품번이 잘못되었거나 중복되었습니다.")
                    before, target = quantities(before), quantities(target)
                    sources, destinations = differences(before, target)
                    if (not sources or not destinations or sources != quantities(outgoing)
                            or destinations != quantities(incoming) or type(qty) is not int
                            or qty != sum(sources.values()) or qty != sum(destinations.values())):
                        raise ValueError("현재·변경 후 수량과 이동 수량이 서로 일치하지 않습니다.")
                    parts[part] = {"before": before, "target": target}
                except ValueError as exc:
                    raise ValueError(f"ERP 이동 {number}행 · {exc}") from exc
            if not parts:
                raise ValueError("‘ERP 이동’ 시트에 이동할 품목이 없습니다.")
            return parts
        finally:
            book.close()


class ERPMoveList(ERPCorrections):
    def __init__(self, store):
        super().__init__(store)
        self.staged = {}

    def _path(self, month):
        self.check_month(month)
        return self.store.root / f"move-list-{month}.json"

    @staticmethod
    def check_month(month):
        try:
            if date.fromisoformat(month + "-01").isoformat()[:7] == month:
                return
        except ValueError:
            pass
        raise WorkflowError("ERP_MONTH_INVALID", "마감월을 YYYY-MM 형식으로 지정해 주세요.")

    def _source(self, month):
        path = self._path(month)
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None

    def _save(self, month, source):
        path = self._path(month)
        temporary = path.with_name(f".move-list-{uuid4().hex}.tmp")
        try:
            temporary.write_text(json.dumps(source, ensure_ascii=False), encoding="utf-8")
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)

    def import_latest(self, month, filename, content):
        self.check_month(month)
        if not filename.lower().endswith(".xlsx"):
            raise WorkflowError("ERP_XLSX_REQUIRED", "ERP 마감처 이동 목록 엑셀을 선택해 주세요.")
        try:
            parts = read_moves(content, month)
        except ValueError as exc:
            raise WorkflowError("ERP_MOVE_LIST_INVALID", str(exc)) from exc
        except WorkflowError:
            raise
        except Exception as exc:
            raise WorkflowError("ERP_MOVE_LIST_INVALID", "이동 목록 엑셀을 열 수 없습니다.") from exc
        source_id = sha256(content).hexdigest()
        with self.edit_lock:
            source = self._source(month)
            if not source or source["id"] != source_id:
                if any(work["status"] not in ("complete", "stale") for work in self.history(month)):
                    raise WorkflowError("ERP_ACTIVE_WORK", "처리 중인 ERP 작업을 마친 후 새 목록을 불러와 주세요.", 409)
                from contextlib import closing
                with closing(load_workbook(BytesIO(content),read_only=True,data_only=True,keep_links=False)) as book:
                    notes=[]
                    for title in ('확인·이동 제외','보고서용 전월 이월'):
                        if title not in book: continue
                        for r in book[title].iter_rows(min_row=6,max_col=6,values_only=True):
                            if any(r):notes.append(title+' · '+' · '.join(str(x) for x in r if x))
                self._save(month, {"id": source_id, "filename": filename, "parts": parts, "routes": {},'notes':notes,
                                   'prior_work':[w['id'] for w in self.history(month)]})
        return self.compare(month)

    def set_route(self, month, part, route):
        with self.edit_lock:
            source = self._source(month)
            row = next((row for row in self.compare(month)["rows"] if row["part"] == part), None)
            if not row or (route and row["status"] != "mapping_required") or (not route and not row["manual_route"]):
                raise WorkflowError("ERP_ROUTE_NOT_REQUIRED", "경로를 지정할 품번을 다시 확인해 주세요.", 409)
            if any(work["part"] == part and work["status"] not in ("complete", "stale") for work in self.history(month)):
                raise WorkflowError("ERP_ACTIVE_WORK", "진행 중인 전표 작업을 마친 후 경로를 바꿔 주세요.", 409)
            if route:
                try:
                    next_move(row["erp"], row["target"], route)
                except ValueError as exc:
                    raise WorkflowError("ERP_ROUTE_INVALID", str(exc)) from exc
                source["routes"][part] = {"before": row["erp"], "route": route}
            else:
                source["routes"].pop(part, None)
            source['parts'][part]['revision'] = uuid4().hex
            self._save(month, source)
        return self.compare(month)

    def stage(self, month, role, filename, content, *, um_final=False):
        from backend.application.erp_materials import read_file
        self.check_month(month)
        if role in ('hs','um'):
            yy,mm=month.split('-')
            label=re.search(r'(?<!\d)(\d{2}|\d{4})년\s*(\d{1,2})월',filename)
            if label and (int(label[1])%100!=int(yy)%100 or int(label[2])!=int(mm)):
                raise WorkflowError('ERP_INPUT','파일명의 연월과 선택한 마감월이 다릅니다.')
        if role not in ('hs','um','erp','stock','price','carry','mobis') or not filename.lower().endswith(('.xlsx','.xlsm')):
            raise WorkflowError('ERP_INPUT','자료 종류에 맞는 엑셀을 선택해 주세요.')
        try:
            data = read_file(role, month, content, um_final=role == 'um' and um_final)
            if not data: raise ValueError('자료에 읽을 수 있는 품번이 없습니다.')
        except WorkflowError:
            raise
        except Exception as exc:
            raise WorkflowError('ERP_INPUT', f'{filename} · {exc}') from exc
        token = fingerprint([sha256(content).hexdigest(), role == 'um' and um_final])
        with self.edit_lock:
            self.staged[month,role]=(token,filename,data)
        return dict(id=token, count=len(data))

    def build(self, month, inputs, refresh, current_id):
        from backend.application.erp_materials import compare_materials
        self.check_month(month)
        with self.edit_lock:
            old=self._source(month)
            if refresh and (not old or old['id']!=current_id or not old.get('legacy',True)):
                raise WorkflowError('ERP_LIST_CHANGED','기존 이동 목록을 다시 불러와 주세요.')
            if 'erp' not in inputs or not refresh and not {'hs','um'}.intersection(inputs):
                raise WorkflowError('ERP_INPUT','거래처별 ERP 입고현황과 촉매사 마감자료가 필요합니다.')
            files, names={},{}
            for role,token in inputs.items():
                saved=self.staged.get((month,role))
                if not saved or token!=saved[0]:
                    raise WorkflowError('ERP_INPUT','자료가 바뀌었습니다. 다시 비교해 주세요.')
                names[role],files[role]=saved[1:]
            if refresh and {'hs','um','carry','mobis'}.intersection(files):
                raise WorkflowError('ERP_INPUT','기존 목록 재대조에는 입고현황과 보조자료만 선택해 주세요.')
            history=self.history(month)
            if any(w["status"] not in ("complete","stale") for w in history):
                raise WorkflowError('ERP_ACTIVE_WORK','진행 중인 작업의 전표를 먼저 확인해 주세요.')
            parts=compare_materials(files, old if refresh else None)
            if not parts:raise WorkflowError('ERP_INPUT','대조할 수량이 없습니다.')
            title=(old.get('original',old['filename']) if refresh else ' · '.join(names[k] for k in ('hs','um') if k in names))
            self._save(month,dict(id=uuid4().hex, routes={}, parts=parts, inputs=names, legacy=refresh, comparison_version=3,
                stock=files.get('stock',{}), price=files.get('price',{}), original=title,
                filename=title+' / '+names['erp'], prior_work=[w['id'] for w in history],
                notes=old.get('notes',[]) if refresh else []))
        return self.compare(month)

    def options(self,month,part):
        source=self._source(month) or {}
        covered = stock_parts(source)
        if covered is not None and part not in covered:
            raise WorkflowError('ERP_LOT_MISSING', f'등록한 LOT 수불에 {part} 품번이 없습니다. 해당 품번을 포함해 다시 대조해 주세요.', 409)
        return {'price':source.get('price',{}).get(part),
                'stock':{k.split('|',1)[1]:v for k,v in source.get('stock',{}).items() if k.startswith(part+'|')}}

    def retain(self,month,part,source_id,allocation,*,confirm_extra=False):
        with self.edit_lock:
            data=self._source(month)
            row=(data or {}).get('parts',{}).get(part,{})
            limits=row.get('retained',{})
            extra=row.get('separate')
            if confirm_extra and extra:
                limits={extra['origin']:extra['new_carry'],extra['extra_site']:extra['extra']}
                if (allocation!=limits or row['before']!={extra['origin']:extra['new_carry']+extra['quantity'],
                                                        extra['extra_site']:extra['extra']}
                        or row['target']!={extra['destination']:extra['quantity']}):
                    raise WorkflowError('ERP_LIMIT','추가 입고와 거래처별 수량을 다시 확인해 주세요.',409)
            if (not limits or data['id']!=source_id or bool(extra)!=confirm_extra or (not extra and row.get('issue'))
                    or not can_reassign(data, part, self.history(month))
                    or clean(data.get('checked',{}).get(part,{}).get('counts',row['before'])) != clean(row['before'])):
                raise WorkflowError('ERP_CHANGED','이월 잔량과 입력 자료를 다시 확인해 주세요.')
            if any(k not in limits or n<0 or n>limits[k] for k,n in allocation.items()):
                raise WorkflowError('ERP_LIMIT','남길 수량이 해당 거래처의 여유 수량을 초과합니다.')
            if sum(allocation.values())!=sum(row['before'].values())-sum(row['target'].values()):
                raise WorkflowError('ERP_LIMIT','거래처별 잔량 합계를 맞춰 주세요.')
            row['before_retention'] = dict(target=dict(row['target']), retained=row.get('retained',{}),
                                            note=row.get('note'), issue=row.get('issue'), separate=extra)
            row['revision'] = uuid4().hex
            data['routes'].pop(part, None)
            for k,n in clean(allocation).items():
                row['target'][k]=row['target'].get(k,0)+n
            row['retained']={}
            row['note']='당월 잔량 유지 · '+' / '.join(f'{k} {n}개' for k,n in clean(allocation).items())
            if extra:
                row.update(issue=None,separate=None)
                row['note']=(f"추가 입고 분리 확인 · {extra['extra_site']} {extra['extra']:,}개 별도 유지 · "
                             f"{extra['origin']} 신규 이월 {extra['new_carry']:,}개")
            self._save(month,data)
        return self.compare(month)

    def reset_retained(self, month, part, source_id):
        with self.edit_lock:
            data = self._source(month)
            row = (data or {}).get('parts', {}).get(part, {})
            if not row.get('before_retention') or data['id'] != source_id:
                raise WorkflowError('ERP_CHANGED', '잔량 배정이나 자료가 바뀌었습니다. 목록을 다시 확인해 주세요.', 409)
            if not can_reassign(data, part, self.history(month)):
                raise WorkflowError('ERP_ACTIVE_WORK', '이미 이동을 시작한 품번입니다. 작업 이력을 확인해 주세요.', 409)
            row.update(row.pop('before_retention'))
            row['revision'] = uuid4().hex
            data['routes'].pop(part, None)
            self._save(month, data)
        return self.compare(month)

    def refresh_part(self,month,part):
        source=self._source(month)
        url=self.connection_url()
        if not source or part not in source['parts'] or not url:
            raise WorkflowError('ERP_INPUT','이동 목록과 ERP 주소를 확인해 주세요.')
        if any(w['part']==part and w['status'] not in ('complete','stale') for w in self.history(month)):
            raise WorkflowError('ERP_ACTIVE_WORK','이 품번은 저장된 작업에서 확인해 주세요.')
        counts=self._run_browser(lambda:self._browser(url,part).totals(month,part))
        with self.edit_lock:
            latest=self._source(month)
            if latest['id']!=source['id']:raise WorkflowError('ERP_INPUT','자료가 바뀌었습니다.')
            latest.setdefault('checked',{})[part]=dict(counts=counts,time=stamp(),
                history=[w['id'] for w in self.history(month) if w['part']==part])
            latest['routes'].pop(part,None)
            latest['parts'][part]['revision'] = uuid4().hex
            self._save(month,latest)
        return self.compare(month)

    def compare(self, month):
        source = self._source(month)
        if not source:
            return {"rows": [], "ready": False}
        history = self.history(month)
        rows = []
        ignored=set(source.get('prior_work',[]))
        covered = stock_parts(source)
        old_rules = not source.get('legacy', True) and source.get('comparison_version', 1) < 3
        for part, item in source["parts"].items():
            checked=source.get('checked',{}).get(part,{})
            counts = checked.get('counts', item["before"])
            verified=checked.get('time')
            for work in reversed(history):
                if work["part"] != part or work["status"] != "complete" or work["id"] in ignored or work["id"] in checked.get("history",[]):
                    continue
                saved = self.journal().work(month, work["id"])["plan"]
                if saved.get('source_id',source['id'])!=source['id']:continue
                if clean(saved["expected_erp"]) == clean(counts):
                    counts = work["result"]["actual"]
                    verified=work["result"].get("checked_at")
            saved_route = source["routes"].get(part)
            route = saved_route["route"] if saved_route and saved_route["before"] == counts else None
            target=item['target']
            issue=item.get('issue')
            if not issue:
                issue = direct_issue(item['before'], target, counts)
            if not issue and (item.get('retained') or item.get('before_retention')) and verified and clean(counts)!=clean(item['before']) and can_reassign(source,part,history):
                issue = '잔량 배정 기준과 ERP 수량이 달라졌습니다. 최신 입고현황으로 다시 대조해 주세요.'
            separate=item.get('separate')
            if old_rules:
                issue = '이전 버전에서 대조한 자료입니다. 마감자료와 입고현황으로 다시 대조해 주세요.'
            if any(v<0 for v in counts.values()) or any(k not in CUSTOMERS.values() for k in clean(counts)):
                issue='음수 순입고 또는 미등록 거래처를 확인해 주세요.'
            if source.get('price',{}).get(part,2)<=1:issue='등록 단가가 1원 이하입니다. 개발·임시 단가 확인'
            if item.get('excluded') and clean(counts)!=clean(item['before']):
                issue='이동 제외 이후 수량이 바뀌었습니다. 마감자료를 다시 대조해 주세요.'
            if issue:
                step=dict(erp=counts,target=target,status='review',message=issue)
                if separate and issue==item.get('issue') and counts==item['before'] and can_reassign(source,part,history):
                    step['separate']=separate
                    step['message']=f"추가 입고 {separate['extra']:,}개 · 별도 유지 여부 확인"
            elif item.get('excluded'):
                step=dict(erp=counts,target=target,status='excluded',message=item['note'])
            else:
                step=next_move(counts,target,route)
            if step['status'] in ('transfer','mapping_required') and covered is not None and part not in covered:
                step = dict(erp=counts, target=target, status='review',
                            message='등록한 LOT 수불에 이 품번이 없습니다. 해당 품번을 포함한 파일로 다시 대조해 주세요.')
            if step['status'] == 'transfer':
                step['selection_id'] = fingerprint([month, source['id'], part, item.get('revision'), step, verified])
            if item.get('before_retention') and can_reassign(source, part, history):
                step['can_reset_retained'] = True
            if step['status']=='quantity_difference':
                step['message']=f"입고 {sum(counts.values()):,}개 · 당월 목표 {sum(target.values()):,}개 · 차이 {sum(counts.values())-sum(target.values()):+,}개. 보류·예정·이월 확인"
            if step['status']=='complete':
                step['message']=('ERP 재조회 일치' if verified else '자료상 일치')+(' · '+item['note'] if item.get('note') else '')
            if step['status']=='quantity_difference' and item.get('retained'):
                step.update(retained=item['retained'],extra=sum(counts.values())-sum(target.values()))
                remaining=step['extra']
                suggestion={}
                for site,limit in sorted(item['retained'].items(),key=lambda pair: pair[1]):
                    if remaining<=0:break
                    suggestion[site]=min(remaining,limit)
                    remaining-=suggestion[site]
                if not remaining:step['suggested_retention']=suggestion
            if step['status']=='mapping_required':step['suggestion']=suggest(step['sources'],step['destinations'])
            rows.append({**step, "part": part, "raw_part": part, "manual_route": route is not None,
                         "note":item.get('note'),"origin_row":item.get('origin_row'),"checked":verified,"remaining":sum(differences(counts,target)[0].values()),
                         "carry":item.get('carry',0),"release":item.get('release',{}),"supplier":item.get('supplier')})
        return {"rows": rows, "ready": True, "source_id": source["id"], "snapshot": "move-list",
                "filename": source["filename"], "configured": bool(self.connection_url()),
                "inputs":source.get('inputs',{}),"legacy":source.get('legacy',True),"notes":source.get('notes',[])}

    def history(self, month):
        self.check_month(month)
        return self.journal().work_history(month)

    def resume(self, month, work_id):
        self.check_month(month)
        work = self.active_work(month, work_id)
        plan = work['plan']
        source = self._source(month)
        if source and plan.get('source_id') == source['id']:
            self.options(month, plan['part'])
        if direct_issue(plan['expected_erp'], plan['expected_target'], plan['expected_erp']):
            raise WorkflowError('ERP_DIRECT', '희성 직거래 수량을 바꾸는 작업은 재개할 수 없습니다. 전표를 확인해 주세요.', 409)
        return super().resume(month, work_id)
