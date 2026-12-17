"""Collect US/Japan free-source earnings forecasts, ADR USD EPS, and verified BPS."""

from calendar import monthrange
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime
import re
import threading
import time
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
import requests

from .data import KST, Forecast, ReportData, number, positive

ALLOWED_YEARS = (2026, 2027, 2028)
US_ADR_SYMBOLS = frozenset({"TSM", "ASML", "ARM", "ASX", "STM", "SIMO", "NOK", "ERIC", "BHP", "BIDU"})
BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
REQUEST_TIMEOUT = (5, 15)
NASDAQ_ADR_TIMEOUT = (5, 12)
NASDAQ_FALLBACK_TIMEOUT = (5, 10)
CIRCUIT_FAILURE_THRESHOLD = 8
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
HOST_MIN_INTERVAL = {
    "stockanalysis.com": 0.22,
    "kabuyoho.jp": 0.20,
    "api.nasdaq.com": 0.22,
    "query1.finance.yahoo.com": 0.18,
    "query2.finance.yahoo.com": 0.18,
}


class HostRateLimiter:
    """Thread-safe per-host pacer so concurrent requests stay polite."""

    def __init__(self, intervals=None):
        self.intervals = intervals or HOST_MIN_INTERVAL
        self._locks = {}
        self._last = {}
        self._guard = threading.Lock()

    def wait(self, url):
        host = urlsplit(url).hostname or ""
        interval = self.intervals.get(host, 0.15)
        with self._guard:
            lock = self._locks.setdefault(host, threading.Lock())
        with lock:
            now = time.monotonic()
            prev = self._last.get(host, 0.0)
            gap = prev + interval - now
            if gap > 0:
                time.sleep(gap)
            self._last[host] = time.monotonic()


class HostCircuitBreaker:
    """Short-circuit a failing host after consecutive unreachable/timeout errors."""

    def __init__(self, failure_threshold=CIRCUIT_FAILURE_THRESHOLD):
        self.failure_threshold = failure_threshold
        self._lock = threading.Lock()
        self._consecutive = Counter()
        self._opened = set()

    @staticmethod
    def _host(url):
        return urlsplit(url).hostname or ""

    def is_open(self, url):
        host = self._host(url)
        with self._lock:
            return host in self._opened

    def record_success(self, url):
        host = self._host(url)
        with self._lock:
            self._consecutive[host] = 0

    def record_failure(self, url):
        host = self._host(url)
        with self._lock:
            self._consecutive[host] += 1
            if self._consecutive[host] >= self.failure_threshold:
                self._opened.add(host)

    def opened_hosts(self):
        with self._lock:
            return sorted(self._opened)


def parse_scaled(text):
    """Parse financial text with T/B/M/K/% suffixes into a finite float or None."""
    if text is None:
        return None
    if isinstance(text, (int, float)):
        return number(text)
    raw = str(text).strip().replace(",", "")
    if not raw or raw in {"-", "—", "--", "Upgrade", "Pro", "N/A", "NA"}:
        return None
    if raw.startswith("(") and raw.endswith(")"):
        raw = "-" + raw[1:-1].strip()
    raw = re.sub(r"^([+-]?)[$€£¥₩]", r"\1", raw)
    mult = 1.0
    if raw.endswith("%"):
        val = number(raw[:-1])
        return val / 100.0 if val is not None else None
    suffix = raw[-1:]
    if suffix in {"T", "B", "M", "K"}:
        mult = {"T": 1e12, "B": 1e9, "M": 1e6, "K": 1e3}[suffix]
        raw = raw[:-1]
    val = number(raw)
    return val * mult if val is not None else None


