import json
from datetime import date

import pytest
from openpyxl import load_workbook

from valuation.api import Quote
from valuation.consensus import parse_annual_page
from valuation.consensus_trend import METRICS, Trend
from valuation.expanded import REFERENCE, build_expanded, yoy_delta
from valuation.run import verify_close_file
from valuation.workbook import FIRST, MAIN, RAW, build, records
from valuation.returns import load_snapshot, DATES, PAIRS, price_return


def test_fnguide_uses_the_annual_table_and_keeps_total_net_separate():
    data = {
        "header": [
            {"YYMM": None, "EP_CHK": None, "CD": "VAL1"},
            {"YYMM": "2025/12", "EP_CHK": " ", "CD": "VAL3"},
            {"YYMM": "2026/12", "EP_CHK": "E", "CD": "VAL4"},
        ],
        "data": [
            {"AC_CODE": "121450", "LVL": 1, "NAME": "영업이익", "VAL3": "121.01", "VAL4": "307.30"},
            {"AC_CODE": "121450", "LVL": 2, "NAME": " 전년동기대비", "VAL4": "153.95"},
            {"AC_CODE": "121450", "LVL": 2, "NAME": " 컨센서스대비", "VAL4": None},
            {"AC_CODE": "122700", "LVL": 1, "NAME": "당기순이익", "VAL3": "154.52", "VAL4": "292.76"},
            {"AC_CODE": "122700", "LVL": 2, "NAME": " 전년동기대비", "VAL4": "89.46"},
            {"AC_CODE": "122710", "LVL": 1, "NAME": "당기순이익(지배)", "VAL3": "154.52", "VAL4": "292.80"},
        ],
    }
    page = "consensus.init({cmp_cd: '420770', consol_typ:'C', perforTrend: " + json.dumps(data) + "});"
    years, basis = parse_annual_page(page, "420770")
    assert basis == "C"
    assert years[2025]["period"] == "2025.12(A)"
    assert years[2026]["net"] == 292.8
    assert years[2026]["net_total"] == 292.76
    assert years[2026]["net_total_yoy"] == pytest.approx(0.8946)
    assert years[2026]["op_yoy"] == pytest.approx(1.5395)
    with pytest.raises(ValueError, match="identity"):
        parse_annual_page(page, "005930")


