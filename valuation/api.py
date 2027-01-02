"""Date and venue checked KIS/KRX market data clients."""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, time as clock_time, timedelta
from urllib.parse import unquote
from zoneinfo import ZoneInfo

import requests

KST = ZoneInfo("Asia/Seoul")
KIS = "https://openapi.koreainvestment.com:9443"
KRX = "https://data-dbg.krx.co.kr/svc/apis/sto"
DATA_GO_KR = "https://apis.data.go.kr/1160100/service/GetStockSecuritiesInfoService/getStockPriceInfo"
KIS_CLOSE_RETRY_UNTIL = clock_time(20, 45)
REQUEST_TIMEOUT = (10, 20)
KIS_TOKEN_BACKOFFS = (2, 5, 15, 30)


class DataError(RuntimeError):
    pass


class KRXCloseEmpty(DataError):
    """Both KRX daily market datasets contain no rows for the requested date."""


class VolumeReconciliationError(DataError):
    """Volume reconciliation failure carrying sanitized numeric diagnostics."""

    def __init__(self, message: str, evidence: str = ""):
        super().__init__(message)
        self.evidence = evidence


@dataclass(frozen=True)
class Quote:
    price: int | None
    shares: int | None
    source: str
    basis: str
    checked_at: str
    reason: str = ""
    trade_date: str = ""
    volume: int | None = None
    volume_source: str = ""
    volume_basis: str = ""
    volume_checked_at: str = ""
    volume_reason: str = ""
    volume_evidence: str = ""


def positive_int(value):
    try:
        number = int(str(value).replace(",", ""))
        return number if number > 0 else None
    except (TypeError, ValueError):
        return None


def credential(name):
    """Ignore accidental whitespace or wrapping quotes in a GitHub Secret."""
    value = os.environ.get(name, "").strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        value = value[1:-1].strip()
    return value


def nonnegative_int(value):
    text = str(value).replace(",", "")
    return int(text) if text.isdigit() else None


def choose_minute(rows: list[dict], day: date, cutoff: str = "113000", *, include_execution_volume=False):
    """Use the requested KRX minute close, else the latest regular minute before it."""
    chosen = None
    for row in rows:
        stamp = str(row.get("stck_cntg_hour", ""))
        if str(row.get("stck_bsop_date", "")) != day.strftime("%Y%m%d"):
            continue
        if not (len(stamp) == 6 and stamp.isdigit() and "090000" <= stamp <= cutoff):
            continue
        price = positive_int(row.get("stck_prpr"))
        if price is not None and (chosen is None or stamp > chosen[0]):
            # Per-minute executions are only a reconciliation input, not
            # the cumulative daily volume displayed in the workbook.
            chosen = ((stamp, price, nonnegative_int(row.get("cntg_vol")))
                      if include_execution_volume else (stamp, price))
    return chosen


