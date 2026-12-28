"""Read the saved, calculated cells only. No Excel automation or macros."""
from collections import Counter, defaultdict
from datetime import date, timedelta
from io import BytesIO
import re

from openpyxl import load_workbook

from backend.adapters.heesung import validate_xlsx
from backend.adapters.erp import read_erp
from backend.application.basis import normalized
from backend.application.erp_move_list import CUSTOMERS as C


UM_EXISTING_SITES = {
    '동희오토': {C['화성']},
    '위아&글로비스': {C['위아'], C['글로비스']},
}


class UmFinalRequired(ValueError):
    """The supplier sheet has no second round on any item row."""


def _check_month_label(value, month):
    """Check explicit closing labels, but never infer a year from file timestamps."""
    if not isinstance(value, str):
        return
    label = re.search(r'(?<!\d)(\d{4}|\d{2})년\s*(\d{1,2})월', value)
    if label and (int(label[1]) % 100, int(label[2])) != (int(month[:4]) % 100, int(month[5:])):
        raise ValueError(f'마감자료 연월이 선택한 {month}과 다릅니다.')


def _check_order_dates(sheet, month):
    # Weekly sheets may have adjoining days, including December/January.
    first = date.fromisoformat(month + '-01')
    following = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    earliest, latest = first - timedelta(days=6), following + timedelta(days=5)
    for row in sheet.iter_rows(max_row=10, max_col=60, values_only=True):
        for cell in row:
            if isinstance(cell, date):
                day = date(cell.year, cell.month, cell.day)
            elif isinstance(cell, str):
                match = re.fullmatch(
                    r'\s*(\d{4}|\d{2})\s*[-./년]\s*(\d{1,2})\s*[-./월]\s*(\d{1,2})\s*일?\.?\s*(?:\([월화수목금토일]\))?\s*', cell)
                if not match:
                    continue
                year = int(match[1])
                day = date(year + 2000 if year < 100 else year, int(match[2]), int(match[3]))
            else:
                continue
            if not earliest <= day <= latest:
                raise ValueError(f'{sheet.title} 발주일 {day}의 연월이 선택한 {month}과 다릅니다.')


def part(value):
    token = str(value or '').strip().upper().removeprefix('R600').replace('-', '')
    if not re.fullmatch('[A-Z0-9]{10}', token):
        raise ValueError(f'품번 형식을 확인해 주세요. {value}')
    return 'R600' + token[:5] + '-' + token[5:]


def num(x, optional=False):
    if optional and x in (None, ''):
        return 0
    if type(x) not in (float, int) or x != int(x) or x < 0:
        raise ValueError('수량이 공란·오류·음수입니다. Excel에서 다시 계산하고 저장해 주세요.')
    return int(x)


def site(text):
    text = re.sub(r'\s+', '', str(text))
    aliases = {'현대울산':'울산','현대자동차울산':'울산','현대자동차전주':'전주','현대전주':'전주',
               '현대아산':'아산','현대글로비스':'글로비스','현대모비스':'모비스','현대위아':'위아',
               '위아(서산)':'위아','기아광명':'광명','기아화성':'화성','기아광주':'광주','세종공업':'세종',
               'GGM':'울산','현대광주글로벌모터스':'울산','서산':'화성','울산CKD':'울산'}
    key = aliases.get(text, text)
    return C.get(key, key if key in C.values() else None)


def clean(counts):
    return {k:v for k,v in counts.items() if v}


def values(ws, cols):
    if (ws.max_row or 0)>30000:
        raise ValueError('해당 월 자료만 선택해 주세요.')
    return list(ws.iter_rows(max_col=cols, values_only=True))


