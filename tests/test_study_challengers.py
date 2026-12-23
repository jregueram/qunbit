"""No ML package is required to test temporal, economic or provenance rules."""
import json
import unittest

from scripts import study_challengers as c


def pair(t, elapsed=900, pnl=.5):
    return c.Pair("USD","kraken:XXBTZUSD",t-t%300,t,t,t+elapsed,10,pnl,(.1,)*10)


class Challengers(unittest.TestCase):
    def test_folds_purge_late_labels_including_tuning(self):
        rows = [pair(1000+i*30) for i in range(600)]
        folds = c.split(rows)
        self.assertEqual(len(folds),3)
        for i,(train,valid) in enumerate(folds):
            self.assertLess(max(r.exited for r in train),min(r.frozen for r in valid))
            if i<2:
                self.assertLess(max(r.exited for r in valid),min(r.frozen for r in folds[i+1][1]))

    def test_match_currency_and_quote_dates(self):
        meta = dict(kind="mature_label_ridge_research_v95",authority=False,quote_currency="USD",
                    observed_at=1201,training_through=1200,prediction_40_bars=.01,training_samples=44,
                    fee_fraction=.008)
        row = ["kraken:XXBTZUSD",1200,1201,.0001,json.dumps(meta),1202,2102,
               "USD","9.99",2130,"9.85"]
        self.assertAlmostEqual(c.example(row,2300).pnl,-.14)
        self.assertIsNone(c.example(row,2210))
        for column,value in [(2,1300),(5,1200),(7,"USDT"),(9,2101),(9,2223),(8,"10.4")]:
            data = list(row)
            data[column] = value
            self.assertIsNone(c.example(data,2300))

    def test_never_reuses_outstanding_capital_in_same_arm(self):
        rows = [pair(1000,pnl=-1),pair(1400,pnl=5),pair(1900,pnl=12),pair(1901,pnl=2)]
        m = c.statistics(rows,[.75]*4)
        self.assertEqual((m["trades"],m["net"],m["drawdown"]),(2,1,1))
        self.assertAlmostEqual(m["profit_factor"],2)
        self.assertAlmostEqual(m["brier"],(.75**2+3*.25**2)/4)
        self.assertEqual(c.statistics(rows,decisions=[False]*4)["net"],0)
        self.assertEqual(c.statistics(rows,[.5]*4)["net"],0)

    def test_invalid_probability_is_not_a_loss_or_a_control(self):
        with self.assertRaises(ValueError):
            c.statistics([pair(1200)],[float("nan")])
        with self.assertRaises(ValueError):
            c.statistics([pair(1200)],[])

    def test_small_cohort_cannot_trigger_training(self):
        with self.assertRaisesRegex(ValueError,"insufficient_pairs"):
            c.split([pair(1200)])

