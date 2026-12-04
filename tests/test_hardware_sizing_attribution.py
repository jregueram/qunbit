import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from engines.quantum.physical import ASYNC_PAPER, bar_hash
from paper_trading import weekly_budget
from paper_trading.universe_strategy import UniverseStrategy
from paper_trading.v2_market import Book, SCALE, stamp
from paper_trading.v2_sizing import amount


class PhysicalSizing(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        path = Path(root.name)
        self.now = 1800000001
        self.key = "kraken:TESTCHF"
        self.vote = dict(asset=self.key, side="buy", applied=2, factor=.6, veto=False,
                         contributors=[dict(id=13, applied=True, weight=.5, effect=.8, veto=False),
                                       dict(id=7, applied=True, weight=.08, effect=0, veto=False)])
        engine = SimpleNamespace(directory=path,
            registry=SimpleNamespace(physical=SimpleNamespace(profile=ASYNC_PAPER), news=lambda **k:{"fresh":True},
                                     committee_for_external=lambda *a, **k:self.vote),
            market_orders=SimpleNamespace(position_units=lambda k:0),
            _conn=lambda:closing(sqlite3.connect(path / "paper_v2.sqlite3")))
        with engine._conn() as db:
            db.executescript(weekly_budget.SCHEMA)
        self.worker = UniverseStrategy(engine, clock=lambda:self.now)
        row = dict(base="TEST",venue="kraken",quote="CHF",quantity_step="1",asset_class="crypto",market_key=self.key)
        book = Book(*map(Decimal, ("1", "1", "10000", "10000")), self.now,self.now,self.now)
        def preview(key,side,quantity):
            _, gross, fee = amount(book,side,int(Decimal(quantity)*SCALE))
            return dict(quote_id="quote",gross_chf=gross/100,fee_chf=fee/100)
        engine.market_orders.preview = preview
        engine.market_orders.execute = lambda *args, **kwargs: {"at":stamp(self.now)}
        bars = [(1800000000-(31-i)*300, .5+i*.01, self.now) for i in range(32)]
        self.sample = dict(row=row,book=book,native=Decimal(1),bars=bars,source="fixture",
                           audit_depth={**row,"source":"fixture","native_depth":book.record()})
        self.state = dict(signal_cycle=1,equity_chf=10000,cash_chf=10000,
                          balances=[],news_gate={"fresh":True},signal_asof=stamp(self.now),asof=stamp(self.now))
        fingerprint = bar_hash(self.key,"fixture",bars)
        self.reading = dict(hash=fingerprint,job_id="measured",known_at=self.now,expires=self.now+30,
                            accepted=True,target_pct=0,reason="accepted",backend="fixture")
        self.op = dict(proposal_batch_hash="batch",model_version="fixture",assets={self.key:dict(physical_job_id="measured",
                       physical_backend="fixture",
                       input_hash=fingerprint,physical_known_at=self.now,physical_expires_at=self.now+30,
                       exposure_source="qpu",max_buy_target_pct=0,physical_target_pct=0)})

    def test_autonomous_pending_reading_preserves_the_tighter_buy_cap(self):
        context, report = self.worker.screen(self.key,self.sample,self.state,self.now,self.reading)
        self.worker.engine.autonomous_paper = True
        self.op["assets"][self.key]["physical_expires_at"] = self.now - 1
        for weekly, pilot, expected in ((4, 2, 2), (0, None, 0), (None, None, None)):
            with self.subTest(weekly=weekly, pilot=pilot), patch(
                "paper_trading.universe_strategy.scan", return_value={"selected": None}
            ) as scan:
                self.worker.consider(self.key,self.sample,self.op,self.state,self.now,
                                     dict(context,weekly_cap_pct=weekly,pilot_cap_pct=pilot),dict(report))
                self.assertEqual(scan.call_args.kwargs["max_buy_target_pct"],expected)

    def quantities(self, *, pilot=None, measured_job="measured"):
        key = self.key
        context,report = self.worker.screen(key,self.sample,self.state,self.now,self.reading)
        self.assertIsNotNone(context,report)
        reports = {key:report}
        if pilot is not None:
            self.worker._size_pilot({key:self.sample},{key:context},reports,[key],self.state,{"max_asset_pct":pilot})
        reports[key] = self.worker.consider(key,self.sample,self.op,self.state,self.now,context,reports[key])
        self.worker.audit_measurements({key:{**self.reading,"job_id":measured_job}},{key:self.sample},reports)
        with closing(sqlite3.connect(self.worker.path)) as db:
            row = db.execute("SELECT facts FROM physical_forward").fetchone()
        return reports[key], json.loads(row[0]) if row else None

    def test_neutral_committee_vote_preserves_the_classical_pilot_ceiling(self):
        # Pilot 1%, committee factor 0.6. Its smallest target is CHF 60.
        # The next target (CHF 120) exceeds the pilot. At 1 CHF plus 5 bp
        # slippage and whole-unit lots, CHF 60 permits 59 units.
        self.reading["target_pct"] = 4
        self.op["assets"][self.key].update(max_buy_target_pct=4,physical_target_pct=4)
        report,pair = self.quantities(pilot=1)
        self.assertEqual(report["quantity_before_qpu"],"59")
        self.assertEqual((pair["quantity_without_qpu"],pair["quantity_with_qpu"]),("59","59"))
        self.assertEqual(pair["baseline_sizing_version"],2)

    def test_weekly_cash_and_target_follow_the_classical_factor(self):
        # A controlled 8% haircut isolates both channels where that factor is used.
        self.vote["contributors"][1]["effect"] = 1
        self.vote["factor"] = .52
        self.worker.engine.diversified = SimpleNamespace(buy_policy=lambda *_:{
            "allow":False,"source":"weekly_crypto_regime","cap_pct":0,"crypto_cap_pct":0})
        report,pair = self.quantities()
        self.assertEqual((report["weekly_available_chf"],report["quantity_before_qpu"]),(52, "51"))
        self.assertEqual((pair["quantity_without_qpu"],pair["quantity_with_qpu"]),("59","0"))

    def test_hardware_only_eligibility_cannot_exist_in_the_classical_weekly_budget(self):
        self.vote.update(applied=1,factor=1,contributors=[self.vote["contributors"][1]])
        self.worker.engine.diversified = SimpleNamespace(buy_policy=lambda *_:{
            "allow":False,"source":"weekly_crypto_regime","cap_pct":0,"crypto_cap_pct":0})
        report,pair = self.quantities()
        self.assertEqual(report["quantity_before_qpu"],"99")
        self.assertEqual(report["physical_evaluation"]["quantity_without_qpu"],"0")
        self.assertIsNone(pair, "Dos cantidades cero no producen beneficio atribuible")

    def test_other_job_with_same_market_bars_cannot_take_credit(self):
        report,pair = self.quantities(measured_job="different-job")
        self.assertEqual(report["physical_evaluation"]["outcome"],"dictamen_no_aplicado")
        self.assertIsNone(pair)

    def test_independent_veto_stays_in_force(self):
        self.vote["contributors"][0]["veto"] = self.vote["veto"] = True
        self.vote["factor"] = 0
        proposal,report = self.worker.screen(self.key,self.sample,self.state,self.now,self.reading)
        self.assertIsNone(proposal)
        self.assertEqual(report["status"],"veto_comite")