def _shipment_table(book, month):
    """Align older supplier layouts by verified labels, not by the number of sheets."""
    label = f'{int(month[5:])}월'
    sheet = label + ' 마감자료'
    if sheet in book:
        return sheet, values(book[sheet], 23), 3, False
    if '마감조정' in book or '전월이월' in book:
        raise ValueError(f'{sheet} 시트를 확인해 주세요.')
    candidates = []
    for ws in book:
        if ws.title not in (label+' 마감', label+' 우신공업 마감', '마감', 'Sheet1', 'Sheet2'):
            continue
        for n, raw in enumerate(ws.iter_rows(max_row=3, max_col=23, values_only=True), 1):
            h = [re.sub(r'\s+', '', str(x or '')) for x in raw]
            if '위아평택' not in h or '계' not in h or '차이' not in h:
                continue
            first, last = h.index('위아평택'), h.index('계')
            single = h[first+1] == '위아서산'
            if h[first-2] not in ('적송','적송(이월)') or h[first-1] not in ('출하','합계:출하'):
                continue
            pn = next((i for i in range(first-2) if h[i] in ('품번','자동차품번')), None)
            if pn is None or h.index('차이') not in (last+1,last+2):
                continue
            candidates.append((ws,n,h,pn,first,last,single))
    if len(candidates)!=1:
        raise ValueError(f'{sheet} 시트를 찾지 못했습니다. 마감월을 확인해 주세요.')
    ws,n,h,pn,first,last,single = candidates[0]
    carry = next((i for i in range(last+1,len(h)) if h[i] in ('이월','이월수량',label+'적송')), None)
    source = values(ws,23)
    rows = [source[0]]
    for index,r in enumerate(source[n-1:], n):
        sites = list(r[first:last])
        if single:
            sites[1:2] = ['위아서산(디젤)','위아서산(카파)'] if index==n else [sites[1],None]
        prior,ship = r[first-2:first]
        gross = r[last+1] if h[last+1]=='적송+출하' else None
        if index>n and gross is None and h[last+1]=='차이' and all(type(v) is int or v is None for v in (prior,ship)):
            gross = (prior or 0)+(ship or 0)
        rows.append([None, '품번' if index==n else r[pn], None, prior, ship, *sites, r[last],
                     gross,r[h.index('차이')],None,None,r[carry] if carry is not None else None])
    return ws.title,rows,n+1,carry is None or '과마감처리' in h