@pytest.mark.parametrize("template", [REFERENCE, REFERENCE.parent / "valuation_universe_149.xlsx"])
def test_all_yoy_formula_references_follow_stock_code_after_per_sort(tmp_path, template):
    with template.open("rb") as source:
        original = load_workbook(source, read_only=True, data_only=True)
        codes = [row[1] for row in original.worksheets[1].iter_rows(min_row=FIRST, values_only=True)]
        original.close()
    quotes = {code: Quote(1000 + i, 1000000, "test", "test", "test", volume=i,
                          volume_source=f"KIS {code}", volume_basis=f"basis {code}",
                          volume_checked_at="checked", volume_evidence=f"evidence {code}")
              for i, code in enumerate(codes)}
    consensus = {}
    for i, code in enumerate(codes):
        years = {}
        for year in range(2025, 2029):
            net = 100 + i * (year - 2024)
            years[year] = {
                "basis": "연결" if i != 1 else "별도", "month": "12",
                "period": f"{year}.12({'A' if year == 2025 else 'E'})",
                "net": net, "op": net * 2,
                "net_total_yoy": 0.24,
                "op_yoy": None if i == 0 else 0.23,
            }
        consensus[code] = {"years": years, "source": "FnGuide", "checked": "KST", "reason": ""}

    path = tmp_path / "expanded.xlsx"
    include_trend = template == REFERENCE
    if include_trend:
        consensus[codes[0]].update(
            trend=Trend("2026-12", "연결", "2026-11-06", "2026-11-09T16:00:00+09:00", "FnGuide",
                        {name: (120, 100, 95, 85, 80) for name, _ in METRICS}),
            trend_reason="",
        )
        consensus[codes[2]]["trend_reason"] = "시계열 표 확인 실패"
    summary = build_expanded(template, path, date(2026, 11, 9), quotes, date(2026, 11, 6), quotes, consensus)
    assert summary["total_stocks"] == len(codes)
    formulas = load_workbook(path)
    values = load_workbook(path, data_only=True)
    main, _, audit = formulas.worksheets[:3]
    main_values, raw, audit_values = values.worksheets[:3]
    assert main.sheet_properties.tabColor.rgb == "FFFFFF00"
    assert main["C10"].value != codes[0]
    rows = {main.cell(row, 3).value: row for row in range(FIRST, main.max_row + 1)}
    if include_trend:
        assert summary["consensus_trend"] == {"selected": 2, "verified": 1}
        trend = values["컨센서스 시계열"]
        for code, label, metric in ((codes[0], "+20.00%", "영업이익"), (codes[2], "미확인", "미확인")):
            cell = main_values[f"AJ{rows[code]}"]
            assert cell.value == f"컨센서스 변화 {label}"
            sheet_name, target = cell.hyperlink.location.split("!")
            assert sheet_name == "'컨센서스 시계열'"
            assert cell.hyperlink.target is None
            detail_row = trend[target].row
            assert trend.cell(detail_row, 1).value == code
            assert trend.cell(detail_row, 7).value == metric
            if code == codes[0]:
                assert trend.cell(detail_row, 14).value == 20
        assert main_values[f"AJ{rows[codes[1]]}"].value is None
    for code, row in rows.items():
        raw_row = codes.index(code) + FIRST
        assert main_values.cell(row, 4).value == quotes[code].volume
        assert raw.cell(raw_row, 54).value == quotes[code].volume
        assert raw.cell(raw_row, 61).value == f"KIS {code}"
        assert raw.cell(raw_row, 65).value == f"evidence {code}"
    assert raw.tables["SourceTable"].ref == f"A9:BU{len(codes) + 9}"
    assert len(raw.tables["SourceTable"].tableColumns) == 73
    last_column = "AJ" if include_trend else "AI"
    assert main.tables["ValuationTable"].ref == f"A9:{last_column}{len(codes) + 9}"
    snapshot = load_snapshot()
    for code, row in rows.items():
        source_row = codes.index(code) + FIRST
        prices = [snapshot["days"][d][code]["close"] for d in DATES]
        expected_pairs = (
            ("BN", "BO", price_return(prices[0], prices[1])),
            ("BN", "BP", price_return(prices[0], prices[2])),
            ("BP", "I", price_return(prices[2], quotes[code].price)),
            ("BN", "I", price_return(prices[0], quotes[code].price)),
        )
        for offset, (start_col, end_col, expected_ret) in enumerate(expected_pairs):
            col = 30 + offset
            assert main_values.cell(row, col).value == pytest.approx(expected_ret)
            assert f"원자료!{start_col}{source_row}" in main.cell(row, col).value
            assert f"원자료!{end_col}{source_row}" in main.cell(row, col).value
        assert main_values[f"AH{row}"].value == pytest.approx(
            (main_values[f"S{row}"].value - main_values[f"R{row}"].value) * 100
        )
        assert main_values[f"AI{row}"].value == pytest.approx(
            (main_values[f"M{row}"].value - main_values[f"L{row}"].value) * 100
        )
    assert audit.max_row == 6 + len(codes) * 6
    assert all(area.max_row == len(codes) + 9 for group in main.conditional_formatting
               for area in group.sqref.ranges)
    for cells in audit.iter_rows(min_row=7, values_only=False):
        code, key, year = cells[0].value, cells[2].value, int(cells[3].value[:4])
        offset = year - 2026
        col = (12 if key == "순이익" else 18) + offset
        main_cell = main.cell(rows[code], col)
        assert cells[10].value == f"='{main.title}'!{main_cell.coordinate}"
        actual = audit_values[cells[10].coordinate].value
        assert actual == pytest.approx(main_values[main_cell.coordinate].value)
        source_row = codes.index(code) + FIRST
        prev_col = (29 if key == "순이익" else 30) + 2 * offset
        previous = raw.cell(source_row, prev_col)
        current = raw.cell(source_row, prev_col + 2)
        assert audit_values[cells[11].coordinate].value == pytest.approx(current.value / previous.value - 1)
        site_used = (key == "순이익" and code == codes[1]) or (key == "영업이익" and code != codes[0])
        if site_used:
            site = raw.cell(source_row, (55 if key == "순이익" else 58) + offset)
            assert main_cell.value == f"=원자료!{site.coordinate}"
            assert actual == pytest.approx(site.value)
        else:
            assert f"원자료!{current.coordinate}/원자료!{previous.coordinate}-1" in main_cell.value
            assert actual == pytest.approx(current.value / previous.value - 1)