def _parse_period_ending(text):
    if not text:
        return None
    for fmt in ("%b %d, %Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text.strip(), fmt).date()
        except ValueError:
            continue
    return None


def _month_end(year, month):
    return date(year, month, monthrange(year, month)[1])


def parse_stock_analysis_html(html_text, url, *, checked):
    """Extract currency and annual actual/forecast rows from Stock Analysis forecast HTML."""
    curr_match = re.search(
        r'curr\s*:\s*\{[^}]*financial\s*:\s*["\']([A-Z]{3})["\']',
        html_text,
    )
    currency = curr_match.group(1) if curr_match else ""
    soup = BeautifulSoup(html_text, "html.parser")
    fin_tbl = next(
        (tbl for tbl in soup.find_all("table") if tbl.find(string=lambda s: s and "Period Ending" in s)),
        None,
    )
    if fin_tbl is None or not currency:
        return {"currency": currency, "years": {}}

    raw_rows = [
        [cell.get_text(" ", strip=True) for cell in tr.find_all(["th", "td"])]
        for tr in fin_tbl.find_all("tr")
    ]
    if len(raw_rows) < 2:
        return {"currency": currency, "years": {}}
    headers = raw_rows[0]
    by_label = {rw[0]: rw for rw in raw_rows[1:] if rw}
    periods = by_label.get("Period Ending", [])

    def col_val(label, idx):
        row = by_label.get(label)
        if not row or idx >= len(row):
            return None
        return parse_scaled(row[idx])

    raw_years = {}
    for col_idx in range(1, len(headers)):
        match = re.search(r"FY\s*(20\d{2})(E?)", headers[col_idx])
        if not match:
            continue
        fy = int(match.group(1))
        is_est = match.group(2) == "E"
        pe_str = periods[col_idx] if col_idx < len(periods) else ""
        pe_date = _parse_period_ending(pe_str) or date(fy, 12, 31)
        rev = col_val("Revenue", col_idx)
        op = col_val("Operating Income", col_idx)
        ni = col_val("Net Income", col_idx)
        eps = col_val("EPS", col_idx)
        if all(v is None for v in (rev, op, ni, eps)):
            continue
        raw_years[fy] = {
            "end": pe_date,
            "actual": (not is_est) and pe_date <= checked.date(),
            "revenue": rev,
            "operating": op,
            "net": ni,
            "eps": eps,
            "fiscal_period": pe_date.strftime("%Y-%m"),
        }
    return {"currency": currency, "years": raw_years}


def _parse_jp_cell(text):
    clean = " ".join(str(text).split())
    m = re.match(r"([+-]?[\d,]+(?:\.\d+)?)\s*[（(]\s*([+-]?[\d.]+)%\s*[）)]", clean)
    if m:
        amt = number(m.group(1).replace(",", ""))
        yoy = number(m.group(2))
        return amt, (yoy / 100.0 if yoy is not None else None)
    m2 = re.match(r"([+-]?[\d,]+(?:\.\d+)?)", clean)
    if m2:
        return number(m2.group(1).replace(",", "")), None
    return None, None


def parse_ifis_html(html_text, url, *, checked):
    """Extract IFIS/Kabuyoho actuals and analyst consensus (`コ`), strictly skipping company guidance (`予`)."""
    soup = BeautifulSoup(html_text, "html.parser")
    target_tbl = None
    for tbl in soup.find_all("table"):
        first_row = tbl.find("tr")
        if not first_row:
            continue
        cols = [c.get_text(" ", strip=True) for c in first_row.find_all(["th", "td"])]
        if "決算期" in cols and "営業利益" in cols and "当期利益" in cols:
            target_tbl = tbl
            break
    if target_tbl is None:
        return {"actuals": {}, "consensus": {}}

    rows = [
        [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])]
        for tr in target_tbl.find_all("tr")
    ]
    if len(rows) < 2:
        return {"actuals": {}, "consensus": {}}
    hdr = rows[0]
    idx_rev = next((i for i, h in enumerate(hdr) if "売上高" in h), None)
    idx_op = next((i for i, h in enumerate(hdr) if "営業利益" in h), None)
    idx_ni = next((i for i, h in enumerate(hdr) if "当期利益" in h), None)

    actuals, consensus = {}, {}
    for rw in rows[1:]:
        if not rw:
            continue
        label = " ".join(rw[0].split())
        pm = re.match(r"^(20\d{2})(0[1-9]|1[0-2])(?:\s*(予|コ))?$", label)
        if not pm:
            continue
        fy, month, kind_mark = int(pm.group(1)), int(pm.group(2)), pm.group(3)
        if kind_mark == "予":
            # Never mix company guidance into analyst consensus.
            continue
        rev, _ = _parse_jp_cell(rw[idx_rev]) if idx_rev is not None and idx_rev < len(rw) else (None, None)
        op, op_yoy = _parse_jp_cell(rw[idx_op]) if idx_op is not None and idx_op < len(rw) else (None, None)
        ni, ni_yoy = _parse_jp_cell(rw[idx_ni]) if idx_ni is not None and idx_ni < len(rw) else (None, None)
        end = _month_end(fy, month)
        entry = {
            "end": end,
            "fiscal_period": f"{fy}-{month:02d}",
            "revenue": rev * 1e6 if rev is not None else None,
            "operating": op * 1e6 if op is not None else None,
            "net": ni * 1e6 if ni is not None else None,
            "operating_yoy": op_yoy,
            "net_yoy": ni_yoy,
        }
        if kind_mark == "コ":
            consensus[fy] = entry
        elif end <= checked.date():
            actuals[fy] = entry
    return {"actuals": actuals, "consensus": consensus}