def read_hs(book, month):
    sheet,rows,first_row,reference_only = _shipment_table(book, month)
    if len(rows) < 2:
        raise ValueError(f'{sheet} 마감자료 머리글이 없습니다.')
    _check_month_label(rows[0][0], month)
    headers = ['위아평택','위아서산(디젤)','위아서산(카파)','아산','기아화성','기아광주','기아광명','울산','울산CKD','글로비스','세종','모비스','계']
    if [re.sub(r'\s+','',str(x)) for x in rows[1][5:18]] != headers or rows[1][1]!='품번':
        raise ValueError(f'{sheet} 2행 공장 순서와 합계 열을 확인해 주세요.')
    group = ['위아']*3+['아산','화성','광주','광명','울산','울산','글로비스','세종','모비스']
    released, opening, notes, adjusted = defaultdict(Counter),Counter(),{},{}
    if '전월이월' in book:
        for n,r in enumerate(values(book['전월이월'],8)[4:],5):
            if not r[0]: continue
            key = part(r[0])
            try:
                start,used,left=num(r[3]),num(r[4],True),num(r[5])
                opening[key]+=start
                if used+left!=start or (used and not site(r[1])):
                    raise ValueError('기존 마감처·정산량·잔량 확인')
                if used: released[key][site(r[1])]+=used
            except ValueError as e:
                notes[key]=f'전월이월 {n}행 · {e}'
    if '마감조정' in book:
        controls=values(book['마감조정'],31)
        if controls[3][15:17]!=('원인','조치 방법'):
            raise ValueError('마감조정 원인·조치 방법 열을 확인해 주세요.')
        for n,r in enumerate(controls[4:],5):
            if not r[0]: continue
            key=part(r[0])
            if key in adjusted: raise ValueError(f'마감조정 중복 품번 {key}')
            adjusted[key]=r
            if r[15]: notes[key]=f'마감조정 {n}행 · {r[15]} · {r[16] or "배분 확인"}'
    result={}
    for n,r in enumerate(rows[2:],first_row):
        if not r[1] or str(r[1]).strip() in ('합계','TOTAL'): continue
        key=part(r[1])
        if key in result:
            if sheet==f'{int(month[5:])}월 마감자료':
                raise ValueError(f'{sheet} {n}행 품번 중복')
            result[key]['issue']=f"{sheet} {result[key]['row']}행과 {n}행 품번 중복 · 원본에서 합계 확인 필요"
            continue
        rec=result[key]=dict(supplier='희성',has_ledger='전월이월' in book,row=n,issue=notes.get(key,''),release=clean(released[key]))
        try:
            subtotal=Counter()
            for label,value in zip(group,r[5:17]):
                subtotal[C[label]]+=num(value,True)
            total,prior,ship=num(r[17]),num(r[3],True),num(r[4],True)
            # Legacy sheets sometimes copy the signed shipment difference into W.
            # A negative difference is a possible additional receipt, never negative stock.
            signed = type(r[22]) is int and r[22]<0 and r[22]==r[19] and not adjusted
            carry=0 if signed else num(r[22],True)
            rec.update(target=clean(subtotal),prior=prior,incoming=ship,carry=carry,ckd=num(r[13],True))
            if total!=sum(subtotal.values()) or num(r[18])!=prior+ship or r[19]!=prior+ship-total:
                raise ValueError('공장별 합계·적송+출하·차이 검산 필요')
            if reference_only:
                raise ValueError('구형 양식의 과마감 또는 월말 이월 수량을 별도 확인해 주세요.')
            if not adjusted and not carry and r[19]<0:
                rec['shipment_gap']=-r[19]
            if adjusted:
                a=adjusted.get(key)
                if not a or num(a[29])!=total or num(a[30],True)!=carry or num(a[1],True)!=prior:
                    raise ValueError('마감조정의 이월·배분 합계와 다릅니다.')
                rec.update(incoming=num(a[2]),direct=num(a[9],True))
                if num(a[6],True): rec['planned']=num(a[6])
            if '전월이월' in book and opening[key]!=prior:
                raise ValueError('전월이월 원장 합계가 적송과 다릅니다.')
        except ValueError as e:
            if not rec['issue']: rec['issue']=f'{sheet} {n}행 · {e}'
    for key in (set(opening)|set(adjusted))-set(result):
        if opening[key] or any(adjusted.get(key,())[1:4]):
            result[key]=dict(supplier='희성',issue='월 마감자료에 품번 누락')
    return result


def _weekly_evidence(book, orders, month):
    """Last ordered day is evidence for an ERP excess, never another delivery."""
    evidence = defaultdict(dict)
    invalid = set()
    for name in orders:
        _check_order_dates(book[name],month)
    for name in orders:
        ws=book[name]
        rows=values(ws,21)
        if len(rows)<3 or rows[1][7:9]!=('Total 발주','Total 납품'):
            return {}
        dates=rows[1][9:21:2]
        if any(not isinstance(d,date) for d in dates) or any(rows[2][i]!='납품' for i in range(10,21,2)):
            return {}
        for r in rows[3:]:
            if not r[2]:continue
            try:
                key=part(r[2])
            except ValueError:
                continue
            try:
                for i,d in enumerate(dates):
                    day=d.isoformat()[:10]
                    if day[:7]!=month:continue
                    pair=(num(r[9+2*i],True),num(r[10+2*i],True))
                    if day in evidence[key]:invalid.add(key)
                    evidence[key][day]=pair
            except ValueError:
                invalid.add(key)
    result={}
    for key,days in evidence.items():
        ordered=[d for d,(q,_) in days.items() if q]
        if key in invalid or not ordered:continue
        last=max(ordered)
        q,delivered=days[last]
        first=date.fromisoformat(month+'-01')
        following=(first.replace(day=28)+timedelta(days=4)).replace(day=1)
        if (date.fromisoformat(last)>=following-timedelta(days=7)
                and q>delivered and not any(d>last and v for d,(_,v) in days.items())):
            result[key]=(last,q-delivered,sum(v for _,v in days.values()))
    return result


