"""Integration checks that require the signed Qunbit 70 source tree."""
from contextlib import closing, contextmanager
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock
import sqlite3

from backend.identity import Denied
from paper_trading import market_orders, opportunity_recovery as recovery, universe_strategy as universe


def commit_fixture_fill(wallet_path, after_first_read, committed, signal):
    """Represent a competing portfolio writer after the real retry saw an empty ledger."""
    if not after_first_read.wait(15):
        raise RuntimeError("The retry did not complete its first wallet read")
    with closing(sqlite3.connect(wallet_path,timeout=5)) as db,db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("INSERT INTO market_fills VALUES(?,?,?,?,?,?,?)",
                   (signal,"a"*48,"gate:TEST","buy",100000000,"automatic",'{"id":"winner"}'))
        db.execute("UPDATE fixture_cash SET cents=cents-100")
    committed.set()


class RevisitExecution(TestCase):
    def setUp(self):
        temp=TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        (self.root/"qwen-pretrade.json").write_text("{}",encoding="utf-8")
        self.strategy=self.root/"universe-strategy.sqlite3"
        self.ledger=self.root/"wallet.sqlite3"
        with recovery.connection(self.strategy) as db:
            recovery.schema(db)
        with self.wallet() as db,db:
            db.execute("CREATE TABLE market_fills(request_id TEXT PRIMARY KEY)")
        self.now=112.
        self.venue=next(iter(sorted(universe.SUPPORTED)))
        self.market=self.venue+":TEST"
        self.signal=universe.automatic_id(self.market,"same-fingerprint","buy")
        self.row={"market_key":self.market,"manual_available":True,"venue":self.venue}
        self.runner=SimpleNamespace(path=self.strategy, stop=SimpleNamespace(is_set=lambda:False),
            clock=lambda:self.now,engine=SimpleNamespace(directory=self.root,_conn=self.wallet,
                      universe=SimpleNamespace(lookup=Mock(return_value=self.row))),
            sample=Mock(return_value=(self.market,dict(source="new-data",bars=[(90,2.5,100)]))),
            _bar_hash=Mock(return_value="same-fingerprint"),evaluate=Mock())
        self.cls=next(value for value in vars(universe).values() if isinstance(value,type)
                    and "revisit_displaced" in vars(value))

    @contextmanager
    def wallet(self):
        with closing(sqlite3.connect(self.ledger)) as db:
            yield db

    def test_freshly_sampled_same_signal_uses_normal_evaluator_and_existing_deadline(self):
        recovery.remember(self.strategy,self.signal,self.market,"buy",100,150)
        self.cls.revisit_displaced(self.runner,set(),{}, {})
        self.runner.sample.assert_called_once_with(self.row)
        sample=self.runner.evaluate.call_args.args[0][self.market]
        self.assertEqual(sample["source"],"new-data")
        self.assertEqual((sample["recheck_id"],sample["recheck_deadline"]),(self.signal,150))

    def test_changed_fingerprint_and_already_committed_signal_never_reach_evaluator(self):
        recovery.remember(self.strategy,self.signal,self.market,"buy",100,150)
        self.runner._bar_hash.return_value="changed-bars"
        self.cls.revisit_displaced(self.runner,set(),{}, {})
        self.runner.evaluate.assert_not_called()
        with recovery.connection(self.strategy) as db:
            self.assertEqual(db.execute("SELECT closed FROM opportunity_rechecks").fetchone()[0],1)
        self.signal=universe.automatic_id(self.market,"changed-bars","buy")
        recovery.remember(self.strategy,self.signal,self.market,"buy",100,150)
        with self.wallet() as db,db:
            db.execute("INSERT INTO market_fills VALUES(?)",(self.signal,))
        self.cls.revisit_displaced(self.runner,set(),{}, {})
        self.runner.evaluate.assert_not_called()

    def test_transient_response_vs_binding_economic_or_invalid_grant(self):
        self.assertTrue(recovery.transient_denial(market_orders.QuoteChanged(409,"precio")))
        self.assertTrue(recovery.transient_denial(Denied(503,"ocupado")))
        self.assertTrue(recovery.transient_denial(Denied(429,"ocupado")))
        self.assertFalse(recovery.transient_denial(Denied(409,"saldo insuficiente")))
        self.assertFalse(recovery.transient_denial(Denied(409,"diario no verificable")))

    def test_real_executor_checks_the_wallet_again_if_another_process_committed_first(self):
        import multiprocessing
        context=multiprocessing.get_context("spawn")
        after_first_read=context.Event()
        committed=context.Event()
        with self.wallet() as db,db:
            db.execute("DROP TABLE market_fills")
            db.execute("""CREATE TABLE market_fills(request_id TEXT PRIMARY KEY,quote_id TEXT UNIQUE,
                market_key TEXT,side TEXT,units INTEGER,origin TEXT,receipt TEXT)""")
            db.execute("CREATE TABLE fixture_cash(cents INTEGER)")
            db.execute("INSERT INTO fixture_cash VALUES(1000)")
        @contextmanager
        def transaction():
            with closing(sqlite3.connect(self.ledger,timeout=5)) as db,db:
                db.row_factory=sqlite3.Row
                db.execute("BEGIN IMMEDIATE")
                yield db
        def refresh_book(*args):
            after_first_read.set()
            if not committed.wait(15):
                raise AssertionError("The fixture writer never committed its order")
            return None,None
        @contextmanager
        def readonly():
            with closing(sqlite3.connect(self.ledger,timeout=5)) as db:
                db.row_factory=sqlite3.Row
                yield db
        api=SimpleNamespace(engine=SimpleNamespace(_conn=readonly),
            _digest_inputs=lambda side,quantity:100000000,
            quote_book=refresh_book,_order_transaction=transaction)
        cls=next(v for v in vars(market_orders).values() if isinstance(v,type)
                 and "execute" in vars(v) and "_order_transaction" in vars(v))
        signal="auto-abcdef12345678"
        writer=context.Process(target=commit_fixture_fill,args=(self.ledger,after_first_read,committed,signal))
        writer.start()
        try:
            with self.assertRaises(Denied):
                cls.execute(api,"gate:TEST","buy","1",signal,"b"*48)
            writer.join(10)
            self.assertEqual(writer.exitcode,0)
            replay=cls.execute(api,"gate:TEST","buy","1",signal,"a"*48)
            self.assertEqual(replay,{"id":"winner"})
            with self.wallet() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM market_fills").fetchone()[0],1)
                self.assertEqual(db.execute("SELECT cents FROM fixture_cash").fetchone()[0],900)
        finally:
            if writer.is_alive():
                writer.terminate()
                writer.join(5)

    def test_one_gemma_observation_is_bound_to_its_specific_proposal_snapshot(self):
        from unittest.mock import patch
        from agents import opportunity_routing as route
        from agents.role_inference import assignment
        from backend.qwen_peer import await_pretrade
        from paper_trading.qwen_execution import current,journal_matches
        role=next(i for i in range(1,41) if assignment(i)["model"]=="gemma4:12b")
        observation=dict(role=role,model="gemma4:12b",cycle=21,fingerprint="d"*64,data_at=99,
            finished=99,summary="Observación verificada de prueba",skills_supplied=[],effect="context")
        source=dict(route="extended",gross_chf="12.83",fee_chf=".10",book=dict(bid_at=100,ask_at=100,
            received_at=100),expires=150,source_roles=[dict(id=role,data_at=99,applied=True,effect=.2,weight_bps=100)])
        proposal=dict(at=100,market=self.market,side="buy",quantity="420.99",action="pass",physical=[],evidence=source)
        def exercise_observation(_directory,_decision,roles,_cutoff):
            self.assertIn(role,roles)
            return [observation]
        with patch.object(route,"_observations",side_effect=exercise_observation):
            grant=await_pretrade(self.root,self.signal,proposal,lambda:100)
            receipt=grant["pretrade_consensus"]["routing_evidence"]
            self.assertEqual((grant["action"],receipt["observed"],receipt["participants"][0]["model"]),
                             ("pass",1,"gemma4:12b"))
            self.assertTrue(journal_matches(self.root,self.signal,grant))
            self.assertTrue(current(grant,self.market,"buy","420.99",1283,10,101))
            self.assertFalse(current(grant,self.market,"buy","420.99",1283,10,150))
            changed=dict(proposal,at=101,evidence=dict(source,gross_chf="12.82"))
            next_grant=await_pretrade(self.root,self.signal,changed,lambda:101)
        from learning.qwen_rules import record_decision
        # An older response finishes after B and tries to write its pointer again.
        record_decision(self.root,self.signal,grant)
        self.assertFalse(journal_matches(self.root,self.signal,grant))
        self.assertTrue(journal_matches(self.root,self.signal,next_grant))
        self.assertNotEqual(grant["pretrade_consensus"]["proposal_hash"],next_grant["pretrade_consensus"]["proposal_hash"])
        veto=dict(changed,at=102,action="wait",authority="risk",reason="Saldo insuficiente")
        await_pretrade(self.root,self.signal,veto,lambda:102)
        record_decision(self.root,self.signal,next_grant)
        with closing(sqlite3.connect(self.root/"qwen-final.sqlite3")) as db:
            latest=json.loads(db.execute("SELECT body FROM decisions WHERE id=?",(self.signal,)).fetchone()[0])
        self.assertEqual((latest["action"],latest["reason"]),("wait","Saldo insuficiente"))
        self.assertFalse(journal_matches(self.root,self.signal,next_grant))

    def test_gemma_grant_charges_once_on_current_book_and_charges_nothing_on_stale_book(self):
        from dataclasses import replace
        from unittest.mock import patch
        from agents import opportunity_routing as route
        from agents.role_inference import assignment
        from backend.qwen_peer import await_pretrade
        from tests.test_autonomous_execution_chain import AutonomousExecutionTests

        fixture=AutonomousExecutionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fx=fixture.fx
        now=fx.feed.now
        role=next(i for i in range(1,41) if assignment(i)["model"]=="gemma4:12b")
        key="fixture-gemma-recovery"
        ticket=fx.orders.preview(fx.key,"buy","10",automatic=True)
        row,book=fx.orders.quote_book(fx.key)
        proposal=dict(at=now,action="pass",market=fx.key,side="buy",quantity="10",physical=[],
                      evidence=dict(route="extended",expires=now+59,book=book.record(),
                                    source_roles=[dict(id=role,applied=True,data_at=now-2,effect=.25,weight_bps=100)],
                                    gross_chf=str(ticket["gross_chf"]),fee_chf=str(ticket["fee_chf"])))
        obs=dict(role=role,model="gemma4:12b",cycle=1,fingerprint="e"*64,data_at=now-2,
                 finished=now-1,summary="Observación documental de prueba",skills_supplied=[],effect="context")
        with patch.object(route,"_observations",return_value=[obs]):
            grant=await_pretrade(fx.path,key,proposal,lambda:fx.feed.now)
        p=grant["pretrade_consensus"]
        self.assertEqual((grant["action"],p["routing_evidence"]["observed"]),("pass",1))
        committee=dict(asset=fx.key,side="buy",veto=False,factor=1,applied=9,signal_cycle=11,
                       profile="committee_async_qpu",decision_at=now,expires_at=p["expires"],
                       quantum_status="sin_dictamen_qpu",qwen_final=grant)
        def bookkeep():
            with fx.engine._conn() as db:
                count,gross,fee=db.execute("SELECT count(*),coalesce(sum(gross),0),coalesce(sum(fee),0) FROM market_fills WHERE request_id=?",(key,)).fetchone()
                cash=db.execute("SELECT units FROM wallet WHERE asset='CHF'").fetchone()[0]
            return count,gross,fee,cash
        def execute():
            return fx.orders.execute(fx.key,"buy","10",key,ticket["quote_id"],committee_receipt=committee)
        before=bookkeep()
        stale=replace(book,bid_at=now-61,ask_at=now-61,received_at=now-61)
        with patch.object(fx.orders,"quote_book",return_value=(dict(row,native_depth=stale.record()),stale)):
            with self.assertRaises(Denied) as failure:
                execute()
        self.assertTrue(failure.exception.reason)
        self.assertEqual(bookkeep(),before)
        receipt=execute()
        self.assertEqual(receipt["id"],execute()["id"])
        count,gross,fee,after_cash=bookkeep()
        self.assertEqual((count,after_cash),(1,before[-1]-gross-fee))
        self.assertEqual(receipt["committee"]["qwen_final"]["pretrade_consensus"]["routing_evidence"]["observed"],1)
