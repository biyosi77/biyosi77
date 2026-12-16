"""Markets and data sources for the overseas regular-session report."""

from dataclasses import dataclass, field
from datetime import date
from functools import lru_cache
from math import isfinite
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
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
    adr_per_share: bool = False
    eps_previous: float | None = None
    revenue_previous: float | None = None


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
    cap_source: str = ""
    book_source: str = ""
    trailing_eps: float | None = None
    ev_ebitda: float | None = None
    opm: float | None = None
    roe: float | None = None
    target_price: float | None = None
    analyst_count: int | None = None
    metrics_source: str = ""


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