def _split_note(text, total):
    text=str(text or '').strip()
    if '+' not in text or '개' not in text:return None
    totals=Counter()
    for term in text.split('+'):
        match=re.fullmatch(r'\s*(\d+|\d{1,3}(?:,\d{3})+)\s*개\s*(.+?)\s*',term)
        dest=site(match[2]) if match else None
        if not dest or dest==C['직거래']:
            raise ValueError('비고의 마감처별 수량을 확인해 주세요.')
        totals[dest]+=int(match[1].replace(',',''))
    if sum(totals.values())!=total:
        raise ValueError('비고의 마감처 합계와 마감 Total이 다릅니다.')
    return clean(totals)


def read_um(book,month,*,um_final=False):
    if '마감조정' in book or '배분경로' in book:
        raise ValueError('희성 파일은 희성 일일관리 칸에 등록해 주세요.')
    orders = [s for s in book.sheetnames if s.startswith(f'발주({int(month[5:])}월')]
    if '납품 Summary' not in book or not orders:
        raise ValueError('유미코아 납품 Summary와 발주 월을 확인해 주세요.')
    data=values(book['납품 Summary'],21)
    if len(data)>=3 and data[1][9]=='Total 납품' and data[2][17]=='Total' and data[1][8]=='전월적송재고':
        data=[(*r[:6],None,*r[6:20]) for r in data]
    if len(data)<3 or data[1][2]!='고객사' or data[1][10]!='Total 납품' or data[2][18]!='Total':
        raise ValueError('유미코아 납품 Summary 머리글을 확인해 주세요.')
    _check_month_label(data[0][0], month)
    weekly=_weekly_evidence(book, orders, month)
    result={}
    has_second = False
    for n,r in enumerate(data[3:],4):
        if not r[3] or str(r[3]).strip() in ('합계','TOTAL'):continue
        key=part(r[3])
        if key in result:
            result[key]['issue']='납품 Summary 품번 중복 · 납품처별 분할 확인'
            result[key]['duplicate']=True
            result[key].pop('unresolved_customer', None)
            continue
        rec=result[key]=dict(supplier='유미코아',row=n)
        try:
            prior,delivery,total,left=map(num,(r[9],r[10],r[18],r[19]))
            rec.update(prior=prior,incoming=delivery,carry=left,target={})
            if prior+delivery!=total+left or num(r[16],True)+num(r[17],True)!=total:
                raise ValueError('전월 적송·납품·마감 Total·월말 적송 검산 필요')
            if r[17] not in (None, ''):
                has_second = True
            if key in weekly and weekly[key][2]==delivery:
                rec['last_order'],rec['unposted']=weekly[key][:2]
            if not total and prior+delivery==left and delivery and '모비스 미등록' in str(r[20]):
                rec['unregistered']=True
            if total:
                dest=site(r[2])
                rec['customer']=str(r[2] or '')
                rec['closed']=total
                split=_split_note(r[20],total)
                if key.endswith('28991-4C520'):
                    if split and split!={C['전주']:total}:
                        raise ValueError('전주 직사급과 비고 배분 불일치')
                    dest=C['전주']
                    rec['fixed_site']=True
                elif split:
                    rec['fixed_site']=True
                elif site(r[20]):
                    dest=site(r[20])
                    rec['fixed_site']=True
                if not dest and not split:
                    rec['unresolved_customer']=True
                    raise ValueError(f'고객사 {r[2] or "미기입"} · 실제 ERP 마감처 확인')
                rec['target']=split or {dest:total}
                if prior!=left: raise ValueError('전월 적송 정산처·당월 보류 수량 확인')
            elif delivery: raise ValueError('당월 마감 수량 없음 · 예정·개발·보류 여부 확인')
        except ValueError as e:
            rec['issue']=f'납품 Summary {n}행 · {e}'
    if result and not has_second and um_final is not True:
        raise UmFinalRequired('유미코아 2차 마감 수량이 모두 비어 있습니다. 최종본을 확인해 주세요.')
    return result


