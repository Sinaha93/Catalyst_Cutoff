"""Prepare a review-only ERP correction for one unambiguous transfer."""
import argparse
from collections.abc import Mapping
from datetime import date
import json
from pathlib import Path


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _quantity(value):
    if type(value) is not int or value < 0:
        raise ValueError("수량은 0 이상의 정수여야 합니다.")
    return value


def check_lot_day(lot, day, *, strict=False):
    """Dates encoded in ERP lots are authoritative only when unambiguous."""
    import re
    match = re.fullmatch(r"(\d{8}|\d{6})(?:[-_].+)?", lot)
    if not match:
        if strict:
            raise ValueError(f"로트 {lot}의 날짜를 식별할 수 없습니다. 원입고 로트일을 확인해 주세요.")
        return
    token = match[1]
    if token != day.replace("-", "")[-len(token):]:
        raise ValueError(f"로트 {lot}와 입고일 {day}가 다릅니다. 해당 로트의 원입고를 확인해 주세요.")


def plan_transfer(month, part, erp, target, receipts):
    """Use current ERP net receipts and live returnable lot quantities.

    The result is for review. It does not authorize writes to ERP.
    """
    if date.fromisoformat(month + "-01").isoformat()[:7] != month or not _text(part):
        raise ValueError("마감월과 품번을 확인해 주세요.")
    if not all(isinstance(x, Mapping) for x in (erp, target)):
        raise ValueError("ERP와 마감 수량은 거래처별로 입력해 주세요.")
    differences = {}
    for destination in sorted(erp.keys() | target.keys()):
        if not _text(destination):
            raise ValueError("ERP 거래처를 확인해 주세요.")
        difference = _quantity(target.get(destination, 0)) - _quantity(erp.get(destination, 0))
        if difference:
            differences[destination] = difference
    result = dict(month=month, part=part, differences=differences, jobs=[])
    if not differences:
        return dict(result, status="matched")
    if sum(differences.values()):
        return dict(result, status="quantity_difference")
    sources = [dest for dest, qty in differences.items() if qty < 0]
    destinations = [dest for dest, qty in differences.items() if qty > 0]
    if len(sources) != 1 or len(destinations) != 1:
        return dict(result, status="mapping_required")

    source, destination = sources[0], destinations[0]
    quantity = differences[destination]
    result.update(source=source, destination=destination, quantity=quantity)
    candidates = []
    unidentified = 0
    seen = set()
    for row in receipts:
        if row.get("part") != part or row.get("destination") != source:
            continue
        available = _quantity(row.get("returnable"))
        if available == 0:
            continue
        receipt, line, lot_id = (_text(row.get(key)) for key in ("receipt", "line", "lot"))
        try:
            lot_date = date.fromisoformat(_text(row.get("lot_date")))
        except ValueError:
            unidentified += available
            continue
        if not all((receipt, line, lot_id)):
            unidentified += available
            continue
        check_lot_day(lot_id, lot_date.isoformat())
        key = (receipt, line, lot_id)
        if key in seen:
            raise ValueError("원입고 전표·행·로트가 중복되었습니다.")
        seen.add(key)
        if lot_date.isoformat()[:7] == month:
            candidates.append((lot_date, receipt, line, lot_id, available))

    total = sum(row[-1] for row in candidates)
    if total < quantity:
        return dict(result, status="blocked", shortage=quantity - total,
                    unidentified_returnable=unidentified)

    remaining = quantity
    jobs = []
    for lot_date, receipt, line, lot_id, available in sorted(candidates):
        applied = min(available, remaining)
        day = lot_date.isoformat()
        jobs.append(dict(receipt=receipt, line=line, lot=lot_id, part=part,
                         source=source, destination=destination, quantity=applied,
                         lot_date=day, dates=dict(order=day, delivery=day, receipt=day, **{"return": day})))
        remaining -= applied
        if remaining == 0:
            break
    return dict(result, status="review", jobs=jobs, expected_erp=dict(erp), expected_target=dict(target))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    args = parser.parse_args()
    data = json.loads(args.input.read_text(encoding="utf-8-sig"))
    try:
        result = plan_transfer(**data)
    except (TypeError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
