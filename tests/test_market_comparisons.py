"""Prove market comparison counts, independent of exchange access or paper fills."""
import json
import sqlite3
from contextlib import closing
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest import TestCase
from hashlib import sha256

from backend.market_comparisons import ComparisonScan,FILE,SCHEMA,encode,report


def product(venue,base,bid,ask,stamp=100,quote="USDT"):
    key=venue+":"+base+quote
    return dict(market_key=key,venue=venue,base=base,quote=quote,bid=bid,ask=ask,
                source_at=stamp,received_at=stamp,expires_at=stamp+90,status="observed")


class Comparisons(TestCase):
    def test_distinct_and_same_pairs_and_verifiable_witness(self):
        a=[product("alpha","BTC",100,102),product("alpha","A",4,5)]
        b=[product("beta","BTC",99,104),product("beta","B",19,21),product("beta","C",20,20)]
        # A different quote, an expired quote and an invalid book must all be excluded.
        a.extend([product("alpha","C",2,3,quote="CHF"),product("alpha","D",2,3,stamp=3),
                  product("alpha","INV",4,2)])
        d={v:{r["market_key"]:r for r in rows} for v,rows in (("alpha",a),("beta",b))}
        sc=ComparisonScan()
        meta={v:{"source_at":100,"received_at":100} for v in d}
        sc.inputs(d,meta,106)
        n,matched,diff,lo,hi,sample,venues=sc.scan(106,2000)
        self.assertEqual((n,matched,venues),(6,1,{"alpha","beta"}))
        self.assertEqual((lo,hi),(100,100))
        self.assertGreater(diff,0)
        claimed=sample.pop("receipt")
        self.assertEqual(claimed,sha256(encode(sample).encode()).hexdigest())
        self.assertAlmostEqual(sample["bid_vs_ask_bps"],10000*(99/102-1),places=5)
        self.assertTrue(abs(sample["difference_bps"]-(sample["left_spread_bps"]-sample["right_spread_bps"]))<.00001)
        sc.inputs(d,meta,120)
        self.assertEqual(sc.scan(120,4000)[0],0)
        sc.inputs(d,meta,300)
        self.assertEqual(sc.scan(300,4000)[0],0)
        restart=ComparisonScan(since=112)
        restart.inputs(d,meta,113)
        self.assertEqual(restart.scan(113,50)[0],0)

    def test_no_current_traffic_is_not_an_active_rate(self):
        with TemporaryDirectory() as tmp:
            path=Path(tmp)
            self.assertEqual(report(path,108)["state"],"measuring")
            with closing(sqlite3.connect(path/FILE)) as db, db:
                db.execute(SCHEMA)
                db.execute("INSERT INTO seconds VALUES(100,6000,100,'[]',5,100,100,NULL,0)")
            row=report(path,108)
            self.assertEqual((row["state"],row["per_second"],row["rolling_60s"]),("stopped",0,100.0))
            self.assertEqual((row["same_pair_count_5m"],row["cross_asset_count_5m"]),(100,5900))
