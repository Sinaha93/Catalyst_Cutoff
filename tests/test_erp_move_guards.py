"""Local service and HTTP checks. All ERP access is replaced with fixtures."""
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from backend.api.app import create_app
from backend.application.erp_move_list import CUSTOMERS as C, ERPMoveList
from backend.domain.errors import WorkflowError

MONTH = '2026-11'
PART = 'R60028957-2JAF0'
OTHER = 'R60028533-08650'
BASE = f'/api/months/{MONTH}/erp-corrections'
URL = 'http://127.0.0.1'


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.delenv('CATALYST_ERP_URL', raising=False)
    monkeypatch.setattr(ERPMoveList, '_browser', lambda *args: pytest.fail('unexpected ERP connection'))
    s = ERPMoveList(SimpleNamespace(root=tmp_path))
    yield s
    s.stop()


def seed(s, before=None, target=None, **extra):
    row = dict(before=before or {C['모비스']: 100}, target=target or {C['아산']: 100})
    s._save(MONTH, dict(id='v1', routes={}, filename='fixture', parts={PART: row}, **extra))
    return s.compare(MONTH)['rows'][0]


def reviewed(row):
    return dict(selection_id=row['selection_id'], source_name=row['source'], destination_name=row['destination'],
                source_code='1', destination_code='2', operator='QA',
                lots=[dict(receipt='20261111001', line='1', lot='261111', lot_date='2026-11-11',
                           production_date='2026-11-11', returnable=540)])


def test_changed_quantity_between_tabs_rejected_before_review_and_execution(service, tmp_path):
    seed(service, {C['광주']: 540, C['울산']: 2622}, {C['글로비스']: 1008, C['화성']: 2154})
    with TestClient(create_app(tmp_path, erp_only=True), base_url=URL) as client:
        client.headers.update({'origin': URL, 'x-session-token': client.get('/api/session').json()['token']})
        route = dict(source=C['광주'], destination=C['글로비스'], quantity=540)
        endpoint = f'{BASE}/{PART}'
        old = reviewed(client.post(endpoint+'/route', json=route).json()['rows'][0])
        preview = client.post(endpoint+'/preview', json=old).json()
        assert preview['quantity'] == 540
        assert client.delete(endpoint+'/route').is_success
        route['quantity'] = 300
        new = reviewed(client.post(endpoint+'/route', json=route).json()['rows'][0])
        assert new['selection_id'] != old['selection_id']
        for body in (old, {k:v for k,v in old.items() if k != 'selection_id'}):
            bad = client.post(endpoint+'/preview', json=body)
            assert bad.status_code == 409 and bad.json()['code'] == 'ERP_PLAN_CHANGED'
        response = client.post(endpoint+'/execute', json=dict(reviewed=old, fingerprint=preview['fingerprint']))
        assert response.status_code == 409 and response.json()['code'] == 'ERP_PLAN_CHANGED'
        assert client.post(endpoint+'/preview', json=new).json()['quantity'] == 300
        assert not service.history(MONTH)


def test_new_source_same_quantities_invalidates_review(service):
    saved = reviewed(seed(service))
    data = service._source(MONTH)
    data['id'] = 'v2'
    service._save(MONTH, data)
    with pytest.raises(WorkflowError, match='최신 목록'):
        service.preview(MONTH, PART, saved)


def test_direct_purchase_protected_after_live_refresh(service):
    old = seed(service)
    service.connection_url = lambda: 'http://fixture.test'
    service._browser = lambda *args: SimpleNamespace(totals=lambda *_: {C['직거래']: 100})
    row = service.refresh_part(MONTH, PART)['rows'][0]
    assert row['status'] == 'review' and '직거래' in row['message']
    with pytest.raises(WorkflowError):
        service.preview(MONTH, PART, reviewed(old))
    service._browser = lambda *args: SimpleNamespace(totals=lambda *_: {C['모비스']: 100})
    restored = service.refresh_part(MONTH, PART)['rows'][0]
    assert restored['status'] == 'transfer' and restored['selection_id'] != old['selection_id']


def test_legacy_direct_quantity_is_never_moved(service):
    row = seed(service, before={C['직거래']: 100})
    assert row['status'] == 'review'
    row = seed(service, before={C['모비스']: 95, C['직거래']: 5}, target={C['아산']: 95, C['직거래']: 5})
    assert row['quantity'] == 95 and row['source'] == C['모비스']


def test_absent_stock_file_differs_from_missing_part(service):
    assert seed(service)['status'] == 'transfer'
    assert service.options(MONTH, PART)['stock'] == {}
    row = seed(service, inputs={'stock':'stock.xlsx'}, stock={OTHER+'|A|261111':500})
    assert row['status'] == 'review' and 'LOT 수불' in row['message']
    with pytest.raises(WorkflowError, match='LOT 수불'):
        service.options(MONTH, PART)
    assert service.options(MONTH, OTHER)['stock'] == {'A|261111':500}
    row = seed(service, inputs={'stock':'stock.xlsx'}, stock={PART+'|A|261111':0})
    assert row['status'] == 'transfer'
    assert service.options(MONTH, PART)['stock'] == {'A|261111':0}
    assert seed(service, inputs={'stock':'stock.xlsx'}, stock={})['status'] == 'review'
    assert seed(service, inputs={'stock':'stock.xlsx'}, stock={}, target={C['모비스']:100})['status'] == 'complete'


def pending_allocation(s):
    seed(s, {C['광주']: 47, C['울산']: 141, C['글로비스']: 566}, {C['글로비스']: 705})
    data = s._source(MONTH)
    data['parts'][PART].update(retained={C['광주']: 47, C['울산']: 141}, note='검산')
    s._save(MONTH, data)


def test_reset_retained_http_restores_original_and_invalidates_preview(service, tmp_path):
    pending_allocation(service)
    with TestClient(create_app(tmp_path, erp_only=True), base_url=URL) as client:
        client.headers.update({'origin': URL, 'x-session-token': client.get('/api/session').json()['token']})
        endpoint = f'{BASE}/{PART}'
        body = dict(source_id='v1', allocation={C['광주']:47, C['울산']:2})
        original = client.post(endpoint+'/retain', json=body).json()['rows'][0]
        assert original['can_reset_retained'] and original['quantity'] == 139
        assert client.post(endpoint+'/reset-retained', json={'source_id':'v0'}).status_code == 409
        reset = client.post(endpoint+'/reset-retained', json={'source_id':'v1'}).json()['rows'][0]
        assert reset['note'] == '검산' and reset['extra'] == 49 and reset['target'] == {C['글로비스']:705}
        reapplied = client.post(endpoint+'/retain', json=body).json()['rows'][0]
        assert reapplied['target'] == original['target']
        assert reapplied['selection_id'] != original['selection_id']
        assert client.post(endpoint+'/preview', json=reviewed(original)).status_code == 409


def test_started_work_prevents_reset(service):
    pending_allocation(service)
    row = service.retain(MONTH, PART, 'v1', {C['광주']:47, C['울산']:2})['rows'][0]
    plan = service.preview(MONTH, PART, reviewed(row))
    db = service.journal()
    db.approve('test', MONTH, PART, {'plan':plan})
    with pytest.raises(WorkflowError, match='이동을 시작'):
        service.reset_retained(MONTH, PART, 'v1')
    db.finish_work('test', {'status':'complete', 'actual':plan['expected_target']})
    assert not service.compare(MONTH)['rows'][0].get('can_reset_retained')
    with pytest.raises(WorkflowError, match='이동을 시작'):
        service.reset_retained(MONTH, PART, 'v1')