def parse_nasdaq_yearly(payload, url, *, checked, adr_per_share=False):
    """Parse Nasdaq annual consensus EPS forecasts (USD) with same-source prior EPS."""
    rows = ((payload.get("data") or {}).get("yearlyForecast") or {}).get("rows") or []
    checked_ts = checked.isoformat(timespec="seconds")
    parsed_rows = {}
    for raw in rows:
        if not isinstance(raw, dict):
            continue
        fe = str(raw.get("fiscalEnd") or "").strip()
        try:
            dt = datetime.strptime(fe, "%b %Y")
        except ValueError:
            continue
        fy = dt.year
        if fy not in ALLOWED_YEARS:
            continue
        eps = number(raw.get("consensusEPSForecast"))
        if eps is None:
            continue
        end = _month_end(fy, dt.month)
        if end <= checked.date():
            continue
        parsed_rows[fy] = (end, dt.month, eps)

    out = {}
    for fy, (end, month, eps) in parsed_rows.items():
        prev_eps = parsed_rows[fy - 1][2] if (fy - 1) in parsed_rows else None
        out[fy] = Forecast(
            end=end,
            currency="USD",
            eps=eps,
            revenue=None,
            net=None,
            ebit=None,
            origin=url,
            checked=checked_ts,
            actual=False,
            operating_metric="",
            fiscal_period=f"{fy}-{month:02d}",
            adr_per_share=adr_per_share,
            eps_previous=prev_eps,
        )
    return out


