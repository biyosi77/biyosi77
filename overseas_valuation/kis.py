"""Read date-checked US and Japan regular-session data from KIS."""

from collections import Counter
from datetime import datetime
from math import isclose
from time import sleep

import requests

from valuation.api import KIS, DataError as KisError, MarketData

from .data import KST, DataError, ReportData, number, positive

DAILY_PATH = "/uapi/overseas-price/v1/quotations/dailyprice"
DAILY_TR = "HHDFS76240000"
DETAIL_PATH = "/uapi/overseas-price/v1/quotations/price-detail"
DETAIL_TR = "HHDFS76200200"
KIS_DOCS = "https://github.com/koreainvestment/open-trading-api/tree/main/examples_llm/overseas_stock/dailyprice"
KIS_DETAIL_DOCS = "https://github.com/koreainvestment/open-trading-api/tree/main/examples_llm/overseas_stock/price_detail"
VENUES = {("USA", "NASDAQ"): "NAS", ("USA", "NYSE"): "NYS", ("JPN", "TOKYO"): "TSE"}
SAMPLE = {"AAPL", "NVDA", "IBM", "6857.T", "6501.T", "8035.T"}
EXCLUDED_SYMBOLS = frozenset({"BRKRP"})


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
                and stock.symbol not in EXCLUDED_SYMBOLS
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


def basic_multiples(snapshot, close):
    last = number(snapshot.get("last"))
    same_price = last is not None and isclose(close, last, abs_tol=1e-8)
    pe = reference_ratio(close, same_price, number(snapshot.get("perx")), number(snapshot.get("epsx")))
    pb = reference_ratio(close, same_price, number(snapshot.get("pbrx")), number(snapshot.get("bpsx")))
    return pe, pb


def apply_snapshot(client, stock, item):
    snapshot = client.kis(DETAIL_PATH, DETAIL_TR, quote_parameters(stock)).get("output")
    if not isinstance(snapshot, dict) or snapshot.get("curr") != stock.currency:
        return None, None
    shares = number(snapshot.get("shar"))
    if stock.whole_company and stock.comparable_share and positive(shares) and shares.is_integer():
        item.cap = number(item.close * shares)
        item.cap_source = f"KIS 상장주식수(shar) × 현지 정규장 종가 {KIS_DETAIL_DOCS}"
    return basic_multiples(snapshot, item.close)


def reference_ratio(close, same_price, ratio, per_share):
    if per_share is not None and per_share <= 0:
        return None
    if same_price and positive(ratio):
        return ratio
    if positive(per_share):
        result = close / per_share
        return number(result)
    return None


def collect_prices(stocks, days, use_snapshot, state):
    confirmed = Counter()
    data, multiples = {}, {}
    state["rows"] = len(stocks)
    with KisPreviewSession() as http:
        try:
            client = MarketData(session=http, require_krx_key=False)
            for stock in stocks:
                if data:
                    sleep(0.35)
                item = daily_report_data(client, stock, days[stock.nation])
                data[stock.symbol] = item
                if item.close is not None:
                    confirmed[stock.nation] += 1
                    if use_snapshot:
                        sleep(0.35)
                        multiples[stock.symbol] = apply_snapshot(client, stock, item)
        finally:
            state.update(kis_token_requests=http.calls["token"], kis_daily_requests=http.calls["daily"],
                         kis_detail_requests=http.calls["detail"])
    state.update(confirmed_closes=sum(confirmed.values()),
                 confirmed_by_market={market: confirmed[market] for market in days},
                 missing_volumes=sum(item.volume is None for item in data.values()),
                 confirmed_market_caps=sum(item.cap is not None for item in data.values()),
                 basic_per=sum(pe is not None for pe, _ in multiples.values()),
                 basic_pbr=sum(pb is not None for _, pb in multiples.values()))
    if not all(confirmed[market] for market in days):
        raise DataError("미국 또는 일본 시장에서 검증된 종가가 없습니다")
    return data, multiples