def _previous_opening(book, month):
    """K is the prior report's closing balance. Exclude subtotals even in merged groups."""
    previous=date.fromisoformat(month+'-01')-timedelta(days=1)
    names=[s for s in book.sheetnames if s.startswith('미정산품목')]
    if len(names)!=1:raise ValueError('전월 마감 보고서의 미정산품목 시트를 확인해 주세요.')
    rows=values(book[names[0]],13)
    if len(rows)<4 or not re.search(r'\d{2}년\s*\d{1,2}월', str(rows[0][1])):
        raise ValueError('미정산품목 B1에서 전월 연월을 확인할 수 없습니다.')
    _check_month_label(rows[0][1],previous.strftime('%Y-%m'))
    if [re.sub(r'\s+','',str(v)) for v in (rows[1][4],rows[2][10])]!=['품번','미마감계']:
        raise ValueError('미정산품목 E열 품번과 K열 미마감 계를 확인해 주세요.')
    totals=defaultdict(Counter)
    current=None
    for n,r in enumerate(rows[3:],4):
        if r[2]:current=site(r[2])
        if not r[4] or not r[10]:continue
        key=part(r[4])
        qty=num(r[10])
        if not current or current==C['직거래'] or num(r[7],True)+num(r[8],True)-num(r[9],True)!=qty:
            raise ValueError(f'전월 미정산품목 {n}행 거래처·이월 수량을 확인해 주세요.')
        totals[key][current]+=qty
    return {k:{'opening':dict(v)} for k,v in totals.items()}


