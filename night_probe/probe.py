"""Two index futures only. Offline by default, fixed historical probe with --live."""
import io
import json
import os
import re
import sys
import time
import zipfile
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

MASTER = "https://new.real.download.dws.co.kr/common/master/fo_idx_code.mst.zip"
BASE = "https://openapi.koreainvestment.com:9443"
PRODUCTS = {b"1": ("KOSPI200", "F"), b"3": ("KSQ150", "코스닥150F")}
KST = timezone(timedelta(hours=9))
DAY, PREV = "20261218", "20261217"


def contracts(blob):
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        lines = archive.read("fo_idx_code.mst").splitlines()
    book, seen = {}, set()
    for row in lines:
        if len(row) != 121:
            raise ValueError("master width")
        if row[:1] not in PRODUCTS:
            continue
        product, prefix = PRODUCTS[row[:1]]
        name = row[22:63].decode("cp949").strip()
        if row[81:].strip().decode("cp949") != product or not name.startswith(prefix + " "):
            continue
        month = name[len(prefix):].strip()
        if not re.fullmatch(r"20[0-9]{2}(0[1-9]|1[0-2])", month):
            continue
        code = row[1:10].strip().decode("ascii")
        if not re.fullmatch("[A-Z0-9]{6}", code) or code in seen or (product, month) in book:
            raise ValueError("missing or duplicate contract")
        book[product, month] = code
        seen.add(code)
    return book


def front(book, product, opened, final_times):
    """opened is the KST opening instant from a verified calendar, None on closure.
    final_times may be partial but must cover every candidate considered.
    """
    if opened is None:
        return None
    if opened.utcoffset() is None:
        raise ValueError("missing session timezone")
    for p, month in sorted(book):
        if p != product:
            continue
        code = book[p, month]
        end = final_times[code]
        if end.utcoffset() is None or end.astimezone(KST).strftime("%Y%m") != month:
            raise ValueError("expiry mismatch")
        if opened < end:
            return month, code
    raise ValueError("no listed expiry")


def positive(value):
    n = Decimal(str(value))
    if not n.is_finite() or n <= 0:
        raise ValueError("invalid price")
    return n


def change(code, price, reference):
    if reference is None or reference["code"] != code:
        return None
    base = positive(reference["price"])
    diff = positive(price) - base
    return [str(diff), str(round(100 * diff / base, 4))]


def night(code, session=None, tick=None, settlement=None):
    result = dict(close=None, last_kst=None, change=None, source="H0MFCNT0",
                  status="no archived final trade / session")
    if (not session or not tick or not session.get("complete")
            or not session.get("business_date") or not tick.get("at")
            or not tick.get("price") or not session.get("start") or not session.get("end")):
        return result
    if (tick.get("source") != "H0MFCNT0" or tick.get("code") != code
            or tick.get("business_date") != session["business_date"]
            or any(t.utcoffset() is None for t in (tick["at"], session["start"], session["end"]))
            or not session["start"] <= tick["at"] <= session["end"]):
        return result
    if settlement and settlement["date"] != session["previous_day"]:
        settlement = None
    result.update(close=str(positive(tick["price"])), last_kst=tick["at"].astimezone(KST).isoformat(),
                  change=change(code, tick["price"], settlement), status="verified close")
    return result


def archive_night(book, product, session, final_times, trades, settlements):
    """Inputs are verified session metadata and an ordered, gap-checked trade archive."""
    if not session or not session.get("start"):
        return None
    month, code = front(book, product, session["start"], final_times)
    key = (code, session.get("business_date"))
    stream = trades.get(key, [])
    tick = stream[-1] if stream else None
    settlement = settlements.get((code, session["previous_day"]))
    return dict(product=product, month=month, code=code, business_date=key[1],
                night=night(code, session, tick, settlement))


def daily(code, body):
    if body["output1"]["futs_shrn_iscd"].strip() != code:
        raise ValueError("contract mismatch")
    rows = {}
    for row in body["output2"]:
        d = row["stck_bsop_date"]
        if d in (DAY, PREV):
            if d in rows:
                raise ValueError("duplicate day")
            rows[d] = str(positive(row["futs_prpr"]))
    if DAY not in rows:
        raise ValueError("missing target")
    ref = dict(code=code, price=rows[PREV]) if PREV in rows else None
    return dict(date=DAY, close=rows[DAY], previous=rows.get(PREV),
                change=change(code, rows[DAY], ref), settlement=None)


