"""Pure in-memory workbooks. No ERP connection or production data."""
from datetime import date
from io import BytesIO

import pytest
from openpyxl import Workbook

from backend.application import erp_materials as materials
from backend.application.erp_move_list import CUSTOMERS as C


MONTH = '2026-12'
PART = 'R60028957-2JBE0'
JEONJU = 'R60028991-4C520'


def content(book):
    data = BytesIO()
    book.save(data)
    book.close()
    return data.getvalue()


def um_book(key=PART, *, customer='울산', second=25, order_date=None, memo=None):
    book = Workbook()
    s = book.active
    s.title = '납품 Summary'
    s['C2'], s['K2'], s['Q3'], s['R3'], s['S3'] = '고객사', 'Total 납품', '1차', '2차', 'Total'
    s['C4'], s['D4'], s['J4'], s['K4'] = customer, key, 0, 75
    s['Q4'], s['R4'], s['S4'], s['T4'], s['U4'] = 75 - (second or 0), second, 75, 0, memo
    s['B5'], s['R5'] = 'Total', 0
    order = book.create_sheet('발주(12월 1일주)')
    order['C2'] = order_date
    return content(book)


def compare_hs(before, **changes):
    hs = dict(supplier='희성', prior=0, incoming=100, carry=10, target={C['울산']: 90})
    hs.update(changes)
    return materials.compare_materials({'hs': {PART: hs}, 'erp': {PART: before}})[PART]


@pytest.mark.parametrize('count', [90, 140])
def test_unexplained_erp_difference_is_never_a_retention_choice(count):
    row = compare_hs({C['화성']: count})
    assert row['issue'] and not row['retained']


def test_new_carry_requires_both_supplier_total_and_erp_receipts():
    before = {C['화성']: 100}
    assert compare_hs(before, incoming=110)['issue']
    assert compare_hs(before, carry=20)['issue']
    assert compare_hs(before, prior=5, release={C['울산']: 7})['issue']
    row = compare_hs(before)
    assert not row['issue'] and row['retained'] == before


def test_current_carry_replaces_prior_release_and_keeps_direct_separate():
    before = {C['울산']: 90, C['화성']: 10, C['직거래']: 5}
    args = dict(prior=20, release={C['울산']: 15}, carry=15,
                target={C['울산']: 105}, direct=5)
    for incoming in (100, 105):
        row = compare_hs(before, incoming=incoming, **args)
        assert not row['issue'] and row['target'] == before and row['direct'] == 5
    assert compare_hs(before, incoming=110, **args)['issue']


def test_legacy_prior_release_can_coexist_with_new_carry():
    hs = {PART: dict(supplier='희성', prior=20, carry=15, incoming=100, target={C['울산']: 105})}
    before = {C['울산']: 90, C['화성']: 10}
    row = materials.compare_materials({'erp': {PART: before}, 'hs': hs,
                                       'carry': {PART: {C['울산']: 15}}})[PART]
    assert not row['issue'] and row['target'] == before
    assert row['release'] == {C['울산']: 15}


def test_previous_release_cannot_use_direct_as_a_destination():
    row = compare_hs({C['울산']: 95, C['직거래']: 5}, prior=5, carry=10,
                     target={C['울산']: 90}, release={C['직거래']: 5})
    assert '직거래' in row['issue'] and row['target'][C['직거래']] == 5


def test_hs_month_sheet_groups_ckd_without_discounting_it_twice():
    book = Workbook()
    sheet = book.active
    sheet.title = '12월 마감자료'
    sheet.append(['2026년 12월'])
    sheet.append([None, '품번', None, None, None, '위아평택', '위아서산(디젤)', '위아서산(카파)',
                  '아산', '기아화성', '기아광주', '기아광명', '울산', '울산CKD', '글로비스', '세종', '모비스', '계'])
    sheet.append([None, PART, None, 0, 90, *([None]*7), 90, 10, None, None, None, 100, 90, -10, None, None, 0])
    data = content(book)
    hs = materials.read_file('hs', MONTH, data)
    row = materials.compare_materials({'hs': hs, 'erp': {PART: {C['화성']: 100}}})[PART]
    assert not row['issue'] and row['target'] == {C['울산']: 100}
    with pytest.raises(ValueError, match='연월'):
        materials.read_file('hs', '2027-12', data)


def test_previous_list_recheck_must_not_disguise_direct_change_as_transfer():
    target = {C['울산']: 90, C['직거래']: 5}
    legacy = {'parts': {PART: dict(target=target, before=target)}}
    before = {C['울산']: 95}
    row = materials.compare_materials({'erp': {PART: before}}, legacy)[PART]
    assert '직거래' in row['issue'] and row['direct'] == 0
    row = materials.compare_materials({'erp': {PART: target}}, legacy)[PART]
    assert not row.get('issue') and row['direct'] == 5


@pytest.mark.parametrize('key,customer,memo,dest', [
    (JEONJU, '글로비스', None, '전주'),
    (PART, 'GGM', None, '울산'),
    (PART, '서산', None, '화성'),
    (PART, '동희오토', '기아 화성', '화성'),
])
def test_mobis_cannot_replace_an_explicit_target(key, customer, memo, dest):
    um = materials.read_file('um', MONTH, um_book(key, customer=customer, memo=memo))
    row = materials.compare_materials({'um': um, 'erp': {key: {C['모비스']: 75}}})[key]
    assert row['target'] == {C[dest]: 75}
    if key == JEONJU:
        assert not row['issue']


@pytest.mark.parametrize('customer', ['위아&글로비스', '동희오토'])
def test_unrelated_erp_destination_cannot_confirm_an_ambiguous_customer(customer):
    um = materials.read_file('um', MONTH, um_book(customer=customer))
    row = materials.compare_materials({'um': um, 'erp': {PART: {C['전주']: 75}}})[PART]
    assert row['issue']


@pytest.mark.parametrize('customer,site', [('위아&글로비스', '위아'), ('위아&글로비스', '글로비스'),
                                           ('동희오토', '화성')])
def test_matching_existing_customer_does_not_generate_an_unnecessary_move(customer, site):
    um = materials.read_file('um', MONTH, um_book(customer=customer))
    before = {C[site]: 75}
    row = materials.compare_materials({'um': um, 'erp': {PART: before}})[PART]
    assert not row['issue'] and row['target'] == before


def test_um_second_stage_needs_file_confirmation_if_all_part_cells_empty():
    data = um_book(second=None)
    with pytest.raises(materials.UmFinalRequired, match='2차'):
        materials.read_file('um', MONTH, data)
    assert materials.read_file('um', MONTH, data, um_final=True)[PART]['closed'] == 75
    assert materials.read_file('um', MONTH, um_book(second=0))[PART]['closed'] == 75


@pytest.mark.parametrize('order_date', [date(2025, 12, 2), '2025-12-02', '25년 12월 2일'])
def test_confirmation_does_not_override_stale_order_year(order_date):
    data = um_book(second=None, order_date=order_date)
    with pytest.raises(ValueError, match='연월'):
        materials.read_file('um', MONTH, data, um_final=True)


def test_week_of_orders_may_start_in_prior_month_or_end_in_next_year():
    for dt in (date(2026, 11, 30), date(2026, 12, 1), date(2027, 1, 2)):
        assert materials.read_file('um', MONTH, um_book(order_date=dt))[PART]['closed'] == 75
