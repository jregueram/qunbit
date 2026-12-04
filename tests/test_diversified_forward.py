import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path

from market_replay.diversified_study import PAIRS
from paper_trading.diversified_forward import CADENCE, SESSION, DiversifiedForward, ORIGIN, trade_plan
from paper_trading.v2_market import Book
from strategies.diversified import ASSETS, WEEK, allocation_problem


def inputs(end):
    return {"history":{a:[float(i+61) for i in range(40)] for a in ASSETS},
            "volumes":{p:100000 for p in PAIRS}, "weeks":[end+(i-40)*WEEK for i in range(40)]}


def rules():
    return {p:(D(".001"),D(".01"),D(".1")) for p in PAIRS}


def book(price, t, depth=200):
    p = D(str(price))
    return Book(p-D(".0001"),p+D(".0001"),D(depth),D(depth),t,t,t)


class Hardware:
    profile = "committee_async_qpu"
    readout = None

    def propose_strategic(self, **args):
        self.problem = args["problem"]
        return {"input_hash":"abcd","status":"queued","weights":None}

    def strategic_status(self, fingerprint, now):
        return {"input_hash":fingerprint,"status":"accepted" if self.readout else "queued",
                "weights":self.readout,"job_id":"test-job" if self.readout else None, "received_at":now,
                "expires_at":ORIGIN+WEEK, "shots":512}


