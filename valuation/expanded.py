"""Refresh the approved 2026–28 grouped layout from verified market and annual sources."""
from copy import copy
from math import isclose
import os
from datetime import timedelta
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.formatting.formatting import ConditionalFormattingList
from openpyxl.formula.translate import Translator
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import TableColumn

from .api import DataError
from .consensus_trend import SHEET as TREND_SHEET, add_sheet, add_summary_links, sheet_rows
from .returns import append_returns, DATES
from .workbook import MAIN, RAW, FIRST, _set_cached_values, metric, yoy, yoy_formula

REFERENCE = Path(__file__).parent / "template" / "valuation_2026_2028.xlsx"
YEARS = (2026, 2027, 2028)
PROFIT_RAW_COLS = {"net": 29, "op": 30}
SITE_RAW_COLS = {"net": 55, "op": 58}

# Final MAIN sheet column layout (with D = KRX regular-session volume included).
COL_RANK = 1
COL_NAME = 2
COL_CODE = 3
COL_VOLUME = 4
COL_CLOSE = 5
COL_PREV_CLOSE = 6
COL_CHANGE = 7
COL_MCAP = 8
COL_NET_26 = 9
COL_NET_YOY = 12
COL_OP_26 = 15
COL_OP_YOY = 18
COL_PER_26 = 21
COL_POR_26 = 24
COL_ROE_26 = 27
MAIN_YOY_COLS = {"net": COL_NET_YOY, "op": COL_OP_YOY}
YOY_STATUSES = ("흑자전환", "적자전환", "적자지속", "손익분기")


def yoy_delta(y26, y27):
    is_num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)
    if is_num(y26) and is_num(y27):
        return (y27 - y26) * 100
    if y26 in (None, "", "미확인") or y27 in (None, "", "미확인"):
        return "미확인"
    if y26 in YOY_STATUSES and y27 in YOY_STATUSES:
        return f"26E {y26} / 27E {y27}"
    if y26 in YOY_STATUSES and is_num(y27):
        return f"26E {y26}"
    if is_num(y26) and y27 in YOY_STATUSES:
        return f"27E {y27}"
    return "미확인"


def yoy_delta_formula(col_26, col_27, row):
    a, b = f"{col_26}{row}", f"{col_27}{row}"
    return (
        f'=IF(AND(ISNUMBER({a}),ISNUMBER({b})),({b}-{a})*100,'
        f'IF(OR({a}="",{a}="미확인",{b}="",{b}="미확인"),"미확인",'
        f'IF(AND(NOT(ISNUMBER({a})),NOT(ISNUMBER({b}))),"26E "&{a}&" / 27E "&{b},'
        f'IF(NOT(ISNUMBER({a})),"26E "&{a},"27E "&{b}))))'
    )


def _append_yoy_deltas(main, ordered, cache):
    last = FIRST + len(ordered) - 1
    main.merge_cells("AH8:AI8")
    main["AH8"] = "YoY 델타 · %p"
    main["AH8"]._style = copy(main["AD8"]._style)
    headers = ((34, "AH", "영업이익\nYoY 델타", "R", "S"), (35, "AI", "순이익\nYoY 델타", "L", "M"))
    table = main.tables["ValuationTable"]
    for col, letter, header, _, _ in headers:
        cell = main.cell(9, col, header)
        cell._style = copy(main["AG9"]._style)
        main.column_dimensions[letter].width = 20
        table.tableColumns.append(TableColumn(id=col, name=header))
    table.ref = f"A9:AI{last}"
    if table.autoFilter is not None:
        table.autoFilter.ref = table.ref
    expected = {}
    for row, code in enumerate(ordered, FIRST):
        row_deltas = []
        for col, letter, _, c26, c27 in headers:
            cell = main.cell(row, col)
            cell._style = copy(main.cell(row, 33)._style)
            cell.number_format = '#,##0.00"%p";-#,##0.00"%p";0.00"%p"'
            cell.value = yoy_delta_formula(c26, c27, row)
            val = yoy_delta(cache[f"{c26}{row}"], cache[f"{c27}{row}"])
            cache[f"{letter}{row}"] = val
            row_deltas.append(val)
        expected[code] = tuple(row_deltas)
    return expected


