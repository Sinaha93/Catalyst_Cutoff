"""Playwright driver for the K-System Ace ERP screens used by the cutoff workflow."""
from calendar import monthrange
from datetime import date
from decimal import Decimal, InvalidOperation
import re
from urllib.parse import urlsplit

from backend.application.erp_transfer_execution import SaveRejected
from backend.application.erp_transfer_plan import check_lot_day


LOOKUP = "501592"
ORDER_LOOKUP = "501579"
DELIVERY_LOOKUP = "501586"
TOTALS = "503084"
FORMS = {"order": "501576", "delivery": "501583", "receipt": "501589", "return": "501590"}
DAY_FIELDS = {"order": "필수 발주일", "delivery": "필수 납품일",
              "receipt": "필수 입고일", "return": "필수 반품일"}
DOC_FIELDS = {"order": "발주번호", "delivery": "납품번호", "receipt": "입고번호", "return": "반품번호"}
QTY_FIELDS = {"order": "발주수량", "delivery": "납품수량", "receipt": "입고수량", "return": "반품수량"}
PRICE_FIELDS = {"order": "단가", "delivery": "단가", "receipt": "입고단가", "return": "반품단가"}
AMOUNT_FIELDS = {"order": "금액", "delivery": "금액", "receipt": "입고금액", "return": "반품금액"}
LEGACY_WORK_MARKER = re.compile(r"CM-[0-9a-f]{24}")

GRID = """(host, operation) => {
    const api = host.ownerDocument.defaultView.GC?.Spread?.Sheets;
    const containers = [host, ...host.querySelectorAll('[gcuielement], [id]')];
    const workbook = containers.map(el => api?.findControl(el)).find(control => control?.getActiveSheet);
    const sheet = workbook?.getActiveSheet();
    if (!sheet) throw new Error('ERP 표를 읽을 수 없습니다.');
    const {kind, row, col} = operation;
    if (kind === 'value') return sheet.getValue(row, col);
    if (kind === 'otherChecked') {
        for (let i=0; i<sheet.getRowCount(); i++) {
            if (i!==row && ['true','1','y'].includes(String(sheet.getValue(i,col)).toLowerCase())) return true;
        }
        return false;
    }
    if (kind === 'point') {
        sheet.showCell(row, col, 0, 0);
        const rect = sheet.getCellRect(row, col);
        if (!rect || rect.width <= 0 || rect.height <= 0) throw new Error('ERP 표 위치를 확인할 수 없습니다.');
        return {x: rect.x + rect.width / 2, y: rect.y + rect.height / 2};
    }
    const columns = sheet.getColumnCount();
    const rows = sheet.getRowCount();
    const area = api.SheetArea.colHeader;
    if (rows > 10000 || columns > 250) throw new Error('ERP 조회 범위를 줄여 주세요.');
    const headers = Array.from({length: sheet.getRowCount(area)}, (_, r) =>
        Array.from({length: columns}, (_, c) => {
            const span = sheet.getSpan(r, c, area);
            return sheet.getText(span?.row ?? r, span?.col ?? c, area).trim();
        }));
    const data = Array.from({length: rows}, (_, r) =>
        Array.from({length: columns}, (_, c) => sheet.getText(r, c).trim()));
    return {headers, data};
}"""


class ERPFormError(RuntimeError):
    pass


def integer(value):
    try:
        qty = Decimal(str(value).replace(",", ""))
        if qty.is_finite() and qty == qty.to_integral_value():
            return int(qty)
    except InvalidOperation:
        pass
    raise ERPFormError(f"ERP 정수 수량 또는 원화 단가를 확인할 수 없습니다. ({value})")


def _columns(table, labels):
    headers = table["headers"][-1]
    if any(headers.count(name) != 1 for name in labels):
        raise ERPFormError("ERP 표에서 필요한 열을 하나씩 식별할 수 없습니다. " + ", ".join(labels))
    return [headers.index(name) for name in labels]


def _rows(table, *labels):
    cols = _columns(table, labels)
    return [(index, dict(zip(labels, (cells[col] for col in cols))))
            for index, cells in enumerate(table["data"])]


def _one(items, message):
    if len(items) != 1:
        raise ERPFormError(message)
    return items[0]


def _ymd(value):
    value = str(value).strip()
    if re.fullmatch(r"\d{8}", value):
        return date(int(value[:4]), int(value[4:6]), int(value[6:])).isoformat()
    return date.fromisoformat(value).isoformat()