def parse_yahoo_summary(payload, symbol, stock, *, checked, close=None):
    """Extract matching-currency consensus, BPS, and TTM/target metrics from Yahoo quoteSummary."""
    result = ((payload.get("quoteSummary") or {}).get("result") or [None])[0]
    if not isinstance(result, dict):
        return {}, None, None, "", "", {}

    fd = result.get("financialData") or {}
    ks = result.get("defaultKeyStatistics") or {}
    fin_curr = str(fd.get("financialCurrency") or "").strip()
    checked_ts = checked.isoformat(timespec="seconds")
    quote_url = f"https://finance.yahoo.com/quote/{symbol}/"
    analysis_url = f"https://finance.yahoo.com/quote/{symbol}/analysis/"

    forecasts = {}
    if fin_curr == stock.currency:
        trend = ((result.get("earningsTrend") or {}).get("trend") or [])
        for row in trend:
            if not isinstance(row, dict):
                continue
            period = row.get("period")
            if period not in {"0y", "+1y"}:
                continue
            ed_str = row.get("endDate")
            try:
                end = date.fromisoformat(str(ed_str))
            except ValueError:
                continue
            if end.year not in ALLOWED_YEARS:
                continue
            ee = row.get("earningsEstimate") or {}
            re_ = row.get("revenueEstimate") or {}
            eps = number((ee.get("avg") or {}).get("raw"))
            rev = number((re_.get("avg") or {}).get("raw"))
            if eps is None and rev is None:
                continue
            eps_prev = number((ee.get("yearAgoEps") or {}).get("raw"))
            # Only trust Yahoo yearAgoRevenue on +1y (which matches 0y); 0y yearAgoRevenue can be stale/mismatched.
            rev_prev = number((re_.get("yearAgoRevenue") or {}).get("raw")) if period == "+1y" else None
            forecasts[end.year] = Forecast(
                end=end,
                currency=fin_curr,
                eps=eps,
                revenue=rev,
                net=None,
                ebit=None,
                origin=analysis_url,
                checked=checked_ts,
                actual=False,
                operating_metric="",
                fiscal_period=end.strftime("%Y-%m"),
                eps_previous=eps_prev,
                revenue_previous=rev_prev,
            )

    bps = None
    book_day = None
    book_currency = ""
    book_source = ""
    raw_bv = number((ks.get("bookValue") or {}).get("raw"))
    bs_list = (result.get("balanceSheetHistoryQuarterly") or {}).get("balanceSheetStatements") or []
    bs_fmt = (bs_list[0].get("endDate") or {}).get("fmt") if bs_list and isinstance(bs_list[0], dict) else None
    try:
        parsed_bs = date.fromisoformat(bs_fmt) if bs_fmt else None
    except ValueError:
        parsed_bs = None

    if stock.comparable_share and fin_curr == stock.currency and positive(raw_bv) and parsed_bs is not None:
        sane = True
        if positive(close):
            pb = close / raw_bv
            if pb < 0.05 or pb > 500:
                sane = False
        if sane:
            bps = raw_bv
            book_day = parsed_bs
            book_currency = fin_curr
            book_source = f"Yahoo Finance quoteSummary(bookValue, {parsed_bs.isoformat()}) {quote_url}"

    ttm_metrics = {}
    if fin_curr == stock.currency:
        if stock.comparable_share:
            trailing_eps = number((ks.get("trailingEps") or {}).get("raw"))
            if trailing_eps is not None:
                ttm_metrics["trailing_eps"] = trailing_eps
            raw_target = number((fd.get("targetMeanPrice") or {}).get("raw"))
            if positive(raw_target) and (not positive(close) or 0.1 <= raw_target / close <= 10.0):
                ttm_metrics["target_price"] = raw_target
                raw_ac = number((fd.get("numberOfAnalystOpinions") or {}).get("raw"))
                if positive(raw_ac):
                    ttm_metrics["analyst_count"] = int(raw_ac)
        if stock.whole_company:
            if stock.comparable_share:
                ev_ebitda = number((ks.get("enterpriseToEbitda") or {}).get("raw"))
                if ev_ebitda is not None and 0 < ev_ebitda <= 500:
                    ttm_metrics["ev_ebitda"] = ev_ebitda
                shares_out = number((ks.get("sharesOutstanding") or {}).get("raw"))
                if positive(shares_out):
                    ttm_metrics["shares_outstanding"] = shares_out
            opm = number((fd.get("operatingMargins") or {}).get("raw"))
            if opm is not None and -5.0 <= opm <= 1.0:
                ttm_metrics["opm"] = opm
            roe = number((fd.get("returnOnEquity") or {}).get("raw"))
            if roe is not None and -10.0 <= roe <= 10.0:
                ttm_metrics["roe"] = roe
        if ttm_metrics:
            ttm_metrics["metrics_source"] = f"Yahoo Finance quoteSummary(TTM·Target) {quote_url}"

    return forecasts, bps, book_day, book_currency, book_source, ttm_metrics


