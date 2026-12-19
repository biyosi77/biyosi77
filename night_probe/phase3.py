"""December 18 read-only verification. Only emit allowlisted numeric facts."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Lock
import sys
import time
from urllib.request import urlopen

import phase2
from phase2 import number as n, report, options, get, hist, snapshot, program, DATES
from probe import DAY, PREV, KST, MASTER, contracts, connect

LOCK = Lock()
F = "futureoption"
STOCK = "stock"
GROUPS = ("frgn","orgn","prsn")


def rows(body, key="output"):
    value = body.get(key) or []
    return [value] if isinstance(value,dict) else value


def dated(records, date):
    selected = [r for r in records if r.get("stck_bsop_date")==date]
    return selected[0] if len(selected)==1 else {}


def selected(r, keys):
    return [n(r.get(k)) for k in keys.split()]


def night_records(b, code):
    h = b.get("output1") or {}
    if str(h.get("futs_shrn_iscd","")).strip()!=code:
        return dict(match=False,error=b.get("error"),count=len(rows(b,"output2")))
    result = {}
    for r in rows(b,"output2"):
        d,t = r.get("stck_bsop_date",""),r.get("stck_cntg_hour","")
        if not phase2.stamp(d,t):
            continue
        entry=result.setdefault(d,dict(first=t,last=t,count=0,edges=[]))
        entry.update(first=min(t,entry["first"]),last=max(t,entry["last"]),count=entry["count"]+1)
        if t in ("180000","180030","300000","295959","295930","060000"):
            entry["edges"].append([t]+selected(r,"futs_prpr cntg_vol futs_oprc futs_hgpr futs_lwpr"))
    return dict(match=True,dates=result)


def investigate(p,code):
    params=dict(FID_COND_MRKT_DIV_CODE="CM",FID_INPUT_ISCD=code)
    b=get(F,"inquire-price","FHMIF10000000",**params)
    h=b.get("output1") or {}
    report(p+"_CM",dict(code=code,error=b.get("error"),fields=selected(h,
        "futs_prpr futs_sdpr futs_prdy_clpr futs_prdy_vrss futs_prdy_ctrt acml_vol futs_last_tr_date stck_bsop_date stck_cntg_hour bsop_hour hts_otst_stpl_qty otst_stpl_qty_icdc")))
    b=get(F,"inquire-daily-fuopchartprice","FHKIF03020100",**params,
          FID_INPUT_DATE_1=PREV,FID_INPUT_DATE_2="20261221",FID_PERIOD_DIV_CODE="D")
    report(p+"_days",dict(match=(b.get("output1") or {}).get("futs_shrn_iscd","").strip()==code,
          error=b.get("error"),daily={d:selected(r,"futs_prpr acml_vol futs_oprc futs_hgpr futs_lwpr")
          for r in rows(b,"output2") if (d:=r.get("stck_bsop_date")) in (PREV,DAY,"20261219","20261221")}))
    for date,hour,interval in [(DAY,"300000","30"),(DAY,"300100","60"),(DAY,"180500","30"),
                               ("20261219","300000","30"),("20261221","300000","30")]:
        b=get(F,"inquire-time-fuopchartprice","FHKIF03020200",**params,FID_INPUT_DATE_1=date,
              FID_INPUT_HOUR_1=hour,FID_HOUR_CLS_CODE=interval,FID_FAKE_TICK_INCU_YN="N",FID_PW_DATA_INCU_YN="Y")
        report(p+"_"+date+"_"+hour,night_records(b,code))
    h=hist(code,"F").get("output1") or {}
    report(p+"_day",dict(match=h.get("futs_shrn_iscd")==code,values=snapshot(h)))


def flow(r):
    return {k:selected(r,f"{k}_ntby_qty {k}_ntby_tr_pbmn {k}_shnu_vol {k}_seln_vol") for k in GROUPS}


def investor(m,c):
    b=get(STOCK,"inquire-investor-time-by-market","FHPTJ04030000",FID_INPUT_ISCD=m,FID_INPUT_ISCD_2=c)
    a=rows(b)
    report(m+"_"+c,dict(count=len(a),error=b.get("error"),snapshot=flow(a[0]) if len(a)==1 else None,
                        date=n(a[0].get("stck_bsop_date")) if a else None))


def spot(m,c,k):
    b=get(STOCK,"inquire-investor-daily-by-market","FHPTJ04040000",FID_COND_MRKT_DIV_CODE="U",
          FID_INPUT_ISCD=c,FID_INPUT_DATE_1=DAY,FID_INPUT_ISCD_1=m,FID_INPUT_DATE_2=DAY,FID_INPUT_ISCD_2=c)
    report(m+"_daily",{d:flow(dated(rows(b),d)) for d in (DAY,PREV)})
    idx=get(STOCK,"inquire-daily-indexchartprice","FHKUP03500100",FID_COND_MRKT_DIV_CODE="U",
            FID_INPUT_ISCD=c,FID_PERIOD_DIV_CODE="D",**DATES)
    b=get(STOCK,"comp-program-trade-daily","FHPPG04600001",FID_COND_MRKT_DIV_CODE="J",
          FID_MRKT_CLS_CODE=k,**DATES)
    report(m+"_program",program(rows(b)))
    for date in (DAY,PREV):
        r=dated(rows(b),date)
        report(m+"_scale_"+date,dict(index=selected(dated(rows(idx,"output2"),date),"acml_tr_pbmn acml_vol"),
            sell=selected(r,"whol_smtn_seln_tr_pbmn whol_seln_tr_pbmn_rate whol_smtn_seln_vol whol_seln_vol_rate"),
            buy=selected(r,"whol_smtn_shnu_tr_pbmn whol_shun_tr_pbmn_rate whol_smtn_shnu_vol whol_shun_vol_rate")))


def option(code):
    try:
        with LOCK:
            time.sleep(.20)
        b=hist(code,"O")
        h=b.get("output1") or {}
        if code not in [str(h.get(k,"")).strip() for k in ("optn_shrn_iscd","futs_shrn_iscd")]:
            return None
        r=dated(rows(b,"output2"),DAY)
        return snapshot(h)+[n(r.get("acml_vol")),n(r.get("hts_otst_stpl_qty"))]
    except Exception:
        return None


def aggregate(chain,values):
    keys=sorted({k for k,s in chain})
    result=dict(listed=len(keys),matched=sum(x is not None for x in values.values()))
    for field,i in (("oi",0),("delta",1),("volume",2),("dated_volume",3),("dated_oi",4)):
        sums=[]
        for side in "CP":
            items=[values.get(chain.get((k,side))) for k in keys]
            sums.append(sum(v[i] for v in items) if all(v and v[i] is not None for v in items) else None)
        result[field]=sums
        if field in ("volume","oi","dated_volume"):
            result[field+"_pcr"]=round(sums[1]/sums[0],6) if sums[0] and sums[1] is not None else None
    result["volume_unverified"]=sum(not v or v[2] is None or v[2]!=v[3] for v in values.values())
    return result


def chain_check(p,book):
    month=min(m for name,m in book if name==p)
    chain=book[p,month]
    codes=list(chain.values())
    if not 0<len(codes)<=650:
        raise ValueError()
    with ThreadPoolExecutor(max_workers=6) as pool:
        values=dict(zip(codes,pool.map(option,codes)))
    report(p+"_pcr",dict(month=month,**aggregate(chain,values)))
    for k in sorted({k for k,s in chain}):
        if k in ((787.5,790,792.5) if p=="KOSPI200" else (1175,1200,1225)):
            report(p+"_check_"+str(k),[values.get(chain.get((k,s))) for s in "CP"])


def main():
    if sys.argv[1:]!=["--live"] or datetime.now(KST).strftime("%Y%m%d")!="20261220":
        raise SystemExit("outside date")
    with urlopen(MASTER,timeout=15) as stream:
        blob=stream.read()
    futures=contracts(blob)
    book,_=options(blob)
    phase2.query=connect(generic=True)
    work=[(investigate,(p,min((m,c) for (name,m),c in futures.items() if name==p)[1]))
          for p in ("KOSPI200","KSQ150")]
    work+=[(spot,("KSP","0001","K")),(spot,("KSQ","1001","Q"))]
    for m,codes in [("KSP",["0001"]),("KSQ",["1001"]),("K2I",["F001","OC01","OP01"]),("KQI",["F002","OC03","OP03"])]:
        work.extend((investor,(m,c)) for c in codes)
    work.extend((chain_check,(p,book)) for p in ("KSQ150","KOSPI200"))
    for fn,args in work:
        try:
            fn(*args)
        except Exception as exc:
            report(fn.__name__+"_"+args[0],type(exc).__name__)


if __name__=="__main__":
    try:
        main()
    except Exception as exc:
        raise SystemExit(type(exc).__name__) from None
