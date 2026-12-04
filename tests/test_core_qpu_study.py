import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from engines.quantum.physical import ASYNC_PAPER, bar_hash
from market_replay.core_qpu_contribution import report
from paper_trading.v2_engine import Engine
from paper_trading.v2_market import Book, stamp
from tests.test_v2_engine import Advisor, Frames


class ReceivedFrames(Frames):
    def snapshot(self):
        return {key:Book(b.bid,b.ask,b.bid_size,b.ask_size,b.bid_at,b.ask_at,self.now)
                for key,b in super().snapshot().items()}


class FixedReadout(Advisor):
    quantum_profile = ASYNC_PAPER
    physical = SimpleNamespace(health={},accepted_job=lambda *args:False,request=lambda *args:False)
    test_target = 0
    risk_veto = False
    job = "fixture-hardware"
    expiry = None

    def signals(self, cycle_id):
        return {"BTC":self.intent}

    def committees(self, cycle_id):
        hardware_veto = self.test_target==0 and self.intent=="buy"
        votes = [dict(id=13,applied=True,weight=.32,effect=0,veto=self.risk_veto),
                 dict(id=7,applied=True,weight=.08,effect=float(hardware_veto),veto=hardware_veto)]
        return {"BTC":{self.intent:dict(asset="BTC",side=self.intent,applied=2,
            factor=0 if hardware_veto or self.risk_veto else 1,veto=hardware_veto or self.risk_veto,
            contributors=votes)}}

    def quantum(self, cycle_id):
        state = self.states[cycle_id][1]
        result = super().quantum(cycle_id)
        bars=state["closed_bars"]["BTC"]
        row=result["assets"]["BTC"]
        row.update(physical_job_id=self.job,physical_backend="fixture-only",physical_known_at=bars[-1][2],
                   physical_expires_at=self.expiry or bars[-1][0]+330,physical_target_pct=self.test_target,
                   input_hash=bar_hash("BTC",state["history_source"],bars),exposure_source="qpu",
                   max_buy_target_pct=self.test_target)
        return result