def test_build_expanded_handles_partial_missing_price_and_records_volume_failure_evidence(tmp_path):
    template = REFERENCE.parent / "valuation_universe_149.xlsx"
    _, rows = records(template)
    codes = list(rows)
    day, prev_day = date(2026, 12, 14), date(2026, 12, 11)
    quotes = {
        code: Quote(
            1000 + i, 1_000_000, "KIS KRX(J) 15:30 분봉; KIS 상장주식수",
            "15:30 KST 정규장 종가", "2026-12-14T20:00:00+09:00", trade_date=day.isoformat(),
            volume=10_000 + i, volume_source="KIS KRX(J) inquire-time-itemconclusion output2.acml_vol",
            volume_basis="2026-12-14 15:30:19 KST 종가 체결",
            volume_checked_at="2026-12-14T20:00:00+09:00",
            volume_evidence=f"직전 152900 누적 {9000 + i} + 15:30 분봉 체결량 1000 = 마감 누적 {10_000 + i}",
        )
        for i, code in enumerate(codes)
    }
    quotes["172670"] = Quote(
        None, None, "KIS KRX(J) 15:30 분봉; KIS 상장주식수",
        "", "2026-12-14T20:00:00+09:00", "15:30 KRX 정규장 분봉 미확인", day.isoformat(),
    )
    volume_reason = "종가 누적 거래량 증분과 15:30 분봉 체결량 불일치"
    volume_evidence = "직전 151959 누적 100 → 마감 153005 누적 250 (증분 150 != 15:30 분봉 체결량 120, 15:30 체결 1건)"
    quotes["327260"] = Quote(
        30500, 17_987_408, "KIS KRX(J) 15:30 분봉; KIS 상장주식수",
        "15:30 KST 정규장 종가", "2026-12-14T20:00:00+09:00", trade_date=day.isoformat(),
        volume=None, volume_source="KIS KRX(J) inquire-time-itemconclusion output2.acml_vol",
        volume_basis="", volume_checked_at="2026-12-14T20:00:00+09:00",
        volume_reason=volume_reason, volume_evidence=volume_evidence,
    )
    previous = {
        code: Quote(1000 + i, 1_000_000, "KRX stk_bydd_trd", "15:30 KST 정규장 종가",
                    "2026-12-14T20:00:00+09:00", trade_date=prev_day.isoformat())
        for i, code in enumerate(codes)
    }
    consensus = {
        code: {
            "years": {
                year: {
                    "basis": "연결", "month": "12",
                    "period": f"{year}.12({'A' if year == 2025 else 'E'})",
                    "net": 100 + i * (year - 2024), "op": (100 + i * (year - 2024)) * 2,
                    "net_total_yoy": 0.2, "op_yoy": 0.2, "roe": 0.1,
                }
                for year in range(2025, 2029)
            },
            "source": "FnGuide", "checked": "2026-12-14T20:05:00+09:00", "reason": "",
        }
        for i, code in enumerate(codes)
    }
    baseline = tmp_path / "baseline.xlsx"
    out = tmp_path / "valuation_20261214_close.xlsx"
    build(template, baseline, day, "close", quotes)
    summary = build_expanded(baseline, out, day, quotes, prev_day, previous, consensus)
    verify_close_file(out, rows, quotes, day)

    assert summary["successful_prices"] == len(codes) - 1
    assert summary["missing"] == ["172670"]
    assert summary["missing_volume"] == ["327260", "172670"]
    assert summary["volume_verification"]["missing_evidence"] == {"327260": volume_evidence}

    values = load_workbook(out, data_only=True)
    try:
        main_sheet, raw_sheet = values[MAIN], values[RAW]
        main_rows = {str(main_sheet.cell(r, 3).value): r for r in range(FIRST, main_sheet.max_row + 1)}
        missing_row = main_rows["172670"]
        assert main_sheet[f"A{missing_row}"].value == "미산출"
        assert main_sheet[f"E{missing_row}"].value == "미확인"
        assert main_sheet[f"G{missing_row}"].value == "미확인"
        assert main_sheet[f"H{missing_row}"].value == "미확인"

        vol_fail_row = main_rows["327260"]
        assert main_sheet[f"D{vol_fail_row}"].value == "미확인"
        assert raw_sheet.cell(rows["327260"], 64).value == volume_reason
        assert raw_sheet.cell(rows["327260"], 65).value == volume_evidence
    finally:
        values.close()


