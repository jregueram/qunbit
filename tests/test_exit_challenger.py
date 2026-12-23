import unittest
from scripts.exit_challenger import paired


class EarlyExitTest(unittest.TestCase):
    ep=dict(start=100,end=180,cost_usd=20,net_usd=-.4)

    def test_first_after_delay_never_maximum(self):
        r=paired(self.ep,[(101,"20","0.10"),(102,"20","1.21"),(103,"20","-0.22"),(105,"20","2")])
        self.assertEqual((r["mark"],r["net"],r["stress"],r["advantage"]),(103,-.22,-.24,.18))

    def test_no_observation_or_late_keeps_realized_control(self):
        for data in [[(105,"20","0.09")],[(105,"20","0.1"),(121,"20","3.32")],[(176,"20","1"),(180,"20","2")]]:
            r=paired(self.ep,data)
            self.assertEqual((r["mark"],r["net"],r["stress"],r["advantage"]),(None,-.4,-.4,0))

    def test_cannot_swap_basis_clock_or_use_future(self):
        for data in [[(105,"30","0.05")],[(180.001,"20","0.1")],[(101,"20","1"),(101,"20","1")]]:
            with self.assertRaises(ValueError):
                paired(self.ep,data)