def connect(*, generic=False):
    key, secret = os.environ["KIS_APP_KEY"], os.environ["KIS_APP_SECRET"]
    auth = dict(grant_type="client_credentials", appkey=key, appsecret=secret)
    req = Request(BASE + "/oauth2/tokenP", json.dumps(auth).encode(),
                  {"Content-Type": "application/json"})
    with urlopen(req, timeout=15) as response:
        token = json.load(response)["access_token"]

    def query(market, path, tr, **params):
        time.sleep(0.4)
        if market not in ("stock", "futureoption", "overseas-futureoption"):
            raise ValueError("market")
        segment = market if market == "overseas-futureoption" else "domestic-" + market
        url = BASE + f"/uapi/{segment}/v1/quotations/" + path
        headers = dict(authorization="Bearer " + token, appkey=key, appsecret=secret,
                       tr_id=tr, custtype="P")
        with urlopen(Request(url + "?" + urlencode(params), headers=headers), timeout=15) as resp:
            body = json.load(resp)
        if body.get("rt_cd") != "0":
            raise RuntimeError("API declined")
        return body
    def quote(code, path, tr, **params):
        return query("futureoption", path, tr, FID_COND_MRKT_DIV_CODE="F", FID_INPUT_ISCD=code, **params)
    return query if generic else quote


def probe(book, product, quote):
    # Fixed historical window. Only accept a snapshot whose earliest listing
    # is beyond the target month. Never infer past expiries from later codes.
    month, code = min((m, c) for (p, m), c in book.items() if p == product)
    if month <= DAY[:6]:
        raise ValueError("needs final session calendar")
    out = dict(product=product, month=month, code=code, regular=None, night=night(code))
    try:
        info = quote(code, "inquire-price", "FHMIF10000000")["output1"]
        last = datetime.strptime(info["futs_last_tr_date"], "%Y%m%d").date()
        if last.strftime("%Y%m") != month:
            raise ValueError("expiry mismatch")
        out["expiry"] = last.isoformat()
        out["has_settlement_field"] = any("sttl_prc" in k for k in info)
    except Exception as exc:
        out["expiry_error"] = type(exc).__name__
    try:
        data = quote(code, "inquire-daily-fuopchartprice", "FHKIF03020100",
                     FID_INPUT_DATE_1=PREV, FID_INPUT_DATE_2=DAY, FID_PERIOD_DIV_CODE="D")
        out["target_present"] = any(r.get("stck_bsop_date") == DAY for r in data["output2"])
        out["daily_count"] = len(data["output2"])
        out["match"] = data["output1"].get("futs_shrn_iscd", "").strip() == code
        out["regular"] = daily(code, data)
    except Exception as exc:
        out["daily_error"] = type(exc).__name__
    try:
        bars = quote(code, "inquire-time-fuopchartprice", "FHKIF03020200",
                     FID_INPUT_DATE_1="20261219", FID_INPUT_HOUR_1="060000",
                     FID_HOUR_CLS_CODE="60", FID_PW_DATA_INCU_YN="Y",
                     FID_FAKE_TICK_INCU_YN="N")
        out["bar_match"] = bars["output1"].get("futs_shrn_iscd", "").strip() == code
        out["bar_count"] = len(bars["output2"])
        out["window_bars"] = sum(
            (r["stck_bsop_date"] == DAY and "180000" <= r["stck_cntg_hour"] <= "235959")
            or (r["stck_bsop_date"] == "20261219" and "000000" <= r["stck_cntg_hour"] <= "060000")
            for r in bars["output2"])
    except Exception as exc:
        out["bar_error"] = type(exc).__name__
    return out


if __name__ == "__main__":
    try:
        if sys.argv[1:] != ["--live"]:
            raise SystemExit("requires --live")
        with urlopen(MASTER, timeout=20) as response:
            listing = contracts(response.read())
        if datetime.now(KST).strftime("%Y%m%d") != "20261219":
            raise SystemExit("outside snapshot date")
        client = connect()
        print("AUTH OK")
        for name, _ in PRODUCTS.values():
            print("RESULT " + json.dumps(probe(listing, name, client)), flush=True)
    except HTTPError as error:
        raise SystemExit("HTTP " + str(error.code)) from None
    except Exception as error:
        raise SystemExit(type(error).__name__) from None