def test_build_expanded_direct_template_and_public_output(tmp_path):
    template = REFERENCE.parent / "valuation_universe_149.xlsx"
    _, rows = records(template)
    codes = list(rows)
    day, prev_day = date(2026, 12, 14), date(2026, 12, 11)
    quotes = {
        code: Quote(
            1000 + i, 1_000_000, "KIS KRX(J) 15:30 분봉; KIS 상장주식수",
            "15:30 KST 정규장 종가", "2026-12-14T20:00:00+09:00", trade_date=day.isoformat(),
            volume=10_000 + i, volume_source="KIS KRX(J) inquire-time-itemconclusion output2.acml_vol",
            volume_basis="2026-12-14 15:30:19 KST 종가 체결",
            volume_checked_at="2026-12-14T20:00:00+09:00",
            volume_evidence=f"evidence {code}",
        )
        for i, code in enumerate(codes)
    }
    previous = {
        code: Quote(1000 + i, 1_000_000, "KRX stk_bydd_trd", "15:30 KST 정규장 종가",
                    "2026-12-14T20:00:00+09:00", trade_date=prev_day.isoformat())
        for i, code in enumerate(codes)
    }
    consensus = {
        code: {
            "years": {
                year: {
                    "basis": "연결", "month": "12",
                    "period": f"{year}.12({'A' if year == 2025 else 'E'})",
                    "net": 100 + i * (year - 2024), "op": (100 + i * (year - 2024)) * 2,
                    "net_total_yoy": 0.2, "op_yoy": 0.2, "roe": 0.1,
                }
                for year in range(2025, 2029)
            },
            "source": "FnGuide", "checked": "2026-12-14T20:05:00+09:00", "reason": "",
        }
        for i, code in enumerate(codes)
    }
    consensus[codes[0]].update(
        trend=Trend("2026-12", "연결", "2026-12-11", "2026-12-14T20:05:00+09:00", "FnGuide",
                    {name: (120, 100, 95, 85, 80) for name, _ in METRICS}),
        trend_reason="",
    )

    private_out = tmp_path / "private" / "valuation_20261214_close.xlsx"
    public_out = tmp_path / "public" / "valuation_20261214_close.xlsx"
    summary = build_expanded(
        template, private_out, day, quotes, prev_day, previous, consensus,
        public_output=public_out,
    )
    assert summary["total_stocks"] == 149
    verify_close_file(private_out, rows, quotes, day)
    verify_close_file(public_out, rows, quotes, day)

    priv_wb = load_workbook(private_out, data_only=True)
    pub_wb = load_workbook(public_out, data_only=True)
    try:
        assert "컨센서스 시계열" in priv_wb.sheetnames
        assert priv_wb[MAIN].tables["ValuationTable"].ref == f"A9:AJ{len(codes) + 9}"
        assert "컨센서스 시계열" not in pub_wb.sheetnames
        assert pub_wb[MAIN].tables["ValuationTable"].ref == f"A9:AI{len(codes) + 9}"
    finally:
        priv_wb.close()
        pub_wb.close()


