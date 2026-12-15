"""Validate the eight metrics in FnGuide's annual consensus trend table."""

import json
import math
import re
from copy import copy
from dataclasses import dataclass
from datetime import datetime

from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.utils.cell import quote_sheetname
from openpyxl.worksheet.hyperlink import Hyperlink
from openpyxl.worksheet.table import TableColumn


METRICS = (
    ("매출액", "억원"), ("영업이익", "억원"), ("당기순이익", "억원"),
    ("EPS", "원"), ("PER", "배"), ("PER(Fwd. 12M)", "배"),
    ("목표주가", "원"), ("투자의견(점수)", "점"),
)
WINDOWS = ("1개월전", "3개월전", "6개월전", "1년전")
RATE_WINDOW_ORDER = (1, 0, 2, 3)
MISSING = "미확인"
SHEET = "컨센서스 시계열"
SUMMARY = "컨센서스 변화"
DETAIL_FIRST_ROW = 5
HIGHLIGHT_COLUMNS = (9, 18)
HIGHLIGHT = PatternFill("solid", fgColor="FFFFF2CC")


@dataclass(frozen=True)
class Trend:
    period: str
    basis: str
    reference_date: str
    checked_at: str
    source: str
    values: dict[str, tuple[float | None, ...]]


def period_parameter(value):
    if not re.fullmatch(r"20\d{2}[-/]?(0[1-9]|1[0-2])", value):
        raise ValueError("컨센서스 시계열 결산기는 YYYY-MM 형식으로 지정하세요")
    return value.replace("-", "").replace("/", "")


def selected_codes(value, universe):
    if value.strip().lower() == "all":
        return tuple(universe)
    codes = tuple(dict.fromkeys(re.findall(r"[^,\s]+", value)))
    if any(not re.fullmatch(r"\d{6}", code) or code not in universe for code in codes):
        raise ValueError("컨센서스 시계열 대상은 국내 밸류에이션 목록의 6자리 종목코드여야 합니다")
    return codes


def page_value(html, key):
    match = re.search(rf"(?m)^\s*{key}:\s*(?=[\[{{])", html)
    if not match:
        raise ValueError("FnGuide 컨센서스 시계열 항목 누락")
    value, _ = json.JSONDecoder().raw_decode(html[match.end():])
    return value


def available_periods(html):
    options = page_value(html, "trendYYMM")
    periods = tuple(period_parameter(item["YYMM"]) for item in options)
    if not periods or len(periods) != len(set(periods)):
        raise ValueError("FnGuide 컨센서스 시계열 결산기 확인 실패")
    return periods


def observed_value(value):
    if value is None or str(value).strip() in {"", "-", "–", "—", "N/A"}:
        return None
    if isinstance(value, bool):
        raise ValueError("FnGuide 컨센서스 시계열 숫자 형식 불일치")
    number = float(str(value).replace(",", ""))
    if not math.isfinite(number):
        raise ValueError("FnGuide 컨센서스 시계열 숫자 형식 불일치")
    return number


def parse_table(dataset, *, period, basis, checked, source):
    entries = dataset["header"]
    header = {column["ID"]: str(column["NM"]).replace(" ", "") for column in entries}
    if len(header) != len(entries) or any(header.get(f"VAL{i}") != window
                                           for i, window in enumerate(WINDOWS, 2)):
        raise ValueError("FnGuide 컨센서스 시계열 비교 기간 확인 실패")
    if "VAL1" not in header:
        raise ValueError("FnGuide 컨센서스 시계열 현재값 열 누락")
    source_day = datetime.strptime(header["ACC_NM"], "%Y/%m/%d").date()
    if source_day > datetime.fromisoformat(checked).date():
        raise ValueError("FnGuide 컨센서스 표 기준일이 조회일 이후입니다")
    metrics = {}
    names = {label.replace(" ", ""): label for label, _ in METRICS}
    for row in dataset["data"]:
        name = names.get(row["ACC_NM"].replace(" ", ""))
        if name is None:
            continue
        if name in metrics:
            raise ValueError("FnGuide 컨센서스 시계열 지표 중복")
        metrics[name] = tuple(observed_value(row.get(f"VAL{i}")) for i in range(1, 6))
    if set(metrics) != set(names.values()) or not any(v is not None for row in metrics.values() for v in row):
        raise ValueError("FnGuide 컨센서스 시계열 지표 미확인")
    return Trend(f"{period[:4]}-{period[4:]}", "연결" if basis == "C" else "별도",
                 source_day.isoformat(), checked, source, metrics)


def metric_change(current, previous):
    if current is None or previous is None:
        return None, None
    return current - previous, current / previous - 1 if previous > 0 and current >= 0 else None