def _build_sa_forecasts(sa_data, url, checked_ts, op_metric):
    years_map = sa_data.get("years") or {}
    curr = sa_data.get("currency") or ""
    forecasts = {}
    for fy in ALLOWED_YEARS:
        row = years_map.get(fy)
        if not row:
            continue
        prev = years_map.get(fy - 1) or {}
        metric = op_metric if row.get("operating") is not None else ""
        forecasts[fy] = Forecast(
            end=row["end"],
            currency=curr,
            eps=row["eps"],
            revenue=row["revenue"],
            net=row["net"],
            ebit=row["operating"],
            origin=url,
            checked=checked_ts,
            actual=row["actual"],
            operating_metric=metric,
            net_previous=prev.get("net"),
            operating_previous=prev.get("operating"),
            fiscal_period=row["fiscal_period"],
            eps_previous=prev.get("eps"),
            revenue_previous=prev.get("revenue"),
        )
    return forecasts


def _yahoo_session(limiter, http_factory=requests.Session):
    sess = http_factory()
    sess.headers.update({"User-Agent": BROWSER_UA})
    try:
        limiter.wait("https://fc.yahoo.com")
        sess.get("https://fc.yahoo.com", timeout=REQUEST_TIMEOUT)
        limiter.wait("https://query1.finance.yahoo.com/v1/test/getcrumb")
        cr = sess.get("https://query1.finance.yahoo.com/v1/test/getcrumb", timeout=REQUEST_TIMEOUT)
        if cr.status_code == 200 and cr.text.strip():
            return sess.cookies, cr.text.strip()
    except requests.RequestException:
        pass
    return None, None


def _request_with_retry(
    session,
    limiter,
    url,
    *,
    headers=None,
    breaker=None,
    attempts=3,
    timeout=REQUEST_TIMEOUT,
):
    if breaker is not None and breaker.is_open(url):
        return None
    merged_headers = {"User-Agent": BROWSER_UA}
    if headers:
        merged_headers.update(headers)
    for attempt in range(attempts):
        if breaker is not None and breaker.is_open(url):
            return None
        limiter.wait(url)
        try:
            resp = session.get(url, headers=merged_headers, timeout=timeout)
        except requests.RequestException:
            if attempt + 1 == attempts:
                if breaker is not None:
                    breaker.record_failure(url)
                return None
            time.sleep(0.5 * (2**attempt))
            continue
        if resp.status_code == 200:
            if breaker is not None:
                breaker.record_success(url)
            return resp
        if resp.status_code in RETRYABLE_STATUS and attempt + 1 < attempts:
            time.sleep(0.7 * (2**attempt))
            continue
        if breaker is not None:
            if resp.status_code in RETRYABLE_STATUS:
                breaker.record_failure(url)
            else:
                breaker.record_success(url)
        return None
    return None


