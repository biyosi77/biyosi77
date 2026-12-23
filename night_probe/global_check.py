"""Single dated read-only verification. Summary fields with no date are excluded."""
import sys
from datetime import datetime
from urllib.request import urlopen
from concurrent.futures import ThreadPoolExecutor
import phase2 as p
import phase3 as q
from phase3 import report, rows, dated, selected, get, n, night_records, flow
from probe import MASTER, KST, contracts, connect

D="20261222"
P="20261221"
DATES=dict(FID_INPUT_DATE_1=P,FID_INPUT_DATE_2=D)
# Contract list checked against KIS ffcode.mst for 23 December.
CODES="ESH27 NQH27 YMH27 CLG27 BRNG27 GCG27 SIH27 HGH27".split()


def foreign(code):
    args=dict(SRS_CD=code)
    a=get("overseas-futureoption","inquire-price","HHDFC55010000",**args)
    b=get("overseas-futureoption","stock-detail","HHDFC55010100",**args)
    h=a.get("output1") or {}
    r=b.get("output1") or {}
    report(code,dict(quote=selected(h,"sttl_price prev_price sbsnsdate proc_date trd_to_date"),
          detail=selected(r,"sttl_date prev_price trd_to_date"),same_market=bool(h.get("exch_cd")) and h.get("exch_cd")==r.get("exch_cd"),
          error=a.get("error") or b.get("error")))


def domestic(pname,code):
    for market in ("F","CM"):
        args=dict(FID_COND_MRKT_DIV_CODE=market,FID_INPUT_ISCD=code)
        a=get("futureoption","inquire-daily-fuopchartprice","FHKIF03020100",**args,**DATES,FID_PERIOD_DIV_CODE="D")
        h=a.get("output1") or {}
        result=dict(match=str(h.get("futs_shrn_iscd","")).strip()==code,code=code,
                    days={d:selected(dated(rows(a,"output2"),d),"futs_prpr acml_vol futs_oprc futs_hgpr futs_lwpr") for d in (D,P)})
        if market=="CM":
            b=get("futureoption","inquire-price","FHMIF10000000",**args)
            result["night"]=selected(b.get("output1") or {},"futs_prpr futs_sdpr futs_prdy_vrss futs_prdy_ctrt acml_vol futs_last_tr_date")
            for hour in ("180500","300000"):
                r=get("futureoption","inquire-time-fuopchartprice","FHKIF03020200",**args,
                      FID_INPUT_DATE_1=D,FID_INPUT_HOUR_1=hour,FID_HOUR_CLS_CODE="30",
                      FID_FAKE_TICK_INCU_YN="N",FID_PW_DATA_INCU_YN="Y")
                result[hour]=night_records(r,code).get("dates",{}).get(D)
        report(pname+"_"+market,result)


def index(code):
    b=get("stock","inquire-daily-indexchartprice","FHKUP03500100",FID_COND_MRKT_DIV_CODE="U",
          FID_INPUT_ISCD=code,FID_PERIOD_DIV_CODE="D",**DATES)
    report("index"+code,{d:n(dated(rows(b,"output2"),d).get("bstp_nmix_prpr")) for d in (P,D)})


def spot(m,c,k):
    b=get("stock","inquire-investor-daily-by-market","FHPTJ04040000",FID_COND_MRKT_DIV_CODE="U",
          FID_INPUT_ISCD=c,FID_INPUT_DATE_1=D,FID_INPUT_ISCD_1=m,FID_INPUT_DATE_2=D,FID_INPUT_ISCD_2=c)
    report(m+"_cash",{d:flow(dated(rows(b),d)) for d in (D,P)})
    b=get("stock","comp-program-trade-daily","FHPPG04600001",FID_COND_MRKT_DIV_CODE="J",
          FID_MRKT_CLS_CODE=k,**DATES)
    report(m+"_program",{d:selected(dated(rows(b),d),"arbt_smtn_ntby_tr_pbmn nabt_smtn_ntby_tr_pbmn whol_smtn_shnu_tr_pbmn whol_smtn_seln_tr_pbmn") for d in (P,D)})


def quantity(code):
    with q.LOCK:
        q.time.sleep(.21)
    b=get("futureoption","inquire-daily-fuopchartprice","FHKIF03020100",FID_COND_MRKT_DIV_CODE="O",
          FID_INPUT_ISCD=code,FID_PERIOD_DIV_CODE="D",**DATES)
    h=b.get("output1") or {}
    if code not in [str(h.get(f,"")).strip() for f in ("optn_shrn_iscd","futs_shrn_iscd")]:
        return None
    return n(dated(rows(b,"output2"),D).get("acml_vol"))


def count(chain,values):
    strikes={k for k,s in chain}
    sums=[]
    for s in "CP":
        side=[values.get(chain.get((k,s))) for k in strikes]
        sums.append(sum(side) if side and None not in side else None)
    return dict(listed=len(chain),matched=sum(v is not None for v in values.values()),volume=sums)


def options(name,book):
    month=min(m for p,m in book if p==name)
    chain=book[name,month]
    codes=list(chain.values())
    if not 0<len(codes)<=750:
        raise ValueError()
    with ThreadPoolExecutor(max_workers=6) as pool:
        values=dict(zip(codes,pool.map(quantity,codes)))
    report(name+"_options",dict(month=month,**count(chain,values)))


def main():
    if sys.argv[1:]!=["--live"] or datetime.now(KST).strftime("%Y%m%d")!="20261223":
        raise SystemExit("outside snapshot")
    with urlopen(MASTER,timeout=18) as r:
        blob=r.read()
    futures=contracts(blob)
    p.query=connect(generic=True)
    tasks=[(index,(c,)) for c in ("0503","2001","3003")]
    tasks.extend((domestic,(name,min((m,c) for (x,m),c in futures.items() if x==name)[1])) for name in ("KOSPI200","KSQ150"))
    tasks.extend((foreign,(c,)) for c in CODES)
    tasks.extend([(spot,("KSP","0001","K")),(spot,("KSQ","1001","Q"))])
    for fn,args in tasks:
        try:
            fn(*args)
        except Exception as exc:
            report(args[0],type(exc).__name__)
    book,_=p.options(blob)
    for name in ("KSQ150","KOSPI200"):
        options(name,book)


if __name__=="__main__":
    try:
        main()
    except Exception as exc:
        raise SystemExit(type(exc).__name__) from None
