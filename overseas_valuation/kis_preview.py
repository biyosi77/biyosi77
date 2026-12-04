"""Manual US and Japan closing-price preview using only the KIS daily API."""

import json
import os
from collections import Counter
from datetime import date, datetime
from math import isclose
from pathlib import Path
from time import sleep

import requests

from valuation.api import KIS, DataError as KisError, MarketData

from .data import KST, DataError, ReportData, number, positive, sessions
from .report import build
from .run import log, manifest, report_cutoff

DAILY_PATH = "/uapi/overseas-price/v1/quotations/dailyprice"
DAILY_TR = "HHDFS76240000"
DETAIL_PATH = "/uapi/overseas-price/v1/quotations/price-detail"
DETAIL_TR = "HHDFS76200200"
KIS_DOCS = "https://github.com/koreainvestment/open-trading-api/tree/main/examples_llm/overseas_stock/dailyprice"
VENUES = {("USA", "NASDAQ"): "NAS", ("USA", "NYSE"): "NYS", ("JPN", "TOKYO"): "TSE"}
SAMPLE = {"AAPL", "NVDA", "IBM", "6857.T", "6501.T", "8035.T"}


class KisPreviewSession(requests.Session):
    def __init__(self):
        super().__init__()
        self.calls = Counter()

    def request(self, method, url, **kwargs):
        permitted = {
            ("POST", KIS + "/oauth2/tokenP"): "token",
            ("GET", KIS + DAILY_PATH): "daily",
            ("GET", KIS + DETAIL_PATH): "detail",
        }
        endpoint = permitted.get((method, url))
        if endpoint is None:
            raise DataError("시세 테스트에서 허용되지 않은 연결입니다")
        self.calls[endpoint] += 1
        return super().request(method, url, **kwargs, allow_redirects=False)


def select_stocks(stocks, scope):
    if scope not in {"sample", "us_japan"}:
        raise DataError("지원하지 않는 미국·일본 테스트 범위입니다")
    selected = [stock for stock in stocks if (stock.nation, stock.exchange) in VENUES
                and (scope == "us_japan" or stock.symbol in SAMPLE)]
    if scope == "sample" and {stock.symbol for stock in selected} != SAMPLE:
        raise DataError("미국·일본 테스트 종목과 승인 목록이 일치하지 않습니다")
    return selected


def quote_parameters(stock):
    exchange = VENUES[stock.nation, stock.exchange]
    symbol = stock.symbol.removesuffix(".T") if exchange == "TSE" else stock.symbol
    return {"AUTH": "", "EXCD": exchange, "SYMB": symbol}


def daily_report_data(client, stock, days):
    params = quote_parameters(stock)
    day, previous_day = days
    close_date, prior_date = (value.strftime("%Y%m%d") for value in days)
    payload = client.kis(DAILY_PATH, DAILY_TR, {
        **params, "GUBN": "0",
        "BYMD": close_date, "MODP": "0",
    })
    rows = payload.get("output2")
    if not isinstance(rows, list):
        raise DataError("KIS 해외 일봉의 응답 형식이 일치하지 않습니다")
    current, previous = ({}, {})
    matched = Counter()
    for row in rows:
        if not isinstance(row, dict):
            continue
        stamp = row.get("xymd")
        if stamp == close_date:
            current = row
            matched["current"] += 1
        elif stamp == prior_date:
            previous = row
            matched["previous"] += 1
    close = number(current.get("clos")) if matched["current"] == 1 else None
    old_close = number(previous.get("clos")) if matched["previous"] == 1 else None
    volume = number(current.get("tvol")) if positive(close) else None
    return ReportData(
        day, previous_day,
        close=close if positive(close) else None,
        previous=old_close if positive(old_close) else None,
        volume=int(volume) if volume is not None and volume >= 0 and volume.is_integer() else None,
        checked=datetime.now(KST).isoformat(timespec="seconds"),
        price_source=f"KIS 해외주식 기간별시세 {params['EXCD']}/{params['SYMB']} (MODP=0) {KIS_DOCS}",
    )


