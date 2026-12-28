"""Offline checks for uncertain commits and delivery-to-receipt recovery."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from backend.adapters.erp_playwright import (
    AMOUNT_FIELDS, DAY_FIELDS, DOC_FIELDS, ERPBrowser, ERPFormError, PRICE_FIELDS, QTY_FIELDS,
)
from backend.application.erp_corrections import ERPCorrections
from backend.application.erp_transfer_execution import run_key, run_transfer
from backend.domain.errors import WorkflowError
from test_erp_transfer_execution import FakeERP, plan


@pytest.fixture
def work(tmp_path):
    p = plan()
    service = ERPCorrections(SimpleNamespace(root=tmp_path))
    erp = FakeERP()
    service.connection_url = lambda: 'http://fixture.test'
    service._browser = lambda *_: erp
    db = service.journal()
    db.approve('w', p['month'], p['part'], dict(
        plan=p, url=service.connection_url(), request=dict(source_code='1', destination_code='2', operator='담당')))
    try:
        yield service, erp, p, db
    finally:
        service.stop()


def test_cancel_does_not_unlock_duplicate_order_after_lost_response(work):
    service, erp, p, db = work
    erp.lose_confirmation = True
    db.finish_work('w', run_transfer(p, db, erp))
    with pytest.raises(WorkflowError, match='저장 결과'):
        service.recover(p['month'], 'w', 'cancel', '1')
    assert db.steps(run_key(p)) == {(0, 'order'): None}
    assert db.work_status(p['month'], 'w') == 'needs_check'
    assert run_transfer(p, db, erp)['status'] == 'complete'
    assert erp.calls.count(('261118', 'order')) == 1


def test_no_save_can_cancel_with_baseline_and_evidence(work):
    service, erp, p, db = work
    with pytest.raises(WorkflowError):
        service.recover(p['month'], 'w', 'cancel', ' ')
    service.recover(p['month'], 'w', 'cancel', '저장 전 취소')
    assert db.work_history(p['month'])[0]['status'] == 'stale'
    assert not erp.calls


def test_saved_order_and_delivery_require_positive_cancellation(work):
    service, erp, p, db = work
    key = run_key(p)
    for stage, number in [('order', '20261118001'), ('delivery', '20261118002')]:
        db.pending(key, 0, stage)
        db.recorded(key, 0, stage, number)
    for accepted in (False, None, 'YES'):
        erp.is_cancelled = Mock(side_effect=[True, accepted])
        with pytest.raises(WorkflowError, match='20261118002'):
            service.recover(p['month'], 'w', 'cancel', '취소 요청')
        assert len(db.steps(key)) == 2
    erp.is_cancelled = Mock(return_value=True)
    erp.totals = Mock(side_effect=[{'OLD': 100}, {'OLD': 99}])
    with pytest.raises(WorkflowError, match='수량이 바뀌어'):
        service.recover(p['month'], 'w', 'cancel', '발주와 납품 취소 확인')
    assert len(db.steps(key)) == 2
    erp.is_cancelled.reset_mock()
    erp.totals = Mock(return_value={'OLD': 100})
    service.recover(p['month'], 'w', 'cancel', '발주와 납품 취소 확인')
    assert erp.is_cancelled.call_count == 2 and not erp.calls
    archived = db.work_history(p['month'])[0]
    assert archived['status'] == 'stale'
    assert len(db.steps(archived['id'])) == 2
    assert db.steps(key) == {}


def test_pending_order_can_be_linked_but_not_shared_between_lots(work):
    service, erp, p, db = work
    key = run_key(p)
    db.pending(key, 0, 'order')
    erp.confirm_open_document = Mock()
    number = '202611180001'
    result = service.recover(p['month'], 'w', 'link', number)
    assert result['can_resume'] and db.steps(key)[0, 'order'] == number
    db.pending(key, 1, 'order')
    with pytest.raises(WorkflowError, match='이미 사용한'):
        service.recover(p['month'], 'w', 'link', number)
    assert db.steps(key)[1, 'order'] is None
    erp.confirm_open_document.assert_called_once()


@pytest.fixture
def driver():
    return ERPBrowser(Mock(), 'http://fixture.test', 'PART', '1', '2', '담당')


@pytest.mark.parametrize('stage', ['order', 'delivery'])
def test_cancel_status_requires_unambiguous_explicit_erp_evidence(driver, stage):
    job = plan()['jobs'][0]
    driver._order_lookup = Mock(return_value=(None, 'grid'))
    driver._delivery_lookup = Mock(return_value='grid')
    number = '20261118002'
    record = ({'품번': 'PART', '발주번호': number, '구매처번호': '2'} if stage == 'order'
              else {'품번': 'PART', '납품번호': number, '구매거래처': 'NEW', 'LotNo': job['lot']})
    def check(rows=1, **data):
        row = {**record, **data}
        driver._table = Mock(return_value={'headers': [list(row)], 'data': [list(row.values())] * rows})
        return driver.is_cancelled(job, stage, number)
    assert not check()
    assert not check(취소여부='N')
    assert not check(전표상태='취소요청')
    assert not check(취소여부='Y', 전표상태='진행')
    assert not check(취소여부='Y', 품번='OTHER')
    assert not check(취소여부='Y', rows=2)
    assert check(취소여부='Y')
    assert check(전표상태='취소완료')


@pytest.mark.parametrize('stage,parent', [('delivery', '발주번호'), ('receipt', '납품번호'),
                                          ('return', '원입고번호'), ('return', '입고번호')])
@pytest.mark.parametrize('saved', [None, '20261118003'])
def test_parent_is_required_before_and_after_save(driver, stage, parent, saved):
    job = dict(plan()['jobs'][0], production_date='2026-11-15')
    driver.parent = {'order': 'PO', 'delivery': 'DEL'}
    driver.originals[driver._key(job)] = {'창고': 'W', '단가': 100, '사업단위': 'UNIT'}
    driver._origin = Mock()
    frame = Mock()
    frame.get_by_role.return_value.evaluate.return_value = 'UNIT'
    driver._frame = Mock(return_value=frame)
    values = {DOC_FIELDS[stage]: saved or '', DAY_FIELDS[stage]: job['lot_date'], '특이사항': '',
              '필수 반품거래처': 'OLD', '필수 구매거래처': 'NEW', '구매처번호': '1' if stage == 'return' else '2'}
    driver._input = lambda _, label: Mock(input_value=Mock(return_value=values[label]))
    row = {'품번': 'PART', QTY_FIELDS[stage]: '60', PRICE_FIELDS[stage]: '100', AMOUNT_FIELDS[stage]: '6000',
           '창고': 'W', 'LotNo': job['lot'], '생산일자': job['production_date']}
    driver._table = lambda _: {'headers': [list(row)], 'data': [list(row.values())]}
    for value in (None, '', 'WRONG'):
        if value is not None:
            row[parent] = value
        with pytest.raises(ERPFormError, match='상위 전표'):
            driver._verify(job, stage, saved)
    row[parent] = {'delivery': 'PO', 'receipt': 'DEL', 'return': job['receipt']}[stage]
    driver._verify(job, stage, saved)


@pytest.mark.parametrize('duplicates', [0, 1, 2])
def test_receipt_reopens_only_exact_delivery_after_preflight(driver, duplicates):
    job = dict(plan()['jobs'][0], production_date='2026-11-15')
    previous = {'order': 'PO', 'delivery': 'DEL'}
    driver.originals[driver._key(job)] = {'창고': 'W', '입고수량': 60}
    driver._return_draft = Mock(return_value=(None, None, None, 60))
    driver._close_return_tab = Mock()
    field = Mock()
    field.input_value.return_value = 'DEL'
    def original(*args):
        field.input_value.return_value = 'ORIGINAL'
        return job['production_date']
    driver._original_production_date = original
    driver.preflight(job)
    assert field.input_value() == 'ORIGINAL'
    driver._input = lambda _, label: field if label == '납품번호' else Mock(input_value=Mock(return_value=''))
    driver._frame = Mock(return_value=Mock())
    driver._wait = Mock()
    driver._delivery_lookup = Mock(return_value='grid')
    driver._table = Mock(return_value={
        'headers': [['품번', 'LotNo', '납품번호', '구매거래처']],
        'data': [['PART', job['lot'], 'ORIGINAL', 'OLD']] + [['PART', job['lot'], 'DEL', 'NEW']] * duplicates})
    def open_delivery(host, index, label, double):
        assert (host, index, label, double) == ('grid', 1, '납품번호', True)
        field.input_value.return_value = 'DEL'
    driver._cell = open_delivery
    driver._date = Mock()
    driver._verify = Mock()
    if duplicates == 1:
        driver.prepare(job, 'receipt', 'marker', previous)
        driver._verify.assert_any_call(job, 'delivery', saved='DEL')
        driver._verify.assert_any_call(job, 'receipt')
        driver._frame.return_value.get_by_role.return_value.click.assert_called_once()
    else:
        with pytest.raises(ERPFormError, match='입고를 보류'):
            driver.prepare(job, 'receipt', 'marker', previous)
        driver._frame.return_value.get_by_role.return_value.click.assert_not_called()