class ForwardTests(unittest.TestCase):
    def test_expired_books_record_each_unfilled_proposal_and_passive_observes_one_window(self):
        with tempfile.TemporaryDirectory() as directory:
            now = [ORIGIN+300]
            hardware = Hardware()
            missing = [True]
            def books():
                return {p:book(1 if p=="USDCHF" else 100,now[0]) for p in PAIRS
                        if p!="USDCHF" or not missing[0]}
            def make():
                return DiversifiedForward(Path(directory),hardware,inputs=inputs,books=books,rules=rules,clock=lambda:now[0])
            observer = make()
            observer.step()
            due = now[0]+WEEK
            now[0] = due+SESSION-1
            observer.step()
            self.assertEqual(observer.status["expired_reviews"],0)
            now[0] = due+SESSION
            missing[0] = False
            observer = make()
            observer.step()
            r = observer.status["last_expired_review"]
            self.assertEqual(r["window_end"],now[0])
            self.assertEqual(r["blockers"],{"USDCHF":"book_unavailable"})
            self.assertEqual(r["orders"]["passive"]["PAXG"],dict(side="buy",requested_units="30.0",filled_units="0",unfilled_units="30.0",reason="book_unavailable"))
            self.assertEqual(r["orders"]["passive"]["ETH"]["reason"],"incomplete_batch")
            self.assertTrue(all(c=="10000" for c in r["cash_chf"].values()))
            self.assertEqual(observer.status["completed_reviews"],0)
            observer = make()
            observer.step()
            self.assertEqual(observer.status["last_expired_review"],r)
            now[0] = ORIGIN+CADENCE+300
            observer.step()
            now[0] += WEEK
            observer.step()
            self.assertEqual(observer.status["completed_reviews"],1)
            with closing(sqlite3.connect(observer.path)) as db:
                self.assertEqual(db.execute("SELECT cash,units FROM wallets WHERE name='passive'").fetchone(),('10000','["0", "0", "0"]'))
                self.assertIsNone(db.execute("SELECT executed FROM plans WHERE week_end=?", (ORIGIN,)).fetchone()[0])

    def test_order_quantities_reconcile_with_minimum_partial_depth_and_cash_left(self):
        t = ORIGIN
        prices = {p:book(1 if p=="USDCHF" else 100,t) for p in PAIRS}
        prices["XBTCHF"] = book(100,t,3)
        minimums = rules()
        minimums["ETHCHF"] = (D(".001"),D("100"),D(".10"))
        minimums["USDCHF"] = (D(".01"),D("5000"),D(".10"))
        audit = {}
        wallet, fills = trade_plan(["10000",["0"]*3],[100]*3,[.1,.1,.3],prices,minimums,inputs(t)["volumes"],outcomes=audit)
        self.assertEqual([f["asset"] for f in fills],["BTC"])
        self.assertEqual(audit["BTC"]["reason"],"native_depth")
        self.assertEqual(D(audit["BTC"]["unfilled_units"]),7)
        self.assertEqual(audit["ETH"]["reason"],"native_size_minimum")
        self.assertEqual(audit["PAXG"]["reason"],"fx_size_minimum")
        for item in audit.values():
            self.assertEqual(D(item["unfilled_units"])+D(item["filled_units"]),D(item["requested_units"]))
        self.assertEqual(D(wallet[0])+D(fills[0]["settlement_chf"]),10000)

    def test_late_restart_records_missed_window_without_inventing_a_venue_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            now = [ORIGIN+10]
            def unavailable():
                raise AssertionError("El vencimiento no debe descargar libros")
            def make():
                return DiversifiedForward(Path(directory),Hardware(),inputs=inputs,books=unavailable,rules=rules,clock=lambda:now[0])
            make().step()
            now[0] += WEEK+SESSION+1
            observer = make()
            observer.step()
            r = observer.status["last_expired_review"]
            self.assertEqual(r["blockers"],{"all":"no_observation_in_window"})
            self.assertEqual(observer.status["last_execution"],None)
            self.assertEqual(r["orders"]["classical_exact"]["BTC"]["filled_units"],"0")

    def test_problem_agrees_with_feasible_masks_and_covariance(self):
        h = inputs(ORIGIN)["history"]
        h["ETH"] = list(reversed(h["ETH"]))
        p = allocation_problem(h,[0,0,0])
        self.assertEqual(p["allowed"], [True,False,True])
        self.assertTrue(p["feasible"][p["exact_state"]])
        self.assertEqual(p["weights_by_state"][5],[.1,0,.3])
        self.assertLess(max(v for v,f in zip(p["energies"],p["feasible"]) if f),
                        min(v for v,f in zip(p["energies"],p["feasible"]) if not f))
        self.assertRaises(ValueError, allocation_problem,h,[-.1,0,0])
        h["BTC"][2] = float("nan")
        self.assertRaises(ValueError, allocation_problem,h,[0,0,0])

    def test_fees_and_depth_both_currency_legs(self):
        levels = {p:book(100 if p!="USDCHF" else 1,42) for p in PAIRS}
        levels["USDCHF"] = book(1,42,10)
        state,fills = trade_plan(["10000",["0"]*3],[100]*3,[0,0,.30],levels,rules(),inputs(ORIGIN)["volumes"])
        fill = fills[0]
        self.assertEqual(fill["asset"],"PAXG")
        self.assertLessEqual(D(fill["fx_units"]),10)
        self.assertGreater(D(fill["settlement_chf"]),D(fill["units"])*100)
        self.assertEqual(D(state[0])+D(fill["settlement_chf"]),10000)
        state2,sales = trade_plan(state,[100]*3,[0,0,0],levels,rules(),inputs(ORIGIN)["volumes"])
        self.assertLess(D(state2[0]),10000)
        self.assertEqual(D(state2[1][2]),0)
        self.assertEqual(sales[0]["side"],"sell")

    def test_entry_delay_stale_books_idempotency_and_measured_vs_fallback(self):
        for physical in (True,False):
            with self.subTest(physical=physical), tempfile.TemporaryDirectory() as d:
                now = [ORIGIN+300]
                hw = Hardware()
                last_quote = [None]
                def books():
                    t = last_quote[0] or now[0]
                    return {p:book(1 if p=="USDCHF" else 100,t) for p in PAIRS}
                def make():
                    return DiversifiedForward(Path(d),hw,inputs=inputs,books=books,rules=rules,clock=lambda:now[0])
                study = make()
                study.step()
                if physical:
                    hw.readout = list(hw.problem["exact_weights"])
                    now[0] += 60
                    study.step()
                # It is too early at the calendar close because first observation was 300 seconds later.
                now[0] = ORIGIN+WEEK
                study.step()
                now[0] += 300
                last_quote[0] = now[0]-61
                study.step()
                with closing(sqlite3.connect(study.path)) as db:
                    self.assertIsNone(db.execute("SELECT executed FROM plans").fetchone()[0])
                last_quote[0] = None
                now[0] += 2
                study = make()
                study.step()
                study.step()
                with closing(sqlite3.connect(study.path)) as db:
                    at, record = db.execute("SELECT executed,execution FROM plans").fetchone()
                    self.assertEqual(at,now[0])
                    r=json.loads(record)
                    self.assertEqual(r["decision_route"],"physical_commitment" if physical else "committee_fallback")
                    self.assertEqual(len(r["fills"]["hybrid"]),3)
                    self.assertEqual(len(r["fills"]["passive"]),3)
                    book_record=r["books"]["USDCHF"]
                    self.assertGreater(book_record["received_at"],r["known"]+WEEK)
                    self.assertEqual(db.execute("SELECT count(*) FROM wallets").fetchone()[0],4)
