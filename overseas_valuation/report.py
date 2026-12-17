"""Render and reconcile the approved US/Japan institutional valuation layout."""

from math import isclose
from unicodedata import east_asian_width

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter as letter
from openpyxl.worksheet.table import Table, TableStyleInfo

from valuation.workbook import _set_cached_values

from .data import positive

YEARS = (2026, 2027, 2028)
MISSING, UNAVAILABLE = "미확인", "미산출"
MAIN, EARNINGS, PRICES, UNIVERSE = "해외 밸류에이션", "연간 실적·전망", "시세 원자료", "종목 분류"
AUDIT = "대체출처 대사"
NAVY, YELLOW, HEADER_YELLOW = "1E344A", "FFF2CC", "F8DD72"
RED, HEADER_RED = "FCE4E4", "F5B7B1"
NUMBER, INT, PCT, MULTIPLE = "#,##0.00", "#,##0", "0.00%;[Red]-0.00%;0.00%", '0.0"x"'
RATIO_2 = '0.00"x"'

HEADERS = [
    "순위", "종목명", "주요 사업·고객군·성장 전망", "종목코드", "거래소", "거래 통화", "현지 거래일",
    "정규장 종가", "전일 종가", "등락률", "목표주가(평균)", "상승여력", "커버리지(명)",
    "거래량(주)", "시가총액(현지 억)", "FY27 결산기",
    "PER(TTM)", "FY27 PER(EPS)", "FY28 PER(EPS)", "PEG(FY27/28)", "FY27 PSR", "FY28 PSR",
    "EV/EBITDA(TTM)", "PBR(최근 결산)",
    "FY27 EPS YoY", "FY28 EPS YoY", "FY27 매출 YoY", "FY28 매출 YoY",
    "OPM(TTM)", "ROE(TTM)", "최근 결산 BPS",
    "FY26 EPS", "FY27 EPS E", "FY28 EPS E", "FY27 매출 E(백만)", "FY28 매출 E(백만)",
    "자료 상태", "첨부 테마",
]


def present(value):
    return value if value is not None else MISSING


def scaled(value, scale):
    return value / scale if value is not None else None


def divide(value, denominator):
    return value / denominator if value is not None and positive(denominator) else UNAVAILABLE


def growth(now, before):
    if now is None or before is None:
        return MISSING
    if positive(before):
        return now / before - 1 if now >= 0 else "적자전환"
    if before < 0:
        return "흑자전환" if now > 0 else "적자지속" if now < 0 else "손익분기"
    return "손익분기" if now == 0 else UNAVAILABLE


def values_for(data, year, field):
    current, previous = data.forecasts.get(year), data.forecasts.get(year - 1)
    now = getattr(current, field, None)
    if current and current.origin:
        if field == "eps" and current.eps_previous is not None:
            return now, current.eps_previous
        if field == "revenue" and current.revenue_previous is not None:
            return now, current.revenue_previous
        if field == "net" and current.net_previous is not None:
            return now, current.net_previous
        if field == "ebit" and current.operating_previous is not None:
            return now, current.operating_previous
    if current and previous and current.currency == previous.currency:
        distance = (current.end - previous.end).days
        same_basis = (current.origin == previous.origin and
                      (field != "ebit" or current.operating_metric == previous.operating_metric))
        if same_basis and 350 <= distance <= 380:
            return now, getattr(previous, field)
    return now, None


def summary(stock, data):
    if (est := data.forecasts.get(2027)) and est.actual:
        return f"{stock.business}\nFY27 전망 미확인 · 변수: {stock.driver}"
    for label, field in (("매출", "revenue"), ("EPS", "eps"), ("순이익", "net"), ("영업이익·EBIT", "ebit")):
        result = earnings_growth(data, 2027, field)
        if isinstance(result, float):
            return f"{stock.business}\nFY27 {label} {result:+.1%} 전망 · 변수: {stock.driver}"
        if result not in (MISSING, UNAVAILABLE, "검토 필요"):
            return f"{stock.business}\nFY27 {label} {result} 전망 · 변수: {stock.driver}"
    return f"{stock.business}\nFY27 성장률 미확인 · 변수: {stock.driver}"


def eps_eligible(stock, estimate):
    return bool(
        estimate
        and not estimate.actual
        and estimate.currency == stock.currency
        and (stock.comparable_share or estimate.adr_per_share)
    )