class ERPBrowser:
    def __init__(self, page, origin, part, source_code, destination_code, operator):
        self.page = page
        self.origin = urlsplit(origin)
        self.part = part
        self.source_code = source_code
        self.destination_code = destination_code
        self.operator = operator
        self.documents = {}
        self.stock = {}
        self.registered_price = None
        self.production = {}
        self.stock_reservations = {}
        self.parent = {}
        self.originals = {}
        self._owns_return_draft = False

    def _origin(self):
        url = urlsplit(self.page.url)
        if (url.scheme, url.netloc) != (self.origin.scheme, self.origin.netloc):
            raise ERPFormError("설정한 ERP 주소에서만 작업할 수 있습니다.")

    def ready(self, timeout=120000):
        self.page.get_by_role("button", name="프로그램조회", exact=True).wait_for(timeout=timeout)
        self._origin()

    def _frame(self, screen):
        return self.page.frame_locator(f'iframe[id="{screen}_iframe"]')

    def _search_page(self, name, menu, screen):
        self._origin()
        frame = self._frame(screen)
        query_button = frame.get_by_role("button", name="조회", exact=True)
        if query_button.is_visible():
            return frame
        link = self.page.get_by_role("link", name=name, exact=True)
        if link.is_visible():
            link.click()
        else:
            search = self.page.locator("#divProgramQueryArea.Open #inputProgramQuery")
            if not search.is_visible():
                self.page.get_by_role("button", name="프로그램조회", exact=True).click()
            search.fill(name)
            self.page.locator("#btnProgramQuery").click()
            if menu:
                result = self.page.get_by_role("link", name=menu, exact=True)
                opened = self.page.locator(f'iframe[id="{screen}_iframe"]:visible')
                result.or_(opened).first.wait_for()
                if result.is_visible():
                    result.click()
        query_button.wait_for()
        return frame

    def _grid(self, frame):
        return frame.locator("#SS")

    def _table(self, host):
        data = host.evaluate(GRID, {"kind": "read"})
        if not data.get("headers"):
            raise ERPFormError("ERP 표 머리글이 없습니다.")
        return data

    def _cell(self, host, row, label, *, double=False):
        col, = _columns(self._table(host), [label])
        point = host.evaluate(GRID, {"kind": "point", "row": row, "col": col})
        canvas = host.locator("canvas").first
        # SpreadJS cell coordinates are relative to the workbook host.
        bounds = host.bounding_box()
        if bounds is None or not canvas.is_visible():
            raise ERPFormError("ERP 표가 화면에 표시되지 않습니다.")
        x, y = bounds["x"] + point["x"], bounds["y"] + point["y"]
        if not host.evaluate("""(el, p) => {
            const rect = el.getBoundingClientRect();
            return p.x >= 0 && p.y >= 0 && p.x < rect.width && p.y < rect.height;
        }""", point):
            raise ERPFormError("ERP 표에서 입력할 셀이 보이지 않습니다.")
        if double:
            self.page.mouse.dblclick(x, y)
        else:
            self.page.mouse.click(x, y)

    def _checked(self, host, row):
        col, = _columns(self._table(host), ["선택"])
        value = host.evaluate(GRID, {"kind": "value", "row": row, "col": col})
        return value is True or str(value).lower() in ("1", "true", "y")

    def _check(self, host, row):
        table=self._table(host)
        col,=_columns(table,['선택'])
        if host.evaluate(GRID,dict(kind='otherChecked',row=row,col=col)):
            raise ERPFormError("ERP에 다른 선택 행이 남아 있습니다. 선택을 해제한 뒤 다시 조회해 주세요.")
        if not self._checked(host, row):
            self._cell(host, row, "선택")
        if not self._checked(host, row):
            self.page.keyboard.press("Space")
        if not self._checked(host, row):
            raise ERPFormError("ERP에서 원입고 또는 품번의 체크 표시가 확인되지 않습니다.")

    def _edit(self, host, row, label, value, *, replace=True):
        self._cell(host, row, label)
        self.page.keyboard.press("F2")
        editor = host.locator("textarea:focus, input:focus")
        if replace and editor.count() == 1 and editor.input_value():
            editor.fill(str(value))
        elif replace:
            self.page.keyboard.press("Control+a")
            self.page.keyboard.insert_text(str(value))
        else:
            self.page.keyboard.insert_text(str(value))
        self.page.keyboard.press("Enter")
        calculation_error = self.page.locator("#messagePopup").get_by_text("금액계산시 오류가 발생하였습니다.", exact=False)
        if calculation_error.is_visible():
            message = calculation_error.inner_text()
            self.page.locator("#messagePopup #msgBtnOk").click()
            raise ERPFormError(f"ERP {label} 입력 실패: {message}")

    @staticmethod
    def _input(frame, label):
        return frame.get_by_role("textbox", name=label, exact=True)

    @staticmethod
    def _date(field, day):
        def matches(value):
            try:
                return _ymd(value) == day
            except ValueError:
                return False
        if matches(field.input_value()):
            return
        field.click()
        field.press("Control+a")
        field.press_sequentially(day.replace("-", ""), delay=25)
        field.press("Tab")
        if matches(field.input_value()):
            return
        field.fill(day.replace("-", ""))
        field.press("Tab")
        actual = field.input_value()
        if not matches(actual):
            raise ERPFormError(f"ERP 날짜가 요청한 날짜와 일치하지 않습니다. ({actual!r}, 적용할 날짜 {day})")

    def _search_part(self, frame, month, receipt="", *, screen):
        start = date.fromisoformat(month + "-01")
        end = start.replace(day=monthrange(start.year, start.month)[1])
        for name, day in zip(("필수 입고일 시작일", "필수 ~ 입고일 종료일"), (start, end)):
            self._date(self._input(frame, name), day.isoformat())
        part = self._input(frame, "품번")
        part.fill(self.part)
        part.press("Tab")
        field = self._input(frame, "입고번호")
        if field.is_visible():
            field.fill(receipt)
            field.press("Tab")
            if field.input_value().strip() != receipt:
                raise ERPFormError("ERP 원입고 번호가 일치하지 않습니다.")
        if part.input_value().strip().upper() != self.part:
            raise ERPFormError("ERP 조회 품번이 일치하지 않습니다.")
        self._query(frame, screen)
        if part.input_value().strip().upper()!=self.part or (field.is_visible() and field.input_value().strip()!=receipt):
            raise ERPFormError('ERP 조회 조건이 변경되었습니다.')
        for name, expected in zip(('필수 입고일 시작일','필수 ~ 입고일 종료일'),(start,end)):
            if _ymd(self._input(frame,name).input_value()) != expected.isoformat():
                raise ERPFormError('ERP 조회 기간이 변경되었습니다.')

    def _query(self, frame, screen):
        handle = self.page.locator(f'iframe[id="{screen}_iframe"]').element_handle()
        query_frame = handle.content_frame() if handle else None
        if not query_frame:
            raise ERPFormError("ERP 조회 화면을 확인하지 못했습니다.")

        def query_response(response):
            request = response.request
            response_origin = urlsplit(response.url)
            return (request.resource_type in ("xhr", "fetch") and request.method == "POST"
                    and (request.frame == query_frame or (request.frame==self.page.main_frame and
                         (screen in (request.post_data or '') or self.part in (request.post_data or '').upper())))
                    and (response_origin.scheme, response_origin.netloc)
                    == (self.origin.scheme, self.origin.netloc))

        # Ignore late background responses that began before this lookup.
        started=set()
        def remember(request):
            started.add(request)
        self.page.on("request",remember)
        try:
            with self.page.expect_response(lambda r:r.request in started and query_response(r), timeout=12000) as query:
                frame.get_by_role("button", name="조회", exact=True).click()
        finally:
            self.page.remove_listener("request",remember)
        if not query.value.ok or query.value.finished():
            raise ERPFormError("ERP 조회 응답을 확인하지 못했습니다.")
        self._wait()
        # Wait for the paint of the completed query; a previous same-part row can still be visible.
        painted=query_frame.evaluate("""() => new Promise(resolve=>{
            const id=setTimeout(()=>resolve(false),2500);
            requestAnimationFrame(()=>requestAnimationFrame(()=>{clearTimeout(id);resolve(true)}))
        })""")
        if not painted:
            raise ERPFormError('조회 화면이 갱신되지 않았습니다. ERP 전용 창을 표시해 주세요.')

    def _order_lookup(self, job, number):
        name = "구매발주품목조회"
        frame = self._search_page(name, "구매/수입 - [구매] 구매 " + name, ORDER_LOOKUP)
        for label in ("필수 발주일 시작일", "필수 ~ 발주일 종료일"):
            self._date(self._input(frame, label), job["lot_date"])
        for label, value in (("발주번호", number), ("품번", self.part)):
            field = self._input(frame, label)
            field.fill(value)
            field.press("Tab")
            if field.input_value().strip().upper() != value:
                raise ERPFormError(f"ERP 원발주 조회 조건이 다릅니다. ({label})")
        self._query(frame, ORDER_LOOKUP)
        return frame, self._grid(frame)

    def _delivery_from_saved_order(self, job, number):
        frame, host = self._order_lookup(job, number)
        for _ in range(12):
            rows = _rows(self._table(host), "발주번호", "품번", "구매처번호")
            matches = [(i, row) for i, row in rows if
                       (row["발주번호"], row["품번"], row["구매처번호"]) ==
                       (number, self.part, self.destination_code)]
            if matches:
                index, _ = _one(matches, "저장한 원발주가 조회에 중복됩니다.")
                self._check(host, index)
                frame.get_by_role("button", name="구매납품등록", exact=True).click()
                return
            host.evaluate("(el) => new Promise(r => setTimeout(r, 250))")
        raise ERPFormError(f"저장된 발주 {number}를 ERP에서 찾지 못했습니다.")

    def _wait(self):
        # Respect the ERP busy overlay when it is displayed; no fixed sleeps.
        for locator in (self.page.locator("[aria-busy='true']"),
                        self.page.get_by_text("처리 중입니다", exact=True)):
            for busy in locator.all():
                busy.wait_for(state='hidden', timeout=12000)

    def totals(self, month, part):
        frame = self._search_page("기간별구매거래처입고현황",
                                  re.compile(r" - .*기간별구매거래처입고현황$"), TOTALS)
        self._search_part(frame, month, screen=TOTALS)
        host = frame.locator("#SS1")
        deadline = 12
        # The query renders to a canvas, so wait for the matching part there.
        for _ in range(deadline):
            table = self._table(host)
            if len(table["headers"]) >= 2 and "품번" in table["headers"][-1]:
                idx, = _columns(table, ["품번"])
                matched = [cells for cells in table["data"] if cells[idx].upper() == self.part]
                if matched:
                    row = _one(matched, "ERP의 품번별 순입고 행이 중복되었습니다.")
                    by_customer = {}
                    for index, sub in enumerate(table["headers"][-1]):
                        if sub == "수량":
                            customer = table["headers"][-2][index]
                            if not customer or customer in by_customer:
                                raise ERPFormError("ERP 거래처별 수량 열을 식별하지 못했습니다.")
                            by_customer[customer] = integer(row[index])
                    total, = _columns(table, ["수량계"])
                    if not by_customer or sum(by_customer.values()) != integer(row[total]):
                        raise ERPFormError("거래처별 순입고 합계가 ERP 전체 수량과 다릅니다.")
                    return by_customer
            host.evaluate("(el) => new Promise(r => setTimeout(r, 250))")
        raise ERPFormError("ERP 순입고 조회에서 해당 품번을 찾을 수 없습니다.")

    def _lookup(self, job):
        frame = self._search_page("구매입고품목조회",
                                  "구매/수입 - [구매] 입고 구매입고품목조회", LOOKUP)
        self._search_part(frame, job["lot_date"][:7], job["receipt"], screen=LOOKUP)
        return frame

    def source_lots(self, month, source, *, destination=None, quantity=0):
        frame = self._search_page("구매입고품목조회",
                                  "구매/수입 - [구매] 입고 구매입고품목조회", LOOKUP)
        self._search_part(frame, month, screen=LOOKUP)
        host = self._grid(frame)
        labels = ["품번", "입고번호", "LotNo", "구매처번호", "구매거래처", "입고일", "입고수량"]
        candidates = []
        for _ in range(12):
            table = self._table(host)
            has_production_date = table["headers"][-1].count("생산일자") == 1
            sites = labels + (["생산일자"] if has_production_date else [])
            candidates = [(i, row) for i, row in _rows(table, *sites)
                          if row["품번"].upper() == self.part and row["구매거래처"] == source
                          and row["입고번호"] and row["LotNo"]]
            if candidates:
                break
            host.evaluate("(el) => new Promise(r => setTimeout(r, 250))")
        lots = [
            dict(receipt=row["입고번호"], line=str(index + 1), lot=row["LotNo"],
                 lot_date=_ymd(row["입고일"]), received=integer(row["입고수량"]), source_code=row["구매처번호"],
                 production_date=_ymd(row["생산일자"]) if row.get("생산일자") else "")
            for index, row in candidates
        ]
        if destination is None:
            return lots
        customer_codes = {row["구매처번호"] for _, row in _rows(table, "품번", "구매거래처", "구매처번호")
                          if row["품번"] == self.part and row["구매거래처"] == destination and row["구매처번호"]}
        self.ambiguous_destination=len(customer_codes)>1
        remaining = quantity
        for lot in sorted(lots, key=lambda row: (row["lot_date"], row["receipt"], row["line"], row["lot"])):
            if remaining <= 0:
                break
            if not lot["production_date"]:
                lot["production_date"] = self._original_production_date(month, source, lot)
            remaining -= lot["received"]
        return lots, next(iter(customer_codes)) if len(customer_codes) == 1 else ""

    def _delivery_lookup(self, month, lot):
        name = "구매납품품목조회"
        frame = self._search_page(name, "구매/수입 - [구매] 입고 " + name, DELIVERY_LOOKUP)
        start = date.fromisoformat(month + "-01")
        for label, value in (("필수 납품일 시작일", start.isoformat()), ("필수 ~ 납품일 종료일", lot["lot_date"])):
            self._date(self._input(frame, label), value)
        for label, value in (("품번", self.part), ("LotNo", lot["lot"])):
            field = self._input(frame, label)
            field.fill(value)
            field.press("Tab")
            if field.input_value().strip() != value:
                raise ERPFormError(f"원납품 조회 조건이 다릅니다. ({label})")
        self._query(frame, DELIVERY_LOOKUP)
        return self._grid(frame)

    def is_cancelled(self, job, stage, number):
        """Only a positive cancellation on the exact ERP document is evidence."""
        if stage == 'order':
            _, host = self._order_lookup(job, number)
            identity = {'발주번호': number, '품번': self.part, '구매처번호': self.destination_code}
        elif stage == 'delivery':
            host = self._delivery_lookup(job['lot_date'][:7], job)
            identity = {'납품번호': number, '품번': self.part, '구매거래처': job['destination'], 'LotNo': job['lot']}
        else:
            return False
        table = self._table(host)
        headers = table['headers'][-1]
        flags = [name for name in ('취소여부', '전표상태') if name in headers]
        if not flags:
            return False
        matches = [row for _, row in _rows(table, *identity, *flags)
                   if all(row[label] == value for label, value in identity.items())]
        if len(matches) != 1:
            return False
        return all(matches[0][label] in (('Y', '예', '취소', '취소완료') if label == '취소여부'
                                         else ('취소', '취소완료')) for label in flags)

    def _original_production_date(self, month, source, lot):
        host = self._delivery_lookup(month, lot)
        labels = ("품번", "LotNo", "납품번호", "구매거래처", "입고수량")
        for _ in range(12):
            matches = [(i, row) for i, row in _rows(self._table(host), *labels) if
                       (row["품번"], row["LotNo"], row["구매거래처"]) == (self.part, lot["lot"], source)
                       and row["입고수량"] and integer(row["입고수량"]) == lot["received"]]
            if matches:
                index, row = _one(matches, "같은 품번·거래처·로트의 원납품 전표가 여러 건입니다.")
                self._cell(host, index, "납품번호", double=True)
                detail = self._frame(FORMS["delivery"])
                field = self._input(detail, "납품번호")
                field.wait_for()
                detail_grid = self._grid(detail)
                for _ in range(12):
                    if field.input_value() == row["납품번호"]:
                        result = [r["생산일자"] for _, r in _rows(self._table(detail_grid), "품번", "LotNo", "생산일자")
                                  if (r["품번"], r["LotNo"]) == (self.part, lot["lot"]) and r["생산일자"]]
                        if result:
                            return _ymd(_one(result, "원납품의 품번·로트별 생산일을 하나로 확인하지 못했습니다."))
                    field.evaluate("(el) => new Promise(r => setTimeout(r, 250))")
                break
            host.evaluate("(el) => new Promise(r => setTimeout(r, 250))")
        raise ERPFormError(f"ERP에서 원납품 생산일을 확인할 수 없습니다. ({self.part}, 로트 {lot['lot']})")

    def _reopen_delivery(self, job, previous):
        # A fresh preflight can leave the source delivery open in this same tab.
        number = previous['delivery']
        host = self._delivery_lookup(job['lot_date'][:7], job)
        matches = [(i, row) for i, row in _rows(self._table(host), '품번', 'LotNo', '납품번호', '구매거래처')
                   if (row['품번'], row['LotNo'], row['납품번호'], row['구매거래처']) ==
                   (self.part, job['lot'], number, job['destination'])]
        index, _ = _one(matches, f'저장된 납품 {number} 한 건을 확인하지 못했습니다. 입고를 보류합니다.')
        self._cell(host, index, '납품번호', double=True)
        frame = self._frame(FORMS['delivery'])
        field = self._input(frame, '납품번호')
        field.wait_for()
        for _ in range(12):
            if field.input_value().strip() == number:
                self._wait()
                self.parent = dict(previous)
                self._verify(job, 'delivery', saved=number)
                return frame
            field.evaluate("(el) => new Promise(r => setTimeout(r, 250))")
        raise ERPFormError(f'저장된 납품 {number} 화면을 확인하지 못해 입고를 보류합니다.')

    def _original(self, job):
        try:
            check_lot_day(job['lot'], job['lot_date'], strict=True)
        except ValueError as exc:
            raise ERPFormError(str(exc)) from exc
        frame = self._lookup(job)
        host = self._grid(frame)
        labels = ("품번", "입고번호", "LotNo", "구매처번호", "구매거래처", "입고일", "입고수량", "단가", "창고", "통화", "사업단위")
        def matches():
            return [(index, row) for index, row in _rows(self._table(host), *labels)
                    if (row["품번"].upper(), row["입고번호"], row["LotNo"], row["구매처번호"]) ==
                       (self.part, job["receipt"], job["lot"], self.source_code)]
        candidates = matches()
        for _ in range(12):
            if candidates:
                break
            host.evaluate("(el) => new Promise(r => setTimeout(r, 250))")
            candidates = matches()
        index, row = _one(candidates, "해당 ERP 원입고·품번·마감처·로트 조합이 하나로 확인되지 않습니다.")
        if (row["구매거래처"] != job["source"] or integer(row["입고수량"]) < job["quantity"]
                or _ymd(row["입고일"]) != job["lot_date"]):
            raise ERPFormError("ERP 원입고 거래처·날짜·수량이 검토한 값과 다릅니다.")
        if not row["창고"] or integer(row["단가"]) <= 0 or row["통화"] != "KRW":
            raise ERPFormError("ERP 원입고 창고·단가·원화 통화를 확인해 주세요.")
        price=integer(row["단가"])
        if price<=1 or self.registered_price is not None and price!=self.registered_price:
            raise ERPFormError(f"원입고 단가 {price:,}원 · 등록 단가 {self.registered_price or '미등록'}. 임시 단가 또는 가격 차이를 확인해 주세요.")
        return frame, host, index, row

    def stock_limit(self, job, original, available):
        if not self.stock:
            return available
        key=original['창고']+'|'+job['lot']
        if key not in self.stock:
            raise ERPFormError(f"LOT 수불에 {key}가 없습니다. 조회 창고와 기간을 확인해 주세요.")
        return min(available,self.stock[key])

    def preflight(self, job):
        if not job.get("production_date"):
            raise ERPFormError("원전표의 생산일자를 확인해 입력해 주세요.")
        _ymd(job["production_date"])
        try:
            _, _, _, available = self._return_draft(job)
            self._require_return_quantity(job, available)
            original=self.originals[self._key(job)]
            self._require_return_quantity(job,self.stock_limit(job,original,available))
            if self.stock:
                group=original['창고']+'|'+job['lot']
                booked=self.stock_reservations.setdefault(group,{})
                booked[self._key(job)]=job['quantity']
                if sum(booked.values())>self.stock[group]:
                    raise ERPFormError('동일 창고·로트의 합계가 수불 재고를 초과합니다.')
        finally:
            self._close_return_tab()
        key=self._key(job)
        if key not in self.production:
            self.production[key]=self._original_production_date(job['lot_date'][:7],job['source'],
                {**job,'received':integer(original['입고수량'])})
        if self.production[key]!=job['production_date']:
            raise ERPFormError(f"로트 {job['lot']} 생산일자가 원납품과 다릅니다.")

    def check_lot(self, job):
        try:
            _, _, _, available = self._return_draft({**job, "quantity": 1})
        finally:
            self._close_return_tab()
        if not available:
            return {"returnable": 0, "production_date": ""}
        original = self.originals[self._key(job)]
        available=self.stock_limit(job,original,available)
        lot = {**job, "received": integer(original["입고수량"])}
        try:
            production_date = self._original_production_date(job["lot_date"][:7], job["source"], lot)
        except ERPFormError:
            production_date = ""
        info = {"returnable": available, "production_date": production_date}
        if '단가' in original:
            info.update(price=integer(original['단가']),warehouse=original['창고'])
        return info

    @staticmethod
    def _require_return_quantity(job, available):
        if available < job["quantity"]:
            raise ERPFormError(
                f"원입고 {job['receipt']} · 로트 {job['lot']}의 ERP 반품 가능 수량 {available:,}개가 "
                f"요청 수량 {job['quantity']:,}개보다 적습니다."
            )

    def _close_return_tab(self):
        tab = self.page.get_by_role("tab").filter(has_text="구매입고반품입력")
        if tab.count() == 1 and tab.is_visible():
            close = tab.locator("#btnCloseOpenPage")
            if not close.is_visible():
                tab.get_by_role("link", name="구매입고반품입력", exact=True).click()
            close.click()
            discard = self.page.locator("#messagePopup").filter(has_text="변경된 내용이 반영되지 않습니다")
            for _ in range(12):
                if not tab.is_visible():
                    break
                if discard.is_visible():
                    if not self._owns_return_draft:
                        discard.locator("#msgBtnCancel:visible").click()
                        raise ERPFormError("기존 ERP 반품 작성 화면을 저장하거나 닫은 후 다시 실행해 주세요.")
                    discard.locator("#msgBtnOk:visible").click()
                    tab.wait_for(state="hidden")
                    break
                self.page.locator("body").evaluate("(el) => new Promise(r => setTimeout(r, 250))")
            else:
                raise ERPFormError("ERP 반품 작성 화면이 닫혔는지 확인하지 못했습니다.")
        self._owns_return_draft = False

    def _return_draft(self, job):
        self._close_return_tab()
        lookup, host, index, source = self._original(job)
        self.originals[self._key(job)] = source
        self._check(host, index)
        lookup.get_by_role("button", name="구매입고반품등록", exact=True).click()
        frame = self._frame(FORMS["return"])
        day = self._input(frame, DAY_FIELDS["return"])
        no_quantity = self.page.locator("#messagePopup").filter(has_text="진행할 수량이 없습니다")
        for _ in range(24):
            if no_quantity.is_visible():
                no_quantity.locator("#msgBtnOk:visible").click()
                return frame, None, None, 0
            if day.is_visible():
                self._owns_return_draft = True
                break
            lookup.locator("body").evaluate("(el) => new Promise(r => setTimeout(r, 250))")
        else:
            raise ERPFormError("ERP 반품 가능 수량을 확인할 화면이 열리지 않았습니다.")
        host = self._grid(frame)
        for _ in range(12):
            rows = _rows(self._table(host), "품번", "LotNo", "반품수량")
            matches = [(i, row) for i, row in rows if
                       (row["품번"], row["LotNo"]) == (self.part, job["lot"]) and row["반품수량"]]
            if matches:
                index, row = _one(matches, "ERP 반품의 품번·로트가 중복됩니다.")
                return frame, host, index, integer(row["반품수량"])
            host.evaluate("(el) => new Promise(r => setTimeout(r, 250))")
        raise ERPFormError("ERP 반품 초안에 선택한 품번·로트·수량이 표시되지 않습니다.")

    @staticmethod
    def _key(job):
        return job["receipt"], job["line"], job["lot"]

    def _code_help(self, title, label, value, *, checkbox=False):
        self.page.get_by_role("heading", name=title, exact=True).wait_for()
        search = self.page.get_by_role("textbox", name="검색어", exact=True)
        search.fill(value)
        search.press("Enter")
        apply = self.page.get_by_role("button", name="적용", exact=True)
        # Match the code-help workbook by the visible title, then inspect its public grid.
        heading = self.page.get_by_role("heading", name=title, exact=True)
        host_id = heading.evaluate("""el => {
            for (let p = el.parentElement; p; p = p.parentElement) {
                const grids = [...p.querySelectorAll('canvas')].map(c => c.closest('[gcuielement="gcSpread"], [id]'));
                for (let g of grids) {
                    for (; g && g !== p; g = g.parentElement) {
                        const lib = el.ownerDocument.defaultView.GC?.Spread?.Sheets;
                        if (g.id && lib?.findControl(g)) return g.id;
                    }
                }
            }
            return null;
        }""")
        if not host_id or not re.fullmatch(r"[\w-]+", host_id):
            raise ERPFormError("ERP 코드 검색 표를 확인할 수 없습니다.")
        host = self.page.locator("#" + host_id)
        matches = []
        for _ in range(12):
            matches = _rows(self._table(host), label)
            matches = [(i, row) for i, row in matches if row[label].upper() == value.upper()]
            if matches:
                break
            host.evaluate("(el) => new Promise(r => setTimeout(r, 250))")
        row, _ = _one(matches, "ERP 코드 검색 결과가 정확히 한 건이어야 합니다.")
        if checkbox:
            self._check(host, row)
        else:
            self._cell(host, row, label)
        apply.click()

    def prepare(self, job, stage, marker, previous):
        key = self._key(job)
        frame = self._frame(FORMS[stage])
        if stage == "order":
            _, _, _, source = self._original(job)
            self.originals[key] = source
            frame = self._search_page("구매발주입력", "구매/수입 - [구매] 구매 구매발주입력", FORMS[stage])
            order_number = self._input(frame, DOC_FIELDS[stage])
            host = self._grid(frame)
            if not order_number.input_value() and any(row["품번"] for _, row in _rows(self._table(host), "품번")):
                raise ERPFormError("기존 발주 작성 중입니다. 작성 내용을 보존하고 해당 탭을 닫아 주세요.")
            if order_number.input_value():
                frame.get_by_role("button", name="신규", exact=True).click()
                for _ in range(12):
                    if not order_number.input_value() and not any(
                            row["품번"] for _, row in _rows(self._table(host), "품번")):
                        break
                    order_number.evaluate("(el) => new Promise(r => setTimeout(r, 250))")
                else:
                    raise ERPFormError("ERP가 새 발주 입력 화면으로 전환되지 않았습니다.")
            self._date(self._input(frame, DAY_FIELDS[stage]), job["dates"][stage])
            field = self._input(frame, "필수 구매거래처")
            field.fill(job["destination"])
            field.press("Enter")
            code = self._input(frame, "구매처번호")
            if code.input_value().strip() != self.destination_code:
                code.fill(self.destination_code)
                code.press("Enter")
            if (field.input_value().strip(), code.input_value().strip()) != (job["destination"], self.destination_code):
                raise ERPFormError(f"ERP에서 발주 거래처 {job['destination']} ({self.destination_code})를 선택하지 못했습니다.")
            host = self._grid(frame)
            self._edit(host, 0, "품번", self.part)
            self._edit(host, 0, "납품예정일", job["lot_date"])
            self._edit(host, 0, "발주수량", job["quantity"])
        elif stage == "return":
            frame, host, row_index, available = self._return_draft(job)
            self._require_return_quantity(job, available)
            self._date(self._input(frame, DAY_FIELDS[stage]), job["dates"][stage])
            if available != job["quantity"]:
                self._edit(host, row_index, "반품수량", job["quantity"])
        else:
            parent, button = (("order", "구매납품등록") if stage == "delivery" else
                              ("delivery", "구매입고등록"))
            if key not in self.originals:
                _, _, _, row = self._original(job)
                self.originals[key] = row
            parent_frame = self._frame(FORMS[parent])
            parent_name = "구매발주입력" if parent == "order" else "구매납품입력"
            link = self.page.get_by_role("link", name=parent_name, exact=True)
            if link.is_visible():
                link.click()
            parent_number = self._input(parent_frame, DOC_FIELDS[parent])
            if parent_number.is_visible() and parent_number.input_value() == previous[parent]:
                parent_frame.get_by_role("button", name=button, exact=True).click()
            elif parent == "order":
                self._delivery_from_saved_order(job, previous[parent])
            else:
                self._reopen_delivery(job, previous).get_by_role("button", name=button, exact=True).click()
            self._input(frame, DAY_FIELDS[stage]).wait_for()
        self._date(self._input(frame, DAY_FIELDS[stage]), job["dates"][stage])
        if stage == "order":
            index, row = _one([(i, row) for i, row in _rows(self._table(host), "품번", "단가")
                               if row["품번"].upper() == self.part],
                              "발주한 품번의 단가 행을 하나로 확인하지 못했습니다.")
            if not row["단가"] or integer(row["단가"]) == 0:
                self._edit(host, index, "단가", self.registered_price or integer(source["단가"]))
        if stage == "delivery":
            host = self._grid(frame)
            self._edit(host, 0, "LotNo", job["lot"], replace=False)
            self._edit(host, 0, "생산일자", job["production_date"], replace=False)
        if stage == "return":
            field = self._input(frame, "필수 반품담당자")
            field.fill(self.operator)
            field.press("Enter")
            if field.input_value().strip() != self.operator:
                raise ERPFormError("ERP 반품담당자가 검토값과 다릅니다.")
        remark = self._input(frame, "특이사항")
        if LEGACY_WORK_MARKER.fullmatch(remark.input_value().strip()):
            remark.fill("")
        self.parent=dict(previous)
        self._verify(job, stage)

    def _verify(self, job, stage, saved=None, *, legacy_marker=None):
        self._origin()
        frame = self._frame(FORMS[stage])
        if self._input(frame, DOC_FIELDS[stage]).input_value().strip() != (saved or ""):
            raise ERPFormError("ERP 화면의 전표번호가 검토한 번호와 다릅니다.")
        expected_name, expected_code = ((job["source"], self.source_code) if stage == "return" else
                                        (job["destination"], self.destination_code))
        name = self._input(frame, "필수 반품거래처" if stage == "return" else "필수 구매거래처").input_value()
        code = self._input(frame, "구매처번호").input_value()
        when = _ymd(self._input(frame, DAY_FIELDS[stage]).input_value())
        if (name.strip(), code.strip(), when) != (expected_name, expected_code, job["lot_date"]):
            raise ERPFormError(f"저장 직전 ERP 거래처·코드·날짜가 다릅니다. "
                               f"(화면: {name!r} / {code!r} / {when}, "
                               f"검토: {expected_name} / {expected_code} / {job['lot_date']})")
        remark = self._input(frame, "특이사항").input_value().strip()
        if legacy_marker is not None and remark != legacy_marker:
            raise ERPFormError("기존 전표의 작업 표시가 바뀌어 연결을 보류합니다.")
        if LEGACY_WORK_MARKER.fullmatch(remark) and legacy_marker is None:
            raise ERPFormError("ERP 전표에 이전 프로그램 메모가 남아 있습니다.")
        qty, price, amount = QTY_FIELDS[stage], PRICE_FIELDS[stage], AMOUNT_FIELDS[stage]
        extra = {"order": ("납품예정일",), "delivery": ("LotNo", "생산일자"),
                 "receipt": ("LotNo",), "return": ("LotNo",)}[stage]
        table=self._table(self._grid(frame))
        parent={'delivery':'발주번호','receipt':'납품번호','return':'원입고번호'}.get(stage)
        if stage=='return' and '원입고번호' not in table['headers'][-1]:parent='입고번호'
        link=[parent] if parent and parent in table['headers'][-1] else []
        data = _rows(table, "품번", qty, price, amount, "창고", *extra, *link)
        _, row = _one([(i, row) for i, row in data if row["품번"]],
                      "한 전표에는 검토한 품번 한 행만 입력할 수 있습니다.")
        if parent:
            expected = job['receipt'] if stage=='return' else self.parent.get('order' if stage=='delivery' else 'delivery')
            if not expected or not row.get(parent):
                raise ERPFormError(f"상위 전표번호({parent})를 확인할 수 없어 처리를 중단합니다.")
            if row[parent]!=expected:
                raise ERPFormError("상위 전표번호가 다릅니다. 기존 전표와 연결을 확인해 주세요.")
        source = self.originals.get(self._key(job))
        if not source:
            raise ERPFormError("원입고 창고와 단가를 다시 확인해 주세요.")
        if (row["품번"].upper() != self.part or integer(row[qty]) != job["quantity"] or row["창고"] != source["창고"]):
            raise ERPFormError(f"ERP 전표의 품번·수량·창고가 검토값과 다릅니다. "
                               f"(화면: {row['품번']} / {row[qty]} / {row['창고']}, "
                               f"검토: {self.part} / {job['quantity']} / {source['창고']})")
        original_price = integer(source["단가"])
        applied_price = integer(row[price])
        if applied_price != original_price:
            raise ERPFormError(f"ERP 전표 단가 {applied_price:,}원과 원입고 단가 {original_price:,}원이 다릅니다.")
        if integer(row[amount]) != job["quantity"] * original_price:
            raise ERPFormError("ERP 공급가가 수량 × 원입고 단가와 일치하지 않습니다.")
        if stage != "order":
            unit = frame.get_by_role("combobox", name="필수 사업단위", exact=True)
            actual_unit = unit.evaluate("(el) => el.selectedOptions[0]?.textContent?.trim()")
            if actual_unit != source["사업단위"]:
                raise ERPFormError("ERP 사업단위가 원입고와 다릅니다.")
        if stage == "order":
            if _ymd(row["납품예정일"]) != job["lot_date"]:
                raise ERPFormError("발주 행의 납품예정일이 로트 날짜와 다릅니다.")
        elif row["LotNo"] != job["lot"]:
            raise ERPFormError(f"ERP 전표 로트가 원입고와 다릅니다. (화면 {row['LotNo'] or '빈칸'}, 원입고 {job['lot']})")
        if stage == "delivery" and _ymd(row["생산일자"]) != job["production_date"]:
            raise ERPFormError("ERP 납품의 생산일자를 확인하지 못했습니다.")

    def save(self, job, stage, marker, previous):
        frame = self._frame(FORMS[stage])
        field = self._input(frame, DOC_FIELDS[stage])
        frame.get_by_role("button", name="저장", exact=True).click()
        for _ in range(30):
            number = field.input_value().strip()
            if re.fullmatch(r"\d{8}\w+", number) and number.startswith(job["lot_date"].replace("-", "")):
                self._verify(job,stage,saved=number)
                self.documents[marker] = number
                return number
            alert = self.page.get_by_text(re.compile("현재고가 부족하여|필수항목이 누락"))
            if alert.count() == 1 and alert.is_visible():
                message = alert.inner_text()
                self.page.get_by_role("button", name="확인", exact=True).click()
                raise SaveRejected(message)
            field.evaluate("(el) => new Promise(r => setTimeout(r, 250))")
        return None

    def find(self, job, stage, marker, previous, document):
        if document:
            return document
        if marker in self.documents:
            return self.documents[marker]
        # A recorded number was already read from the committed ERP form.
        # Previously marked documents can still be recognized on screen.
        # Without proof of a save, leave the step unresolved to avoid duplicates.
        frame = self._frame(FORMS[stage])
        field = self._input(frame, DOC_FIELDS[stage])
        if field.is_visible() and self._input(frame, "특이사항").input_value().strip() == marker:
            number = field.input_value().strip()
            if re.fullmatch(r"\d{8}\w+", number) and number.startswith(job["lot_date"].replace("-", "")):
                self.confirm_open_document(job, stage, previous, number, legacy_marker=marker)
                return number
        return document


    def confirm_open_document(self, job, stage, previous, number, *, legacy_marker=None):
        """Verify the selected committed form before resolving an uncertain save."""
        if not number.startswith(job['lot_date'].replace('-','')):
            raise ERPFormError('전표번호와 로트 날짜가 다릅니다.')
        _,_,_,original=self._original(job)
        self.originals[self._key(job)]=original
        name={'order':'구매발주입력','delivery':'구매납품입력','receipt':'구매입고입력','return':'구매입고반품입력'}[stage]
        tab=self.page.get_by_role('link', name=name, exact=True)
        if tab.is_visible():tab.click()
        self.parent=previous
        self._verify(job,stage,saved=number,legacy_marker=legacy_marker)