def read_file(role,month,content,*,um_final=False):
    if role=='erp':
        data=read_erp(content,month,'erp_receipts')
        if data['status']!='ready':
            i=data['issues'][0]
            raise ValueError(f"{i['location']} · {i['message']}")
        result={}
        for r in data['records']:
            v=normalized(r)
            if not v['included']:continue
            raw=v['raw_part']
            if raw!=part(raw):raise ValueError(f'ERP R600 품번 확인 · {raw}')
            result[raw]=clean({k:int(n) for k,n in v['by_customer'].items()})
        return result
    validate_xlsx(content)
    w=load_workbook(BytesIO(content),read_only=True,data_only=True,keep_links=False)
    try:
        if role=='hs':return read_hs(w,month)
        if role=='um':return read_um(w,month,um_final=um_final)
        result={}
        if role=='mobis':
            rows=values(w.worksheets[0],10)
            if not rows or [rows[0][i] for i in (1,2,3,5,7)]!=['부품번호','품명','판매번호','판매일자','판매수량']:
                raise ValueError('모비스 유상판매현황 원본을 선택해 주세요.')
            seen=set()
            for n,r in enumerate(rows[1:],2):
                if str(r[2]).strip().upper()!='CATALYST':continue
                key=part(str(r[1]).strip().upper().removesuffix('-SG'))
                if not isinstance(r[5],date) or r[5].isoformat()[:7]!=month:
                    raise ValueError(f'{n}행 모비스 판매일자가 마감월과 다릅니다.')
                if not r[3] or (key,r[3]) in seen:
                    raise ValueError(f'{n}행 판매번호 중복 또는 누락')
                seen.add((key,r[3]))
                qty=r[7]
                if isinstance(qty,str) and re.fullmatch(r'\d+(?:\.0+)?',qty):
                    qty=int(qty.split('.')[0])
                result[key]=result.get(key,0)+num(qty)
        elif role=='carry':
            if '보고서용 전월 이월' not in w:
                return _previous_opening(w,month)
            sheet=w['보고서용 전월 이월']
            if not str(sheet['A1'].value).startswith(f'{int(month[5:])}월 '):
                raise ValueError('보고서용 전월 이월의 마감월이 다릅니다.')
            for r in values(sheet,5)[5:]:
                if not r[0]:continue
                key=part(r[0])
                items={}
                for token in str(r[4]).split('/'):
                    label,q=token.strip().rsplit(' ',1)
                    dest=site(label)
                    if not dest or dest in items:raise ValueError(f'{key} 전월 정산처 확인')
                    items[dest]=num(int(q.replace(',','')))
                if sum(items.values())!=num(r[3]) or key in result:raise ValueError(f'{key} 전월 정산량 확인')
                result[key]=items
        elif role=='stock':
            data=values(w.worksheets[0],19)
            if [data[1][j] for j in (5,8,13,18)]!=['품번','LotNo','창고','재고수량']:
                raise ValueError('창고별 LOT수불집계조회 원본을 선택해 주세요.')
            for r in data[3:]:
                if not str(r[5]).startswith('R600'):continue
                if not r[8] or not r[13]:raise ValueError('창고와 로트번호를 확인해 주세요.')
                tag='|'.join((part(r[5]),str(r[13]).strip(),str(r[8]).strip()))
                result[tag]=result.get(tag,0)+num(r[18])
        elif role=='price':
            data=values(w.worksheets[0],2)
            if data[0] not in [('품번','단가'),('촉매 품번','단가')]:
                raise ValueError('구매단가등록 첫 행에 품번, 단가 두 열이 필요합니다.')
            for pn,price in data[1:]:
                if not pn: continue
                key=part(pn)
                if key in result:raise ValueError(f'{pn} 단가 중복')
                result[key]=num(price)
        else: raise ValueError('자료 종류를 확인해 주세요.')
        return result
    finally:
        w.close()


def _hs_issue(rec, received, current, released, direct):
    """Current already includes direct trades and excludes prior settlements."""
    prior = rec.get('prior', 0)
    new_carry = rec.get('carry', 0) - (prior - released)
    if released > prior or new_carry < 0:
        return '전월 이월·정산·월말 잔량을 확인해 주세요.'
    expected = current + new_carry
    if expected != received:
        return (f'희성 당월 정산 {current:,}개 + 신규 이월 {new_carry:,}개와 '
                f'ERP 입고 {received:,}개 차이 {received - expected:+,}개 · 입고·이월 확인')
    incoming = rec.get('incoming')
    # The older form can omit separately listed CKD and direct quantities
    # from 출하. Neither quantity may be counted again in the ERP target.
    if (rec.get('shipment_gap') and not rec.get('carry') and not rec.get('ckd')
            and not direct and not rec.get('planned') and incoming is not None
            and received-incoming == rec['shipment_gap'] and rec.get('prior',0)==released):
        return None
    if incoming is not None and received - incoming not in {
            0, direct, rec.get('ckd', 0), direct + rec.get('ckd', 0)}:
        return (f'희성 입고 {incoming:,}개와 ERP 입고 {received:,}개 차이 '
                f'{received - incoming:+,}개 · 추가 입고·직거래·CKD 확인')
    return None


