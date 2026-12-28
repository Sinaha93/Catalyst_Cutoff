"""Visible browser harness for the ERP lookup-only test."""
import argparse
from datetime import datetime
import json
from urllib.parse import urlsplit

from backend.application.erp_browser_preview import PART_FIELD, lookup_frame, preview_lot


def main():
    from playwright.sync_api import TimeoutError, sync_playwright

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True)
    parser.add_argument("--month", required=True)
    parser.add_argument("--part", required=True)
    parser.add_argument("--receipt", required=True)
    parser.add_argument("--lot", required=True)
    parser.add_argument("--quantity", required=True, type=int)
    args = parser.parse_args()
    origin = urlsplit(args.url)
    if origin.scheme not in ("http", "https") or not origin.netloc or origin.username:
        parser.error("ERP 주소를 확인해 주세요.")
    if datetime.strptime(args.month, "%Y-%m").strftime("%Y-%m") != args.month:
        parser.error("마감월 형식은 YYYY-MM입니다.")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=False)
        page = browser.new_page()
        try:
            page.goto(args.url, wait_until="domcontentloaded", timeout=15000)
            print("브라우저 준비됨. 로그인 후 구매입고품목조회 화면을 엽니다.", flush=True)
            frame = lookup_frame(page)
            frame.locator(PART_FIELD).wait_for(state="visible", timeout=300000)
            current = urlsplit(page.url)
            if (current.scheme, current.netloc) != (origin.scheme, origin.netloc):
                print('{"status":"unexpected_origin"}', flush=True)
                return
            result = preview_lot(frame, args.month, args.part, args.receipt, args.lot, args.quantity)
            print(json.dumps(result, ensure_ascii=False), flush=True)
        except TimeoutError:
            print('{"status":"lookup_not_ready"}', flush=True)
        finally:
            browser.close()


if __name__ == "__main__":
    main()
