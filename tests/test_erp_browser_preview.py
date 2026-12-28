import pytest
sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright

from backend.application.erp_browser_preview import preview_lot


@pytest.fixture
def page():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome")
        yield browser.new_page()
        browser.close()


def setup_page(page, *, reset_end=False, duplicates=False):
    row = "<tr><td>P1</td><td>V1</td><td>L1</td><td>80</td></tr>"
    page.set_content(f"""
        <input id="datDelvInDateFr_dat" value="2026-11-27">
        <input id="datDelvInDateTo_dat" value="2026-11-27">
        <input id="txtItemNo_txt"><input id="txtDelvInNo_txt">
        <button onclick="document.querySelector('table').hidden=false">조회</button>
        <button onclick="window.saved=true">저장</button>
        <table hidden><thead><tr><th>품번</th><th>입고번호</th>
        <th>LotNo</th><th>반품가능수량</th></tr></thead>
        <tbody>{row}{row if duplicates else ""}</tbody></table>
        <script>
        for (const field of document.querySelectorAll('input[id$="_dat"]')) {{
            field.onblur = () => {{
                const digits = field.value.replace(/[^0-9]/g, '');
                field.value = digits.slice(0,4)+'-'+digits.slice(4,6)+'-'+digits.slice(6);
                if ({str(reset_end).lower()} && field.id.includes('To')) field.value='2026-11-27';
            }};
        }}
        </script>""")


def test_lookup_proves_lot_and_never_saves(page):
    setup_page(page)
    result = preview_lot(page, "2026-11", "P1", "V1", "L1", 80)
    assert result["status"] == "lot_verified"
    assert result["returnable"] == 80
    assert not page.evaluate("Boolean(window.saved)")


def test_reset_date_stops_before_lookup(page):
    setup_page(page, reset_end=True)
    result = preview_lot(page, "2026-11", "P1", "V1", "L1", 80)
    assert result["status"] == "date_mismatch"
    assert not page.locator("table").is_visible()


def test_ambiguous_rows_are_not_selected(page):
    setup_page(page, duplicates=True)
    result = preview_lot(page, "2026-11", "P1", "V1", "L1", 80)
    assert result["status"] == "lot_ambiguous"


def test_insufficient_returnable_stops(page):
    setup_page(page)
    result = preview_lot(page, "2026-11", "P1", "V1", "L1", 81)
    assert result["status"] == "insufficient_returnable"



def test_live_screen_frame_and_receipt_filter_stop_at_canvas(page):
    from html import escape

    from backend.application.erp_browser_preview import lookup_frame

    body = """
      <input id="datDelvInDateFr_dat" value="20261127">
      <input id="datDelvInDateTo_dat" value="20261127">
      <input id="txtItemNo_txt"><input id="txtDelvInNo_txt">
      <button onclick="document.title=document.querySelector('#txtDelvInNo_txt').value">조회</button>
      <button onclick="window.saved=true">저장</button>
      <canvas>SpreadJS</canvas>
    """
    page.set_content(f'<iframe id="501592_iframe" srcdoc="{escape(body, quote=True)}"></iframe>')
    frame = lookup_frame(page)
    assert preview_lot(frame, "2026-11", "P1", "V1", "L1", 80) == {
        "status": "grid_unverified", "actual_dates": ("20261101", "20261130")
    }
    assert frame.locator("canvas").evaluate("(el) => el.ownerDocument.title") == "V1"
    assert not frame.locator("canvas").evaluate("(el) => Boolean(el.ownerDocument.defaultView.saved)")