def eps_per(stock, data, year):
    estimate = data.forecasts.get(year)
    if not eps_eligible(stock, estimate):
        return UNAVAILABLE
    return divide(data.close, estimate.eps)


def ttm_eps_value(stock, data):
    return data.trailing_eps if stock.comparable_share else None


def revenue_eligible(stock, estimate):
    return bool(
        estimate
        and not estimate.actual
        and estimate.currency == stock.currency
        and stock.whole_company
    )


def psr(stock, data, year):
    estimate = data.forecasts.get(year)
    if not revenue_eligible(stock, estimate):
        return UNAVAILABLE
    return divide(data.cap, estimate.revenue)


def amount_eligible(stock, estimate, field):
    return (estimate and not estimate.actual and estimate.currency == stock.currency and stock.whole_company
            and (field != "ebit" or estimate.operating_metric != "EBIT"))


def yoy_gap(current, previous, published):
    if current is None or current < 0 or not positive(previous) or published is None:
        return None
    return round((current / previous - 1 - published) * 100, 2)


def earnings_growth(data, year, field):
    current, previous = values_for(data, year, field)
    record = data.forecasts.get(year)
    published_field = {"net": "net_yoy", "ebit": "operating_yoy"}.get(field)
    published = getattr(record, published_field, None) if published_field else None
    gap = yoy_gap(current, previous, published)
    if gap is not None and abs(gap) > 0.1:
        return "검토 필요"
    return growth(current, previous)


def peg(stock, data):
    fy27_per = eps_per(stock, data, 2027)
    fy28_yoy = earnings_growth(data, 2028, "eps")
    if isinstance(fy27_per, float) and isinstance(fy28_yoy, float) and fy28_yoy > 0:
        return fy27_per / (fy28_yoy * 100)
    return UNAVAILABLE


def book_value(stock, data):
    return data.bps if stock.comparable_share and stock.currency == data.book_currency else None


def ev_ebitda_value(stock, data):
    if stock.whole_company and stock.comparable_share and data.ev_ebitda is not None:
        return data.ev_ebitda
    return UNAVAILABLE


def target_price_value(stock, data):
    if stock.comparable_share and positive(data.target_price):
        return data.target_price
    return None


def header(sheet, row, headers):
    for col, title in enumerate(headers, 1):
        cell = sheet.cell(row, col, title)
        cell.font = Font(name="맑은 고딕", size=9, bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor=NAVY)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    sheet.row_dimensions[row].height = 34


def table(sheet, row, size, name):
    target = Table(displayName=name, ref=f"A{row}:{letter(size)}{sheet.max_row}")
    target.tableStyleInfo = TableStyleInfo(name="TableStyleLight1", showRowStripes=True)
    sheet.add_table(target)
    sheet.sheet_view.showGridLines = False
    for cells in sheet.iter_rows(min_row=row + 1, max_col=size):
        for cell in cells:
            cell.font = Font(name="맑은 고딕", size=9, color=NAVY)
            cell.alignment = Alignment(horizontal="center", vertical="center")


def note(sheet, row, text):
    sheet.merge_cells(start_row=row, start_column=1, end_row=row, end_column=10)
    cell = sheet.cell(row, 1, text)
    cell.font = Font(name="맑은 고딕", size=15 if row == 2 else 9, bold=row == 2, color=NAVY)


def width_of(value, fmt):
    if isinstance(value, (int, float)):
        if fmt == PCT:
            value = f"{value:.2%}"
        elif fmt == NUMBER:
            value = f"{value:,.2f}"
        elif fmt in (MULTIPLE, RATIO_2):
            value = f"{value:.2f}x" if fmt.startswith("0.00") else f"{value:.1f}x"
        else:
            value = f"{value:,}"
    return max((sum(2 if east_asian_width(ch) in "WF" else 1 for ch in line)
                for line in str(value if value is not None else "").splitlines()), default=0)


def autosize(sheet, header_row, cache=None):
    """Fit the displayed values, including formulas, rather than formula text."""
    cache = cache or {}
    for column in sheet.iter_cols(min_row=header_row):
        widths = [width_of(cache.get(cell.coordinate, cell.value), cell.number_format) for cell in column]
        limit = 82 if sheet.title == MAIN and column[0].column == 3 else 50
        sheet.column_dimensions[column[0].column_letter].width = min(limit, max(9, max(widths) + 4))


