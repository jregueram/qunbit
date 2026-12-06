"""Causal multi-market execution with a local transport standing in for IBM."""

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from unittest.mock import Mock

from agents.registry import Registry
from agents.quantum_allocation import allocation
from engines.quantum.physical import Physical, REQUIRED, ASYNC_PAPER
from engines.quantum.setup_ibm import save_policy
from paper_trading.universe_strategy import (
    UniverseStrategy,
    diverse_markets,
    parse_bars,
)
from paper_trading.v2_engine import Engine
from paper_trading.v2_market import Book, stamp
from paper_trading.v2_opportunities import scan
from tests.test_physical_quantum import FixtureDevice
from tests.test_v2_engine import Frames


class FixtureUniverse:
    key = "gate:DOGE_USDT"

    def __init__(self):
        self.row = dict(
            venue="gate",
            market_id="DOGE_USDT",
            base="DOGE",
            quote="USDT",
            market_key=self.key,
            asset_class="crypto",
            manual_available=True,
        )

    def shortlist(self, now, limit):
        return [dict(self.row)]

    def lookup(self, key, now):
        return dict(self.row) if key == self.key else None


class MarketStrategyTest(unittest.TestCase):
    def test_clock_is_sampled_after_reading_the_portfolio_snapshot(self):
        strategy = UniverseStrategy.__new__(UniverseStrategy)
        registry = Mock(quantum_profile=REQUIRED)
        current_time = [1_800_000_000]

        def state():
            current_time[0] += 1
            timestamp = stamp(current_time[0])
            return dict(signal_cycle=1, signal_asof=timestamp, asof=timestamp, halted=False)

        strategy.engine = SimpleNamespace(state=state, registry=registry)
        strategy.clock = lambda: current_time[0]
        strategy.pinned = []
        strategy.screen = Mock(return_value=(None, {"status": "evaluado"}))
        strategy.admit_entries = Mock(return_value={})
        reports = {}
        strategy.evaluate({"market": {}}, reports, {})
        self.assertEqual(reports["market"]["status"], "evaluado")

    def test_own_candles_hardware_readout_committee_and_single_shared_fill(self):
        self.market_flow(REQUIRED)

    def test_async_committee_moves_first_and_hardware_never_duplicates_the_signal(self):
        self.market_flow(ASYNC_PAPER)

    def test_idle_technical_side_can_preload_same_instrument_before_a_later_buy(self):
        self.market_flow(ASYNC_PAPER, early=True)

    def test_receipt_revisits_dropped_market_and_zero_vetoes_an_otherwise_sized_buy(
        self,
    ):
        self.market_flow(ASYNC_PAPER, physical_zero=True)

    def test_belenos_veto_rechecks_dropped_market_without_ibm_or_order(self):
        self.market_flow(ASYNC_PAPER, physical_zero=True, photonic=True)

    def test_strict_orders_require_each_provider_in_extended_wallet(self):
        from engines.quantum.paper_limits import REQUIRED_PROVIDERS
        for absent in ("none", *REQUIRED_PROVIDERS):
            with self.subTest(absent=absent):
                self.market_flow(ASYNC_PAPER, absent=absent)

    def test_rejected_quote_is_audited_and_same_candidate_can_retry(self):
        self.market_flow(ASYNC_PAPER, deny_once=True)

    def market_flow(self, profile, *, physical_zero=False, early=False, photonic=False, absent=None, deny_once=False):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            feed = Frames()
            clock = lambda: feed.now
            save_policy(path, enable=True, profile=profile, decision_quorum="all_four" if absent else None)
            registry = Registry(path / "agents.sqlite3", quantum_profile=profile)
            device = FixtureDevice()
            registry.physical = Physical(path, clock=clock, factory=lambda: device)
            engine = Engine(path, registry, feed=feed, clock=clock)
            engine.universe = market = FixtureUniverse()
            key = market.key
            midpoint = D(str(100 * 1.01**27)) if early else D("138")

            def bars(row, clock):
                last = int(clock() // 300) * 300
                if physical_zero:
                    return [
                        (last - (31 - i) * 300, 100 * 0.99**i, clock())
                        for i in range(32)
                    ]
                return [
                    (last - (31 - i) * 300, 100 * 1.01**i, clock()) for i in range(32)
                ]

            def quote(market_key):
                self.assertEqual(market_key, key)
                now = clock()
                book = Book(
                    midpoint - D(".01"), midpoint + D(".01"),
                    D("100000"), D("100000"), now, now, now
                )
                fx = Book(
                    D(".906"), D(".9061"), D("1000000"), D("1000000"), now, now, now
                )
                from paper_trading.market_orders import converted

                return dict(
                    market.row,
                    source="fixture: Gate × Kraken",
                    native_depth=book.record(),
                    fx_depth=fx.record(),
                    fx_rules={"quantity_step":"0.00000001","min_quantity":"5","min_quote":"0.5"},
                ), converted(book, fx)

            worker = UniverseStrategy(engine, fetch=bars, clock=clock)
            with (
                patch.object(registry, "news", return_value={"fresh": True}),
                patch.object(engine.market_orders, "quote_book", side_effect=quote),
            ):
                with patch.object(
                    registry, "signals", return_value={a: "hold" for a in feed.mid}
                ):
                    engine.step()
                    feed.now += 1
                    engine.step()
                if absent:
                    from engines.quantum import paper_limits
                    def readings(directory, opportunity, instrument, side, now):
                        if not opportunity:
                            return []
                        input_hash,expires,_ = opportunity
                        return [dict(provider=name,backend="fixture-device",job_id="fixture-"+name,
                                     instrument=instrument,side=side,input_hash=input_hash,
                                     received=now,expires=expires,target_pct=12)
                                for name in paper_limits.REQUIRED_PROVIDERS[1:] if name != absent]
                    with patch.object(paper_limits, "readings", side_effect=readings):
                        worker.step()
                        self.assertEqual(engine.state()["fill_count"],0)
                        if absent != "IBM Quantum":
                            registry.physical.tick()
                            registry.physical.tick()
                        feed.now += 1
                        worker.step()
                        state = engine.state()
                        self.assertEqual(state["fill_count"], int(absent == "none"), str(worker.snapshot)[:1500])
                        if absent == "none":
                            self.assertEqual(state["orders"][0]["quantum"]["job_id"],"fixture-job")
                            self.assertEqual(len(state["orders"][0]["committee"]["provider_measurements"]),3)
                        else:
                            self.assertIn(absent,worker.snapshot["markets"][key]["provider_quorum"]["missing"])
                    return
                if early:
                    with patch.object(engine.market_orders, "preview",
                                      side_effect=AssertionError("Precompute cannot place an order")):
                        worker.step()
                        self.assertIsNone(registry.physical.latest,"A cold pilot cannot spend IBM quota for an idle signal")
                        from paper_trading.entry_calibration import COST_EVIDENCE
                        with closing(sqlite3.connect(worker.path)) as db,db:
                            db.execute("INSERT INTO entry_blocks VALUES(?,?,?)",(int(feed.now)-2000,feed.now,
                                       json.dumps({"graduated":True,"positive_run":3,"buys_allowed":True,
                                                   "cost_evidence":COST_EVIDENCE})))
                        worker.step()
                    self.assertEqual(worker.snapshot["markets"][key]["side"], "hold")
                    self.assertEqual(engine.state()["fill_count"], 0)
                    self.assertEqual(set(registry.physical.latest[2]), {key})
                    self.assertFalse(registry.physical.latest[4], "Speculation cannot spend the urgent allowance")
                    registry.physical.tick()
                    registry.physical.tick()
                    feed.now += 1
                    worker.step()  # A physical receipt by itself cannot create a trade.
                    self.assertEqual(engine.state()["fill_count"], 0)
                    midpoint = D("138")
                    feed.now += 1
                    worker.step()
                    receipt = engine.state()["orders"][0]
                    self.assertEqual(receipt["quantum_status"], "dictamen_fisico")
                    self.assertEqual(receipt["quantum"]["asset"], key)
                    self.assertEqual(receipt["quantum"]["job_id"], "fixture-job")
                    self.assertEqual(len(device.sent), 1)
                    return
                if physical_zero:
                    sample = worker.sample(market.row)[1]
                    inputs = {key: sample["bars"]}
                    _, metrics = allocation(
                        dict(
                            bars=inputs,
                            asof=stamp(clock()),
                            source="Mercados spot · retorno nativo",
                            sources={key: sample["source"]},
                        )
                    )
                    out = registry.physical.prepare(metrics["allocation"], inputs)
                    if photonic:
                        from uuid import uuid4
                        from engines.quantum import belenos_decision, belenos_live

                        job = str(uuid4())
                        side = "buy"
                        row = out["assets"][key]
                        proposal = belenos_decision.opportunity(out,key,side,row["proposal_hash"],clock())
                        belenos_decision.offer(path,proposal,key,side,clock(),True)
                        counts = {format(i,"03b"):int(p*512) for i,p in enumerate(row["probabilities"])}
                        counts["000"] += 512-sum(counts.values())
                        h, expiry, _ = proposal
                        with closing(belenos_live.connect(path)) as db,db:
                            db.execute("INSERT INTO submissions VALUES(?,?,?,?,?)",(h,clock(),"completed",job,None))
                            db.execute("INSERT INTO results VALUES(?,?,?,?,?,?,?,?,?)",
                                (h,key,side,expiry,clock(),job,"qpu:belenos",json.dumps(counts),'{"provider_shots":512}'))
                        with patch.object(market,"shortlist",return_value=[]):
                            worker.step(urgent=True)
                        self.assertEqual(worker.snapshot["markets"][key]["status"],"objetivo_belenos_alcanzado")
                        self.assertEqual(engine.state()["fill_count"],0)
                        with closing(sqlite3.connect(worker.path)) as db:
                            outcome, baseline, after = db.execute(
                                "SELECT outcome,before_qty,after_qty FROM belenos_decisions WHERE job_id=?",
                                (job,)).fetchone()
                        self.assertEqual((outcome,after),("veto_belenos","0"))
                        self.assertGreater(float(baseline),0)
                        return
                    registry.physical.request(
                        out["proposal_batch_hash"], key, "sell", 0.01, 0.003
                    )
                    registry.physical.tick()
                    registry.physical.tick()
                    with patch.object(market, "shortlist", return_value=[]):
                        worker.step(urgent=True)
                    activity = worker.snapshot["physical_decisions"][0]
                    self.assertTrue(activity["same_input"] and activity["accepted"])
                    self.assertEqual(activity["outcome"], "qpu_objetivo_cero")
                    self.assertEqual(activity["target_pct"], 0)
                    self.assertGreater(float(activity["quantity_before_qpu"]), 0)
                    self.assertIsNone(activity["quantity_after_qpu"])
                    self.assertIsNone(activity["order_id"])
                    self.assertEqual(engine.state()["fill_count"], 0)
                    with closing(sqlite3.connect(worker.path)) as db:
                        persisted = db.execute(
                            "SELECT facts FROM physical_forward WHERE job=? AND market=?",
                            (activity["job_id"],key),
                        ).fetchone()
                    self.assertIsNotNone(persisted)
                    terms = json.loads(persisted[0])
                    self.assertGreater(float(terms["quantity_without_qpu"]), 0)
                    self.assertEqual(terms["costs"]["execution_legs"], 2)
                    return
                if deny_once:
                    from backend.identity import Denied
                    with patch.object(engine.market_orders, "execute", side_effect=Denied(409, "Cotización vencida")):
                        worker.step()
                    with closing(sqlite3.connect(worker.path)) as db:
                        status,raw=db.execute("SELECT status,receipt FROM attempts").fetchone()
                    self.assertEqual(status,"rejected")
                    self.assertEqual(json.loads(raw)["execution_rejection"]["reason"],"Cotización vencida")
                    self.assertEqual(engine.state()["fill_count"],0)
                worker.step()
                if deny_once:
                    with closing(sqlite3.connect(worker.path)) as db:
                        self.assertEqual(db.execute("SELECT status FROM attempts").fetchall(),[("executed",)])
                self.assertEqual(
                    worker.snapshot["markets"][key]["status"],
                    "esperando_qpu" if profile == REQUIRED else "ejecutada",
                    worker.snapshot,
                )
                self.assertEqual(
                    engine.state()["fill_count"], 0 if profile == REQUIRED else 1
                )
                self.assertEqual(set(registry.physical.latest[2]), {key})
                registry.physical.tick()
                registry.physical.tick()
                feed.now += 1
                worker.step()
                if profile == REQUIRED:
                    self.assertEqual(
                        worker.snapshot["markets"][key]["status"],
                        "ejecutada",
                        worker.snapshot,
                    )
                state = engine.state()
                receipt = state["orders"][0]
                self.assertEqual(
                    (receipt["origin"], receipt["market_key"], receipt["side"]),
                    ("automatic", key, "buy"),
                )
                if profile == REQUIRED:
                    self.assertEqual(receipt["quantum"]["asset"], key)
                    self.assertEqual(receipt["quantum"]["job_id"], "fixture-job")
                    observed = worker.snapshot["physical_decisions"][0]
                    self.assertTrue(observed["same_input"] and observed["accepted"])
                    self.assertEqual(observed["outcome"], "ejecutada")
                    self.assertEqual(
                        observed["order_id"], receipt["id"].removeprefix("M-")
                    )
                else:
                    self.assertEqual(receipt["quantum_status"], "sin_dictamen_qpu")
                    self.assertIsNone(receipt["quantum"])
                    worker = UniverseStrategy(engine, fetch=bars, clock=clock)
                self.assertEqual(len(receipt["committee"]["contributors"]), 40)
                self.assertFalse(receipt["committee"]["veto"])
                self.assertEqual(
                    state["cash_chf"], round(10000 - receipt["net_chf"], 2)
                )
                self.assertEqual(state["market_positions"][0]["market_key"], key)
                worker.step()
                self.assertEqual(engine.state()["fill_count"], 1)
                self.assertEqual(len(device.sent), 1)
                feed.now += 121
                worker.step()
                self.assertEqual(
                    worker.snapshot["markets"][key]["status"], "esperando_agentes"
                )
                self.assertEqual(engine.state()["fill_count"], 1)

    def test_finalized_by_venue_and_current_asset(self):
        self.assertEqual(
            parse_bars(
                "kraken",
                {"result": {"X": [[300, 1, 1, 1, 3], [600, 1, 1, 1, 4]]}},
                903,
                "X",
            ),
            [(600, 3.0, 903)],
        )
        with self.assertRaises(ValueError):
            parse_bars("kraken", {"result": {"Y": []}}, 903, "X")
        rows = [[300, 0, 3, 4, 2, 1, 5, True], [600, 0, 4, 5, 3, 2, 6, False]]
        self.assertEqual(parse_bars("gate", rows, 903, "X"), [(600, 3.0, 903)])
        raws = [[300000, 0, 0, 0, 3, 0, 599999], [600000, 0, 0, 0, 4, 0, 899999]]
        self.assertEqual(parse_bars("mexc", raws, 650, "X"), [(600, 3.0, 650)])

    def test_committee_changes_executable_amount_and_veto_prevents_hardware_demand(
        self,
    ):
        feed = Frames()
        book = feed.snapshot()["BTC"]
        common = dict(
            now=feed.now,
            signal="buy",
            cash_chf=10000,
            equity_chf=10000,
            held_units=0,
            can_buy=True,
        )
        history = [float(book.mid) * (0.80 + 0.005 * i) for i in range(32)]
        for side in ("buy", "sell"):
            args = dict(common, signal=side, held_units=0 if side == "buy" else 0.1)
            series = (
                history
                if side == "buy"
                else [float(book.mid) * (1.2 - 0.001 * i) for i in range(32)]
            )
            full = scan("BTC", series, book, committee_factor=1, **args)["selected"]
            small = scan("BTC", series, book, committee_factor=0.6, **args)["selected"]
            self.assertLess(float(small["quantity"]), float(full["quantity"]))
            self.assertAlmostEqual(
                small["target_pct_after_committee"], small["raw_target_pct"] * 0.6
            )
            vetoed = scan(
                "BTC",
                series,
                book,
                committee_factor=0,
                committee_veto=True,
                physical_target_pct=-1,
                proposal_cap_pct=12,
                **args,
            )
            self.assertIsNone(vetoed["selected"])
            self.assertIsNone(vetoed["hardware_candidate"])
            self.assertGreater(vetoed["rejected"]["committee"], 0)

    def test_secondary_selection_rotates_venues_and_preserves_pending_batch(self):
        short = [
            dict(venue=v, asset_class="crypto", market_key=f"{v}:{i}")
            for v in ("gate", "mexc", "kraken")
            for i in range(16)
        ]
        first = diverse_markets(short, ["gate:HELD"], ["mexc:PIN"], 0)
        second = diverse_markets(short, ["gate:HELD"], ["mexc:PIN"], 1)
        self.assertEqual(len(first), 24)
        self.assertTrue(set(first[:2]) == {"gate:HELD", "mexc:PIN"})
        self.assertGreaterEqual(len(set(first) | set(second)), 30)
        self.assertEqual({k.split(":")[0] for k in first}, {"gate", "mexc", "kraken"})

    def test_prefetch_observes_near_cost_without_relaxing_the_actual_screen(self):
        from paper_trading.v2_sizing import round_trip_cost, size_order
        book = Book(D("99.99"), D("100.01"), D("10000"), D("10000"), 10, 10, 10)
        minimum = min(
            round_trip_cost(book, "buy", size_order(book, "buy", weight, cash=1000000, equity=1000000, held=0))
            for weight in (.01, .02, .04, .06, .08, .10, .12)
        )
        observed = []
        args = dict(now=10, signal="buy", cash_chf=10000, equity_chf=10000,
                    held_units=0, can_buy=True)
        history = [100 / (1 + .9 * minimum)] * 32
        control = scan("gate:test", history, book, **args)
        watched = scan("gate:test", history, book, **args,
                       observe_cost_margin=lambda *item: observed.append(item))
        self.assertEqual(watched, control)
        self.assertIsNone(watched["selected"])
        self.assertTrue(observed)
        observed.clear()
        for override in ({"now": 500}, {"can_buy": False}, {"committee_veto": True}, {"cash_chf": 0}):
            scan("gate:test", history, book, **{**args, **override},
                 observe_cost_margin=lambda *item: observed.append(item))
        self.assertEqual(observed, [])

    def test_early_batch_caps_eight_skips_matching_receipts_and_prioritizes_inventory_and_recent(self):
        from engines.quantum.physical import bar_hash
        keys = [f"gate:s{i:02}" for i in range(14)]
        buy = "kraken:buy"
        mock_physical = SimpleNamespace(request=Mock(return_value=True))
        with tempfile.TemporaryDirectory() as tmp:
            worker = UniverseStrategy(SimpleNamespace(directory=Path(tmp),
                                      registry=SimpleNamespace(physical=mock_physical)))
            samples = {k: {"source": k, "bars": [(900, 12.0, 902)]} for k in [*keys, buy]}
            def op(group, samples, now):
                return {"assets": {k: {} for k in group}, "proposal_batch_hash": "only-batch"}
            proposals = {buy: {"side": "buy", "cost": .001, "strength": .005}}
            watch = {k: ("sell", .0004, .001, True) for k in keys}
            samples[keys[1]]["bars"] = [(600, 12.0, 605)]
            worker.last_demand[keys[-1]] = 901
            measured = {keys[0]: {"known_at": 903, "expires": 1230,
                        "accepted": False, "hash": bar_hash(keys[0], keys[0], samples[keys[0]]["bars"])}}
            with patch.object(worker, "opinion", side_effect=op):
                group, submitted, _ = worker.prime(samples, proposals, watch, measured, 904)
                self.assertEqual(len(group), 8)
                self.assertEqual(set(group), submitted)
                self.assertEqual(group[0], keys[-1])
                self.assertIn(buy, group)
                self.assertNotIn(keys[0], group)
                self.assertNotIn(keys[1], group)
                self.assertEqual({call.args[0] for call in mock_physical.request.call_args_list}, {"only-batch"})
                self.assertEqual([call.args[1] for call in mock_physical.request.call_args_list
                                  if not call.kwargs["speculative"]], [buy])

    def test_receipt_backlog_cannot_displace_positions_or_all_market_discovery(self):
        holdings = [f"gate:held{i}" for i in range(41)]
        receipts = [f"gate:read{i}" for i in range(30)]
        short = [
            {"market_key": f"mexc:new{i}", "venue": "mexc"}
            for i in range(25)
        ]
        picks = diverse_markets(short, holdings, receipts, 0)
        self.assertEqual(len(set(picks)), 24)
        self.assertTrue(set(receipts[:8]).issubset(picks))
        self.assertTrue(set(holdings[:12]).issubset(picks))
        self.assertTrue(set(picks).intersection(r["market_key"] for r in short))

    def test_every_open_position_reaches_screen_under_urgent_receipts_and_restarts(self):
        now = 1_800_000_000
        held = [f"gate:h{i:02}" for i in range(41)]
        receipts = [f"gate:p{i:02}" for i in range(30)]
        stale = "gate:stale"
        no_bars = held[0]
        measured = {k: {"known_at": now, "accepted": True} for k in receipts}
        physical = SimpleNamespace(profile=ASYNC_PAPER, recent_markets=lambda at: measured)
        registry = SimpleNamespace(physical=physical, quantum_profile=ASYNC_PAPER,
                                   signals=lambda cycle: {"BTC": "hold"}, quantum=lambda cycle: {})
        def lookup(key, at):
            return {"market_key": key, "venue": "gate", "manual_available": key != stale}

        with tempfile.TemporaryDirectory() as tmp:
            engine = SimpleNamespace(
                registry=registry, directory=Path(tmp),
                universe=SimpleNamespace(lookup=lookup, shortlist=lambda at, limit: []),
                market_orders=SimpleNamespace(held_keys=lambda: [stale, *held]),
                state=lambda: {"asof": stamp(now), "signal_asof": stamp(now), "halted": False, "signal_cycle": 1},
            )
            covered = set()
            for i in range(4):
                # The clock never advances. Recreate the service to exercise the durable queue.
                worker = UniverseStrategy(engine, clock=lambda: now)
                def sample(row):
                    key = row["market_key"]
                    return key, {"error": "Sin velas"} if key == no_bars else {"bars": [1]}

                with (
                    patch.object(worker, "sample", side_effect=sample),
                    patch.object(worker, "screen", side_effect=lambda *args: (None, {"side": "sell"})) as screen,
                    patch.object(worker, "audit_measurements", return_value=[]),
                ):
                    worker.step(urgent=True)
                screened_keys = {call.args[0] for call in screen.call_args_list}
                covered.update(screened_keys.intersection(held))
                summary = worker.snapshot
                self.assertEqual(summary["positions_seen"], len(held) + 1)
                self.assertEqual(summary["positions_eligible"], len(held))
                self.assertGreaterEqual(summary["positions_attempted"], 12)
                self.assertLessEqual(len(summary["markets"]), 24)
                self.assertEqual(summary["positions_with_inputs"], len(screened_keys.intersection(held)))
                self.assertTrue(set(receipts[:8]).issubset(screened_keys))
                self.assertNotIn(stale, summary["markets"])
                if i == 0:
                    self.assertEqual(summary["markets"][no_bars]["status"], "sin_datos")
            self.assertEqual(covered, set(held) - {no_bars})

    def test_new_holdings_join_after_waiting_positions_and_closed_positions_leave(self):
        with tempfile.TemporaryDirectory() as tmp:
            worker = UniverseStrategy(SimpleNamespace(directory=Path(tmp)))
            self.assertEqual(worker.holding_queue(["B", "A", "C"]), ["A", "B", "C"])
            worker.holding_queue(["B", "A", "C"], attempted=["A"])
            self.assertEqual(worker.holding_queue(["D", "C", "A"]), ["C", "A", "D"])
            self.assertEqual(worker.holding_queue(["B", "D", "C", "A"]), ["C", "A", "D", "B"])
