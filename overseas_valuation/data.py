"""Markets and data sources for the overseas regular-session report."""

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from functools import lru_cache
from math import isfinite
from time import monotonic, sleep
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import requests

KST = ZoneInfo("Asia/Seoul")
API = "https://financialmodelingprep.com/stable"
PRICE = "historical-price-eod/non-split-adjusted"
CAP = "historical-market-capitalization"
RATIOS = "ratios"
ESTIMATES = "analyst-estimates"
CALENDARS = {
    "USA": "XNYS", "JPN": "XTKS", "TWN": "XTAI", "CHN": "XSHG",
    "HKG": "XHKG", "FRA": "XPAR", "DEU": "XETR", "NLD": "XAMS",
    "ITA": "XMIL", "BEL": "XBRU", "DNK": "XCSE",
}


class DataError(RuntimeError):
    pass


@dataclass(frozen=True)
class Stock:
    symbol: str
    name: str
    nation: str
    exchange: str
    currency: str
    whole_company: bool
    comparable_share: bool
    business: str
    driver: str
    themes: str
    profile: str


@dataclass(frozen=True)
class Forecast:
    end: date
    currency: str
    eps: float | None
    revenue: float | None
    net: float | None
    ebit: float | None
    origin: str = ""
    checked: str = ""
    actual: bool = False
    operating_metric: str = ""
    net_previous: float | None = None
    operating_previous: float | None = None
    net_yoy: float | None = None
    operating_yoy: float | None = None
    fiscal_period: str = ""


@dataclass
class ReportData:
    day: date
    previous_day: date
    close: float | None = None
    previous: float | None = None
    volume: int | None = None
    cap: float | None = None
    bps: float | None = None
    book_day: date | None = None
    book_currency: str = ""
    checked: str = ""
    forecasts: dict[int, Forecast] = field(default_factory=dict)
    price_source: str = ""


def number(value):
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (ValueError, TypeError):
        return None
    return value if isfinite(value) else None


def positive(value):
    return value is not None and value > 0


def parse_date(value):
    try:
        return date.fromisoformat(value)
    except (ValueError, TypeError):
        return None


@lru_cache
def sessions(nation, cutoff):
    import exchange_calendars as xcals

    calendar = xcals.get_calendar(CALENDARS[nation])
    local_day = cutoff.astimezone(calendar.tz).date()
    day = calendar.date_to_session(local_day.isoformat(), direction="previous")
    if calendar.session_close(day).to_pydatetime() > cutoff:
        day = calendar.previous_session(day)
    return day.date(), calendar.previous_session(day).date()


def source(path, symbol):
    return f"{API}/{path}?" + urlencode({"symbol": symbol})


class Fmp:
    def __init__(self, key, interval=0.30, session=None):
        if not key:
            raise DataError("FMP_API_KEY 미설정")
        self.key = key
        self.interval = interval
        self.http = session or requests.Session()
        self.last_request = 0

    def get(self, path, symbol, **parameters):
        for attempt in range(2):
            sleep(max(0, self.last_request + self.interval - monotonic()))
            self.last_request = monotonic()
            try:
                response = self.http.get(f"{API}/{path}",
                    params={"symbol": symbol, "apikey": self.key, **parameters},
                    timeout=(5, 12), allow_redirects=False)
            except requests.RequestException:
                if attempt == 0:
                    continue
                return []
            if response.status_code in (401, 402, 403, 429):
                raise DataError(f"FMP API 인증·가입 범위·호출 제한 HTTP {response.status_code}")
            if response.status_code >= 500 and attempt == 0:
                continue
            if response.status_code == 404 or response.status_code >= 500:
                return []
            if response.status_code != 200:
                raise DataError(f"FMP API 응답 HTTP {response.status_code}")
            try:
                records = response.json()
            except ValueError:
                raise DataError("FMP API JSON 형식 오류") from None
            if not isinstance(records, list):
                raise DataError("FMP API 응답 범위 또는 형식 오류")
            return [row for row in records if isinstance(row, dict) and row.get("symbol") == symbol]
        return []

    def fetch(self, stock, cutoff, *, include_forecasts=True):
        symbol = stock.symbol
        day, previous_day = sessions(stock.nation, cutoff)
        data = ReportData(day, previous_day, checked=datetime.now(KST).isoformat(timespec="seconds"))
        prices = self.get(PRICE, symbol, **{"from": previous_day.isoformat(), "to": day.isoformat()})
        indexed = {key: [row for row in prices if parse_date(row.get("date")) == key]
                   for key in (day, previous_day)}
        # Never substitute the latest available bar when a required session is missing.
        current = indexed[day][0] if len(indexed[day]) == 1 else {}
        old = indexed[previous_day][0] if len(indexed[previous_day]) == 1 else {}
        close, previous, volume = map(number, (current.get("close"), old.get("close"), current.get("volume")))
        data.close = close if positive(close) else None
        data.previous = previous if positive(previous) else None
        data.volume = int(volume) if data.close and volume is not None and volume >= 0 and volume.is_integer() else None
        if data.close:
            caps = self.get(CAP, symbol, **{"from": day.isoformat(), "to": day.isoformat()})
            cap = [number(row.get("marketCap")) for row in caps if parse_date(row.get("date")) == day]
            data.cap = cap[0] if len(cap) == 1 and positive(cap[0]) else None
        actuals = self.get(RATIOS, symbol, period="quarter", limit=4)
        known = [(when, row) for row in actuals if (when := parse_date(row.get("date"))) and when < cutoff.date()]
        if known:
            data.book_day, latest = max(known, key=lambda pair: pair[0])
            data.book_currency = latest.get("reportedCurrency") or ""
            if len(data.book_currency) != 3 or not data.book_currency.isascii() or not data.book_currency.isalpha():
                data.book_currency = ""
            data.bps = number(latest.get("bookValuePerShare"))
        if include_forecasts and data.book_currency:
            estimates = self.get(ESTIMATES, symbol, period="annual", page=0, limit=10)
            for row in estimates:
                end = parse_date(row.get("date"))
                if end is None or end < cutoff.date() or end.year not in range(2025, 2029):
                    continue
                eps_count = number(row.get("numAnalystsEps"))
                revenue_count = number(row.get("numAnalystsRevenue"))
                if not (positive(eps_count) or positive(revenue_count)):
                    continue
                if end.year in data.forecasts:
                    raise DataError("동일 회계연도 FMP 추정치 중복")
                data.forecasts[end.year] = Forecast(end, data.book_currency,
                    number(row.get("epsAvg")) if positive(eps_count) else None,
                    number(row.get("revenueAvg")) if positive(revenue_count) else None,
                    number(row.get("netIncomeAvg")) if positive(eps_count) else None,
                    number(row.get("ebitAvg")) if positive(eps_count) else None)
        return data
