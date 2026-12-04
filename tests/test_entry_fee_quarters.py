from copy import deepcopy
from decimal import Decimal as D
import gzip
import json
import unittest

from market_replay import entry_fee_quarters as study
from market_replay import kraken_quarter_inputs as src


class QuarterlyEntryStudy(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw=json.loads(gzip.decompress(src.ARCHIVE.read_bytes()))

    def test_calendar_archives_and_zero_volume_intervals(self):
        initial=src.STARTS[0]
        for start in src.STARTS:
            dates,rows,coverage=study.align(self.raw["windows"][str(start)],start)
            self.assertEqual(dates[src.WARM],start)
            self.assertEqual(dates[-1]+300,start+7*86400)
            self.assertEqual(len(dates)-src.WARM,2016)
            for asset in rows:
                self.assertEqual(coverage[asset]["traded"]+coverage[asset]["untraded"],2016)
                self.assertTrue(self.raw["members"][asset]["name"].endswith("_5.csv"))
                for prior,current in zip(rows[asset],rows[asset][1:]):
                    if not current[7]:
                        self.assertEqual(D(current[6]),0)
                        self.assertEqual(current[1:5],[prior[4]]*4)
        altered=deepcopy(self.raw["windows"][str(initial)])
        altered["ADA"]["previous"][0]=initial
        with self.assertRaisesRegex(ValueError,"anchor"):
            study.align(altered,initial)

    def test_same_fill_trace_as_original_and_passive_booked_costs(self):
        frozen=json.loads(study.harness.REPORT.read_bytes())["public_inputs"]
        original=json.loads((src.ROOT/"docs/ENTRY_FEE_STUDY.json").read_bytes())["results"]["all"]
        dates,rows=study.harness.align(study.harness.unpack(frozen))
        after=len(dates)//3-src.WARM
        dates=dates[after:]
        rows={a:r[after:] for a,r in rows.items()}
        cost=study.harness.SCENARIOS["paper_10bp"]
        for name,enabled in (("legacy",False),("reserve",True)):
            result=study.run_rule(dates,rows,enabled,cost)
            for k in ("fill_trace_sha256", "liquidation_net_pl_usd", "buys", "sells"):
                self.assertEqual(result[k],original[name][k])
        first=src.STARTS[0]
        dates,rows,_=study.align(self.raw["windows"][str(first)],first)
        flat={a:[[t,"10","10","10","10",None,"200000",2] for t in dates[:src.WARM+2]] for a in rows}
        passive=study.buy_and_hold(dates[:src.WARM+2],flat,cost)
        self.assertEqual(passive["buys"],6)
        self.assertLessEqual(passive["turnover_usd"]+passive["fees_paid_usd"],6000)
        self.assertLess(passive["liquidation_net_pl_usd"],passive["ending_marked_pl_usd"])
        self.assertLess(passive["ending_marked_pl_usd"],0)
