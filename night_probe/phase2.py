"""One-off 18 Dec observations. Never promote an undated snapshot to a close."""
import io
import json
import re
import sys
import zipfile
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal
from urllib.request import urlopen
from probe import connect, contracts, DAY, PREV, MASTER, KST

DATES = dict(FID_INPUT_DATE_1=PREV, FID_INPUT_DATE_2=DAY)
F = "futureoption"
METRICS = ("hts_otst_stpl_qty", "otst_stpl_qty_icdc", "acml_vol")


def number(x):
    try:
        n = Decimal(str(x).strip().replace(",", ""))
        if n.is_finite() and abs(n) < 10**18:
            return int(n) if n == int(n) else float(n)
    except ArithmeticError:
        pass


def report(label, data):
    print("CHECK", label, json.dumps(data, separators=(",",":")), flush=True)


def get(*args, **kw):
    try:
        return query(*args, **kw)
    except Exception as exc:
        return {"error": type(exc).__name__}


def options(blob):
    book, indexes, seen = defaultdict(dict), {}, set()
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        for r in z.read("fo_idx_code.mst").splitlines():
            if r[:1] not in (b"5", b"6", b"J", b"K"):
                continue
            p = r[81:].strip().decode("ascii")
            name, month, label = r[22:62].decode("cp949").split()
            side = name[-1]
            expected = {b"5":("KOSPI200","C"), b"6":("KOSPI200","P"),
                        b"J":("KSQ150","코스닥150C"), b"K":("KSQ150","코스닥150P")}
            code = r[1:10].strip().decode("ascii")
            strike = number(r[63:71].decode())
            if (expected[r[:1]] != (p,name) or not re.fullmatch(r"20\d{2}(0[1-9]|1[0-2])",month)
                    or not strike or strike != number(label) or code in seen
                    or not re.fullmatch("[A-Z0-9]{9}",code) or (strike,side) in book[p,month]):
                raise ValueError("invalid option")
            seen.add(code)
            book[p,month][strike,side] = code
            indexes[p] = r[72:76].decode().strip()
    return book, indexes


def program(rows):
    result = {}
    for r in rows:
        date = r.get("stck_bsop_date")
        if date not in (PREV, DAY):
            continue
        if date in result:
            raise ValueError("duplicate")
        a,b = [number(r.get(k+"_smtn_ntby_tr_pbmn")) for k in ("arbt","nabt")]
        if a is None or b is None:
            continue
        result[date] = [a,b,a+b]
        buy,sell = [number(r.get("whol_smtn_"+k+"_tr_pbmn")) for k in ("shnu","seln")]
        if None not in (buy,sell):
            result["difference_"+date] = buy-sell-a-b
    if DAY in result and PREV in result:
        result["change"] = [x-y for x,y in zip(result[DAY],result[PREV])]
    return result


def stamp(d,t):
    if not re.fullmatch("[0-9]{8}",d) or not re.fullmatch("[0-9]{6}",t):
        return None
    h,m,s = int(t[:2]),int(t[2:4]),int(t[4:])
    if h>30 or m>59 or s>59 or (h==30 and (m or s)):
        return None
    try:
        return datetime.strptime(d,"%Y%m%d").replace(tzinfo=KST)+timedelta(hours=h,minutes=m,seconds=s)
    except ValueError:
        return None


def bars(body,code):
    rows = body.get("output2") or []
    matched = body.get("output1",{}).get("futs_shrn_iscd","").strip()==code
    groups = defaultdict(list)
    for r in rows:
        d,t = r.get("stck_bsop_date",""),r.get("stck_cntg_hour","")
        ts = stamp(d,t)
        if not ts:
            continue
        groups[d].append((t,number(r.get("futs_prpr"))))
    return dict(error=body.get("error"), match=matched,n=len(rows),
                ranges={d:[len(v),min(t for t,_ in v),max(t for t,_ in v),
                           [x for t,x in v if t in ("300000","060000") and matched]]
                        for d,v in groups.items()})


def snapshot(h):
    return [number(h.get(k)) for k in METRICS]


def hist(code,market):
    return get(F,"inquire-daily-fuopchartprice","FHKIF03020100",FID_COND_MRKT_DIV_CODE=market,
               FID_INPUT_ISCD=code, FID_PERIOD_DIV_CODE="D", **DATES)


def future(p, code):
    info = dict(FID_COND_MRKT_DIV_CODE="F", FID_INPUT_ISCD=code)
    b = get(F,"inquire-price","FHMIF10000000",**info)
    h = b.get("output1") or {}
    daily = hist(code,"F")
    head = daily.get("output1") or {}
    report(p+"_F",dict(code=code, price=number(h.get("futs_prpr")),base=number(h.get("futs_sdpr")),
           diff=number(h.get("futs_prdy_vrss")),pct=number(h.get("futs_prdy_ctrt")),
           snap=snapshot(h), summary=snapshot(head), match=head.get("futs_shrn_iscd")==code,
           has_date=bool(h.get("stck_bsop_date")),has_time=bool(h.get("bsop_hour") or h.get("stck_cntg_hour")),
           dated_oi={r["stck_bsop_date"]:number(r.get(METRICS[0])) for r in daily.get("output2",[])
                     if r.get("stck_bsop_date") in (DAY,PREV)}))
    for d,t in [(DAY,"300000"),("20261219","060000"),(DAY,"235959"),("20261221","060000")]:
        b = get(F,"inquire-time-fuopchartprice","FHKIF03020200",**info,
                FID_INPUT_DATE_1=d,FID_INPUT_HOUR_1=t,FID_HOUR_CLS_CODE="60",
                FID_PW_DATA_INCU_YN="Y",FID_FAKE_TICK_INCU_YN="N")
        report(p+"_"+d+"_"+t,bars(b,code))