def reconcile_closing_volume(rows, day, close_price, auction_volume):
    """Reconcile timestamped cumulative volume to the dated closing minute."""
    if auction_volume is None:
        raise DataError("15:30 분봉 체결량 미확인: 누적 거래량 대사 불가")
    valid = []
    for row in rows:
        stamp = str(row.get("stck_cntg_hour", ""))
        business_day = str(row.get("stck_bsop_date") or day.strftime("%Y%m%d"))
        if business_day != day.strftime("%Y%m%d"):
            raise DataError("거래량 체결일 불일치")
        if not (len(stamp) == 6 and stamp.isdigit() and "090000" <= stamp < "153100"):
            continue
        volume = nonnegative_int(row.get("acml_vol"))
        price = positive_int(row.get("stck_prpr"))
        if volume is None or price is None:
            raise DataError("정규장 체결 가격 또는 누적 거래량 미확인")
        valid.append((stamp, volume, price))
    before = [row for row in valid if row[0] < "153000"]
    closing = [row for row in valid if row[0] >= "153000"]
    if not before:
        raise VolumeReconciliationError(
            "종가 직전 누적 거래량 미확인: 분봉 대사 불가",
            f"정규장 체결 {len(valid)}건(15:30 이전 0건, 15:30 이후 {len(closing)}건), 15:30 분봉 체결량 {auction_volume}",
        )
    prior = max(before)
    final = max(closing) if closing else prior
    if final[2] != close_price:
        raise VolumeReconciliationError(
            "거래량 체결 가격과 15:30 종가 불일치",
            f"마감 체결 {final[0]} 가격 {final[2]} != 15:30 종가 {close_price} "
            f"(직전 {prior[0]} 누적 {prior[1]}, 마감 누적 {final[1]}, 분봉 체결량 {auction_volume})",
        )
    if auction_volume > 0 and not closing:
        raise VolumeReconciliationError(
            "종가 동시호가 체결 미확인",
            f"15:30 체결 0건 (직전 {prior[0]} 누적 {prior[1]}, 15:30 분봉 체결량 {auction_volume})",
        )
    if any(row[2] != close_price for row in closing):
        mismatched = sorted({row[2] for row in closing if row[2] != close_price})
        raise VolumeReconciliationError(
            "종가 동시호가 체결 가격 불일치",
            f"15:30 체결 가격 {mismatched} != 종가 {close_price} "
            f"(15:30 체결 {len(closing)}건, 직전 {prior[0]} 누적 {prior[1]}, 마감 누적 {final[1]})",
        )
    if final[1] - prior[1] != auction_volume:
        delta = final[1] - prior[1]
        raise VolumeReconciliationError(
            "종가 누적 거래량 증분과 15:30 분봉 체결량 불일치",
            f"직전 {prior[0]} 누적 {prior[1]} → 마감 {final[0]} 누적 {final[1]} "
            f"(증분 {delta} != 15:30 분봉 체결량 {auction_volume}, 15:30 체결 {len(closing)}건)",
        )
    evidence = (f"직전 {prior[0]} 누적 {prior[1]} + "
                f"15:30 분봉 체결량 {auction_volume} = 마감 누적 {final[1]}")
    return final[1], f"{day.isoformat()} {final[0][:2]}:{final[0][2:4]}:{final[0][4:]} KST 종가 체결", evidence


