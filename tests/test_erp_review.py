from types import SimpleNamespace
from unittest.mock import Mock
from io import BytesIO
import pytest
from openpyxl import Workbook
from backend.application.erp_materials import read_file,compare_materials
from backend.application.erp_move_list import ERPMoveList, CUSTOMERS as C, suggest
from backend.application.erp_transfer_execution import TransferJournal,run_transfer,run_key
from backend.application.erp_transfer_plan import check_lot_day
from backend.adapters.erp_playwright import ERPBrowser,ERPFormError
from backend.domain.errors import WorkflowError
from test_erp_transfer_execution import FakeERP,plan

PART='R60028957-03PA0'
MONTH='2026-11'


def workbook(rows,name='Sheet1'):
    w=Workbook()
    w.active.title=name
    for row in rows:w.active.append(row)
    f=BytesIO()
    w.save(f)
    return f.getvalue()


def test_current_month_separates_release_direct_and_unknown():
    ledger={PART:{C['광주']:24192,C['직거래']:5},'other':{'x':1}}
    hs={PART:dict(supplier='희성',target={C['화성']:19164,C['광주']:3449,C['울산']:10476,C['글로비스']:1890},
                  release={C['화성']:10787},prior=10787,direct=5)}
    rows=compare_materials(dict(erp=ledger,hs=hs))
    assert not rows[PART]['issue'] and rows[PART]['target'][C['화성']]==8377
    assert sum(rows[PART]['target'].values())==24197 and rows[PART]['target'][C['직거래']]==5
    assert rows['other']['issue']
    hs[PART].update(release={C['울산']:10787})
    assert compare_materials(dict(erp=ledger,hs=hs))[PART]['issue']


def test_drift_stops_before_second_order_and_resume_does_not_repeat_commits(tmp_path):
    class Drift(FakeERP):
        def save(self,*args):
            doc=super().save(*args)
            if len(self.calls)==4:self.counts['OLD']+=5
            return doc
    e=Drift()
    j=TransferJournal(tmp_path/'j.db')
    assert run_transfer(plan(),j,e)['status']=='totals_mismatch'
    assert len(e.calls)==4
    e.counts['OLD']-=5
    assert run_transfer(plan(),j,e)['status']=='complete'
    assert run_transfer(plan(),j,e)['status']=='complete'
    assert len(e.calls)==8


def test_partial_second_receipt_resume(tmp_path):
    j=TransferJournal(tmp_path/'j.db')
    e=FakeERP()
    e.fail=('261120','return')
    assert run_transfer(plan(),j,e)['status']=='needs_check'
    assert run_transfer(plan(),j,e)['status']=='needs_check'
    assert len(e.calls)==8


def test_day_check_and_stock():
    check_lot_day('261111','2026-11-11')
    check_lot_day('20261111-A','2026-11-11')
    for lot in ['261110','20261112','abc']:
        with pytest.raises(ValueError):check_lot_day(lot,'2026-11-11',strict=True)
    b=ERPBrowser(Mock(),'http://fixture.test',PART,'1','2','abc')
    b.stock={'A|261111':40}
    assert b.stock_limit({'lot':'261111'},{'창고':'A'},60)==40
    with pytest.raises(ERPFormError):b.stock_limit({'lot':'261111'},{'창고':'B'},60)


def test_recommend_exact_pairs_and_auto_split():
    routes=suggest({'A':100,'B':70},{'C':70,'D':40,'E':60})
    assert len(routes)==3 and sum(x['quantity'] for x in routes)==170
    assert routes[0]=={'source':'B','destination':'C','quantity':70}


def test_monthly_price_and_carry_input():
    prices=workbook([['품번','단가'],[PART,45000]])
    assert read_file('price',MONTH,prices)=={PART:45000}
    data=workbook([['11월 보고서용 전월 이월'],[],[],[],[],[PART,1,4,3,'기아 화성 2 / 현대 울산 1']],'보고서용 전월 이월')
    assert read_file('carry',MONTH,data)=={PART:{C['화성']:2,C['울산']:1}}
    with pytest.raises(ValueError):read_file('carry','2026-12',data)