def _process_stock(
    stock,
    item,
    *,
    now,
    limiter,
    yahoo_cookies,
    yahoo_crumb,
    thread_local,
    http_factory,
    breaker=None,
):
    sess = getattr(thread_local, "session", None)
    if sess is None:
        sess = http_factory()
        sess.headers.update({"User-Agent": BROWSER_UA})
        if yahoo_cookies is not None:
            sess.cookies.update(yahoo_cookies)
        thread_local.session = sess

    checked_ts = now.isoformat(timespec="seconds")
    forecasts = {}
    errors = []
    sources_used = set()
    nasdaq_headers = {
        "Accept": "application/json",
        "Origin": "https://www.nasdaq.com",
        "Referer": "https://www.nasdaq.com/",
    }

    # 1. US ADRs (Option B): Nasdaq USD EPS only; keep BPS and company-wide metrics gated.
    if stock.nation == "USA" and (not stock.comparable_share or stock.symbol in US_ADR_SYMBOLS):
        n_url = f"https://api.nasdaq.com/api/analyst/{stock.symbol}/earnings-forecast"
        resp = _request_with_retry(
            sess,
            limiter,
            n_url,
            headers=nasdaq_headers,
            breaker=breaker,
            attempts=3,
            timeout=NASDAQ_ADR_TIMEOUT,
        )
        if resp is not None:
            try:
                forecasts = parse_nasdaq_yearly(resp.json(), n_url, checked=now, adr_per_share=True)
                if forecasts:
                    sources_used.add("nasdaq_adr")
            except ValueError:
                errors.append(f"{stock.symbol}:nasdaq_json")
        else:
            errors.append(f"{stock.symbol}:nasdaq_http")
        return forecasts, None, {}, errors, sources_used

    # 2. US Ordinary & Japan Ordinary: Stock Analysis for FY26A/FY27E baselines (IFIS removed for speed/simplicity)
    if stock.nation == "USA":
        sa_slug = stock.symbol.lower().replace(".", "-")
        sa_url = f"https://stockanalysis.com/stocks/{sa_slug}/forecast/"
    else:
        jp_code = stock.symbol.removesuffix(".T").lower()
        sa_url = f"https://stockanalysis.com/quote/tyo/{jp_code}/forecast/"

    sa_resp = _request_with_retry(sess, limiter, sa_url, breaker=breaker)
    if sa_resp is not None:
        sa_data = parse_stock_analysis_html(sa_resp.text, sa_url, checked=now)
        if sa_data and sa_data.get("currency") == stock.currency and sa_data.get("years"):
            op_metric = "operating_income" if stock.nation == "USA" else "EBIT"
            forecasts.update(_build_sa_forecasts(sa_data, sa_url, checked_ts, op_metric))
            if forecasts:
                sources_used.add("stock_analysis")

    # 3. Yahoo quoteSummary: fill missing years (FY27E/FY28E EPS+Revenue), BPS, and TTM/Target metrics
    bps_info = None
    ttm_metrics = {}
    if yahoo_crumb:
        qs_url = (
            f"https://query2.finance.yahoo.com/v10/finance/quoteSummary/{stock.symbol}"
            f"?modules=defaultKeyStatistics,financialData,balanceSheetHistoryQuarterly,earningsTrend&crumb={yahoo_crumb}"
        )
        qs_resp = _request_with_retry(sess, limiter, qs_url, breaker=breaker)
        if qs_resp is not None:
            try:
                yf_forecasts, bps, bday, bcurr, bsrc, ttm_metrics = parse_yahoo_summary(
                    qs_resp.json(),
                    stock.symbol,
                    stock,
                    checked=now,
                    close=item.close if item else None,
                )
                for fy, yf_row in yf_forecasts.items():
                    if fy not in forecasts:
                        forecasts[fy] = yf_row
                        sources_used.add("yahoo_summary")
                if bps is not None:
                    bps_info = (bps, bday, bcurr, bsrc)
            except ValueError:
                errors.append(f"{stock.symbol}:yahoo_json")

    # 4. US fallback/supplement from Nasdaq API if 2027 or 2028 EPS is still missing
    if stock.nation == "USA" and (
        2027 not in forecasts or forecasts[2027].eps is None or 2028 not in forecasts or forecasts[2028].eps is None
    ):
        n_url = f"https://api.nasdaq.com/api/analyst/{stock.symbol}/earnings-forecast"
        n_resp = _request_with_retry(
            sess,
            limiter,
            n_url,
            headers=nasdaq_headers,
            breaker=breaker,
            attempts=2,
            timeout=NASDAQ_FALLBACK_TIMEOUT,
        )
        if n_resp is not None:
            try:
                ndaq = parse_nasdaq_yearly(n_resp.json(), n_url, checked=now, adr_per_share=False)
                for fy, nf in ndaq.items():
                    if fy not in forecasts:
                        forecasts[fy] = nf
                        sources_used.add("nasdaq_us")
            except ValueError:
                errors.append(f"{stock.symbol}:nasdaq_json")

    return forecasts, bps_info, ttm_metrics, errors, sources_used