def comparable_periods(previous, current):
    return bool(previous.get("basis") and previous["basis"] == current.get("basis")
                and previous.get("month") == current.get("month"))


def same_yoy(left, right, tolerance=1e-12):
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return isclose(left, right, rel_tol=0, abs_tol=tolerance)
    return left == right


def use_site_yoy(key, previous, current):
    same_metric = key == "op" or current.get("basis") == "별도"
    return (same_metric and comparable_periods(previous, current)
            and previous.get(key) is not None and current.get(key) is not None
            and current.get("op_yoy" if key == "op" else "net_total_yoy") is not None)


def historical_source_mode():
    mode = os.getenv("VALUATION_HISTORICAL_SOURCE", "auto").strip().lower() or "auto"
    if mode not in ("auto", "krx", "data_go_kr", "kis"):
        raise ValueError("VALUATION_HISTORICAL_SOURCE must be auto, krx, data_go_kr, or kis")
    return mode


def prior_close(market, codes, day):
    source_mode = historical_source_mode()
    candidate = day - timedelta(days=1)
    for _ in range(10):
        if candidate.weekday() < 5 and market.is_open(candidate):
            if source_mode == "data_go_kr":
                return candidate, market.collect_data_go_kr_close(codes, candidate)
            if source_mode == "kis" and hasattr(market, "collect_kis_historical_close"):
                return candidate, market.collect_kis_historical_close(codes, candidate, include_shares=False)
            last_error = None
            if source_mode == "krx" or getattr(market, "krx_key", True):
                try:
                    return candidate, market.collect_verified_close(codes, candidate)
                except DataError as exc:
                    if source_mode == "krx":
                        raise
                    last_error = exc
            if source_mode == "auto" and getattr(market, "data_go_kr_key", "") and hasattr(market, "collect_data_go_kr_close"):
                try:
                    return candidate, market.collect_data_go_kr_close(codes, candidate)
                except DataError as exc:
                    last_error = exc
            if source_mode == "auto" and hasattr(market, "collect_kis_historical_close"):
                return candidate, market.collect_kis_historical_close(codes, candidate, include_shares=False)
            if last_error is not None:
                raise last_error
            raise DataError("previous trading day source unavailable")
        candidate -= timedelta(days=1)
    raise DataError("previous trading day not verified")


def _prepare_main_layout(main, last, day, previous_day):
    """Insert the volume column into the template skeleton and align headers, CF, and table."""
    main.insert_cols(COL_VOLUME)
    # openpyxl does not move conditional formatting on column insertion.
    old_rules = main.conditional_formatting
    main.conditional_formatting = ConditionalFormattingList()
    for group in old_rules:
        for area in group.sqref.ranges:
            start_col = area.min_col + (area.min_col >= COL_VOLUME)
            end_col = area.max_col + (area.max_col >= COL_VOLUME)
            end_row = last if area.max_row >= FIRST else area.max_row
            address = f"{get_column_letter(start_col)}{area.min_row}:{get_column_letter(end_col)}{end_row}"
            for rule in old_rules[group]:
                adjusted = copy(rule)
                if adjusted.formula:
                    adjusted.formula = [
                        Translator("=" + value.lstrip("="), origin="D10").translate_formula("E10").lstrip("=")
                        for value in adjusted.formula]
                main.conditional_formatting.add(address, adjusted)
    main["D9"]._style = copy(main["E9"]._style)
    main["D9"] = "거래량"
    main.column_dimensions["D"].width = 17
    main["E9"] = day.strftime("%m/%d") + " 당일 종가"
    main["F9"] = previous_day.strftime("%m/%d") + " 전일 종가"
    table = main.tables["ValuationTable"]
    table.ref = f"A9:AC{last}"
    if table.autoFilter is not None:
        table.autoFilter.ref = table.ref
    table.tableColumns.insert(3, TableColumn(id=COL_VOLUME, name="거래량"))
    for col, table_col in enumerate(table.tableColumns, 1):
        table_col.id = col
        table_col.name = str(main.cell(9, col).value)


