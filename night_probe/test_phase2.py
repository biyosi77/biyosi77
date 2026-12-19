import unittest
from phase2 import program, stamp, bars, ratio, DAY, PREV, number


class Checks(unittest.TestCase):
    def test_extended(self):
        self.assertEqual(stamp(DAY,"300000"),stamp("20261219","060000"))
        self.assertEqual(stamp(DAY,"240000"),stamp("20261219","000000"))
        self.assertIsNone(stamp(DAY,"300001"))
        self.assertIsNone(stamp(DAY,"286000"))

    def test_wrong_code(self):
        b = dict(output1=dict(futs_shrn_iscd="X"),output2=[
            dict(stck_bsop_date=DAY,stck_cntg_hour="300000",futs_prpr="791.60")])
        self.assertEqual(bars(b,"X")["ranges"][DAY][-1],[791.6])
        self.assertEqual(bars(b,"Y")["ranges"][DAY][-1],[])

    def test_program(self):
        r = dict(stck_bsop_date=DAY,arbt_smtn_ntby_tr_pbmn="-10",nabt_smtn_ntby_tr_pbmn="30")
        prior = r | dict(stck_bsop_date=PREV,arbt_smtn_ntby_tr_pbmn="20")
        self.assertEqual(program([r,prior])["change"],[-30,0,-30])
        with self.assertRaises(ValueError):
            program([r,r])
        self.assertFalse(program([r|dict(nabt_smtn_ntby_tr_pbmn="")]))

    def test_pcr(self):
        self.assertEqual(ratio([dict(C=[10,1,0],P=[20,1,10])]),[2,None])
        self.assertEqual(ratio([dict(C=[10,1,2],P=[None,1,1])]),[None,0.5])
        self.assertIsNone(number("NaN"))
