import json
import threading
from datetime import date
from unittest.mock import Mock

import pytest
from openpyxl import Workbook, load_workbook

from valuation.api import DataError
from valuation.consensus import fetch_consensus, read_trend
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


def test_fetch_consensus_concurrent_preserves_order_and_aborts_on_restriction(monkeypatch):
    import valuation.consensus as consensus_mod

    def make_annual_html(code):
        annual_data = {
            "header": [
                {"YYMM": "2025/12", "EP_CHK": " ", "CD": "VAL3"},
                {"YYMM": "2026/12", "EP_CHK": "E", "CD": "VAL4"},
                {"YYMM": "2027/12", "EP_CHK": "E", "CD": "VAL5"},
            ],
            "data": [
                {"AC_CODE": "121450", "LVL": 1, "NAME": "영업이익", "VAL3": "100", "VAL4": "120", "VAL5": "140"},
                {"AC_CODE": "121450", "LVL": 2, "NAME": " 전년동기대비", "VAL4": "20", "VAL5": "16.67"},
                {"AC_CODE": "122700", "LVL": 1, "NAME": "당기순이익", "VAL3": "80", "VAL4": "96", "VAL5": "112"},
                {"AC_CODE": "122700", "LVL": 2, "NAME": " 전년동기대비", "VAL4": "20", "VAL5": "16.67"},
                {"AC_CODE": "122710", "LVL": 1, "NAME": "당기순이익(지배)", "VAL3": "80", "VAL4": "96", "VAL5": "112"},
            ],
        }
        return (
            f"consensus.init({{cmp_cd: '{code}', consol_typ:'C', perforTrend: "
            + json.dumps(annual_data) + "});\n" + html(dataset())
        )

    roe_payload = {
        "dataset": {
            "header": [
                {"YYMM": "2025/12", "EP_CHK": " ", "CD": "VAL3", "CONSOL_TYPE": "연결"},
                {"YYMM": "2026/12", "EP_CHK": "E", "CD": "VAL4", "CONSOL_TYPE": "연결"},
            ],
            "data": [{"NAME": "ROE", "VAL3": "10.0", "VAL4": "12.5"}],
        }
    }

    codes = ["005930", "000660", "035420", "005380", "051910", "006400"]
    seen_sessions = set()
    lock = threading.Lock()

    def fake_get(session, url, headers=None):
        with lock:
            seen_sessions.add(id(session))
        code = url.split("cmp_cd=")[1][:6]
        resp = Mock()
        if "getSnpFinancial" in url:
            resp.json.return_value = roe_payload
        else:
            resp.text = make_annual_html(code)
        return resp

    monkeypatch.setattr(consensus_mod, "_get", fake_get)
    result = fetch_consensus(
        codes, date(2026, 12, 14), trend_codes=("005930", "035420"), max_workers=4, min_interval=0
    )
    assert list(result) == codes
    assert result["005930"]["years"][2026]["roe"] == pytest.approx(0.125)
    assert "trend" in result["005930"] and "trend" in result["035420"]
    assert "trend" not in result["000660"]
    assert len(seen_sessions) >= 1

    # Restriction (429) triggers early abort
    many_codes = [f"0000{i:02d}" for i in range(12)]
    call_count = 0

    def failing_get(session, url, headers=None):
        nonlocal call_count
        with lock:
            call_count += 1
        if "000000" in url:
            raise DataError("FnGuide access restricted: HTTP 429")
        resp = Mock()
        resp.text = make_annual_html(url.split("cmp_cd=")[1][:6])
        resp.json.return_value = roe_payload
        return resp

    monkeypatch.setattr(consensus_mod, "_get", failing_get)
    with pytest.raises(DataError, match="429"):
        fetch_consensus(many_codes, date(2026, 12, 14), max_workers=2, min_interval=0.05)
    assert call_count < len(many_codes) * 2

    # Pre-set cancel_event makes zero requests
    call_count = 0
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(DataError, match="cancelled"):
        fetch_consensus(codes, date(2026, 12, 14), max_workers=2, min_interval=0, cancel_event=cancel)
    assert call_count == 0
