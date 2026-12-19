import io
import unittest
import zipfile
from datetime import datetime
from probe import contracts, front, change, daily, night, KST, DAY, PREV


def row(code="A01703", month="202703", kind="1", name="F", product="KOSPI200"):
    return (kind.encode() + code.encode().ljust(9) + b"KR4A01730006"
            + (name + " " + month).encode("cp949").ljust(41)
            + b" " * 18 + product.encode().ljust(40))


def master(*rows):
    f = io.BytesIO()
    with zipfile.ZipFile(f, "w") as z:
        z.writestr("fo_idx_code.mst", b"\r\n".join(rows))
    return contracts(f.getvalue())


def at(m, d, h):
    return datetime(2027, m, d, h, tzinfo=KST)


class Verify(unittest.TestCase):
    def test_products(self):
        data = master(row(), row("A01706", "202706"),
                      row("A06703", "202703", "3", "코스닥150F", "KSQ150"),
                      row("A06706", "202706", "3", "코스닥150F", "KSQ150"),
                      row(kind="B"), row(name="연결F"), row(name="스프레드"), row(kind="2"))
        self.assertEqual(data, {("KOSPI200","202703"):"A01703", ("KOSPI200","202706"):"A01706",
                                ("KSQ150","202703"):"A06703", ("KSQ150","202706"):"A06706"})

    def test_bad_master(self):
        for rows in [(row(), row()), (row(), row("ABCDEF")), (row(""),),
                     (row(), row(month="202706")), (row()[:-1],)]:
            with self.assertRaises(ValueError):
                master(*rows)

    def test_march(self):
        data = master(row(), row("A01706", "202706"))
        ends = {"A01703":at(3,11,15), "A01706":at(6,10,15)}
        self.assertEqual(front(data,"KOSPI200",at(3,11,8),ends)[0],"202703")
        self.assertEqual(front(data,"KOSPI200",at(3,11,18),ends)[0],"202706")

    def test_year(self):
        data = master(row("DEC123","202712"),row("MAR123","202803"))
        ends = {"DEC123":at(12,9,15),"MAR123":datetime(2028,3,9,15,tzinfo=KST)}
        self.assertEqual(front(data,"KOSPI200",at(12,9,18),ends)[0],"202803")

    def test_holiday_gap(self):
        data = master(row(),row("SEP123","202709"))
        ends = {"A01703":at(3,10,15),"SEP123":at(9,9,15)}
        self.assertIsNone(front(data,"KOSPI200",None,ends))
        self.assertEqual(front(data,"KOSPI200",at(3,12,8),ends)[0],"202709")
        with self.assertRaises(ValueError):
            front(data,"KSQ150",at(3,12,8),ends)

    def test_daily(self):
        body = {"output1":{"futs_shrn_iscd":"X"}, "output2":[
            dict(stck_bsop_date=PREV,futs_prpr="100"),dict(stck_bsop_date=DAY,futs_prpr="101")]}
        self.assertEqual(daily("X",body)["change"],["1","1.0000"])
        with self.assertRaises(ValueError):
            daily("Y",body)
        body["output2"].pop()
        with self.assertRaises(ValueError):
            daily("X",body)

    def test_night(self):
        s = dict(start=at(3,11,18),end=at(3,12,6),business_date="20270312",
                 previous_day="20270311",complete=True)
        t = dict(at=s["end"],price="102",code="X",source="H0MFCNT0",business_date="20270312")
        ref = dict(date="20270311",code="X",price="100")
        self.assertEqual(night("X",s,t,ref)["change"],["2","2.0000"])
        for patch in [dict(code="Y"),dict(at=at(3,12,7)),dict(source="bar"),
                      dict(business_date="20270311"),dict(at=at(3,11,15))]:
            self.assertIsNone(night("X",s,t|patch,ref)["close"])
        self.assertIsNone(night("X",s|dict(complete=False),t,ref)["close"])
        self.assertIsNone(night("X",s,t,ref|dict(code="Y"))["change"])
        self.assertIsNone(night("X",s,t,ref|dict(date="20270310"))["change"])
        self.assertIsNone(night("X",s,None,ref)["close"])

    def test_rollover_archive(self):
        from probe import archive_night
        data = master(row(), row("A01706","202706"))
        ends = {"A01703":at(3,11,15), "A01706":at(6,10,15)}
        s = dict(start=at(3,11,18),end=at(3,12,6),business_date="20270312",
                 previous_day="20270311",complete=True)
        trade = dict(code="A01706",source="H0MFCNT0",price="110",business_date="20270312")
        tape = {("A01706","20270312"):[trade|dict(at=at(3,12,6))]}
        refs = {("A01703","20270311"):dict(code="A01703",date="20270311",price="90")}
        result = archive_night(data,"KOSPI200",s,ends,tape,refs)
        self.assertEqual(result["code"],"A01706")
        self.assertEqual(result["night"]["close"],"110")
        self.assertIsNone(result["night"]["change"])
        tape["A01706","20270312"].append(trade)
        self.assertIsNone(archive_night(data,"KOSPI200",s,ends,tape,refs)["night"]["close"])
