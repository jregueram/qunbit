import unittest
from learning.qwen_rules import verdict


class ProspectiveRisk(unittest.TestCase):
    def test_incomplete_windows_stay_in_shadow(self):
        self.assertEqual(verdict({i:(1,0) for i in range(19)},False),"testing")

    def test_qpu_rejects_lost_timely_receipt(self):
        self.assertEqual(verdict({i:(5,int(i==2)) for i in range(20)},True),"rejected")

    def test_negative_net_blocks_paper_promotion(self):
        self.assertEqual(verdict({i:(1 if i else -100,0) for i in range(20)},False),"rejected")