def sheet_rows(items):
    rows = []
    for code, item in items.items():
        trend = item.get("trend")
        if trend is None:
            rows.append([code, MISSING, MISSING, "연간", MISSING, item.get("checked") or MISSING,
                         MISSING, MISSING, *([MISSING] * 13), item["source"], item["trend_reason"]])
            continue
        for name, unit in METRICS:
            current, *history = trend.values[name]
            changes = [metric_change(current, prior) for prior in history]
            rows.append([code, trend.period, trend.basis, "연간", trend.reference_date, trend.checked_at,
                         name, unit, current, *history, *[delta for delta, _ in changes[:3]],
                         *[changes[index][1] for index in RATE_WINDOW_ORDER],
                         changes[3][0], trend.source, "확인" if current is not None else "현재값 미확인"])
    return [[MISSING if value is None else value for value in row] for row in rows]


def add_sheet(book, rows):
    sheet = book.create_sheet(SHEET)
    sheet.append(["FnGuide 컨센서스 시계열 추이"])
    sheet.append(["조회일과 FnGuide 표 기준일을 함께 기록합니다. 비교값과의 차이는 원자료 자릿수로 계산합니다."])
    sheet.append(["당기순이익은 FnGuide 시계열 표 항목입니다. 밸류에이션 본표의 연결 지배주주 순이익과 기준을 확인하세요."])
    sheet.append(["종목코드", "결산기", "재무 기준", "주기", "표 기준일", "조회시각(KST)", "지표", "단위",
                  "현재", *WINDOWS, *[f"{w} 차이" for w in WINDOWS[:3]],
                  *[f"{WINDOWS[index]} 변화율" for index in RATE_WINDOW_ORDER],
                  f"{WINDOWS[3]} 차이", "출처", "상태"])
    for row in rows:
        sheet.append(row)
    sheet.sheet_properties.tabColor = "FF92D050"
    sheet.freeze_panes = "J5"
    sheet.auto_filter.ref = f"A4:W{sheet.max_row}"
    sheet.sheet_view.showGridLines = False
    for cell in sheet[4]:
        highlighted = cell.column in HIGHLIGHT_COLUMNS
        cell.fill = HIGHLIGHT if highlighted else PatternFill("solid", fgColor="1E344A")
        cell.font = Font(name="맑은 고딕", bold=True, color="1E344A" if highlighted else "FFFFFF")
        cell.alignment = Alignment(horizontal="center")
    sheet["A1"].font = Font(name="맑은 고딕", bold=True, size=15, color="1E344A")
    widths = (12, 12, 12, 9, 14, 27, 19, 9, *([15] * 13), 60, 36)
    for col, width in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(col)].width = width
    for row in sheet.iter_rows(min_row=DETAIL_FIRST_ROW):
        for cell in (*row[8:16], row[20]):
            cell.number_format = "#,##0.00"
        for cell in row[16:20]:
            cell.number_format = "0.00%"
        for column in HIGHLIGHT_COLUMNS:
            row[column - 1].fill = HIGHLIGHT
    return sheet


def add_summary_links(main, ordered_codes, first_row, details):
    """Link each selected stock's report row to its operating-income detail."""
    targets = {}
    for detail_row, cells in enumerate(details, DETAIL_FIRST_ROW):
        code, period, basis, _, _, _, metric = cells[:7]
        if metric not in ("영업이익", MISSING):
            continue
        change = cells[17]
        value = MISSING
        if isinstance(change, (int, float)):
            rounded = round(change * 100, 2)
            value = f"{rounded:+.2f}%" if rounded else "0.00%"
        location = f"{quote_sheetname(SHEET)}!A{detail_row}"
        tooltip = (f"{code} · {period} {basis} 영업이익 · 1개월 전 대비" if metric == "영업이익"
                   else f"{code} · 컨센서스 시계열 조회 상태")
        targets[code] = (f"{SUMMARY} {value}", location, tooltip)

    table = main.tables["ValuationTable"]
    col = len(table.tableColumns) + 1
    letter = get_column_letter(col)
    prev_letter = get_column_letter(col - 1)
    main[f"{letter}8"] = "영업이익 · 1개월 전 대비"
    main[f"{letter}8"]._style = copy(main["AD8"]._style)
    main[f"{letter}9"] = SUMMARY
    main[f"{letter}9"]._style = copy(main[f"{prev_letter}9"]._style)
    main.column_dimensions[letter].width = 31
    table.tableColumns.append(TableColumn(id=col, name=SUMMARY))
    table.ref = f"A9:{letter}{first_row + len(ordered_codes) - 1}"
    if table.autoFilter is not None:
        table.autoFilter.ref = table.ref

    linked = {}
    for row, code in enumerate(ordered_codes, first_row):
        if code not in targets:
            continue
        value, location, tooltip = targets[code]
        cell = main.cell(row, col, value)
        cell._style = copy(main.cell(row, col - 1)._style)
        font = copy(cell.font)
        font.color = "0563C1"
        font.underline = "single"
        cell.font = font
        cell.hyperlink = Hyperlink(ref=cell.coordinate, location=location, tooltip=tooltip, display=value)
        linked[cell.coordinate] = (value, location)
    return linked
