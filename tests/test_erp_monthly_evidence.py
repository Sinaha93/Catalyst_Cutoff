"""Offline checks for supplier evidence and explicit hold decisions."""
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from openpyxl import Workbook
from backend.application.erp_materials import compare_materials, read_file
from backend.application.erp_move_list import ERPMoveList, CUSTOMERS as C
from backend.domain.errors import WorkflowError
from test_erp_material_guards import PART, MONTH, content, um_book


def um_compare(um, before, **evidence):
    return compare_materials(dict(erp={PART:before},um=um,**evidence))[PART]


def weekly_data(first=date(2026,12,28),duplicate=False):
    from io import BytesIO
    from openpyxl import load_workbook
    b=load_workbook(BytesIO(um_book()))
    s=b.worksheets[1]
    s['H2'],s['I2']='Total 발주','Total 납품'
    s['C4']=PART
    for n in range(6):
        s.cell(2,10+2*n,first+timedelta(days=n))
        s.cell(3,11+2*n,'납품')
    s['J4'],s['K4']=90,75
    s['R4']=77  # next month when the week starts on Dec 28
    if duplicate:s['C5']=PART
    return read_file('um',MONTH,content(b))


def test_only_exact_period_end_residual_may_be_reported_separately():
    um=weekly_data()
    row=um_compare(um,{C['울산']:90})
    assert row['excluded'] and row['target']=={C['울산']:75} and '15개' in row['note']
    for data,before in [(um,{C['울산']:91}),(um,{C['광주']:90}),
                        (um,{C['울산']:75,C['광주']:15}),
                        (weekly_data(duplicate=True),{C['울산']:90}),
                        (weekly_data(date(2026,12,1)),{C['울산']:152})]:
        row=um_compare(data,before)
        assert not row['excluded'] and row['issue']


def test_mobis_requires_matching_sales_month_quantity_and_unique_number():
    b=Workbook()
    s=b.active
    s.append(['No.','부품번호','품명','판매번호','계열구분','판매일자','업체코드','판매수량'])
    for n,qty in enumerate([40,35]):
        s.append([n,PART[4:].replace('-','')+'-SG','CATALYST',str(n),None,date(2026,12,5),None,qty])
    mob=read_file('mobis',MONTH,content(b))
    assert mob=={PART:75}
    um=read_file('um',MONTH,um_book())
    before={C['모비스']:75}
    assert um_compare(um,before)['issue']
    assert um_compare(um,before,mobis={PART:76})['issue']
    matched=um_compare(um,before,mobis=mob)
    assert matched['target']==before and not matched['issue']
    explicit=read_file('um',MONTH,um_book(memo='전주'))
    assert um_compare(explicit,before,mobis=mob)['target']=={C['전주']:75}
    s['D3']='0'
    with pytest.raises(ValueError,match='판매번호'):read_file('mobis',MONTH,content(b))
    with pytest.raises(ValueError,match='판매일자'):read_file('mobis','2027-01',content(b))


def test_split_remarks_do_not_send_the_entire_balance_to_one_site():
    before={C['글로비스']:50,C['전주']:25}
    for remark in ['50개 글로비스+25개 전주','20개글로비스 + 30개 글로비스 + 25개 전주']:
        item=read_file('um',MONTH,um_book(customer='현대자동차 전주',memo=remark))
        assert um_compare(item,before)['target']==before
    for remark in ['50개 글로비스+26개 전주','50개 글로비스+25개 미확인']:
        assert read_file('um',MONTH,um_book(memo=remark))[PART]['issue']


def test_opening_report_releases_only_a_full_proven_balance():
    b=Workbook()
    s=b.active
    s.title='미정산품목(26년11월)'
    s['B1'],s['E2'],s['K3']='▣ 26년 11월 이월 및 정산품목','품 번','미마감 계'
    s['C4'],s['E4'],s['I4'],s['K4']='기아 화성',PART,50,50
    s['E5'],s['H5'],s['J5'],s['K5']=PART,30,5,25
    s['C6'],s['K6']='소 계',75
    carry=read_file('carry',MONTH,content(b))
    assert carry=={PART:{'opening':{C['화성']:75}}}
    hs={PART:dict(supplier='희성',target={C['화성']:90},prior=75,carry=0,incoming=15)}
    sources=dict(hs=hs,erp={PART:{C['울산']:15}},carry=carry)
    assert compare_materials(sources)[PART]['target']=={C['화성']:15}
    hs[PART]['carry']=1
    assert compare_materials(sources)[PART]['issue']
    with pytest.raises(ValueError,match='연월'):read_file('carry','2027-01',content(b))
    s['K5']=24
    with pytest.raises(ValueError,match='이월 수량'):read_file('carry',MONTH,content(b))


def test_legacy_shipment_gap_needs_erp_and_factory_equality():
    hs={PART:dict(supplier='희성',target={C['화성']:110},incoming=100,prior=0,carry=0,shipment_gap=10)}
    assert not compare_materials(dict(hs=hs,erp={PART:{C['울산']:110}}))[PART]['issue']
    for count in (100,109,111):
        assert compare_materials(dict(hs=hs,erp={PART:{C['울산']:count}}))[PART]['issue']
    hs[PART]['shipment_gap']=11
    assert compare_materials(dict(hs=hs,erp={PART:{C['울산']:110}}))[PART]['issue']


def test_separate_receipt_is_blocked_until_confirmed_and_can_be_reversed(tmp_path):
    service=ERPMoveList(SimpleNamespace(root=tmp_path))
    hs={PART:dict(supplier='희성',target={C['글로비스']:9},incoming=33,prior=302,carry=326)}
    before={C['화성']:33,C['울산']:40}
    parts=compare_materials(dict(hs=hs,erp={PART:before}))
    service._save(MONTH,dict(id='s',filename='test',parts=parts,routes={}))
    first=service.compare(MONTH)['rows'][0]
    assert first['status']=='review' and first['separate']['extra']==40
    correct={C['화성']:24,C['울산']:40}
    with pytest.raises(WorkflowError):service.retain(MONTH,PART,'s',correct)
    with pytest.raises(WorkflowError):service.retain(MONTH,PART,'s',{C['울산']:39,C['화성']:25},confirm_extra=True)
    row=service.retain(MONTH,PART,'s',correct,confirm_extra=True)['rows'][0]
    assert row['target']=={**correct,C['글로비스']:9} and row['source']==C['화성'] and row['quantity']==9
    assert row['carry']==326 and row['can_reset_retained']
    reset=service.reset_retained(MONTH,PART,'s')['rows'][0]
    assert reset['status']=='review' and reset['separate']==first['separate']
    assert not compare_materials(dict(hs=hs,erp={PART:{C['화성']:33,C['울산']:33}}))[PART]['separate']
    service.stop()