def build(path, stocks, mapping, data, cutoff, *, kis_multiples=None, preview=False):
    show_kis = kis_multiples is not None
    book = Workbook()
    main = book.active
    main.title = MAIN
    earnings, prices, universe = (book.create_sheet(name) for name in (EARNINGS, PRICES, UNIVERSE))
    alternative = any(est.origin for item in data.values() for est in item.forecasts.values())
    audit = book.create_sheet(AUDIT) if alternative else None
    headings = HEADERS.copy()
    note(main, 2, "[테스트] 미국·일본 정규장 시세" if preview else "해외주식 밸류에이션 (미국·일본)")
    note(main, 3, f"{len(stocks)}종목 · {cutoff:%Y-%m-%d %H:%M} KST 기준 현지 정규장 종가 · R열 FY27 PER(EPS) 순위")
    note(main, 4, "시가총액은 현지 통화 억 단위, 매출은 보고 통화 백만 단위입니다. Q열은 PER(TTM), R·S열은 FY27~28 Forward PER(EPS)입니다.")
    if show_kis and not alternative:
        note(main, 5, "컨센서스는 미확인입니다. KIS 참고 PER·PBR은 시세 원자료에 표시합니다.")
    else:
        note(main, 5, "PEG는 FY27 PER÷FY28 EPS YoY(%), PSR은 시가총액÷예상 매출, EV/EBITDA·OPM·ROE는 TTM 기준입니다.")
    note(main, 6, "기업 요약의 전망 우선순위는 매출, EPS, 순이익, 영업이익·EBIT입니다. ADR 종목은 USD 기준 PER(EPS)·PEG만 산출합니다.")
    for left, right, title in [
        (1, 2, "종목"),
        (3, 3, "기업 개요와 성장 전망"),
        (4, 7, "종목코드와 시세 기준"),
        (8, 13, "가격과 목표주가"),
        (14, 16, "거래량과 시가총액"),
        (17, 24, "핵심 밸류에이션 배수"),
        (25, 28, "이익·매출 성장률"),
        (29, 31, "수익성과 장부가치"),
        (32, 36, "실적·컨센서스 원값"),
        (37, 38, "자료 확인"),
    ]:
        if left < right:
            main.merge_cells(start_row=7, start_column=left, end_row=7, end_column=right)
        cell = main.cell(7, left, title)
        cell.font = Font(name="맑은 고딕", size=9, bold=True, color="FFFFFF")
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.fill = PatternFill("solid", fgColor=NAVY)
    header(main, 8, headings)
    evidence_headers = [
        "종목코드", "종목명", "거래소", "거래 통화", "현지 거래일", "전일 거래일", "종가", "전일 종가",
        "거래량(주)", "시가총액(원자료)", "결산 BPS", "BPS 결산기", "재무 통화", "조회시각(KST)",
        "가격·거래량 출처", "시총 출처", "BPS 출처", "사업 설명 참고 출처", "자료 확인",
        "TTM EPS", "TTM·목표가 출처",
    ]
    if show_kis:
        evidence_headers.extend(["KIS 참고 PER", "KIS 참고 PBR"])
        note(prices, 3, "KIS 가격상세의 동일 통화 배수입니다. 현재가가 다르면 정규장 종가와 조회 시점 EPS·BPS로 계산합니다.")
    forecast_headers = [
        "종목코드", "종목명", "FY", "결산기", "재무 통화", "EPS", "매출(백만)", "순이익(백만)",
        "영업이익·EBIT(백만)", "전년 EPS", "전년 매출(백만)", "전년 순이익(백만)", "전년 영업이익·EBIT(백만)", "이익 출처",
        "추정 기준", "조회시각(KST)",
    ]
    mapping_headers = ["첨부 종목명", "확인된 종목코드", "처리", "근거", "첨부 시트", "첨부 행", "첨부 분류", "식별 출처"]
    for sheet, title, headers_list in [
        (prices, "시세 원자료", evidence_headers),
        (earnings, "연간 실적과 전망", forecast_headers),
        (universe, "첨부 종목 분류", mapping_headers),
    ]:
        note(sheet, 2, title)
        header(sheet, 6, headers_list)
        sheet.freeze_panes = "A7"
    if show_kis and not alternative:
        note(earnings, 3, "이 보고서에 반영된 승인 컨센서스가 없습니다.")
    else:
        note(
            earnings,
            3,
            "공개 실적, 컨센서스, 영업이익과 EBIT는 자료 기준에서 구분합니다."
            if alternative
            else "연도별 같은 통화·회계 기간의 전망값끼리 YoY를 대사합니다.",
        )
    if audit is not None:
        note(audit, 2, "연간 이익 YoY 대사")
        note(audit, 3, "같은 출처의 전년 금액과 공개 YoY를 비교합니다. 0.10%p 초과 차이는 검토가 필요합니다.")
        audit_headers = [
            "종목코드", "FY", "자료 구분", "영업손익 항목", "공개 순이익 YoY", "공개 영업손익 YoY",
            "순이익 YoY 차이(%p)", "영업손익 YoY 차이(%p)", "대사 상태", "출처", "조회시각(KST)",
        ]
        header(audit, 6, audit_headers)
        audit.freeze_panes = "A7"

    def order(stock):
        value = eps_per(stock, data[stock.symbol], 2027)
        return (value if isinstance(value, float) else float("inf"), stock.nation, stock.symbol)

    cache, expected = {}, {}
    rank = 0
    for row, stock in enumerate(sorted(stocks, key=order), 9):
        item = data[stock.symbol]
        bps = book_value(stock, item)
        fy27 = item.forecasts.get(2027)
        if isinstance(eps_per(stock, item, 2027), float):
            rank += 1
            place = rank
        else:
            place = UNAVAILABLE

        issues = []
        if item.close is None:
            issues.append("현지 종가 미확인")
        if item.volume is None:
            issues.append("거래량 미확인")
        if item.cap is None:
            issues.append("시총 미확인")
        if not fy27 or fy27.actual:
            issues.append("FY27 전망 미확인")
        issues.extend(f"FY{year % 100} 실적" for year, est in item.forecasts.items() if est.actual)
        if not stock.whole_company:
            issues.append("시총·이익 범위 검증 필요")
        if not stock.comparable_share and fy27 and fy27.adr_per_share and eps_eligible(stock, fy27):
            issues.append("ADR USD EPS 기준")
        if bps is None:
            issues.append("동일 종목 단위·통화 BPS 미확인")
        issue = " · ".join(issues)

        ttm_eps = ttm_eps_value(stock, item)
        evidence = [
            stock.symbol, stock.name, stock.exchange, stock.currency, item.day.isoformat(), item.previous_day.isoformat(),
            present(item.close), present(item.previous), present(item.volume), present(item.cap), present(item.bps),
            item.book_day.isoformat() if item.book_day else MISSING, item.book_currency or MISSING, item.checked,
            item.price_source or MISSING, item.cap_source or MISSING, item.book_source or MISSING, stock.profile, issue,
            present(ttm_eps), item.metrics_source or MISSING,
        ]
        if show_kis:
            evidence.extend(present(value) for value in kis_multiples.get(stock.symbol, (None, None)))
        prices.append(evidence)
        pr = prices.max_row
        prices.cell(pr, 20).number_format = NUMBER
        if show_kis:
            for col in (22, 23):
                prices.cell(pr, col).number_format = NUMBER

        tp = target_price_value(stock, item)
        ac_val = item.analyst_count if tp is not None and positive(item.analyst_count) else MISSING
        main.append([
            place, stock.name, summary(stock, item), stock.symbol, stock.exchange, stock.currency, item.day.isoformat(),
            present(item.close), present(item.previous), None, present(tp), None, ac_val,
            present(item.volume), present(scaled(item.cap, 1e8)),
            (fy27.fiscal_period or fy27.end.isoformat()) if fy27 else MISSING,
        ])
        main.cell(row, 37, issue)
        main.cell(row, 38, stock.themes)

        def set_formula(column, formula, calculated, fmt=NUMBER):
            cell = main.cell(row, column, formula)
            cell.number_format = fmt
            cache[cell.coordinate] = calculated

        def guarded(numerator, denominator, permitted, scale=""):
            if not permitted:
                return '="미산출"'
            return f'=IF(AND(ISNUMBER({numerator}),ISNUMBER({denominator}),{denominator}>0),{numerator}/{denominator}{scale},"미산출")'

        change = divide(item.close, item.previous)
        set_formula(10, guarded(f"H{row}", f"I{row}", True, "-1"), change - 1 if isinstance(change, float) else change, PCT)
        upside = tp / item.close - 1 if tp is not None and positive(item.close) else UNAVAILABLE
        set_formula(12, guarded(f"K{row}", f"H{row}", tp is not None, "-1"), upside, PCT)

        ear_rows = {}
        for offset, year in enumerate(YEARS):
            est = item.forecasts.get(year)
            eps = getattr(est, "eps", None)
            revenue = getattr(est, "revenue", None)
            net = getattr(est, "net", None)
            ebit = getattr(est, "ebit", None)
            previous = [values_for(item, year, field)[1] for field in ("eps", "revenue", "net", "ebit")]
            er = earnings.max_row + 1
            ear_rows[year] = er
            kind = "공개 실적" if est and est.actual else "애널리스트 컨센서스"
            metric = "영업이익" if est and est.operating_metric == "operating_income" else "EBIT" if ebit is not None else MISSING
            basis = f"{kind} · {metric}" if est and est.origin else "연간 전망" if est else MISSING
            earnings.append([
                stock.symbol, stock.name, year, (est.fiscal_period or est.end.isoformat()) if est else MISSING,
                est.currency if est else MISSING, present(eps), present(scaled(revenue, 1e6)), present(scaled(net, 1e6)),
                present(scaled(ebit, 1e6)), present(previous[0]), *[present(scaled(v, 1e6)) for v in previous[1:]],
                (est.origin or MISSING) if est else MISSING, basis,
                (est.checked or item.checked) if est else MISSING,
            ])
            if audit is not None and est and est.origin:
                gaps = [yoy_gap(net, previous[2], est.net_yoy), yoy_gap(ebit, previous[3], est.operating_yoy)]
                valid_gaps = [gap for gap in gaps if gap is not None]
                review = (
                    "검토 필요" if any(abs(gap) > 0.1 for gap in valid_gaps)
                    else "대사 일치" if valid_gaps else "대사 자료 없음"
                )
                audit.append([
                    stock.symbol, year, kind, metric, present(est.net_yoy), present(est.operating_yoy),
                    *[present(gap) for gap in gaps], review, est.origin, est.checked,
                ])
                for col in (5, 6):
                    audit.cell(audit.max_row, col).number_format = PCT
                for col in (7, 8):
                    audit.cell(audit.max_row, col).number_format = "0.00"

            set_formula(32 + offset, f"='{EARNINGS}'!F{er}", present(eps), NUMBER)

        # Q (17): PER(TTM)
        set_formula(
            17,
            guarded(f"H{row}", f"'{PRICES}'!T{pr}", ttm_eps is not None),
            divide(item.close, ttm_eps) if ttm_eps is not None else UNAVAILABLE,
            MULTIPLE,
        )
        # R (18) & S (19): FY27 PER(EPS), FY28 PER(EPS)
        for offset, year in ((1, 2027), (2, 2028)):
            est = item.forecasts.get(year)
            set_formula(
                17 + offset,
                guarded(f"H{row}", f"{letter(32 + offset)}{row}", eps_eligible(stock, est)),
                eps_per(stock, item, year),
                MULTIPLE,
            )

        # T (20): PEG(FY27/28)
        set_formula(
            20,
            f'=IF(AND(ISNUMBER(R{row}),ISNUMBER(Z{row}),Z{row}>0),R{row}/(Z{row}*100),"미산출")',
            peg(stock, item),
            RATIO_2,
        )

        # U (21), V (22): FY27/28 PSR; AI (35), AJ (36): FY27/28 매출 E(백만)
        for offset, yr in ((0, 2027), (1, 2028)):
            est = item.forecasts.get(yr)
            rev_val = scaled(getattr(est, "revenue", None), 1e6)
            set_formula(35 + offset, f"='{EARNINGS}'!G{ear_rows[yr]}", present(rev_val), NUMBER)
            set_formula(
                21 + offset,
                guarded(f"O{row}", f"{letter(35 + offset)}{row}", revenue_eligible(stock, est), "*100"),
                psr(stock, item, yr),
                MULTIPLE,
            )

        # W (23): EV/EBITDA(TTM), X (24): PBR(최근 결산)
        ev_cell = main.cell(row, 23, ev_ebitda_value(stock, item))
        ev_cell.number_format = MULTIPLE
        set_formula(24, guarded(f"H{row}", f"AE{row}", True), divide(item.close, bps), RATIO_2)

        # Y (25), Z (26): FY27/28 EPS YoY; AA (27), AB (28): FY27/28 매출 YoY
        for col, yr, fld in ((25, 2027, "eps"), (26, 2028, "eps"), (27, 2027, "revenue"), (28, 2028, "revenue")):
            cell = main.cell(row, col, earnings_growth(item, yr, fld))
            cell.number_format = PCT

        # AC (29): OPM(TTM), AD (30): ROE(TTM), AE (31): 최근 결산 BPS
        opm_cell = main.cell(row, 29, item.opm if stock.whole_company and item.opm is not None else MISSING)
        opm_cell.number_format = PCT
        roe_cell = main.cell(row, 30, item.roe if stock.whole_company and item.roe is not None else MISSING)
        roe_cell.number_format = PCT
        main.cell(row, 31, present(bps))

        for col in (8, 9, 11, 15, 31):
            main.cell(row, col).number_format = NUMBER
        for col in (13, 14):
            main.cell(row, col).number_format = INT
        expected[stock.symbol] = (place, item.close, item.previous, item.volume, item.cap, bps)

    for item in mapping:
        universe.append(item)
    tables = [
        (main, 8, headings, "GlobalValuation"),
        (prices, 6, evidence_headers, "PriceEvidence"),
        (earnings, 6, forecast_headers, "EarningsEvidence"),
        (universe, 6, mapping_headers, "UniverseEvidence"),
    ]
    if audit is not None:
        tables.append((audit, 6, audit_headers, "AlternativeEarningsAudit"))
    for sheet, top, columns, name in tables:
        table(sheet, top, len(columns), name)
        autosize(sheet, top, cache if sheet is main else None)
    main.freeze_panes = "D9"
    for row in range(8, main.max_row + 1):
        for col in (17, 18, 19):
            cell = main.cell(row, col)
            cell.fill = PatternFill("solid", fgColor=HEADER_YELLOW if row == 8 else YELLOW)
            if row == 8:
                cell.font = Font(name="맑은 고딕", size=9, bold=True, color=NAVY)
        for col in (20, 21, 22):
            cell = main.cell(row, col)
            cell.fill = PatternFill("solid", fgColor=HEADER_RED if row == 8 else RED)
            if row == 8:
                cell.font = Font(name="맑은 고딕", size=9, bold=True, color=NAVY)
        if row > 8:
            main.row_dimensions[row].height = 32
            main.cell(row, 3).alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    book.save(path)
    _set_cached_values(path, cache)
    verify(path, expected, cache, kis_multiples=kis_multiples)