def test_new_source_rejects_old_history_and_rechecks_erp(tmp_path):
    s=ERPMoveList(SimpleNamespace(root=tmp_path))
    before={C['모비스']:81}
    target={C['아산']:81}
    s._save(MONTH,dict(id='new',filename='x',routes={},parts={PART:dict(before=before,target=target)}))
    j=s.journal()
    j.approve('old',MONTH,PART,{'plan':dict(expected_erp=before,source_id='old')})
    j.finish_work('old',{'status':'complete','actual':target})
    assert s.compare(MONTH)['rows'][0]['status']=='transfer'
    s.connection_url=lambda:'http://fixture.test'
    s._browser=lambda *args:SimpleNamespace(totals=lambda *_:target)
    assert s.refresh_part(MONTH,PART)['rows'][0]['status']=='complete'
    with s.operation():
        with pytest.raises(WorkflowError):
            with s.operation():pass
    with pytest.raises(WorkflowError):s.resume(MONTH,'old')
    s.stop()


def test_recovery_does_not_save_and_requires_actual_totals(tmp_path):
    s=ERPMoveList(SimpleNamespace(root=tmp_path))
    s.connection_url=lambda:'http://fixture.test'
    e=FakeERP()
    s._browser=lambda *args:e
    j=s.journal()
    p=plan()
    j.approve('w',MONTH,'PART',{'plan':p,'url':s.connection_url(),'request':dict(source_code='1',destination_code='2',operator='abc')})
    e.fail=('261118','return')
    j.finish_work('w',run_transfer(p,j,e))
    check=s.recover(MONTH,'w')
    assert check['waiting']==60 and not check['can_resume'] and check['pending']=='return'
    with pytest.raises(WorkflowError):s.recover(MONTH,'w','cancel','ref')
    e.counts={'OLD':100}
    with pytest.raises(WorkflowError, match='저장 결과'):
        s.recover(MONTH,'w','cancel','수동 취소 전표 확인')
    assert j.steps(run_key(p))[(0, 'return')] is None and len(e.calls)==4
    assert j.work_history(MONTH)[0]['status']=='needs_check'
    s.stop()


def test_retain_never_creates_unallocated_stock(tmp_path):
    service=ERPMoveList(SimpleNamespace(root=tmp_path))
    before={C['광주']:47,C['울산']:141,C['글로비스']:566}
    hs={PART:dict(supplier='희성',target={C['글로비스']:705},prior=109,carry=158)}
    source=compare_materials(dict(erp={PART:before},hs=hs))
    service._save(MONTH,dict(id='x',parts=source,routes={},filename='file'))
    with pytest.raises(WorkflowError):
        service.retain(MONTH,PART,'x',{C['광주']:49})
    with pytest.raises(WorkflowError):
        service.retain(MONTH,PART,'x',{C['울산']:48})
    r=service.retain(MONTH,PART,'x',{C['광주']:47,C['울산']:2})['rows'][0]
    assert r['source']==C['울산'] and r['destination']==C['글로비스'] and r['quantity']==139
    service.stop()


def test_completed_codes_are_per_environment_and_never_guessed(tmp_path):
    service=ERPMoveList(SimpleNamespace(root=tmp_path))
    db=service.journal()
    url='http://fixture.test'
    for i in range(2):
        db.approve(str(i),MONTH,PART,dict(plan=plan(),url=url,request=dict(source_code=str(i+1))))
        db.finish_work(str(i),dict(status='complete'))
        assert service.saved_code(url,'OLD')==('1' if i==0 else '')
    assert service.saved_code('http://elsewhere.test','OLD')==''
    service.stop()


def test_erp_opening_does_not_hide_supplier_shortage():
    hs={PART:dict(supplier='희성',target={C['울산']:10},prior=0,carry=0)}
    row=compare_materials(dict(erp={},hs=hs))[PART]
    assert row['issue'] and row['before']=={}
