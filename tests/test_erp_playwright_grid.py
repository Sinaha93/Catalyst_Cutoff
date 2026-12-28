"""Read a SpreadJS-shaped workbook through a real local Playwright browser."""
import pytest
from unittest.mock import Mock, call

from backend.adapters.erp_playwright import ERPBrowser, ERPFormError, _columns, _rows, integer


playwright = pytest.importorskip("playwright.sync_api")


def test_preflight_uses_remaining_return_quantity_in_erp_draft():
    driver = ERPBrowser(Mock(), "http://fixture.test", "R600PART", "1", "2", "담당")
    job = {"receipt": "123", "line": "1", "lot": "261103", "quantity": 1008,
           "production_date": "2026-11-03"}
    driver._original = Mock(return_value=(None, None, 0, {"입고수량": "1512"}))
    driver._return_draft = Mock(return_value=(None, None, 0, 504))
    driver._close_return_tab = Mock()

    with pytest.raises(ERPFormError, match="반품 가능 수량 504"):
        driver.preflight(job)
    driver._close_return_tab.assert_called_once()


def test_check_lot_reads_live_returnable_and_original_production_date():
    driver = ERPBrowser(Mock(), "http://fixture.test", "R600PART", "1", "2", "담당")
    job = {"receipt": "202611030001", "line": "1", "lot": "261103",
           "lot_date": "2026-11-03", "source": "울산"}
    driver._return_draft = Mock(return_value=(None, None, 0, 504))
    driver._close_return_tab = Mock()
    driver.originals[driver._key(job)] = {"입고수량": "1,512"}
    driver._original_production_date = Mock(return_value="2026-11-02")
    result = driver.check_lot(job)

    assert result == {"returnable": 504, "production_date": "2026-11-02"}
    assert driver._return_draft.call_args.args[0]["quantity"] == 1
    assert driver._original_production_date.call_args.args[2]["received"] == 1512
    driver._close_return_tab.assert_called_once()


def test_exhausted_lot_does_not_require_a_production_date_lookup():
    driver = ERPBrowser(Mock(), "http://fixture.test", "R600PART", "1", "2", "담당")
    job = {"receipt": "202611030001", "line": "1", "lot": "261103",
           "lot_date": "2026-11-03", "source": "울산"}
    driver._return_draft = Mock(return_value=(None, None, None, 0))
    driver._close_return_tab = Mock()
    driver._original_production_date = Mock()
    assert driver.check_lot(job) == {"returnable": 0, "production_date": ""}
    driver._original_production_date.assert_not_called()


@pytest.mark.parametrize("erp_price,fallback", [("", True), ("0.00", True), ("191,355.00", False), ("191,000", False)])
def test_order_fills_original_price_only_when_erp_price_is_missing(erp_price, fallback):
    driver = ERPBrowser(Mock(), "http://fixture.test", "R600PART", "1", "2", "담당")
    job = {"receipt": "123", "line": "1", "lot": "261103", "quantity": 1, "lot_date": "2026-11-03",
           "destination": "테스트", "dates": {"order": "2026-11-03"}}
    driver._original = Mock(return_value=(None, None, 0, {"단가": "191,355.00"}))
    driver._frame = Mock()
    driver._search_page = Mock()
    driver._grid = Mock()
    driver._edit = Mock()
    driver._table = Mock(side_effect=[
        {"headers": [["품번", "단가"]], "data": [["", ""]]},
        {"headers": [["품번", "단가"]], "data": [["R600PART", erp_price]]},
    ])
    driver._date = Mock()
    driver._verify = Mock()
    fields = {label: Mock() for label in ("필수 구매거래처", "구매처번호")}
    fields["필수 구매거래처"].input_value.return_value = "테스트"
    fields["구매처번호"].input_value.return_value = "2"
    blank = Mock()
    blank.input_value.return_value = ""
    driver._input = lambda frame, label: fields.get(label, blank)
    driver.prepare(job, "order", "marker", {})
    assert (call(driver._grid.return_value, 0, "단가", 191355) in driver._edit.call_args_list) is fallback
    driver._verify.assert_called_once_with(job, "order")


@pytest.mark.parametrize("remark,cleared", [("", False), ("현장 메모", False), ("CM-" + "a" * 24, True)])
def test_prepare_receipt_does_not_write_an_erp_work_marker(remark, cleared):
    page = Mock()
    driver = ERPBrowser(page, "http://fixture.test", "R600PART", "1", "2", "담당")
    job = {"receipt": "123", "line": "1", "lot": "261103", "dates": {"receipt": "2026-11-03"}}
    driver.originals[driver._key(job)] = {}
    driver._frame = Mock()
    driver._date = Mock()
    driver._verify = Mock()
    document, note, field = Mock(), Mock(), Mock()
    document.is_visible.return_value = True
    document.input_value.return_value = "456"
    note.input_value.return_value = remark
    driver._input = lambda frame, label: {"납품번호": document, "특이사항": note}.get(label, field)
    driver.prepare(job, "receipt", "CM-" + "b" * 24, {"delivery": "456"})
    if cleared:
        note.fill.assert_called_once_with("")
    else:
        note.fill.assert_not_called()


def test_browser_reads_canvas_grid_with_merged_headings():
    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=True)
        try:
            page = browser.new_page()
            page.set_content("""
            <div id="SS" style="width:450px;height:120px"><canvas></canvas></div>
            <script>
            const header = [
              ['품번', '합계', '모비스', '', '현대 아산', ''],
              ['품번', '수량계', '수량', '금액', '수량', '금액']
            ];
            const rows = [['R600PART', '80.00', '0.00', '0', '80.00', '7,867,040']];
            const sheet = {
              getColumnCount: () => 6,
              getRowCount: (area) => area === 1 ? 2 : 1,
              getSpan: (r,c,a) => a === 1 && r === 0 && (c === 3 || c === 5) ? {row:0, col:c-1} : null,
              getText: (r,c,area) => (area === 1 ? header : rows)[r][c]
            };
            window.GC = {Spread:{Sheets:{SheetArea:{colHeader:1}, findControl: host =>
                host.id === 'SS' ? {getActiveSheet: () => sheet} : null}}};
            </script>
            """)
            driver = ERPBrowser(page, "http://fixture.test", "R600PART", "1", "2", "담당")
            table = driver._table(page.locator("#SS"))
            assert table["headers"][0][4:] == ["현대 아산", "현대 아산"]
            assert list(_rows(table, "품번", "수량계")) == [(0, {"품번": "R600PART", "수량계": "80.00"})]
            assert integer(table["data"][0][4]) == 80
        finally:
            browser.close()
