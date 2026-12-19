import unittest
from phase3 import aggregate, dated, night_records, flow, DAY


class Phase3(unittest.TestCase):
    def test_session_edges(self):
        rows=[dict(stck_bsop_date=d,stck_cntg_hour="300000",futs_prpr=v,cntg_vol="133")
              for d,v in [(DAY,"791.60"),("20261217","814.70")]]
        data=dict(output1=dict(futs_shrn_iscd="abc"),output2=rows)
        self.assertFalse(night_records(data,"wrong")["match"])
        r=night_records(data,"abc")["dates"]
        self.assertEqual(r[DAY]["edges"][0][1:3],[791.6,133])
        self.assertEqual(len(r),2)

    def test_full_chain(self):
        book={(1,"C"):"a",(1,"P"):"b"}
        values={"a":[100,3,5,5,None],"b":[70,-6,6,6,None]}
        r=aggregate(book,values)
        self.assertEqual(r["oi_pcr"],.7)
        self.assertEqual(r["dated_volume_pcr"],1.2)
        self.assertEqual(r["dated_oi"],[None,None])
        self.assertEqual(r["volume_unverified"],0)

    def test_partial(self):
        book={(1,"C"):"a",(1,"P"):"b"}
        v={"a":[0,0,3,None,None]}
        self.assertIsNone(aggregate(book,v)["volume_pcr"])
        v["b"]=[10,1,4,4,None]
        self.assertIsNone(aggregate(book,v)["oi_pcr"])
        self.assertIsNone(aggregate(book,v)["dated_volume_pcr"])

    def test_flow(self):
        r=dict(stck_bsop_date=DAY,frgn_ntby_qty="-3",prsn_ntby_qty="0")
        self.assertEqual(flow(dated([r],DAY))["frgn"][0],-3)
        self.assertEqual(flow(r)["prsn"][0],0)
        self.assertIsNone(flow(r)["orgn"][0])
        self.assertFalse(dated([r,r],DAY))
