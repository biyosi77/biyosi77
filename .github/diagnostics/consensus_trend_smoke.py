"""Check the live FnGuide trend table and workbook using one issuer."""

import argparse
import json
from datetime import datetime
from math import isclose
from pathlib import Path

import requests
from openpyxl import Workbook, load_workbook

from valuation.api import KST
from valuation.consensus import ANNUAL_PAGE, _get, parse_annual_page, read_trend
from valuation.consensus_trend import add_sheet, sheet_rows


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("output_dir", type=Path)
    args = parser.parse_args()
    code = "005930"
    periods = ("202612", "202712")
    source = f"{ANNUAL_PAGE}?cmp_cd={code}"
    with requests.Session() as session:
        page = _get(session, source)
        _, basis = parse_annual_page(page.text, code)
        if basis != "C":
            raise ValueError("Expected consolidated Samsung Electronics data")
        checked = datetime.now(KST).isoformat(timespec="seconds")
        trends = [read_trend(session, page.text, code, basis, period, checked, source)
                  for period in periods]
    if trends[0].reference_date != trends[1].reference_date:
        raise ValueError("FnGuide table dates differ between the two fiscal periods")
    expected = [row for trend in trends for row in sheet_rows({code: {"trend": trend}})]
    book = Workbook()
    sheet = add_sheet(book, expected)
    title = sheet.title
    book.remove(book.worksheets[0])
    args.output_dir.mkdir(parents=True, exist_ok=True)
    date_label = datetime.fromisoformat(checked).strftime("%Y%m%d")
    output = args.output_dir / f"fnguide_{code}_consensus_test_{date_label}.xlsx"
    book.save(output)
    book.close()
    saved = load_workbook(output, data_only=True, read_only=True)
    try:
        actual = list(saved[title].iter_rows(min_row=5, values_only=True))
        if len(actual) != 16 or any(len(left) != len(right) for left, right in zip(actual, expected)):
            raise ValueError("Workbook row or column count mismatch")
        for left, right in zip(actual, expected):
            for value, wanted in zip(left, right):
                equal = (isclose(value, wanted, rel_tol=1e-14, abs_tol=1e-8)
                         if isinstance(value, (int, float)) and isinstance(wanted, (int, float))
                         else value == wanted)
                if not equal:
                    raise ValueError("Workbook value mismatch")
    finally:
        saved.close()
    print(json.dumps({
        "status": "verified", "basis": basis, "periods": [item.period for item in trends],
        "source_date": trends[0].reference_date, "checked_at": checked,
        "verified_rows": len(actual), "requests": 2, "file": output.name,
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