def _um_no_move(rec, before, target, fixed, mobis):
    """Only explain an existing balance. Never initiate a transfer from weekly orders."""
    if len(before)!=1 or rec.get('duplicate'):
        return
    single,received=next(iter(before.items()))
    if received<=0 or single==C['직거래']:
        return
    posted=rec.get('incoming',0)
    if (rec.get('unregistered') and not target and single==C['모비스'] and received==posted
            and rec.get('carry')==rec.get('prior',0)+posted and not mobis):
        return Counter(),f'모비스 미등록 · 마감 0개 · 당월 입고 {posted:,}개 전량 이월',True
    if rec.get('issue') and not rec.get('unresolved_customer'):
        return
    if rec.get('closed')!=posted or rec.get('prior')!=rec.get('carry') or not posted:return
    if single==C['모비스'] and not fixed and posted==received==mobis:
        return Counter(before),f'모비스 유상판매 {received:,}개 · ERP 입고와 일치',False
    excess=received-posted
    permitted=rec.get('unresolved_customer') and single in UM_EXISTING_SITES.get(rec.get('customer'),set())
    if (excess>0 and rec.get('unposted')==excess and rec.get('last_order')
            and (clean(target)=={single:posted} or permitted)):
        note=(f"마감 후 입고 {excess:,}개 · {rec['last_order']} 발주 잔량과 일치 "
              f"· 납품 {posted:,}개 / ERP {received:,}개")
        return Counter({single:posted}),note,True


def _separate_extra(rec, before, target, release, direct):
    """Only propose a split when one site uniquely covers the supplier's receipts."""
    if (direct or release or rec.get('planned') or rec.get('ckd') or rec.get('issue')
            or len(before)!=2 or len(target)!=1 or set(target)&set(before)
            or min(before.values())<=0 or not rec.get('incoming')):
        return None
    received=rec['incoming']
    new=rec.get('carry',0)-rec.get('prior',0)
    if new<0 or received!=sum(target.values())+new:return None
    origins=[d for d,q in before.items() if q==received]
    if len(origins)!=1:return None
    origin=origins[0]
    other=next(d for d in before if d!=origin)
    return dict(origin=origin, extra_site=other, extra=before[other], new_carry=new,
                destination=next(iter(target)), quantity=sum(target.values()))