def collect_free_consensus(stocks, data_by_symbol, *, now, max_workers=4, state=None, http_factory=requests.Session):
    """Fetch free hybrid US/Japan forecasts, BPS, and TTM/target metrics across stocks."""
    limiter = HostRateLimiter()
    breaker = HostCircuitBreaker()
    yahoo_cookies, yahoo_crumb = _yahoo_session(limiter, http_factory=http_factory)
    thread_local = threading.local()

    results = {}
    source_counts = Counter()
    error_list = []
    bps_verified = 0
    adr_eps_verified = 0
    ttm_per_verified = 0
    ev_ebitda_verified = 0
    roe_verified = 0
    target_verified = 0

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        future_map = {
            pool.submit(
                _process_stock,
                stock,
                data_by_symbol.get(stock.symbol),
                now=now,
                limiter=limiter,
                yahoo_cookies=yahoo_cookies,
                yahoo_crumb=yahoo_crumb,
                thread_local=thread_local,
                http_factory=http_factory,
                breaker=breaker,
            ): stock
            for stock in stocks
        }
        for future in as_completed(future_map):
            stock = future_map[future]
            forecasts, bps_info, ttm_metrics, errs, srcs = future.result()
            results[stock.symbol] = forecasts
            for s_name in srcs:
                source_counts[s_name] += 1
            error_list.extend(errs)
            if stock.symbol in US_ADR_SYMBOLS and 2027 in forecasts and forecasts[2027].eps is not None:
                adr_eps_verified += 1
            item = data_by_symbol.get(stock.symbol)
            if item is not None:
                if bps_info is not None and item.bps is None:
                    bps, bday, bcurr, bsrc = bps_info
                    item.bps = bps
                    item.book_day = bday
                    item.book_currency = bcurr
                    item.book_source = bsrc
                    bps_verified += 1
                if ttm_metrics:
                    for attr in (
                        "trailing_eps",
                        "ev_ebitda",
                        "opm",
                        "roe",
                        "target_price",
                        "analyst_count",
                        "metrics_source",
                    ):
                        if attr in ttm_metrics:
                            setattr(item, attr, ttm_metrics[attr])
                    if (
                        item.cap is None
                        and stock.whole_company
                        and stock.comparable_share
                        and positive(item.close)
                        and positive(ttm_metrics.get("shares_outstanding"))
                    ):
                        item.cap = item.close * ttm_metrics["shares_outstanding"]
                        item.cap_source = (
                            f"Yahoo Finance sharesOutstanding × 현지 정규장 종가 https://finance.yahoo.com/quote/{stock.symbol}/"
                        )
                    if positive(item.trailing_eps) and positive(item.close):
                        ttm_per_verified += 1
                    if item.ev_ebitda is not None:
                        ev_ebitda_verified += 1
                    if item.roe is not None:
                        roe_verified += 1
                    if item.target_price is not None:
                        target_verified += 1

    if state is not None:
        state["consensus_sources"] = dict(source_counts)
        state["consensus_errors"] = len(error_list)
        state["bps_verified"] = bps_verified
        state["adr_eps_verified"] = adr_eps_verified
        state["ttm_per_verified"] = ttm_per_verified
        state["ev_ebitda_verified"] = ev_ebitda_verified
        state["roe_verified"] = roe_verified
        state["target_verified"] = target_verified
        if breaker.opened_hosts():
            state["consensus_circuit_opened"] = breaker.opened_hosts()
    return results