def basic_multiples(client, stock, close):
    snapshot = client.kis(DETAIL_PATH, DETAIL_TR, quote_parameters(stock)).get("output")
    if not isinstance(snapshot, dict) or snapshot.get("curr") != stock.currency:
        return None, None
    last = number(snapshot.get("last"))
    same_price = last is not None and isclose(close, last, abs_tol=1e-8)
    pe = reference_ratio(close, same_price, number(snapshot.get("perx")), number(snapshot.get("epsx")))
    pb = reference_ratio(close, same_price, number(snapshot.get("pbrx")), number(snapshot.get("bpsx")))
    return pe, pb


def reference_ratio(close, same_price, ratio, per_share):
    if per_share is not None and per_share <= 0:
        return None
    if same_price and positive(ratio):
        return ratio
    if positive(per_share):
        result = close / per_share
        return number(result)
    return None


def run():
    output = Path(os.getenv("OUTPUT_DIR", "overseas-kis-preview"))
    output.mkdir(parents=True, exist_ok=True)
    now = datetime.now(KST)
    raw_day = os.getenv("REPORT_DATE") or now.date().isoformat()
    scope = os.getenv("KIS_PREVIEW_SCOPE", "sample")
    state = {"report_date": raw_day, "status": "started", "scope": scope, "source": "KIS",
             "dry_run": True, "fmp_requests": 0, "telegram_sent": False}
    with KisPreviewSession() as http:
        try:
            cutoff = report_cutoff(date.fromisoformat(raw_day))
            if cutoff > now:
                raise DataError("시세 기준시각 16:25 KST 전")
            stocks, mapping = manifest()
            stocks = select_stocks(stocks, scope)
            symbols = {stock.symbol for stock in stocks}
            mapping = [row for row in mapping if row[1] in symbols]
            days = {nation: sessions(nation, cutoff) for nation in sorted({s.nation for s in stocks})}
            state["local_sessions"] = {nation: day.isoformat() for nation, (day, _) in days.items()}
            state["rows"] = len(stocks)
            client = MarketData(session=http, require_krx_key=False)
            # The detail endpoint is a current snapshot, not a point-in-time history.
            use_snapshot = cutoff.date() == now.date()
            confirmed = Counter()
            data = {}
            multiples = {}
            for stock in stocks:
                if data:
                    sleep(0.35)
                item = daily_report_data(client, stock, days[stock.nation])
                data[stock.symbol] = item
                if item.close is not None:
                    confirmed[stock.nation] += 1
                    if use_snapshot:
                        sleep(0.35)
                        multiples[stock.symbol] = basic_multiples(client, stock, item.close)
            state.update(confirmed_closes=sum(confirmed.values()),
                         confirmed_by_market={market: confirmed[market] for market in days},
                         missing_volumes=sum(item.volume is None for item in data.values()),
                         basic_per=sum(pe is not None for pe, _ in multiples.values()),
                         basic_pbr=sum(pb is not None for _, pb in multiples.values()))
            if not all(confirmed[market] for market in days):
                raise DataError("미국 또는 일본 시장에서 검증된 종가가 없습니다")
            report_output = Path(os.getenv("REPORT_OUTPUT_DIR") or output)
            report_output.mkdir(parents=True, exist_ok=True)
            file = report_output / f"overseas_kis_test_{cutoff:%Y%m%d}.xlsx"
            build(file, stocks, mapping, data, cutoff, kis_multiples=multiples)
            state["status"] = "test_workbook_verified"
        except (DataError, KisError, ValueError, OSError) as exc:
            reason = str(exc) if isinstance(exc, (DataError, KisError)) else type(exc).__name__
            state.update(status="failed", reason=reason)
            raise SystemExit(reason) from None
        finally:
            state.update(kis_token_requests=http.calls["token"], kis_daily_requests=http.calls["daily"],
                         kis_detail_requests=http.calls["detail"])
            log(output / "run.json", state)
            print(json.dumps(state, ensure_ascii=False))


if __name__ == "__main__":
    run()