def ratio(pairs):
    result = []
    for i in (0,2):
        calls,puts = [[pair[s][i] for pair in pairs] for s in ("C","P")]
        result.append(None if None in calls+puts or not sum(calls) else round(sum(puts)/sum(calls),5))
    return result


def check_chain(p,month,chain,index):
    strikes = sorted(k for k,s in chain if s=="C" and (k,"P") in chain)
    idx = get("stock","inquire-daily-indexchartprice","FHKUP03500100",FID_COND_MRKT_DIV_CODE="U",
              FID_INPUT_ISCD=index,FID_PERIOD_DIV_CODE="D",**DATES)
    spot = next((number(r.get("bstp_nmix_prpr")) for r in idx.get("output2",[])
                 if r.get("stck_bsop_date")==DAY),None)
    board = {}
    if p=="KOSPI200":
        b = get(F,"display-board-callput","FHPIF05030100",FID_COND_MRKT_DIV_CODE="O",
                FID_COND_SCR_DIV_CODE="20503",FID_MRKT_CLS_CODE="CO",FID_MTRT_CNT=month,
                FID_MRKT_CLS_CODE1="PO",FID_COND_MRKT_CLS_CODE="")
        for side,field in zip("CP",("output1","output2")):
            for r in b.get(field,[]):
                k = number(r.get("acpr"))
                if chain.get((k,side)) and chain[k,side]==r.get("optn_shrn_iscd","").strip():
                    board.setdefault(k,{})[side]=snapshot(r)
        pairs = [v for v in board.values() if len(v)==2]
        report(p+"_board",dict(matched=len(pairs),pcr=ratio(pairs)))
    report(p+"_master",dict(index=index,spot=spot,month=month,count=len(strikes)))
    if not spot or not strikes[0]<=spot<=strikes[-1]:
        report(p+"_fallback", "centered on regular future, not ATM")
        spot = {"KOSPI200":782.55, "KSQ150":1211.20}[p]
    pos = min(range(len(strikes)),key=lambda i:abs(strikes[i]-spot))
    sample = {}
    for k in strikes[max(0,pos-1):pos+2]:
        pair = {}
        for side in "CP":
            code = chain[k,side]
            b = hist(code,"O")
            h = b.get("output1") or {}
            match = code in [str(h.get(f,"")).strip() for f in ("optn_shrn_iscd","futs_shrn_iscd")]
            vals = snapshot(h) if match else [None]*3
            daily = {r["stck_bsop_date"]:snapshot(r) for r in b.get("output2",[])
                     if r.get("stck_bsop_date") in (DAY,PREV) and match}
            current = get(F,"inquire-price","FHMIF10000000",FID_COND_MRKT_DIV_CODE="O",
                          FID_INPUT_ISCD=code).get("output1") or {}
            pair[side] = dict(code=code,match=match,summary=vals,dated=daily,
                              quote=snapshot(current),expiry=number(current.get("futs_last_tr_date") or current.get("optn_last_tr_date")),board=board.get(k,{}).get(side))
        sample[k]=pair
    report(p+"_sample",dict(center=strikes[pos],rows=sample,
           pcr=ratio([{s:v["summary"] for s,v in pair.items()} for pair in sample.values()])))


def main():
    global query
    if sys.argv[1:]!=["--live"] or datetime.now(KST).strftime("%Y%m%d")!="20261219":
        raise SystemExit("snapshot window closed")
    with urlopen(MASTER,timeout=15) as response:
        blob = response.read()
    futures = contracts(blob)
    chains, indexes = options(blob)
    query = connect(generic=True)
    for market in ("K","Q"):
        b=get("stock","comp-program-trade-daily","FHPPG04600001",FID_COND_MRKT_DIV_CODE="J",
              FID_MRKT_CLS_CODE=market,**DATES)
        report("program_"+market,program(b.get("output",[])))
    for product in ("KOSPI200","KSQ150"):
        month=min(m for p,m in chains if p==product)
        code=min((m,c) for (p,m),c in futures.items() if p==product)[1]
        for func,args in [(future,(product,code)),(check_chain,(product,month,chains[product,month],indexes[product]))]:
            try:
                func(*args)
            except Exception as exc:
                report(product+"_error",type(exc).__name__)


if __name__=="__main__":
    try:
        main()
    except Exception as exc:
        raise SystemExit(type(exc).__name__) from None