def test_expanded_explicit_schema_formulas_and_conditional_formatting(tmp_path):
    template = REFERENCE.parent / "valuation_universe_149.xlsx"
    _, rows = records(template)
    codes = list(rows)
    day, prev_day = date(2026, 12, 14), date(2026, 12, 11)
    quotes = {
        code: Quote(
            1000 + i, 1_000_000, "KIS KRX(J) 15:30 분봉; KIS 상장주식수",
            "15:30 KST 정규장 종가", "2026-12-14T20:00:00+09:00", trade_date=day.isoformat(),
            volume=10_000 + i, volume_source="KIS KRX(J) inquire-time-itemconclusion output2.acml_vol",
            volume_basis="2026-12-14 15:30:19 KST 종가 체결",
            volume_checked_at="2026-12-14T20:00:00+09:00", volume_evidence="ok",
        )
        for i, code in enumerate(codes)
    }
    previous = {
        code: Quote(1000 + i, 1_000_000, "KRX stk_bydd_trd", "15:30 KST 정규장 종가",
                    "2026-12-14T20:00:00+09:00", trade_date=prev_day.isoformat())
        for i, code in enumerate(codes)
    }
    consensus = {
        code: {
            "years": {
                year: {
                    "basis": "연결", "month": "12",
                    "period": f"{year}.12({'A' if year == 2025 else 'E'})",
                    "net": 100 + i * (year - 2024), "op": (100 + i * (year - 2024)) * 2,
                    "net_total_yoy": 0.2, "op_yoy": 0.2, "roe": 0.1,
                }
                for year in range(2025, 2029)
            },
            "source": "FnGuide", "checked": "2026-12-14T20:05:00+09:00", "reason": "",
        }
        for i, code in enumerate(codes)
    }
    consensus[codes[0]].update(
        trend=Trend("2026-12", "연결", "2026-12-11", "2026-12-14T20:05:00+09:00", "FnGuide",
                    {name: (120, 100, 95, 85, 80) for name, _ in METRICS}),
        trend_reason="",
    )

    out = tmp_path / "valuation_20261214_close.xlsx"
    build_expanded(template, out, day, quotes, prev_day, previous, consensus)

    wb = load_workbook(out, data_only=False)
    try:
        main = wb[MAIN]
        code10 = str(main["C10"].value)
        rr10 = rows[code10]
        assert main["D10"].value == f'=IF(ISNUMBER(원자료!BB{rr10}),원자료!BB{rr10},"미확인")'
        assert main["E10"].value == f'=IF(ISNUMBER(원자료!I{rr10}),원자료!I{rr10},"미확인")'
        assert main["F10"].value == f'=IF(ISNUMBER(원자료!AW{rr10}),원자료!AW{rr10},"미확인")'
        assert main["G10"].value == '=IF(AND(ISNUMBER(E10),ISNUMBER(F10),F10>0),E10/F10-1,"미확인")'
        assert main["H10"].value == f'=IF(AND(ISNUMBER(E10),ISNUMBER(원자료!J{rr10})),E10*원자료!J{rr10}/100000000,"미확인")'
        for income_col, multiple_col in (("I", "U"), ("J", "V"), ("K", "W"), ("O", "X"), ("P", "Y"), ("Q", "Z")):
            assert main[f"{multiple_col}10"].value == (
                f'=IF(AND(ISNUMBER(H10),ISNUMBER({income_col}10),{income_col}10>0),H10/{income_col}10,"미산출")'
            )

        cf_ranges = {str(area) for group in main.conditional_formatting for area in group.sqref.ranges}
        assert cf_ranges == {"G10:G158", "L10:N158", "R10:T158", "E10:AC158"}

        table = main.tables["ValuationTable"]
        assert table.ref == "A9:AJ158"
        assert len(table.tableColumns) == 36
        for idx, table_col in enumerate(table.tableColumns, 1):
            assert table_col.id == idx
            assert table_col.name == str(main.cell(9, idx).value)
        assert "(S10-R10)*100" in main["AH10"].value
        assert "(M10-L10)*100" in main["AI10"].value
        trend_row = next(r for r in range(FIRST, main.max_row + 1) if str(main.cell(r, 3).value) == codes[0])
        assert main[f"AJ{trend_row}"].hyperlink is not None
        assert main["AF9"].value == "10/06→12/14\n종가 수익률"
        assert main["AG9"].value == "07/30→12/14\n종가 수익률"
    finally:
        wb.close()