def compare_materials(files, legacy=None):
    """All quantities in this comparison refer to current-month net receipts."""
    ledger=files['erp']
    result={}
    if legacy:
        for key, rec in legacy['parts'].items():
            before=ledger.get(key)
            direct=(before or {}).get(C['직거래'],0)
            row=result[key]=dict(target=rec['target'],before=before or {},direct=direct)
            if before is None or sum(before.values())!=sum(rec['target'].values()):
                row['issue']='새 입고현황에 품번이 없거나 총량이 달라 마감자료 재대조가 필요합니다.'
            elif (direct != rec['target'].get(C['직거래'],0) or
                  direct != rec.get('direct', rec.get('before',{}).get(C['직거래'],direct))):
                row['issue']='직거래 수량이 기존 이동 목록과 다릅니다. 마감자료를 다시 대조해 주세요.'
        return result
    hs,um=files.get('hs',{}),files.get('um',{})
    for key in sorted(set(hs)|set(um)|set(ledger)):
        rec=hs.get(key) or um.get(key) or {}
        before=ledger.get(key,{})
        target=Counter(rec.get('target',{}))
        issue=rec.get('issue')
        if key in hs and key in um: issue='두 촉매사에 품번 중복'
        elif not rec: issue='마감자료 미등록 · 촉매사와 품번 확인'
        elif key not in ledger:
            if not issue and not (sum(target.values()) or rec.get('incoming') or rec.get('prior')):continue
            issue=issue or 'ERP 당월 입고 없음 · 이월 정산·예정·보류 확인'
        direct=before.get(C['직거래'],0)
        if rec.get('direct',direct)!=direct:issue=issue or '직거래 수량과 희성 ERP 입고가 다릅니다.'
        if direct:target[C['직거래']]+=direct
        release=rec.get('release',{})
        carry_info=files.get('carry',{}).get(key,{})
        if not release and carry_info and not rec.get('has_ledger'):
            if 'opening' in carry_info:
                opening=carry_info['opening']
                prior=rec.get('prior',0)
                if prior and prior==sum(opening.values()) and rec.get('carry')==0:
                    release=opening
                    if (rec.get('supplier')=='유미코아' and not rec.get('duplicate') and key not in hs
                            and before and not direct and rec.get('closed')==prior+rec.get('incoming',0)
                            and issue and '전월 적송 정산처·당월 보류 수량 확인' in issue):
                        issue=None
            elif rec.get('supplier')=='희성':
                release=carry_info
        for dest,q in release.items():
            if dest==C['직거래'] and q:
                issue=issue or '전월 정산으로 희성 직거래 수량을 변경할 수 없습니다.'
            elif q>target[dest]:
                issue=issue or '전월 정산처와 이번 배분처가 다릅니다. 보고서에 별도 표시하고 이동 보류'
            else: target[dest]-=q
        if rec.get('supplier')=='희성' and not release and rec.get('prior',0)>rec.get('carry',0):
            issue=issue or '전월 이월 정산 마감처가 필요합니다. 전월이월 시트를 확인해 주세요.'
        note=None
        excluded=False
        if rec.get('supplier')=='유미코아':
            fixed = rec.get('fixed_site') or key.endswith('28991-4C520')
            if C['모비스'] in before and before!=target and not fixed:
                issue=issue or '모비스 기존 정산분 유지 · 고객사명만으로 변경하지 않습니다.'
            if rec.get('incoming')!=sum(before.values()):
                issue=issue or '유미코아 Total 납품과 당월 입고 차이'
            if direct:
                issue=issue or '유미코아 품번에 희성 직거래 입고가 있습니다.'
            if (rec.get('unresolved_customer') and not target and issue==rec.get('issue')
                    and rec.get('incoming')==sum(before.values())==rec.get('closed')
                    and len(before)==1 and rec['prior']==rec['carry']
                    and set(before) <= UM_EXISTING_SITES.get(rec.get('customer'), set())):
                note='기존 거래처 유지 · 고객사만으로 이동하지 않음'
                target=Counter(before)
                issue=None
            if key not in hs:
                explained=_um_no_move(rec,before,target,fixed,files.get('mobis',{}).get(key))
                if explained:
                    target,note,excluded=explained
                    issue=None
                elif (issue and not fixed and set(before)=={C['모비스']} and
                      (not rec.get('issue') or rec.get('unresolved_customer')) and rec.get('incoming')==sum(before.values())):
                    issue='모비스 유상판매현황을 보조자료에 추가해 주세요.' if 'mobis' not in files else '모비스 판매 수량과 ERP 입고가 다릅니다.'
        if not before and not target and rec.get('prior',0)>0 and rec.get('carry')==rec['prior'] and not rec.get('incoming') and not rec.get('issue') and key not in ledger and not (key in hs and key in um):
            note='전월 잔량 유지 · 당월 이동 없음'
            issue=None
        retained={}
        separate=None
        excess=sum(before.values())-sum(target.values())
        if not issue and rec.get('supplier')=='희성':
            issue=_hs_issue(rec, sum(before.values()), sum(target.values()), sum(release.values()), direct)
            if issue:
                separate=_separate_extra(rec,before,clean(target),release,direct)
            if not issue and rec.get('shipment_gap') and not rec.get('ckd') and not direct:
                note=f"추가 입고 {rec['shipment_gap']:,}개 · 출하 차이와 ERP 입고, 공장별 합계 일치"
        if not issue and excess>0 and rec.get('supplier')=='희성' and rec.get('carry',0)>0:
            surplus={d:q-target[d] for d,q in before.items() if q>target[d]}
            if sum(surplus.values())==excess:
                target.update(surplus)
                note='이월분 기존 마감처 유지'
            elif sum(surplus.values())>excess:
                retained=surplus
        if rec.get('planned') and sum(before.values())!=sum(target.values()):
            issue=issue or '예정분 실제 입고 확인 필요'
        result[key]=dict(before=before,target=clean(target),issue=issue,note=note,retained=retained,excluded=excluded,separate=separate,
                         supplier=rec.get('supplier'),release=release,carry=rec.get('carry',0),direct=direct,
                         origin_row=rec.get('row'))
    return result
