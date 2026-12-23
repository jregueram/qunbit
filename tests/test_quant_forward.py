import unittest
from backend.quant_forward import initial,step
from scripts.quant_kernel import Signals

class QuantForward(unittest.TestCase):
    def test_freeze_uses_only_new_bars_and_costs(self):
        s=initial(dict(end=1000,latest_long=True,qualified=False),1001)
        c=list(range(1000000,1000680))
        meta=dict(last=1000,minutes=5,observed=1001)
        self.assertEqual(step(s,c,c,meta,"trend",[3,30,0],1001),s)
        meta=dict(last=1300,minutes=5,observed=1301)
        a=step(s,c,c,meta,"trend",[3,30,0],1302)
        self.assertEqual(a["bars"],1)
        self.assertEqual(a["position"],20.)
        self.assertAlmostEqual(a["fees"],.28)
        self.assertAlmostEqual(a["liquidation"],99.44)
        self.assertFalse(a["order_authority"])
        self.assertEqual(step(a,c,c,meta,"trend",[3,30,0],1302),a)
        b=step(dict(a,pending=False),c,c,dict(last=1600,minutes=5,observed=1601),"trend",[3,30,0],1602)
        self.assertEqual(b["closed_trades"],1)
        self.assertEqual(b["position"],0.)
    def test_gap_and_late_signal_never_backfill(self):
        s=initial(dict(end=1000,latest_long=True,qualified=False),1001)
        c=list(range(1000000,1000680))
        for old,meta in [(s,dict(last=1600,minutes=5,observed=1601)),
                         (dict(s,known=1300),dict(last=1300,minutes=5,observed=1301))]:
            a=step(old,c,c,meta,"trend",[3,30,0],1700)
            self.assertEqual(a["state"],"suspended_gap")
            self.assertEqual(a["cash"],100.)
            self.assertEqual(a["position"],0.)