def build_expanded(old_file, output, day, quotes, previous_day, previous, consensus, *,
                   include_trends=True, public_output=None):
    old = load_workbook(old_file, data_only=True)
    book = load_workbook(REFERENCE)
    main, raw, audit = book.worksheets
    main.sheet_properties.tabColor = "FFFFFF00"
    try:
        original = old[RAW]
        codes = {str(original.cell(row, 2).value): row for row in range(FIRST, original.max_row + 1)}
        if set(codes) != set(quotes) or set(codes) != set(previous) or set(codes) != set(consensus):
            raise ValueError("expanded stock mapping mismatch")
        last = FIRST + len(codes) - 1
        main["A2"] = f"국내주식 {len(codes)}종목 2026–2028년 밸류에이션"
        if not codes:
            raise ValueError("empty stock universe")
        # Grow the approved layout using styles only; never copy another stock's data.
        from .template.expand_20261020 import extend_sheet
        for sheet, columns in ((main, 28), (raw, 60)):
            prior_last = sheet.max_row
            for row in range(prior_last + 1, last + 1):
                extend_sheet(sheet, prior_last, row, columns)
        audit_last = 6 + len(codes) * 6
        prior_last = audit.max_row
        for row in range(prior_last + 1, audit_last + 1):
            extend_sheet(audit, prior_last, row, 15)
        for row in range(FIRST, last + 1):
            for col in range(1, 25):
                raw.cell(row, col).value = original.cell(row, col).value
            code = str(raw.cell(row, 2).value)
            q = quotes[code]
            raw.cell(row, 9).value = q.price if q.price is not None else "미확인"
            raw.cell(row, 10).value = q.shares if q.shares is not None else "미확인"
            raw.cell(row, 11).value = q.basis or "미확인"
            raw.cell(row, 13).value = q.source
            raw.cell(row, 14).value = q.source
            raw.cell(row, 25).value = q.source
            raw.cell(row, 26).value = q.basis or "미확인"
            raw.cell(row, 27).value = q.checked_at
            raw.cell(row, 28).value = q.reason or ""
    finally:
        old.close()
    raw["A4"] = f"{day.isoformat()} KRX 정규장 15:30 종가 기준."
    raw["I9"] = day.strftime("%m/%d") + " 당일 종가"
    raw["AW9"] = "직전 거래일 종가"
    raw["AX9"] = "직전 거래일"
    raw["AY9"] = "전일 종가 출처"
    raw["AZ9"] = "전일 종가 조회시각 (KST)"
    raw["BA9"] = "전일 종가 예외 사유"
    raw_headers = ["2025A 순이익", "2025A 영업이익", "2026E 순이익", "2026E 영업이익",
                   "2027E 순이익", "2027E 영업이익", "2028E 순이익", "2028E 영업이익"]
    for col, label in enumerate(raw_headers, 29):
        raw.cell(9, col).value = label
    for row in range(FIRST, last + 1):
        code = str(raw.cell(row, 2).value)
        item = consensus[code]
        years = item["years"]
        for year, cols in ((2025, (29, 30)), (2026, (31, 32)),
                           (2027, (33, 34)), (2028, (35, 36))):
            for key, col in zip(("net", "op"), cols):
                value = years.get(year, {}).get(key)
                raw.cell(row, col).value = value if value is not None else "미확인"
        raw.cell(row, 37).value = " / ".join(
            f"{years[y]['period']} {years[y]['basis']}" for y in sorted(years))
        raw.cell(row, 38).value = item["source"]
        raw.cell(row, 39).value = item["checked"]
        raw.cell(row, 40).value = item["reason"]
        raw.cell(row, 41).value = " / ".join(years[y]["period"] for y in sorted(years))
        old_net, old_op = raw.cell(row, 4).value, raw.cell(row, 5).value
        new_net, new_op = years.get(2027, {}).get("net"), years.get(2027, {}).get("op")
        raw.cell(row, 42).value = new_net / old_net - 1 if isinstance(old_net, (int, float)) and old_net and new_net is not None else "미확인"
        raw.cell(row, 43).value = new_op / old_op - 1 if isinstance(old_op, (int, float)) and old_op and new_op is not None else "미확인"
        for year, col in ((2026, 45), (2027, 46), (2028, 47)):
            value = years.get(year, {}).get("roe")
            raw.cell(row, col).value = value if value is not None else "미확인"
        raw.cell(row, 48).value = item.get("roe_source") or "미확인"
        q = previous[code]
        raw.cell(row, 49).value = q.price if q.price is not None else "미확인"
        raw.cell(row, 50).value = previous_day.isoformat()
        raw.cell(row, 51).value = q.source
        raw.cell(row, 52).value = q.checked_at
        raw.cell(row, 53).value = q.reason or ""
        for year in YEARS:
            for key, field in (("net", "net_total_yoy"), ("op", "op_yoy")):
                value = years.get(year, {}).get(field)
                cell = raw.cell(row, SITE_RAW_COLS[key] + year - 2026)
                cell.value = value if value is not None else "미확인"
                cell.number_format = "0.00%"
        today_quote = quotes[code]
        volume = today_quote.volume
        raw.cell(row, 54).value = volume if volume is not None else "미확인"
        for col, value in enumerate((
            today_quote.volume_source, today_quote.volume_basis, today_quote.volume_checked_at,
            today_quote.volume_reason or ("거래량 검증 정보 없음" if volume is None else ""),
            today_quote.volume_evidence,
        ), 61):
            cell = raw.cell(row, col)
            cell.value = value
            cell._style = copy(raw.cell(row, 53)._style)
    raw["BB9"] = "당일 KRX 정규장 거래량"
    raw.column_dimensions["BB"].width = 23
    source_table = raw.tables["SourceTable"]
    source_table.ref = f"A9:BM{last}"
    if source_table.autoFilter is not None:
        source_table.autoFilter.ref = source_table.ref
    for col in range(1, 54):
        source_table.tableColumns[col - 1].name = str(raw.cell(9, col).value)
    source_table.tableColumns.append(TableColumn(id=54, name=raw["BB9"].value))
    for key, label in (("net", "전체 당기순이익"), ("op", "영업이익")):
        for year in YEARS:
            col = SITE_RAW_COLS[key] + year - 2026
            header = f"{year}E FnGuide {label} YoY"
            raw.cell(9, col).value = header
            raw.column_dimensions[get_column_letter(col)].width = 32
            source_table.tableColumns.append(TableColumn(id=col, name=header))
    for col, header in enumerate(("거래량 출처", "거래량 기준시각", "거래량 조회시각 (KST)",
                                  "거래량 예외 사유", "거래량 분봉 대사 근거"), 61):
        raw.cell(9, col)._style = copy(raw["BB9"]._style)
        raw.cell(9, col).value = header
        raw.column_dimensions[get_column_letter(col)].width = 35
        source_table.tableColumns.append(TableColumn(id=col, name=header))
    caps = {code: quotes[code].price * quotes[code].shares / 100_000_000
            if quotes[code].price is not None and quotes[code].shares is not None else None
            for code in codes}
    per = {code: metric(caps[code], consensus[code]["years"].get(2027, {}).get("net"))
           for code in codes}
    ordered = sorted(codes, key=lambda c: (per[c] is None, per[c] if per[c] is not None else float("inf"), c))
    _prepare_main_layout(main, last, day, previous_day)
    main["A3"] = f"{day.isoformat()} 15:30 KST KRX 정규장 종가. 단위: 억원, 원, %, 배."
    main["A5"] = "연간 YoY. 연결 순이익은 지배주주 기준. FnGuide 공개값 및 대사는 YoY 대사 시트 참조."
    cache = {}
    for index, code in enumerate(ordered):
        row, rr = FIRST + index, codes[code]
        q, pq, years = quotes[code], previous[code], consensus[code]["years"]
        main.cell(row, COL_RANK).value = index + 1 if per[code] is not None else "미산출"
        main.cell(row, COL_NAME).value = raw.cell(rr, 1).value
        main.cell(row, COL_CODE).value = code
        vol_cell = main.cell(row, COL_VOLUME)
        vol_cell._style = copy(main.cell(row, COL_CLOSE)._style)
        vol_cell.number_format = '#,##0'
        vol_cell.value = f'=IF(ISNUMBER(원자료!BB{rr}),원자료!BB{rr},"미확인")'
        direct = {
            COL_CLOSE: (9, q.price),
            COL_PREV_CLOSE: (49, pq.price),
            COL_NET_26: (31, years.get(2026, {}).get("net")),
            COL_NET_26 + 1: (33, years.get(2027, {}).get("net")),
            COL_NET_26 + 2: (35, years.get(2028, {}).get("net")),
            COL_OP_26: (32, years.get(2026, {}).get("op")),
            COL_OP_26 + 1: (34, years.get(2027, {}).get("op")),
            COL_OP_26 + 2: (36, years.get(2028, {}).get("op")),
            COL_ROE_26: (45, years.get(2026, {}).get("roe")),
            COL_ROE_26 + 1: (46, years.get(2027, {}).get("roe")),
            COL_ROE_26 + 2: (47, years.get(2028, {}).get("roe")),
        }
        values = {
            COL_VOLUME: q.volume,
            COL_CLOSE: q.price,
            COL_PREV_CLOSE: pq.price,
            COL_CHANGE: q.price / pq.price - 1 if q.price and pq.price else None,
            COL_MCAP: caps[code],
        }
        for col, (raw_col, value) in direct.items():
            main.cell(row, col).value = f'=IF(ISNUMBER(원자료!{get_column_letter(raw_col)}{rr}),원자료!{get_column_letter(raw_col)}{rr},"미확인")'
            values[col] = value
        main.cell(row, COL_CHANGE).value = f'=IF(AND(ISNUMBER(E{row}),ISNUMBER(F{row}),F{row}>0),E{row}/F{row}-1,"미확인")'
        main.cell(row, COL_MCAP).value = f'=IF(AND(ISNUMBER(E{row}),ISNUMBER(원자료!J{rr})),E{row}*원자료!J{rr}/100000000,"미확인")'
        for year in YEARS:
            prev, curr = years.get(year - 1, {}), years.get(year, {})
            for key, field in (("net", "net_total_yoy"), ("op", "op_yoy")):
                offset = year - 2026
                result_col = MAIN_YOY_COLS[key] + offset
                if use_site_yoy(key, prev, curr):
                    source_col = get_column_letter(SITE_RAW_COLS[key] + offset)
                    formula, value = f"=원자료!{source_col}{rr}", curr[field]
                elif comparable_periods(prev, curr):
                    prior_col = PROFIT_RAW_COLS[key] + 2 * offset
                    formula = yoy_formula(f"원자료!{get_column_letter(prior_col)}",
                                          f"원자료!{get_column_letter(prior_col + 2)}", rr)
                    value = yoy(prev.get(key), curr.get(key))
                else:
                    formula, value = '="미확인"', "미확인"
                main.cell(row, result_col).value = formula
                values[result_col] = value
        for income_col, multiple_col in (
            (COL_NET_26, COL_PER_26), (COL_NET_26 + 1, COL_PER_26 + 1), (COL_NET_26 + 2, COL_PER_26 + 2),
            (COL_OP_26, COL_POR_26), (COL_OP_26 + 1, COL_POR_26 + 1), (COL_OP_26 + 2, COL_POR_26 + 2),
        ):
            letter = get_column_letter(income_col)
            main.cell(row, multiple_col).value = f'=IF(AND(ISNUMBER(H{row}),ISNUMBER({letter}{row}),{letter}{row}>0),H{row}/{letter}{row},"미산출")'
            values[multiple_col] = metric(caps[code], values[income_col])
        for col, value in values.items():
            cache[f"{get_column_letter(col)}{row}"] = value if value is not None else (
                "미산출" if COL_PER_26 <= col < COL_ROE_26 else "미확인")
    audit["A4"] = "공개값은 FnGuide 연간 표에서 조회. 연결 순이익 공개값은 전체 순이익 기준이며 지배주주 YoY와 구분."
    audit_headers = {
        16: "FnGuide 공개 YoY", 17: "공개값 이익 기준", 18: "조회시각 (KST)",
        19: "FnGuide 비교 전기 이익 (억원)", 20: "FnGuide 비교 당기 이익 (억원)",
    }
    audit_table = audit.tables["YoyAuditTable"]
    audit_table.ref = f"A6:T{audit_last}"
    if audit_table.autoFilter:
        audit_table.autoFilter.ref = audit_table.ref
    for col, label in audit_headers.items():
        audit.cell(6, col).value = label
        audit.column_dimensions[get_column_letter(col)].width = 26
        audit_table.tableColumns.append(TableColumn(id=col, name=label))
    audit_cache = {}
    index = 7
    for main_row, code in enumerate(ordered, FIRST):
        item = consensus[code]
        years, raw_row = item["years"], codes[code]
        for key, label, field in (("net", "순이익", "net_total_yoy"), ("op", "영업이익", "op_yoy")):
            for year in YEARS:
                prev, cur = years.get(year - 1, {}), years.get(year, {})
                comparable = comparable_periods(prev, cur)
                # Recompute from the two values placed in the audit sheet.
                prior = raw.cell(raw_row, PROFIT_RAW_COLS[key] + 2 * (year - 2026)).value
                current = raw.cell(raw_row, PROFIT_RAW_COLS[key] + 2 * (year - 2025)).value
                recalc = yoy(prior, current) if comparable else "미확인"
                site_value = cur.get(field)
                yoy_col = MAIN_YOY_COLS[key] + year - 2026
                main_address = f"{get_column_letter(yoy_col)}{main_row}"
                report_value = cache[main_address]
                site_used = use_site_yoy(key, prev, cur)
                if not same_yoy(report_value, site_value if site_used else recalc):
                    raise DataError(f"YoY report reconciliation failed for {code} {year} {key}")
                if recalc == "미확인":
                    verdict, note = "미확인", "전기·당기 이익 또는 같은 결산월·회계 기준 확인 필요"
                elif site_value is None:
                    verdict, note = "공개값 없음", "연간 이익으로 재계산"
                elif key == "net" and cur.get("basis") == "연결":
                    verdict, note = "비교 기준 다름", "본표는 지배주주순이익, 공개 YoY는 전체 당기순이익"
                elif same_yoy(recalc, site_value, tolerance=0.000100001):
                    verdict, note = "일치", "공개값과 재계산값 차이 0.01%p 이내"
                else:
                    verdict, note = "공개값 차이", "공개 YoY를 표시하고 이익 재계산값과의 차이를 기록"
                site_profit_key = "net_total" if key == "net" else "op"
                values = (
                    code, raw.cell(raw_row, 1).value, label, f"{year}E",
                    prev.get("period"), cur.get("period"), prev.get("basis"), cur.get("basis"),
                    prior, current, f"='{main.title}'!{main_address}",
                    yoy_formula("I", "J", index) if comparable else '="미확인"',
                    verdict, note, item["source"], site_value,
                    ("전체 당기순이익" if key == "net" and cur.get("basis") == "연결" else label),
                    item["checked"], prev.get(site_profit_key), cur.get(site_profit_key),
                )
                for col, value in enumerate(values, 1):
                    audit.cell(index, col).value = value if value is not None else "미확인"
                audit.cell(index, 16).number_format = "0.00%"
                for col in (19, 20):
                    audit.cell(index, col).number_format = "#,##0.00"
                audit_cache[f"K{index}"] = report_value
                audit_cache[f"L{index}"] = recalc
                index += 1
    return_values = append_returns(main, raw, ordered, codes, cache, day=day, quotes=quotes)
    delta_values = _append_yoy_deltas(main, ordered, cache)
    audit["A2"]=f"{len(codes)}종목 · {len(codes) * 6}항목 | {day.isoformat()} 기준"
    from openpyxl.workbook.properties import CalcProperties
    book.calculation = CalcProperties(fullCalcOnLoad=True)
    output=Path(output)
    trends = {code: consensus[code] for code in ordered if include_trends and "trend_reason" in consensus[code]}
    trend_rows = sheet_rows(trends)
    trend_links = {}
    if public_output is not None:
        public_path = Path(public_output)
        public_path.parent.mkdir(parents=True, exist_ok=True)
        book.save(public_path)
        _set_cached_values(public_path, cache, audit_cache=audit_cache)
    if trend_rows:
        add_sheet(book, trend_rows)
        trend_links = add_summary_links(main, ordered, FIRST, trend_rows)
    output.parent.mkdir(parents=True,exist_ok=True)
    book.save(output)
    _set_cached_values(output, cache, audit_cache=audit_cache)
    book.close()
    check = load_workbook(output, data_only=True)
    try:
        if len({str(check[MAIN].cell(r, 3).value) for r in range(FIRST, last + 1)}) != len(codes):
            raise DataError("saved stock code universe mismatch")
        for row in range(FIRST, last + 1):
            code = str(check[MAIN].cell(row, 3).value)
            q = quotes[code]
            if check[MAIN].cell(row, 5).value != (q.price if q.price is not None else "미확인"):
                raise DataError("saved close price does not match the stock code")
            if check[MAIN].cell(row, 4).value != (q.volume if q.volume is not None else "미확인"):
                raise DataError("saved volume does not match the stock code")
            rr = codes[code]
            for col, expected in ((61, q.volume_source), (62, q.volume_basis),
                                  (63, q.volume_checked_at), (65, q.volume_evidence)):
                if (check[RAW].cell(rr, col).value or "") != expected:
                    raise DataError("saved volume provenance mismatch")
        if any(not same_yoy(check[audit.title][address].value, value) for address, value in audit_cache.items()):
            raise DataError("saved YoY audit values could not be verified")
        if trend_rows:
            saved = list(check[TREND_SHEET].iter_rows(min_row=5, values_only=True))
            if len(saved) != len(trend_rows) or any(not same_yoy(a, b, tolerance=1e-8)
                    for row, expected in zip(saved, trend_rows) for a, b in zip(row, expected)):
                raise DataError("saved FnGuide consensus trend values could not be verified")
            for address, (value, location) in trend_links.items():
                cell = check[MAIN][address]
                if cell.value != value or cell.hyperlink is None or cell.hyperlink.location != location:
                    raise DataError("saved FnGuide consensus trend link could not be verified")
        for row, code in enumerate(ordered, FIRST):
            if any(not same_yoy(check[MAIN].cell(row, 30 + i).value, value)
                   for i, value in enumerate(return_values[code])):
                raise DataError("saved fixed-date return mismatch")
            if any(not same_yoy(check[MAIN].cell(row, 34 + i).value, value, tolerance=1e-8)
                   for i, value in enumerate(delta_values[code])):
                raise DataError("saved YoY delta mismatch")
    finally:
        check.close()
    if public_output is not None:
        public_check = load_workbook(public_output, data_only=True)
        try:
            if TREND_SHEET in public_check.sheetnames:
                raise DataError("public artifact must not include consensus trend sheet")
        finally:
            public_check.close()
    return {"total_stocks":len(codes),"successful_prices":sum(q.price is not None and q.shares is not None for q in quotes.values()),
        **({"consensus_trend": {"selected": len(trends), "verified": sum("trend" in v for v in trends.values())}}
           if trends else {}),
        "missing":[c for c in ordered if quotes[c].price is None or quotes[c].shares is None],
        "missing_volume":[c for c in ordered if quotes[c].volume is None],
        "fixed_returns": {"dates": DATES, "verified_stocks": sum(
            all(isinstance(v, (int, float)) for v in values) for values in return_values.values()),
            "missing": [c for c, values in return_values.items() if "미확인" in values]},
        "volume_verification": {
            "verified_stocks": sum(q.volume is not None for q in quotes.values()),
            "missing_reasons": {c: quotes[c].volume_reason or "거래량 검증 정보 없음"
                                for c in ordered if quotes[c].volume is None},
            "missing_evidence": {c: quotes[c].volume_evidence
                                 for c in ordered if quotes[c].volume is None and quotes[c].volume_evidence},
            "sources": sorted({q.volume_source for q in quotes.values() if q.volume_source}),
        },
        "uncomputed_per":[c for c in ordered if per[c] is None],
        "uncomputed_por":[c for c in ordered if metric(caps[c],consensus[c]["years"].get(2027,{}).get("op")) is None]}

