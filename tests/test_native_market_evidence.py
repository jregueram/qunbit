"""Fixtures for native market evidence only. No HTTP, exchange API, owners or trading engine."""
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
import zlib

from agents import native_market_evidence as market


NOW = 1770000050
END = (NOW//300)*300


def bars(last=END, slope=.1):
    return [[last-300*i, 100+i*slope, last-300*i+2] for i in reversed(range(40))]


def offer(key="gate:ETH_USDT", bid="99", ask="100", at=NOW-1):
    return dict(version="paired15-v1", at=at, market=key, base="ETH",
                currency="USDT" if key.endswith("USDT") else "USD",
                frozen_at=at+.2, quantity=".09", step=".001", min_quantity=".01",
                min_notional="1", fee_fraction=".001", minimum_fee=".05", slippage="0",
                closed_bars=bars(), private="PRIVATE-DATA",
                quote=dict(bid=bid, ask=ask, bid_at=str(at-1), ask_at=str(at-.5),
                           received_at=str(at), bid_size="1", ask_size="1"))


class NativeMarketEvidence(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.pairs = self.root/"hybrid-learning-v93.sqlite3"
        with closing(sqlite3.connect(self.pairs)) as con, con:
            con.executescript("""
                CREATE TABLE paired15(market,currency,entered REAL,entry,commitment,reread);
                CREATE INDEX paired15_cohort ON paired15(entered);
            """)

    def entries(self, *records, corrupt=False):
        with closing(sqlite3.connect(self.pairs)) as con, con:
            for row in records:
                raw = json.dumps(row).encode()
                digest = "wrong" if corrupt else sha256(raw).hexdigest()
                con.execute("INSERT INTO paired15 VALUES(?,?,?,?,?,0)",
                            (row["market"], row["currency"], row["at"], zlib.compress(raw), digest))

    def rates(self):
        day = datetime.fromtimestamp(NOW-86400, timezone.utc).date().isoformat()
        data = dict(fed_rate=[dict(date=day, value=3.9)], ecb_rate=[dict(date=day, value=2.)])
        digest = sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
        macro = dict(timestamp=NOW-200, data=data, digest=digest)
        (self.root/"agent-public-sources.json").write_text(json.dumps(dict(official_macro=macro)))

    def hardware(self):
        with closing(sqlite3.connect(self.root/"native-shadow.sqlite3")) as con, con:
            con.executescript("""
                CREATE TABLE provider_readouts(provider,backend,received,expires,accepted,job);
                CREATE TABLE hardware(backend,received,expires,accepted);
            """)
            con.executemany("INSERT INTO provider_readouts VALUES('IQM Resonance',?,?,?,?, 'PRIVATE-DATA')",
                            [("garnet", NOW-40, NOW-1, 1),
                             ("emerald", NOW-20, NOW-30, 1),
                             ("garnet", NOW-10, NOW-5, 0),
                             ("simulator", NOW-2, NOW+1, 1),
                             ("emerald", NOW+1, NOW+3, 1),
                             ("garnet", NOW-90000, NOW-80000, 1)])
            con.execute("INSERT INTO hardware VALUES('qpu:belenos',?,?,0)", (NOW-50, NOW-49))

    @staticmethod
    def state():
        return dict(native_market_bars={"kraken:BTCUSDT": bars(slope=-.5)},
                    native_portfolio=dict(mode="paper", reference="USD", valuation_fresh=True,
                                          asof=NOW-8, equity_usd="123456", exit_value_usd="123400",
                                          exit_status="l2_estimate", orders=["PRIVATE-DATA"]))

    def test_wire_format_deterministic_private_and_paper_only(self):
        self.rates()
        self.hardware()
        self.entries(offer(), offer("mexc:ETHUSDT", "100", "101", NOW-5))
        packet = market.extract(self.root, self.state(), NOW)
        wire = json.dumps(packet, sort_keys=True, allow_nan=False)
        self.assertLess(len(zlib.compress(wire.encode())), 45*1024)
        for value in ("PRIVATE-DATA", "123456", "123400", "orders", "job", "backend"):
            self.assertNotIn(value, wire)
        reviews = market.calculate(json.loads(wire))
        self.assertEqual(reviews, market.opinions(self.root, self.state(), NOW))
        self.assertEqual(set(reviews), set(market.ROLES))
        self.assertEqual(len(reviews), 12)
        for role, record in reviews.items():
            self.assertEqual(record["status"], "funcional", (role, record))
            self.assertEqual(set(record), {"summary", "status", "metrics", "kind", "quality",
                                           "source", "data_at", "duration_ms"})
            self.assertLessEqual(datetime.fromisoformat(record["data_at"]).timestamp(), NOW)
            self.assertFalse(record["metrics"]["execution_authority"])
            self.assertEqual(record["metrics"]["scope"], market.SCOPE)
        self.assertEqual(reviews[3]["metrics"]["usd_eur_spread_pp"], 1.9)
        quantum = reviews[7]["metrics"]
        self.assertEqual((quantum["physical_sample"], quantum["accepted"], quantum["accepted_timely"]),
                         (4, 2, 1))
        self.assertNotIn("allocation", quantum)
        self.assertLess(reviews[23]["metrics"]["change_bps"], 0)
        self.assertEqual(reviews[35]["metrics"]["engine"], "deterministic")

    def test_costs_common_lot_and_rounding(self):
        right = offer("mexc:ETHUSDT", "100", "101", NOW-4)
        right.update(step=".02", quantity=".08")
        self.entries(offer(), right)
        reviews = market.opinions(self.root, {}, NOW)
        chosen, edge = reviews[17]["metrics"], reviews[18]["metrics"]
        self.assertEqual(chosen["selected"], "gate:ETH_USDT")
        self.assertEqual(chosen["currency"], "USDT")
        self.assertAlmostEqual(float(chosen["quantity"]), .08)
        self.assertAlmostEqual(chosen["unit_cost_quote"]["gate:ETH_USDT"], 100.625)
        self.assertAlmostEqual(edge["edge_quote"], -1.25)
        self.assertFalse(edge["positive"])
        costs = reviews[25]["metrics"]["min_edge_required_bps"]
        self.assertAlmostEqual(costs["gate:ETH_USDT"], 10000*(9.10/8.91-1))

    def test_no_cross_currency_time_or_depth_substitution(self):
        right = offer("mexc:ETHUSDT")
        right["quote"]["bid_size"] = "0.001"
        self.entries(offer(), offer("kraken:ETHUSD"), offer("kraken:ETHUSDT", at=NOW-30), right)
        reviews = market.opinions(self.root, {}, NOW)
        self.assertEqual(reviews[8]["status"], "funcional")
        for role in (17, 18, 20, 10):
            self.assertEqual(reviews[role]["status"], "sin datos")
        self.assertNotIn(right["market"], reviews[25]["metrics"]["min_edge_required_bps"])

    def test_stale_crossed_future_or_undated_books_do_not_enter_costs(self):
        old = offer()
        old["quote"]["bid_at"] = NOW-61
        future = offer("mexc:ETHUSDT")
        future["quote"]["ask_at"] = NOW+.5
        self.entries(old, future, offer("kraken:ETHUSD", "100", "99"))
        state = dict(asof=NOW, books={"mexc:BTCUSDT": dict(bid=1, ask=2, age_s=3)})
        reviews = market.opinions(self.root, state, NOW)
        quality = reviews[26]["metrics"]
        self.assertEqual(quality["checked"], 3)
        self.assertEqual(quality["crossed"], ["kraken:ETHUSD"])
        self.assertEqual(len(quality["older_than_60s_or_future"]), 2)
        for role in (8, 17, 18, 25):
            self.assertEqual(reviews[role]["status"], "sin datos")

    def test_bad_commitments_future_seals_old_or_incomplete_inputs_abstain(self):
        self.entries(offer(), corrupt=True)
        self.entries(offer("mexc:ETHUSDT", at=NOW-100), offer("kraken:ETHUSD", at=NOW))
        state = self.state()
        state["native_market_bars"]["kraken:BTCUSDT"][-1][2] = NOW+1
        state["native_portfolio"]["exit_status"] = "not_sampled"
        state["history"] = {"kraken:ETHUSD": [12.]*40}
        self.rates()
        path = self.root/"agent-public-sources.json"
        path.write_text(path.read_text().replace("3.9", "8.7"))
        for record in market.opinions(self.root, state, NOW).values():
            self.assertEqual(record["status"], "sin datos")
            self.assertIsNone(record["data_at"])

    def test_correlations_require_contiguous_distinct_nonflat_series(self):
        state = self.state()
        second = bars()
        del second[14]
        state["native_market_bars"].update({"gate:ETH_USDT": second, "kraken:SOLUSDT": bars(slope=0),
                                           "mexc:BTCUSDT": bars(), "kraken:ETHUSD": bars()})
        reviews = market.opinions(self.root, state, NOW)
        self.assertEqual(reviews[20]["status"], "sin datos")
        self.assertEqual(reviews[19]["metrics"]["interval_s"], 300)
        state["native_market_bars"]["gate:ETH_USDT"] = bars()
        reviews = market.opinions(self.root, state, NOW)
        self.assertEqual(reviews[10]["metrics"]["training_sessions"], 39)
        self.assertEqual(reviews[20]["metrics"]["sessions"], 39)

    def test_when_sqlite_missing_no_creation_and_only_dated_state_books(self):
        root = self.root/"absent"
        at = datetime.fromtimestamp(NOW-3, timezone.utc).isoformat()
        state = dict(asof=NOW-1, books={"kraken:ETHUSD": dict(currency="USD", bid=90, ask=91,
                                                              bid_at=at, ask_at=at)})
        reviews = market.opinions(root, state, NOW)
        self.assertFalse(root.exists())
        self.assertEqual(reviews[8]["metrics"]["median_age_s"], 3)
        self.assertEqual(reviews[25]["status"], "sin datos")


if __name__ == "__main__":
    unittest.main()