class CorePairedDecision(unittest.TestCase):
    def setUp(self):
        d=tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.feed,self.registry=ReceivedFrames(),FixedReadout()
        self.enterContext(patch("time.time", return_value=self.feed.now + 86400))
        self.enterContext(patch("paper_trading.core_qpu_study.PUBLIC_SOURCES",(self.feed.source,)))
        self.directory=Path(d.name)
        self.engine=Engine(self.directory,self.registry,feed=self.feed,clock=lambda:self.feed.now)
        self.prior=dict(source="weekly_crypto_regime",allow=False,cap_pct=0,crypto_cap_pct=0)
        self.engine.diversified=SimpleNamespace(buy_policy=lambda *args:self.prior,
                                                state=lambda *args:{})
        self.tick()

    def tick(self):
        self.feed.now+=1
        return self.engine.step()

    def facts(self):
        with self.engine._conn() as db:
            row=db.execute("SELECT facts FROM core_qpu_decisions ORDER BY cycle LIMIT 1").fetchone()
        return json.loads(row[0]) if row else None

    def test_isolated_control_obeys_budget_and_preserves_a_physical_veto(self):
        state=self.tick()
        facts=self.facts()
        self.assertEqual((state["fill_count"],facts["quantity_after_qpu"],facts["factual_fill_cycle"]),(0,"0",None))
        self.assertEqual((facts["control_reason"],facts["control_cash_budget_cents"]),("eligible",10000))
        # 100 CHF pilot with fee leaves 99.90 CHF for units at 50,005 CHF plus 5 bp.
        self.assertEqual(facts["quantity_without_qpu"],"0.0019968")
        self.assertEqual(facts["control_weekly"]["cap_pct"],1)
        self.assertEqual(facts["job_id"],self.registry.job)
        with self.engine._conn() as db:
            pair=db.execute("SELECT facts,entry_at,exit_at FROM physical_forward").fetchone()
            self.assertIsNotNone(pair)
            self.assertEqual((pair[1],pair[2]),(None,None))
            self.assertEqual(json.loads(pair[0])["baseline_sizing_version"],2)
            self.assertEqual(db.execute("SELECT count(*) FROM fills").fetchone()[0],0)
        original=dict(facts)
        self.tick()
        with self.engine._conn() as db:
            self.assertEqual(db.execute("SELECT entry_at FROM physical_forward").fetchone()[0],self.feed.now)
        self.feed.now = (self.feed.now//300+1)*300-1
        self.tick()
        self.assertEqual(self.facts(),original)
        with self.engine._conn() as db:
            self.assertEqual(db.execute("SELECT exit_at FROM physical_forward").fetchone()[0],self.feed.now)

    def test_neutral_receipt_matches_paper_fill_and_does_not_duplicate_on_restart(self):
        self.registry.test_target=12
        state=self.tick()
        facts=self.facts()
        self.assertEqual(state["fill_count"],1)
        self.assertEqual(facts["quantity_after_qpu"],facts["quantity_without_qpu"])
        self.assertEqual(facts["factual_fill_cycle"],state["cycle"])
        restarted=Engine(self.directory,self.registry,feed=self.feed,clock=lambda:self.feed.now)
        self.engine=restarted
        self.assertEqual(self.tick()["fill_count"],1)
        self.assertEqual(self.facts(),facts)
        with self.engine._conn() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM core_qpu_decisions").fetchone()[0],1)
        from backend.verdicts import epoch
        (self.directory/"qpu-evidence.sqlite3").touch()
        key = (facts["job_id"],facts["market_key"])
        proof = dict(core=True, backend=facts["backend"], hash=facts["input_hash"], target_pct=12,
                     known=epoch(facts["known_at"]), expires=epoch(facts["expires_at"]))
        with patch("market_replay.core_qpu_contribution.approvals",return_value=(1,{key:proof})):
            self.assertEqual(report(self.directory,self.feed.now)["trabajos_mercado_con_decision_verificada"],1)
            with self.engine._conn() as db:
                db.execute("UPDATE fills SET units=units+1 WHERE cycle=?", (facts["factual_fill_cycle"],))
            self.assertEqual(report(self.directory,self.feed.now)["trabajos_mercado_sin_correspondencia"],1)

    def test_common_veto_and_expired_receipt_do_not_invent_an_economic_pair(self):
        self.registry.risk_veto=True
        self.tick()
        facts=self.facts()
        self.assertEqual(facts["quantity_without_qpu"],"0")
        self.assertEqual(facts["pair_status"],"sin_cantidad_economica")
        with self.engine._conn() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM physical_forward").fetchone()[0],0)
        self.registry.job="expired"
        self.registry.expiry=self.feed.now
        self.tick()
        with self.engine._conn() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM core_qpu_decisions WHERE job='expired'").fetchone()[0],0)

    def test_sell_control_uses_inventory_and_preserves_a_physical_floor(self):
        self.registry.test_target=12
        self.tick()
        self.feed.now += 20
        self.registry.intent="sell"
        self.registry.job="sell-floor"
        state=self.tick()
        with self.engine._conn() as db:
            facts=json.loads(db.execute("SELECT facts FROM core_qpu_decisions WHERE job='sell-floor'").fetchone()[0])
            self.assertEqual(db.execute("SELECT count(*) FROM fills WHERE side='sell'").fetchone()[0],0)
        self.assertEqual(state["fill_count"],1)
        self.assertEqual((facts["quantity_without_qpu"],facts["quantity_after_qpu"]),("0.0019968","0"))
        self.assertEqual(facts["asset_before_units"],199680)

    def test_report_requires_the_exact_archived_hardware_fingerprint(self):
        self.tick()
        facts=self.facts()
        self.tick()
        self.feed.now=(self.feed.now//300+1)*300-1
        self.tick()
        cutoff=self.feed.now+61
        (self.directory/"qpu-evidence.sqlite3").touch()
        from backend.verdicts import epoch
        key=(facts["job_id"],facts["market_key"])
        proof=dict(core=True,backend=facts["backend"],hash=facts["input_hash"],target_pct=0,
                   known=epoch(facts["known_at"]),expires=epoch(facts["expires_at"]))
        with patch("market_replay.core_qpu_contribution.approvals",return_value=(1,{key:proof})):
            result=report(self.directory,cutoff)
            self.assertEqual(result["trabajos_mercado_con_decision_verificada"],1)
            comparison=result["estudio_prospectivo_central"]
            self.assertEqual(comparison["por_lado"]["buy"]["pares"],1)
            self.assertEqual(comparison["costes_por_plaza"]["exclusiones"],{"sin_tarifa_archivada":1})
            # A second side can share a job and market but still lacks its own engine decision.
            with self.engine._conn() as db:
                db.execute("""INSERT INTO physical_forward
                    (job, market, side, decision_at, close_at, facts, decision_book, entry_at, entry_book, exit_at, exit_book)
                    SELECT job, market, 'sell', decision_at, close_at, json_set(facts,'$.side','sell'),
                           decision_book, entry_at, entry_book, exit_at, exit_book FROM physical_forward WHERE side='buy'""")
            orphan = report(self.directory,cutoff)["estudio_prospectivo_central"]
            self.assertNotIn("sell", orphan["por_lado"])
            self.assertEqual(orphan["sin_valoracion"], {"decision_central_sin_conciliar":1})
            # The comparison uses quantity_with_qpu. The factual arm here was
            # a veto with no fill. A different size must never be scored.
            with self.engine._conn() as db:
                db.execute("""UPDATE physical_forward SET facts=json_set(facts,'$.quantity_with_qpu','0.001')""")
            wrong_size = report(self.directory,cutoff)
            self.assertEqual(wrong_size["trabajos_mercado_con_decision_verificada"],0)
            self.assertFalse(wrong_size["estudio_prospectivo_central"]["por_lado"])
            with self.engine._conn() as db:
                db.execute("""UPDATE physical_forward SET facts=json_set(facts,'$.quantity_with_qpu','0')""")
            proof["hash"]="different-bars"
            refused=report(self.directory,cutoff)
            self.assertEqual(refused["trabajos_mercado_sin_correspondencia"],1)
            self.assertFalse(refused["estudio_prospectivo_central"]["por_lado"])

    def test_venue_scenario_only_uses_dated_rules_and_public_market_books(self):
        now=self.feed.now
        self.engine.universe=SimpleNamespace(lookup=lambda key,t:dict(market_key=key,base="BTC",quote="CHF",
            quantity_step=".00000001",min_quantity=".0001",min_quote="1",catalog_observed_at=now))
        self.tick()
        facts=self.facts()
        self.tick()
        self.feed.now=(now//300+1)*300-1
        self.tick()
        with self.engine._conn() as db:
            record=db.execute("SELECT entry_book,exit_book FROM physical_forward").fetchone()
        for raw in record:
            observed=json.loads(raw)
            self.assertEqual(observed["source"],"kraken · XBTCHF")
            self.assertEqual(observed["feed_source"],self.feed.source)
        from backend.verdicts import epoch
        (self.directory/"qpu-evidence.sqlite3").touch()
        key=(facts["job_id"],facts["market_key"])
        proof=dict(core=True,backend=facts["backend"],hash=facts["input_hash"],target_pct=0,
                   known=epoch(facts["known_at"]),expires=epoch(facts["expires_at"]))
        with patch("market_replay.core_qpu_contribution.approvals",return_value=(1,{key:proof})):
            venue=report(self.directory,self.feed.now+61)["estudio_prospectivo_central"]["costes_por_plaza"]
            self.assertEqual(venue["por_lado"]["buy"]["pares"],1)
            self.assertEqual(venue["exclusiones"],{})
