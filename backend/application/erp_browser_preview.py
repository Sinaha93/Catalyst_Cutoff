"""Check ERP date inputs and an explicitly identified lot on the lookup screen."""
from calendar import monthrange
from datetime import date


DATE_FIELDS = ("#datDelvInDateFr_dat", "#datDelvInDateTo_dat")
PART_FIELD = "#txtItemNo_txt"
RECEIPT_FIELD = "#txtDelvInNo_txt"
LOOKUP_FRAME = 'iframe[id="501592_iframe"]'


def lookup_frame(page):
    """Scope all lookup actions to the purchase receipt lookup screen."""
    return page.frame_locator(LOOKUP_FRAME)


def _month_bounds(month):
    start = date.fromisoformat(month + "-01")
    end = start.replace(day=monthrange(start.year, start.month)[1])
    return start.isoformat(), end.isoformat()


def _same_date(value, expected):
    return value.strip() in (expected, expected.replace("-", ""))


def _input_date(field, day):
    field.click()
    field.press("Control+a")
    field.press_sequentially(day.replace("-", ""), delay=35)
    field.press("Tab")


def preview_lot(page, month, part, receipt, lot, quantity):
    """Run a lookup only, and withhold a match when the visible evidence is insufficient."""
    if not all(isinstance(x, str) and x.strip() for x in (part, receipt, lot)):
        raise ValueError("품번, 입고번호, 로트가 필요합니다.")
    if type(quantity) is not int or quantity < 1:
        raise ValueError("수량은 양의 정수여야 합니다.")
    expected = _month_bounds(month)
    fields = [page.locator(selector) for selector in DATE_FIELDS]
    search = page.get_by_role("button", name="조회", exact=True)
    item = page.locator(PART_FIELD)
    receipt_field = page.locator(RECEIPT_FIELD)
    if not all(field.count() == 1 and field.is_visible()
               for field in (*fields, item, receipt_field, search)):
        return {"status": "lookup_screen_unconfirmed"}

    item.fill(part)
    item.press("Tab")
    receipt_field.fill(receipt)
    receipt_field.press("Tab")
    for field, day in zip(fields, expected):
        _input_date(field, day)
    actual = tuple(field.input_value() for field in fields)
    if not all(_same_date(a, e) for a, e in zip(actual, expected)):
        return {"status": "date_mismatch", "expected": expected, "actual": actual}
    if item.input_value().strip().upper() != part.strip().upper():
        return {"status": "part_mismatch"}
    if receipt_field.input_value().strip() != receipt:
        return {"status": "receipt_mismatch"}

    search.click()
    # Only consume a grid that exposes all four column names as visible HTML.
    headers = ("품번", "입고번호", "LotNo", "반품가능수량")
    candidates = []
    for table in page.get_by_role("table").all():
        if table.is_visible():
            names = [name.strip() for name in table.get_by_role("columnheader").all_inner_texts()]
            if all(names.count(name) == 1 for name in headers):
                candidates.append((table, [names.index(name) for name in headers]))
    if len(candidates) != 1:
        return {"status": "grid_unverified", "actual_dates": actual}
    table, columns = candidates[0]
    matches = []
    for row in table.get_by_role("row").all():
        if not row.is_visible():
            continue
        values = row.get_by_role("cell").all_inner_texts()
        if len(values) <= max(columns):
            continue
        found_part, found_receipt, found_lot, returnable = (values[i].strip() for i in columns)
        if (found_part.upper(), found_receipt, found_lot) == (part.upper(), receipt, lot):
            matches.append(returnable)
    if len(matches) != 1:
        return {"status": "lot_ambiguous" if matches else "lot_unverified"}
    try:
        available = int(matches[0].replace(",", ""))
    except ValueError:
        return {"status": "returnable_unverified"}
    return {"status": "lot_verified" if available >= quantity else "insufficient_returnable",
            "returnable": available, "requested": quantity, "actual_dates": actual}