class MarketData:
    def __init__(self, session=None, sleep=time.sleep, *, require_krx_key=False):
        self.session = session or requests.Session()
        self.sleep = sleep
        self.token = None
        self.app_key = credential("KIS_APP_KEY")
        self.app_secret = credential("KIS_APP_SECRET")
        self.krx_key = credential("KRX_API_KEY")
        self.data_go_kr_key = unquote(credential("DATA_GO_KR_API_KEY"))
        if require_krx_key and not self.krx_key:
            raise DataError("KRX_API_KEY 설정 필요")

    def _request(self, method, url, *, headers=None, params=None, json=None):
        service = ("KIS token" if url.endswith("/oauth2/tokenP") else
                   "KIS market" if url.startswith(KIS) else
                   "data.go.kr market" if url.startswith("https://apis.data.go.kr") else "KRX market")
        backoffs = KIS_TOKEN_BACKOFFS if service == "KIS token" else (1, 2)
        max_attempts = len(backoffs) + 1
        waited_for_token_cooldown = False
        attempt = 0
        while attempt < max_attempts:
            try:
                response = self.session.request(method, url, headers=headers, params=params,
                                                json=json, timeout=REQUEST_TIMEOUT)
                if response.status_code == 429:
                    raise DataError(f"{service} rate limited; defer to next scheduled attempt")
                if response.status_code in (500, 502, 503, 504) and attempt < max_attempts - 1:
                    self.sleep(backoffs[attempt])
                    attempt += 1
                    continue
                response.raise_for_status()
                return response.json()
            except (requests.RequestException, ValueError) as exc:
                status = getattr(getattr(exc, "response", None), "status_code", None)
                response = getattr(exc, "response", None)
                code = ""
                if response is not None and "json" in response.headers.get("Content-Type", ""):
                    try:
                        body = response.json()
                        code = str(body.get("error_code") or body.get("msg_cd") or "")
                    except (ValueError, AttributeError):
                        pass
                if service == "KIS token" and code == "EGW00133" and not waited_for_token_cooldown:
                    # KIS limits token issuance to once per minute. A fresh
                    # Actions runner cannot reuse the preceding run's token.
                    waited_for_token_cooldown = True
                    self.sleep(65)
                    continue
                if attempt == max_attempts - 1 or (status is not None and status not in (429, 500, 502, 503, 504)):
                    # Service and HTTP code identify a configuration failure without
                    # exposing the request URL, authorization header, or response body.
                    detail = f"HTTP {status}" if status else type(exc).__name__
                    if code and re.fullmatch(r"[A-Za-z0-9_]{1,24}", code):
                        detail += f", code {code}"
                    raise DataError(f"{service} request failed ({detail})") from None
                self.sleep(backoffs[attempt])
                attempt += 1
        raise DataError("market API retries exhausted")

    def _access_token(self):
        if self.token is None:
            if not self.app_key or not self.app_secret:
                raise DataError("KIS_APP_KEY, KIS_APP_SECRET 설정 필요")
            payload = self._request("POST", KIS + "/oauth2/tokenP", headers={
                "Accept": "text/plain", "charset": "UTF-8",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/114.0.0.0 Safari/537.36"}, json={
                "grant_type": "client_credentials", "appkey": self.app_key,
                "appsecret": self.app_secret})
            self.token = payload.get("access_token")
            if not self.token:
                raise DataError("KIS access token unavailable")
        return self.token

    def kis(self, path, tr_id, params):
        for attempt in range(3):
            payload = self._request("GET", KIS + path, headers={
                "authorization": "Bearer " + self._access_token(),
                "appkey": self.app_key, "appsecret": self.app_secret,
                "tr_id": tr_id, "custtype": "P"}, params=params)
            if str(payload.get("rt_cd")) == "0":
                return payload
            code = str(payload.get("msg_cd", "unknown"))
            if code == "OPSQ1002" and attempt < 2:
                self.sleep(2 ** attempt)
                continue
            safe_code = code if re.fullmatch(r"[A-Za-z0-9_]{1,24}", code) else "unknown"
            raise DataError(f"KIS rejected {tr_id}: {safe_code}")
        raise DataError("KIS session retries exhausted")

    def krx(self, endpoint, day):
        if not self.krx_key:
            raise DataError("KRX_API_KEY 설정 필요")
        payload = self._request("GET", KRX + "/" + endpoint,
                                headers={"AUTH_KEY": self.krx_key},
                                params={"basDd": day.strftime("%Y%m%d")})
        rows = payload.get("OutBlock_1")
        if not isinstance(rows, list):
            raise DataError(f"KRX invalid response: {endpoint}")
        return rows

    def is_open(self, day):
        payload = self.kis("/uapi/domestic-stock/v1/quotations/chk-holiday", "CTCA0903R",
                           {"BASS_DT": day.strftime("%Y%m%d"),
                            "CTX_AREA_FK": "", "CTX_AREA_NK": ""})
        rows = payload.get("output", [])
        if isinstance(rows, dict):
            rows = [rows]
        matching = [r for r in rows if str(r.get("bass_dt")) == day.strftime("%Y%m%d")]
        if len(matching) != 1 or matching[0].get("opnd_yn") not in ("Y", "N"):
            raise DataError("KIS trading calendar did not confirm the requested date")
        return matching[0]["opnd_yn"] == "Y"

    @staticmethod
    def _code(row):
        code = str(row.get("ISU_SRT_CD") or row.get("ISU_CD") or "")
        return code if len(code) == 6 and code.isdigit() else None

    def shares(self, day):
        result = {}
        for endpoint in ("stk_isu_base_info", "ksq_isu_base_info"):
            for row in self.krx(endpoint, day):
                code = self._code(row)
                if code:
                    if code in result:
                        raise DataError("KRX duplicate listed share code")
                    result[code] = (positive_int(row.get("LIST_SHRS")), endpoint)
        if not result:
            raise DataError("KRX listed share dataset empty")
        return result

    def closes(self, day):
        result = {}
        for endpoint in ("stk_bydd_trd", "ksq_bydd_trd"):
            for row in self.krx(endpoint, day):
                code = self._code(row)
                if not code:
                    continue
                if code in result:
                    raise DataError("KRX duplicate close code")
                if str(row.get("BAS_DD", "")).replace("-", "") != day.strftime("%Y%m%d"):
                    continue
                result[code] = (positive_int(row.get("TDD_CLSPRC")),
                                positive_int(row.get("LIST_SHRS")), endpoint, positive_int(row.get("ACC_TRDVOL")))
        if not result:
            raise KRXCloseEmpty("KRX confirmed close dataset empty or not yet published")
        return result

    def minute(self, code, day, cutoff="113000", *, include_execution_volume=False):
        if cutoff in ("150000", "153000") and day == datetime.now(KST).date():
            # KIS's dedicated same-day endpoint is the live intraday source.
            payload = self.kis("/uapi/domestic-stock/v1/quotations/inquire-time-itemchartprice",
                               "FHKST03010200", {"FID_COND_MRKT_DIV_CODE": "J",
                               "FID_INPUT_ISCD": code, "FID_INPUT_HOUR_1": cutoff,
                               "FID_PW_DATA_INCU_YN": "Y", "FID_ETC_CLS_CODE": ""})
        else:
            payload = self.kis("/uapi/domestic-stock/v1/quotations/inquire-time-dailychartprice",
                               "FHKST03010230", {"FID_COND_MRKT_DIV_CODE": "J",
                               "FID_INPUT_ISCD": code, "FID_INPUT_HOUR_1": cutoff,
                               "FID_INPUT_DATE_1": day.strftime("%Y%m%d"),
                               "FID_PW_DATA_INCU_YN": "N", "FID_FAKE_TICK_INCU_YN": ""})
        return choose_minute(payload.get("output2", []), day, cutoff,
                             include_execution_volume=include_execution_volume)

    def closing_volume(self, code, day, price, auction_volume):
        # This endpoint has no date input. Only pair it with today's dated
        # 15:30 minute, and check again after the request to exclude rollover.
        if day != datetime.now(KST).date():
            raise DataError("거래량 당일 체결 API의 날짜 불일치")
        payload = self.kis("/uapi/domestic-stock/v1/quotations/inquire-time-itemconclusion",
                           "FHPST01060000", {"FID_COND_MRKT_DIV_CODE": "J",
                           "FID_INPUT_ISCD": code, "FID_INPUT_HOUR_1": "153100"})
        if day != datetime.now(KST).date():
            raise DataError("거래량 조회 중 거래일 변경")
        return reconcile_closing_volume(payload.get("output2", []), day, price, auction_volume)

    def current_shares(self, code):
        payload = self.kis("/uapi/domestic-stock/v1/quotations/inquire-price",
                           "FHKST01010100", {"FID_COND_MRKT_DIV_CODE": "J",
                                                "FID_INPUT_ISCD": code})
        return positive_int(payload.get("output", {}).get("lstn_stcn"))

    def kis_regular_close_snapshot(self, code, day):
        """Exact 15:30 KRX(J) bar plus listed shares; never use daily last price."""
        bar = self.minute(code, day, "153000", include_execution_volume=True)
        if bar is None or bar[0] != "153000":
            reason = (f"15:30 KRX 정규장 분봉 미확인 (마지막 {bar[0][:2]}:{bar[0][2:4]})"
                      if bar else "15:30 KRX 정규장 분봉 미확인")
            return Quote(None, None, "KIS KRX(J) 15:30 분봉; KIS 상장주식수", "",
                         datetime.now(KST).isoformat(timespec="seconds"), reason,
                         day.isoformat())
        shares = self.current_shares(code)
        volume, basis, evidence, volume_reason = None, "", "", ""
        try:
            volume, basis, evidence = self.closing_volume(code, day, bar[1], bar[2])
        except DataError as exc:
            if any(term in str(exc) for term in ("rate limited", "EGW00201", "HTTP 401", "HTTP 403", "token")):
                raise
            volume_reason = str(exc)
            evidence = getattr(exc, "evidence", "")
        return Quote(bar[1], shares, "KIS KRX(J) 15:30 분봉; KIS 상장주식수",
                     "15:30 KST 정규장 종가", datetime.now(KST).isoformat(timespec="seconds"),
                     "" if shares else "상장주식 수 미확인", day.isoformat(), volume,
                     "KIS KRX(J) inquire-time-itemconclusion output2.acml_vol",
                     basis, datetime.now(KST).isoformat(timespec="seconds"), volume_reason, evidence)

    def collect_same_day_close(self, codes, day, *, now=None):
        """Poll one sentinel until published, then collect each stock once."""
        now = now or (lambda: datetime.now(KST))
        ordered = list(codes)
        if not ordered:
            raise DataError("empty stock universe")
        deadline = datetime.combine(day, KIS_CLOSE_RETRY_UNTIL, tzinfo=KST)
        first_code = ordered[0]
        for attempt in range(3):
            first = self.kis_regular_close_snapshot(first_code, day)
            if first.price and first.shares:
                break
            checked = now()
            if checked.date() != day or checked + timedelta(minutes=5) > deadline or attempt == 2:
                raise DataError("KIS same-day KRX 15:30 close was not confirmed after bounded checks")
            self.sleep(300)
        quotes = {first_code: first}
        for code in ordered[1:]:
            self.sleep(0.2)  # Well below KIS's real-account requests/second limit.
            try:
                quotes[code] = self.kis_regular_close_snapshot(code, day)
            except DataError as exc:
                if any(term in str(exc) for term in ("rate limited", "EGW00201", "HTTP 401", "HTTP 403", "token")):
                    raise
                quotes[code] = Quote(None, None, "KIS KRX(J) 15:30 분봉; KIS 상장주식수",
                                     "", datetime.now(KST).isoformat(timespec="seconds"),
                                     "KIS 종가/주식 수 조회 실패", day.isoformat())
        missing = [code for code, quote in quotes.items()
                   if quote.price is None or quote.shares is None]
        checked = now()
        if missing and checked.date() == day and checked + timedelta(seconds=20) <= deadline:
            self.sleep(20)
            for code in missing:
                self.sleep(0.2)
                try:
                    quotes[code] = self.kis_regular_close_snapshot(code, day)
                except DataError as exc:
                    if any(term in str(exc) for term in ("rate limited", "EGW00201", "HTTP 401", "HTTP 403", "token")):
                        raise
        if not any(q.price is not None and q.shares is not None for q in quotes.values()):
            raise DataError("KIS same-day KRX close collection failed for all stocks")
        # Daily totals and output1 are not timestamped at the closing auction.
        # Never overwrite a time-verified volume with a later cumulative total.
        return quotes

    def collect_verified_close(self, codes, day):
        """Two market-wide daily requests; never substitute minute/current prices."""
        daily = self.closes(day)  # BAS_DD must match day for every accepted row.
        missing = [code for code in codes
                   if code not in daily or not all(daily[code][:2])]
        if missing:
            raise DataError(f"confirmed KRX close/share data incomplete ({len(missing)}/{len(codes)})")
        checked = datetime.now(KST).isoformat(timespec="seconds")
        return {code: Quote(daily[code][0], daily[code][1],
                            "KRX " + daily[code][2], "15:30 KST 정규장 종가",
                            checked, trade_date=day.isoformat(),
                            volume_reason="과거 일별 거래량은 15:30 누적과 분리 검증 불가") for code in codes}

    def data_go_kr_closes(self, day):
        if not self.data_go_kr_key:
            raise DataError("DATA_GO_KR_API_KEY 설정 필요")
        result = {}
        seen = 0
        target_day = day.strftime("%Y%m%d")
        for page in range(1, 11):
            payload = self._request("GET", DATA_GO_KR, params={
                "serviceKey": self.data_go_kr_key,
                "resultType": "json",
                "numOfRows": 3000,
                "pageNo": page,
                "basDt": target_day,
            })
            response = payload.get("response") or {}
            header = response.get("header") or {}
            if str(header.get("resultCode", "")) != "00":
                code = str(header.get("resultCode", "unknown"))
                raise DataError(f"data.go.kr rejected getStockPriceInfo: {code}")
            body = response.get("body") or {}
            total_count = int(body.get("totalCount") or 0)
            items = body.get("items")
            if isinstance(items, dict):
                rows = items.get("item", [])
                if isinstance(rows, dict):
                    rows = [rows]
            elif isinstance(items, list):
                rows = items
            else:
                rows = []
            for row in rows:
                seen += 1
                if row.get("mrktCtg") not in ("KOSPI", "KOSDAQ"):
                    continue
                if str(row.get("basDt", "")).replace("-", "") != target_day:
                    continue
                code = str(row.get("srtnCd") or "").removeprefix("A")
                if not (len(code) == 6 and code.isdigit()):
                    continue
                result[code] = (
                    positive_int(row.get("clpr")),
                    positive_int(row.get("lstgStCnt") or row.get("lstgStcnt")),
                )
            if not rows or seen >= total_count:
                break
        if not result:
            raise KRXCloseEmpty("data.go.kr confirmed close dataset empty or not yet published")
        return result

    def collect_data_go_kr_close(self, codes, day):
        """Bulk confirmed closes from data.go.kr (published T+1 ~13:00 KST)."""
        daily = self.data_go_kr_closes(day)
        missing = [code for code in codes
                   if code not in daily or not all(daily[code][:2])]
        if missing:
            raise DataError(f"data.go.kr close/share data incomplete ({len(missing)}/{len(codes)})")
        checked = datetime.now(KST).isoformat(timespec="seconds")
        return {code: Quote(daily[code][0], daily[code][1],
                            "공공데이터포털 getStockPriceInfo", "15:30 KST 정규장 종가",
                            checked, trade_date=day.isoformat(),
                            volume_reason="과거 일별 거래량은 15:30 누적과 분리 검증 불가") for code in codes}

    def collect_kis_historical_close(self, codes, day, *, include_shares=True):
        """Collect exact 15:30 KRX(J) minute closes for a past trade date via KIS."""
        ordered = list(codes)
        if not ordered:
            raise DataError("empty stock universe")
        source_label = "KIS KRX(J) 15:30 분봉; KIS 상장주식수"
        quotes = {}
        for index, code in enumerate(ordered):
            if index:
                self.sleep(0.2)
            checked = datetime.now(KST).isoformat(timespec="seconds")
            try:
                bar = self.minute(code, day, "153000")
                if bar is None or bar[0] != "153000":
                    reason = (f"15:30 KRX 정규장 분봉 미확인 (마지막 {bar[0][:2]}:{bar[0][2:4]})"
                              if bar else "15:30 KRX 정규장 분봉 미확인")
                    quotes[code] = Quote(
                        None, None, source_label, "", checked, reason, day.isoformat(),
                        volume_reason="과거 일별 거래량은 15:30 누적과 분리 검증 불가",
                    )
                    continue
                shares = self.current_shares(code) if include_shares else None
                reason = "" if (not include_shares or shares is not None) else "상장주식 수 미확인"
                if not include_shares:
                    reason = "전일 종가 전용 (상장주식 수 생략)"
                quotes[code] = Quote(
                    bar[1], shares, source_label, "15:30 KST 정규장 종가", checked,
                    reason, day.isoformat(),
                    volume_reason="과거 일별 거래량은 15:30 누적과 분리 검증 불가",
                )
            except DataError as exc:
                if any(term in str(exc) for term in ("rate limited", "EGW00201", "HTTP 401", "HTTP 403", "token")):
                    raise
                quotes[code] = Quote(
                    None, None, source_label, "", checked, "KIS 과거 종가/주식 수 조회 실패",
                    day.isoformat(), volume_reason="과거 일별 거래량은 15:30 누적과 분리 검증 불가",
                )
        if include_shares:
            ok = any(q.price is not None and q.shares is not None for q in quotes.values())
        else:
            ok = any(q.price is not None for q in quotes.values())
        if not ok:
            raise DataError("KIS historical KRX close collection failed for all stocks")
        return quotes

    def collect(self, codes, day, slot):
        if slot not in ("1130", "1500"):
            raise DataError("invalid price slot")
        shares = {}
        for attempt in range(3):
            try:
                shares = self.shares(day)
            except DataError:
                shares = {}
            if all(c in shares and shares[c][0] for c in codes) or attempt == 2:
                break
            self.sleep(10 * (attempt + 1))
        quotes = {}
        for code in codes:
            minute = None
            minute_error = ""
            for attempt in range(3):
                try:
                    minute = self.minute(code, day, "150000" if slot == "1500" else "113000")
                except DataError as exc:
                    minute = None
                    minute_error = str(exc)
                if minute or attempt == 2:
                    break
                self.sleep(3 * (attempt + 1))
            share, share_endpoint = shares.get(code, (None, ""))
            if not share and day == datetime.now(KST).date():
                try:
                    share = self.current_shares(code)
                    share_endpoint = "KIS KRX 현재가 상장주식수(lstn_stcn)"
                except DataError:
                    share = None
            checked = datetime.now(KST).isoformat(timespec="seconds")
            if minute and share:
                quotes[code] = Quote(minute[1], share,
                    "KIS KRX 분봉; " + (share_endpoint if share_endpoint.startswith("KIS") else "KRX " + share_endpoint),
                    f"{minute[0][:2]}:{minute[0][2:4]} KST", checked)
            else:
                quotes[code] = Quote(None, None, "KIS KRX; KRX", "", checked,
                    (minute_error or f"당일 {'15:00' if slot == '1500' else '11:30'} 이전 정규장 분봉 없음") if not minute else "상장주식 수 미확인")
            self.sleep(0.12)
        return quotes
