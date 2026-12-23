"""OSC24.1 deterministic examples, standard-library only. Run with -B."""
from decimal import Decimal
import json
import math
import unittest
from learning import osc24 as osc


def bars(prices,step=300):
    return [[step*i,p,p,p,p,100] for i,p in enumerate(prices,1)]


def run(a):
    result=osc.decide(a,36000,300,"BTC")
    json.dumps(result,allow_nan=False)
    return result


class Oscillators(unittest.TestCase):
    def test_flat(self):
        for r in run(bars([100]*120)).values():
            self.assertFalse(r["valid"] or r["buy"] or r["exit"])

    def test_money_flow(self):
        r=run(bars([100]*118+[90,93]))["mfi"]
        self.assertTrue(r["buy"])
        self.assertEqual(r["prior_mfi"],0.)
        self.assertAlmostEqual(r["mfi"],100*93/183)
        self.assertEqual(r["prior_williams"],-100.)
        self.assertEqual(r["williams"],-70.)
        self.assertAlmostEqual(r["target"],(1800+90+93)/20)

    def test_no_volume(self):
        rows=bars([100]*118+[90,93])
        for r in rows:r[5]=0
        self.assertFalse(run(rows)["mfi"]["valid"])

    def test_money_exit(self):
        r=run(bars(list(range(100,220))))["mfi"]
        self.assertEqual(r["mfi"],100.)
        self.assertTrue(r["exit"])
        self.assertFalse(r["buy"])

    def test_cci(self):
        rows=bars([100]*118+[101,110])
        r=run(rows)["cci"]
        mean=(18*100+101+110)/20
        dev=(18*(mean-100)+101-mean+110-mean)/20
        self.assertAlmostEqual(r["cci"],(110-mean)/(.015*dev))
        self.assertFalse(r["buy"])
        self.assertTrue(run(bars([100]*118+[99,110]))["cci"]["buy"])

    def test_cross(self):
        rows=bars([100]*109+list(range(99,89,-1))+[105])
        r=run(rows)["kama"]
        self.assertTrue(r["buy"])
        self.assertFalse(r["exit"])
        self.assertLessEqual(r["prior_fast"],r["prior_slow"])
        self.assertGreater(r["fast"],r["slow"])
        self.assertGreater(r["slow"],r["prior_slow"])

    def test_kama_linear(self):
        rows=bars(list(range(100,220)))
        r=run(rows)["kama"]
        # Closed form for a unit slope with constant smoothing alpha=4/9.
        for n,key in ((10,"fast"),(30,"slow")):
            lag=5/4+((n-1)/2-5/4)*(5/9)**(120-n)
            self.assertAlmostEqual(r[key],219-lag)

    def test_causality(self):
        rows=bars(list(range(100,220)))
        before=run(rows)
        more=rows+[[36300,81,81,81,81,111]]
        self.assertEqual(run(more[:-1]),before)
        with self.assertRaises(ValueError):run(more)
        with self.assertRaises(ValueError):run(rows[:-1])
        rows[18][0]=rows[16][0]
        with self.assertRaises(ValueError):run(rows)

    def test_data(self):
        rows=bars([Decimal(100)]*120)
        run(rows)
        for index,value in ((5,-1),(5,True),(1,"2"),(1,math.nan),(0,math.inf),(4,99),(4,0)):
            rows=bars([100]*120)
            rows[100][index]=value
            with self.assertRaises(ValueError):run(rows)

    def test_scaling(self):
        prices=[100]*118+[90,93]
        left=run(bars(prices))
        right=osc.decide(bars(prices,14400),120*14400,14400,"BTC")
        for k in osc.NAMES:
            self.assertEqual(left[k]["buy"],right[k]["buy"])
            self.assertEqual(left[k]["score"],right[k]["score"])
            self.assertNotEqual(left[k]["digest"],right[k]["digest"])


if __name__=="__main__":unittest.main(verbosity=2)