def collect_yahoo_dryrun_prices(stocks, days, state, *, max_workers=4, http_factory=requests.Session):
    """Fetch unadjusted local regular-session closes from Yahoo Finance strictly for DRY_RUN=true tests."""
    from zoneinfo import ZoneInfo

    limiter = HostRateLimiter()
    thread_local = threading.local()
    yahoo_cookies, yahoo_crumb = _yahoo_session(limiter, http_factory=http_factory)
    checked_ts = datetime.now(KST).isoformat(timespec="seconds")

    def fetch_one(stock):
        sess = getattr(thread_local, "session", None)
        if sess is None:
            sess = http_factory()
            sess.headers.update({"User-Agent": BROWSER_UA})
            if yahoo_cookies is not None:
                sess.cookies.update(yahoo_cookies)
            thread_local.session = sess

        day, prev_day = days[stock.nation]
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{stock.symbol}?range=15d&interval=1d"
        resp = _request_with_retry(sess, limiter, url)
        close = prev = volume = cap = None
        cap_source = ""
        price_source = ""
        if resp is not None:
            try:
                res = (resp.json().get("chart") or {}).get("result") or []
                if res:
                    meta = res[0].get("meta") or {}
                    tz = ZoneInfo(meta["exchangeTimezoneName"])
                    ts_list = res[0].get("timestamp") or []
                    quote = (res[0].get("indicators") or {}).get("quote") or [{}]
                    closes = quote[0].get("close") or []
                    vols = quote[0].get("volume") or []
                    bars = {}
                    for ts, c, v in zip(ts_list, closes, vols):
                        local_d = datetime.fromtimestamp(ts, tz=tz).date()
                        bars[local_d] = (
                            float(c) if positive(c) else None,
                            int(v) if v is not None and v >= 0 else None,
                        )
                    cur_close, cur_vol = bars.get(day, (None, None))
                    if cur_close is None and meta.get("regularMarketTime") and positive(meta.get("regularMarketPrice")):
                        rm_date = datetime.fromtimestamp(meta["regularMarketTime"], tz=tz).date()
                        if rm_date == day and cur_vol is not None:
                            cur_close = float(meta["regularMarketPrice"])
                    prev = bars.get(prev_day, (None, None))[0]
                    if meta.get("currency") == stock.currency:
                        close = cur_close
                        volume = cur_vol if close is not None else None
                        price_source = f"Yahoo Finance 정규장 시세(dry-run) https://finance.yahoo.com/quote/{stock.symbol}/history/"
            except (ValueError, KeyError):
                pass

        if close is not None and stock.whole_company and stock.comparable_share and yahoo_crumb:
            p_url = f"https://query2.finance.yahoo.com/v10/finance/quoteSummary/{stock.symbol}?modules=price&crumb={yahoo_crumb}"
            p_resp = _request_with_retry(sess, limiter, p_url)
            if p_resp is not None:
                try:
                    pr = (((p_resp.json().get("quoteSummary") or {}).get("result") or [{}])[0] or {}).get("price") or {}
                    mcap = number((pr.get("marketCap") or {}).get("raw"))
                    if pr.get("currency") == stock.currency and positive(mcap):
                        cap = mcap
                        cap_source = f"Yahoo Finance quoteSummary(marketCap) https://finance.yahoo.com/quote/{stock.symbol}/"
                except ValueError:
                    pass

        return ReportData(
            day=day,
            previous_day=prev_day,
            close=close,
            previous=prev,
            volume=volume,
            cap=cap,
            checked=checked_ts,
            price_source=price_source,
            cap_source=cap_source,
        )

    data = {}
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        future_map = {pool.submit(fetch_one, stock): stock for stock in stocks}
        for future in as_completed(future_map):
            stock = future_map[future]
            data[stock.symbol] = future.result()

    confirmed = Counter(stock.nation for stock in stocks if data[stock.symbol].close is not None)
    state.update(
        rows=len(stocks),
        price_source="yahoo_dryrun",
        confirmed_closes=sum(confirmed.values()),
        confirmed_by_market={m: confirmed[m] for m in days},
        missing_volumes=sum(item.volume is None for item in data.values()),
        confirmed_market_caps=sum(item.cap is not None for item in data.values()),
    )
    return data, {}
