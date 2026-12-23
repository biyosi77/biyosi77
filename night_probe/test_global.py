import unittest
from global_check import count,dated,D
class Global(unittest.TestCase):
    def test_partial_chain(self):
        chain={(1,"C"):"a",(1,"P"):"b"}
        self.assertEqual(count(chain,{"a":1,"b":0})["volume"],[1,0])
        self.assertEqual(count(chain,{"a":1})["volume"],[1,None])
    def test_date(self):
        self.assertFalse(dated([{"stck_bsop_date":"20261223"}],D))