def test_yoy_delta_calculations_and_status_preservation(tmp_path):
    assert yoy_delta(0.20, 0.35) == pytest.approx(15.0)
    assert yoy_delta("미확인", 0.35) == "미확인"
    assert yoy_delta(0.20, "") == "미확인"
    assert yoy_delta(None, 0.20) == "미확인"
    assert yoy_delta("흑자전환", 0.25) == "26E 흑자전환"
    assert yoy_delta(0.25, "적자전환") == "27E 적자전환"
    assert yoy_delta("적자지속", "흑자전환") == "26E 적자지속 / 27E 흑자전환"
    assert yoy_delta("손익분기", 0.1) == "26E 손익분기"
    for status in ("흑자전환", "적자전환", "적자지속", "손익분기"):
        res = yoy_delta(status, 0.1)
        assert isinstance(res, str) and res != 1

    template = REFERENCE.parent / "valuation_universe_149.xlsx"
    _, rows = records(template)
    codes = list(rows)
    day, prev_day = date(2026, 12, 14), date(2026, 12, 11)
    quotes = {
        code: Quote(
            1000 + i, 1_000_000, "KIS KRX(J) 15:30 분봉; KIS 상장주식수",
            "15:30 KST 정규장 종가", "2026-12-14T20:00:00+09:00", trade_date=day.isoformat(),
            volume=10_000 + i, volume_source="KIS KRX(J) inquire-time-itemconclusion output2.acml_vol",
            volume_basis="2026-12-14 15:30:19 KST 종가 체결",
            volume_checked_at="2026-12-14T20:00:00+09:00", volume_evidence="ok",
        )
        for i, code in enumerate(codes)
    }
    previous = {
        code: Quote(1000 + i, 1_000_000, "KRX stk_bydd_trd", "15:30 KST 정규장 종가",
                    "2026-12-14T20:00:00+09:00", trade_date=prev_day.isoformat())
        for i, code in enumerate(codes)
    }
    consensus = {
        code: {
            "years": {
                y: {
                    "basis": "연결", "month": "12",
                    "period": f"{y}.12({'A' if y == 2025 else 'E'})",
                    "net": 100.0, "op": 200.0,
                    "net_total_yoy": 0.20 if y == 2026 else 0.35,
                    "op_yoy": 0.20 if y == 2026 else 0.35,
                    "roe": 0.1,
                }
                for y in range(2025, 2029)
            },
            "source": "FnGuide", "checked": "2026-12-14T20:05:00+09:00", "reason": "",
        }
        for code in codes
    }
    # Inject special status / missing cases
    c_turn, c_both, c_miss = codes[0], codes[1], codes[2]
    consensus[c_turn]["years"][2026].update({"op": 10.0, "op_yoy": "흑자전환", "net": -5.0})
    consensus[c_turn]["years"][2027].update({"op": 12.5, "op_yoy": 0.25, "net": 10.0})
    consensus[c_both]["years"][2026].update({"op": -20.0, "op_yoy": "적자지속"})
    consensus[c_both]["years"][2027].update({"op": 30.0, "op_yoy": "흑자전환"})
    consensus[c_miss]["years"][2026].update({"op": None, "op_yoy": None})

    out = tmp_path / "yoy_delta.xlsx"
    build_expanded(template, out, day, quotes, prev_day, previous, consensus)
    wb = load_workbook(out, data_only=True)
    try:
        main = wb[MAIN]
        main_rows = {str(main.cell(r, 3).value): r for r in range(FIRST, main.max_row + 1)}
        assert main[f"AH{main_rows[c_turn]}"].value == "26E 흑자전환"
        assert main[f"AI{main_rows[c_turn]}"].value == "26E 적자전환 / 27E 흑자전환"
        assert main[f"AH{main_rows[c_both]}"].value == "26E 적자지속 / 27E 흑자전환"
        assert main[f"AH{main_rows[c_miss]}"].value == "미확인"
        assert main[f"AH{main_rows[codes[3]]}"].value == pytest.approx(15.0)
        assert main[f"AI{main_rows[codes[3]]}"].value == pytest.approx(0.0)
    finally:
        wb.close()