def verify(path, expected, cache, *, kis_multiples=None):
    book = load_workbook(path, data_only=True)
    main = book[MAIN]
    if main.freeze_panes != "D9" or main.max_row != 8 + len(expected):
        raise ValueError("보고서 행 수·틀 고정 대사 실패")
    found = set()

    def same(left, right):
        if isinstance(right, (int, float)):
            return isinstance(left, (int, float)) and isclose(left, right, abs_tol=1e-10)
        return left == right

    for row in range(9, main.max_row + 1):
        symbol = main.cell(row, 4).value
        if symbol in found or symbol not in expected:
            raise ValueError("보고서 종목 연결 대사 실패")
        found.add(symbol)
        rank, close, previous, volume, cap, bps = expected[symbol]
        measured = [main.cell(row, c).value for c in (1, 8, 9, 14, 15, 31)]
        correct = [rank, present(close), present(previous), present(volume), present(scaled(cap, 1e8)), present(bps)]
        if not all(same(a, b) for a, b in zip(measured, correct)):
            raise ValueError("보고서 가격·BPS 연결 대사 실패")
    if not all(same(main[address].value, value) for address, value in cache.items()):
        raise ValueError("보고서 밸류에이션 수식 대사 실패")
    if kis_multiples is not None:
        audit_rows = {row[0]: row[21:23] for row in book[PRICES].iter_rows(min_row=7, values_only=True)}
        if set(audit_rows) != found:
            raise ValueError("KIS 참고 배수 종목 대사 실패")
        for symbol, measured in audit_rows.items():
            correct = [present(value) for value in kis_multiples.get(symbol, (None, None))]
            if not all(same(left, right) for left, right in zip(measured, correct)):
                raise ValueError("KIS 참고 배수 저장값 대사 실패")
