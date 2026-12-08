import json
from unittest.mock import Mock

import pytest
from openpyxl import Workbook, load_workbook

from valuation.consensus import read_trend
from valuation.consensus_trend import METRICS, WINDOWS, add_sheet, metric_change, selected_codes, sheet_rows


SOURCE = "https://wcomp.fnguide.com/CompanyInfo/Consensus?cmp_cd=005930"
CHECKED = "2026-12-08T14:00:00+09:00"


def dataset():
    return {
        "header": [{"ID": "ACC_NM", "NM": "2026/12/07"}, {"ID": "VAL1", "NM": "당기순이익"},
                   *[{"ID": f"VAL{i}", "NM": window} for i, window in enumerate(WINDOWS, 2)]],
        "data": [{"ACC_NM": label, "VAL1": "120.25", "VAL2": "100.10", "VAL3": "0",
                  "VAL4": "-", "VAL5": "80"} for label, _ in METRICS],
    }


def html(table):
    return ('\ntrendYYMM: [{"YYMM":"202612"},{"YYMM":"202712"}],\n'
            + "cnsTrend: " + json.dumps(table, ensure_ascii=False))


def test_embedded_trend_needs_no_extra_request_and_saves_source_dates(tmp_path):
    session = Mock()
    trend = read_trend(session, html(dataset()), "005930", "C", "202612", CHECKED, SOURCE)
    session.get.assert_not_called()
    book = Workbook()
    rows = sheet_rows({"005930": {"trend": trend}})
    add_sheet(book, rows)
    book.save(tmp_path / "preview.xlsx")
    with (tmp_path / "preview.xlsx").open("rb") as handle:
        book = load_workbook(handle, data_only=True)
        sheet = book["컨센서스 시계열"]
        assert sheet["E5"].value == "2026-12-07"
        assert sheet["F5"].value == CHECKED
        assert sheet["I5"].value == 120.25
        assert sheet["N5"].value == pytest.approx(20.15)
        assert [cell.value for cell in sheet["Q4":"T4"][0]] == [
            "3개월전 변화율", "1개월전 변화율", "6개월전 변화율", "1년전 변화율",
        ]
        assert sheet["Q5"].value == "미확인"
        assert sheet["R5"].value == pytest.approx(120.25 / 100.10 - 1)
        assert sheet["S5"].value == "미확인"
        assert sheet["T5"].value == pytest.approx(120.25 / 80 - 1)
        assert sheet["U5"].value == pytest.approx(40.25)
        assert sheet["V5"].value == SOURCE
        assert sheet.freeze_panes == "J5"
        assert sheet.sheet_properties.tabColor.rgb == "FF92D050"
        assert all(cell.number_format == "0.00%" for cell in sheet["Q5":"T5"][0])
        assert all(sheet[address].fill.fgColor.rgb == "FFFFF2CC" for address in ("I4", "I5", "R4", "R5"))


def test_requested_fiscal_period_uses_explicit_screen_parameters(monkeypatch):
    monkeypatch.setattr("valuation.consensus.time.sleep", lambda _: None)
    session = Mock()
    result = dataset()
    result["data"][1]["VAL1"] = "210"
    session.get.return_value.status_code = 200
    session.get.return_value.json.return_value = {"dataset": result}
    trend = read_trend(session, html(dataset()), "005930", "C", "202712", CHECKED, SOURCE)
    assert "select_gsym=202712" in session.get.call_args.args[0]
    assert "freq_typ=Y" in session.get.call_args.args[0]
    assert session.get.call_args.kwargs["headers"]["Referer"] == SOURCE
    assert trend.period == "2027-12"
    assert trend.values["영업이익"][0] == 210
    with pytest.raises(ValueError, match="결산기"):
        read_trend(session, html(dataset()), "005930", "C", "202812", CHECKED, SOURCE)
    session.get.assert_called_once()


def test_missing_or_nonpositive_baselines_keep_percent_empty():
    assert metric_change(17, 0) == (17, None)
    assert metric_change(17, -5) == (22, None)
    assert metric_change(None, 9) == (None, None)
    assert selected_codes("005930, 005930 000660", {"005930", "000660"}) == ("005930", "000660")
    assert selected_codes(" all ", {"005930": {}, "000660": {}}) == ("005930", "000660")
    with pytest.raises(ValueError, match="종목코드"):
        selected_codes("999999", {"005930"})
