import tempfile
import unittest

from backend.batch_market_model import research_priority
from backend.markets import MarketUniverse, classify


class BatchResearch(unittest.TestCase):
    def row(self, key, price):
        return dict(market_key=key, venue="gate", market_id=key, base=key, quote="CHF",
                    asset_class="crypto", bid=price, ask=price*1.0001, quote_volume_24h=1000000)

    def test_equal_observations_equal_scores_across_symbols_and_scales(self):
        rows = [None, None]
        for i in range(18):
            now=1800000000+i*30
            for j,(key,unit) in enumerate([("B",1),("A",100)]):
                rows[j]=classify(self.row(key,unit*1.007**i), rows[j], now,now)
        a,b=rows
        self.assertAlmostEqual(research_priority(a),research_priority(b),places=8)
        m=a["batch_model"]
        self.assertEqual(m["samples"],17)
        self.assertGreater(m["median_error_gain"],0)
        self.assertLess(m["net_bps"],m["prediction_bps"])
        self.assertEqual(a["status"],"candidate")
        self.assertIsNone(classify(self.row("B",1),a,now,now)["batch_model"])
        self.assertIsNone(classify(self.row("B",1),a,now+120,now+120)["batch_model"])

    def test_research_selection_uses_validated_rank_and_keeps_cost_gate(self):
        now=1800000000
        def row(key,rank,model,status="candidate"):
            return dict(market_key=key,venue="gate",asset_class="crypto",received_at=now,
                        expires_at=now+90,status=status,rank_bps=rank,batch_model=model)
        with tempfile.TemporaryDirectory() as d:
            u=MarketUniverse(d)
            verified=dict(comparisons=8,median_error_gain=1,net_bps=5)
            a=row("A",100,verified)
            b=row("B",10,None)
            veto=row("C",200,verified,"below_cost")
            for products in ((a,b,veto),(veto,b,a)):
                u.by_key={r["market_key"]:r for r in products}
                self.assertEqual([r["market_key"] for r in u.shortlist(now)],["B","A"])
    def test_rotation_covers_all_liquid_pairs_without_amending_the_cost_gate(self):
        from paper_trading.universe_strategy import diverse_markets
        now=1800000000
        with tempfile.TemporaryDirectory() as d:
            u=MarketUniverse(d)
            for i in range(10):
                key=f"gate:{i}"
                u.by_key[key]=dict(market_key=key,status="below_cost",venue="gate",comparison_s=30,
                                   received_at=now,expires_at=now+1000,manual_available=True)
            selected=set()
            for at in range(now,now+300,60):
                rows=u.research_rotation(at)
                self.assertEqual(len(rows),2)
                self.assertTrue(all(r["status"]=="below_cost" for r in rows))
                keys=[r["market_key"] for r in rows]
                studied=diverse_markets([],[],[],at//60,keys)
                selected.update(studied)
                self.assertEqual(u.shortlist(at),[])
            self.assertEqual(selected,set(u.by_key))
