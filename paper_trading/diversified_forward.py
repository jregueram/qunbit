"""Four segregated CHF paper portfolios with decisions committed before the next week's books."""

import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal as D, ROUND_DOWN, ROUND_UP

from market_replay.diversified_study import PAIRS, fetch_pair, load_prices, observed
from paper_trading.market_orders import market_book
from paper_trading.v2_market import stamp
from strategies.diversified import ASSETS, BASE_FRICTION, LEGS, LIMITS, WEEK, WINDOW, allocation_problem

NAMES = ("hybrid", "classical_exact", "trend", "passive")
ORIGIN = int(datetime(2021, 1, 7, tzinfo=UTC).timestamp())
CADENCE = 4 * WEEK
SESSION = 3600
INITIAL = D(10000)
UNIT = D(".00000001")
CENT = D(".01")
SOURCE = "Kraken · XBTCHF, ETHCHF, PAXGUSD y USDCHF · cierres semanales CHF"
# Captured venue metadata supply the actual quantity step and order minimums.
SCHEMA = """
CREATE TABLE IF NOT EXISTS plans(
 week_end INTEGER PRIMARY KEY,known REAL NOT NULL,inputs TEXT NOT NULL,problems TEXT NOT NULL,
 wallets TEXT NOT NULL,input_hash TEXT,receipt TEXT,executed REAL,execution TEXT);
CREATE TABLE IF NOT EXISTS wallets(name TEXT PRIMARY KEY, cash TEXT NOT NULL, units TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS weekly_marks(week_end INTEGER PRIMARY KEY, observed REAL NOT NULL,
 evidence TEXT NOT NULL, equity TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS execution_windows(
 week_end INTEGER PRIMARY KEY, last_blocker TEXT, closed REAL, outcome TEXT);
"""


def weekly_inputs(end):
    with ThreadPoolExecutor(4) as pool:
        blob = dict(zip(PAIRS, pool.map(lambda p: fetch_pair(p, end=end), PAIRS), strict=True))
    series, times = load_prices(blob)
    times = times[-WINDOW:]
    if len(times) != WINDOW or times[-1] + WEEK != end:
        raise ValueError("Falta el último cierre semanal común en Kraken")
    history = {a: [observed(series, t, 1)[j] for t in times] for j, a in enumerate(ASSETS)}
    return dict(history=history, weeks=times, raw={p: blob[p]["candles"][-WINDOW:] for p in PAIRS},
                volumes={p:series[p][times[-1]][2] for p in PAIRS},
                sources={p: blob[p]["url"] for p in PAIRS})


def books_now():
    with ThreadPoolExecutor(4) as pool:
        futures = {p: pool.submit(market_book, "kraken", p) for p in PAIRS}
        books = {}
        for pair, future in futures.items():
            try:
                books[pair] = future.result()
            except (OSError, ValueError, KeyError, IndexError):
                continue
        return books


def monetary_weights(wallet, marks):
    cash, qty = D(wallet[0]), list(map(D, wallet[1]))
    values = [q * D(str(p)) for q, p in zip(qty, marks, strict=True)]
    equity = cash + sum(values)
    if equity <= 0 or cash < 0:
        raise ValueError("Saldo estratégico incoherente")
    return equity, [float(v/equity) for v in values]


def requested_units(wallet, marks, targets):
    eq, weights = monetary_weights(wallet, marks)
    requests = {}
    for j, target in enumerate(targets):
        if not (0 <= target <= LIMITS[j]):
            raise ValueError("Objetivo fuera de presupuesto")
        held = D(wallet[1][j])
        delta = eq * D(str(target)) / D(str(marks[j])) - held
        if (target == 0 and held > 0) or abs(weights[j]-target) >= .02:
            requests[j] = delta
    return requests


def order_record(delta, filled, reason):
    return dict(side="buy" if delta > 0 else "sell", requested_units=str(abs(delta)),
                filled_units=str(filled), unfilled_units=str(abs(delta)-filled), reason=reason)


def trade_plan(wallet, marks, targets, books, rules, volume, *, outcomes=None):
    cash, held = D(wallet[0]), list(map(D, wallet[1]))
    requests = requested_units(wallet, marks, targets)
    fills = []
    if outcomes is None:
        outcomes = {}
    policy = D(str(BASE_FRICTION))
    for j, delta in sorted(requests.items(), key=lambda x:x[1] > 0):
        pair = PAIRS[j]
        b, side = books[pair], "buy" if delta > 0 else "sell"
        is_buy = side == "buy"
        touch = b.ask if is_buy else b.bid
        limits = {"target":abs(delta), "native_depth":b.ask_size if is_buy else b.bid_size,
                  "prior_week_volume":D(str(volume[pair])) / 100}
        rate = 1+policy if is_buy else 1-policy
        price = touch * rate
        if LEGS[j] == 2:
            fx = books["USDCHF"]
            fx_depth = fx.ask_size if is_buy else fx.bid_size
            fx_volume = D(str(volume["USDCHF"]))/100
            fx_step, fx_min, fx_cost = rules["USDCHF"]
            for label, amount in (("fx_depth",fx_depth),("fx_prior_week_volume",fx_volume)):
                limits[label] = (amount/fx_step).to_integral_value(rounding=ROUND_DOWN)*fx_step/price
            price *= (fx.ask if is_buy else fx.bid)*rate
            if is_buy:
                limits["cash_after_fx_rounding"] = max(D(0), cash/(fx.ask*rate)-fx_step)/(touch*rate)
        step, minimum, min_cost = rules[pair]
        limits["available_cash" if is_buy else "inventory"] = cash/price if is_buy else held[j]
        limiting = min(limits, key=limits.get)
        q = limits[limiting]
        q = (q/step).to_integral_value(rounding=ROUND_DOWN)*step
        if q <= 0 or q < minimum or q * touch < min_cost:
            reason = "native_size_minimum" if q < minimum or q <= 0 else "native_value_minimum"
            outcomes[ASSETS[j]] = {**order_record(delta,D(0),reason), "limiting_input":limiting}
            continue
        if LEGS[j] == 2:
            fx_units = ((q*touch*rate)/fx_step).to_integral_value(rounding=ROUND_UP if is_buy else ROUND_DOWN)*fx_step
            fx_touch = fx.ask if is_buy else fx.bid
            if fx_units < fx_min or fx_units*fx_touch < fx_cost:
                reason = "fx_size_minimum" if fx_units < fx_min else "fx_value_minimum"
                outcomes[ASSETS[j]] = order_record(delta,D(0),reason)
                continue
            settlement = fx_units*fx_touch*rate
        else:
            settlement = q*price
        paid = settlement.quantize(CENT, rounding=ROUND_UP if is_buy else ROUND_DOWN)
        if paid > cash and is_buy:
            raise ValueError("Saldo insuficiente para el redondeo")
        held[j] += q if is_buy else -q
        cash += -paid if is_buy else paid
        reason = "complete" if q == abs(delta) else "lot_rounding" if limiting == "target" else limiting
        outcomes[ASSETS[j]] = order_record(delta,q,reason)
        fills.append(dict(asset=ASSETS[j], side=side, units=str(q), settlement_chf=str(paid),
                          native_touch=str(touch), modeled_friction_per_leg=str(policy), legs=LEGS[j],
                          fx_units=str(fx_units) if LEGS[j]==2 else None))
    return [str(cash), list(map(str, held))], fills


def live_rules():
    from paper_trading.market_orders import request_json
    data = request_json("https://api.kraken.com/0/public/AssetPairs", {"pair": ",".join(PAIRS)})
    if data["error"]:
        raise ValueError("Mínimos de negociación no disponibles")
    return {p:(D(1).scaleb(-int(r["lot_decimals"])), D(r["ordermin"]), D(r["costmin"]))
            for p,r in data["result"].items() if p in PAIRS and r["status"] == "online"}


class DiversifiedForward:
    def __init__(self, directory, physical, *, inputs=weekly_inputs, books=books_now, rules=live_rules, clock=time.time):
        self.path = directory / "diversified-forward.sqlite3"
        self.physical, self.inputs, self.books, self.rules, self.clock = physical, inputs, books, rules, clock
        self.stop, self.thread = threading.Event(), None
        self.regime = None
        self.status = {"status":"iniciando", "mode":"paper_independiente", "model":"chf-diversified-40w-v1"}
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript(SCHEMA)
            db.executemany("INSERT OR IGNORE INTO wallets VALUES(?,?,?)",
                           [(n, str(INITIAL), json.dumps(["0"]*3)) for n in NAMES])

    @staticmethod
    def wallets(db):
        return {name:[cash,json.loads(held)] for name,cash,held in db.execute("SELECT * FROM wallets")}

    def observe(self, db, week, now):
        if db.execute("SELECT 1 FROM weekly_marks WHERE week_end=?", (week,)).fetchone():
            return
        data = self.inputs(week)
        known = self.clock()
        if not week <= known < week+WEEK:
            return
        marks = [data["history"][a][-1] for a in ASSETS]
        with db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM weekly_marks WHERE week_end=?", (week,)).fetchone():
                return
            wallets = self.wallets(db)
            balances = {n:float(monetary_weights(w,marks)[0].quantize(CENT)) for n,w in wallets.items()}
            db.execute("INSERT INTO weekly_marks VALUES(?,?,?,?)", (week,known,json.dumps(data),json.dumps(balances)))
            if (week - ORIGIN) % CADENCE:
                return
            problems = {n:allocation_problem(data["history"],monetary_weights(w,marks)[1]) for n,w in wallets.items()}
            db.execute("INSERT INTO plans(week_end,known,inputs,problems,wallets) VALUES(?,?,?,?,?)",
                       (week,known,json.dumps(data["history"]),json.dumps(problems),json.dumps(wallets)))

    def buy_policy(self, base, asset_class, now):
        """A slow regime may protect new directional paper risk across the shared wallet."""
        directional = asset_class in {"crypto", "meme"}
        benchmark = ((base in ("BTC", "ETH") and asset_class == "crypto")
                     or (base == "PAXG" and asset_class == "gold_token"))
        if not (benchmark or directional):
            return {"allow": True, "source":"unrelated_asset"}
        regime = self.regime
        if not regime or not regime["known"] <= now < regime["expires"]:
            return {"allow":False,"source":"weekly_inputs_pending"}
        result = {"source":"weekly_trend","week_end":regime["week_end"],"known":regime["known"],
                  "expires":regime["expires"],"job_id":None}
        if directional:
            # Alternative crypto buys share the weekly directional allowance with both majors.
            result["crypto_cap_pct"] = round(100 * sum(regime["targets"][:2]), 8)
        if benchmark:
            j = ASSETS.index(base)
            physical = regime.get("receipt")
            if physical and physical["decision_frozen_at"] <= now < physical["expires_at"]:
                return {**result,"source":"weekly_physical","allow":physical["weights"][j] > 0,
                        "job_id":physical["job_id"],"cap_pct":100*physical["weights"][j],
                        "expires":min(result["expires"],physical["expires_at"])}
            return {**result,"allow":regime["targets"][j] > 0,"cap_pct":100*regime["targets"][j]}
        return {**result,"allow":any(regime["targets"][:2]),"source":"weekly_crypto_regime"}

    def decision(self, db, plan, now):
        week,known,raw,problems,wallets,fingerprint,receipt = plan
        if not week <= now < week+WEEK or receipt:
            return
        history, problems, wallets = map(json.loads,(raw,problems,wallets))
        marks = [history[a][-1] for a in ASSETS]
        if fingerprint:
            result = self.physical.strategic_status(fingerprint, now=now)
        else:
            result = self.physical.propose_strategic(week_end=week,known_at=known,
                history=history,current_weights=monetary_weights(wallets["hybrid"],marks)[1],
                problem=problems["hybrid"],source=SOURCE)
        if not result or not result.get("input_hash"):
            return
        key = result["input_hash"]
        if fingerprint and fingerprint != key:
            raise ValueError("Cambió la identidad de la señal estratégica")
        # Freeze the decision while the original inputs and IBM evidence are valid.
        frozen = self.clock()
        receipt_at, expires = result.get("received_at"), result.get("expires_at")
        accepted = bool(result.get("status") == "accepted" and result.get("weights") is not None
                        and result.get("job_id") and result.get("shots") == 512
                        and isinstance(receipt_at,(int,float)) and isinstance(expires,(int,float))
                        and known <= receipt_at <= frozen < expires <= week+WEEK
                        and tuple(result["weights"]) == tuple(problems["hybrid"]["exact_weights"]))
        with db:
            db.execute("UPDATE plans SET input_hash=?,receipt=coalesce(receipt,?) WHERE week_end=?",
                       (key,json.dumps({**result,"decision_frozen_at":frozen}) if accepted else None,week))
        self.status = {**self.status,"hardware_status":result.get("status"),"input_hash":key,
                       "job_id":result.get("job_id"),"proposed_weights":problems["hybrid"]["targets"],
                       "classical_weights":problems["hybrid"]["exact_weights"],
                       "hardware_weights":result.get("weights") if accepted else None}

    def targets(self, db, week, problems, receipt):
        first = db.execute("SELECT min(week_end) FROM plans").fetchone()[0]
        strict = getattr(self.physical,"profile",None) == "hardware_required"
        return {
            "passive": LIMITS if week == first else None,
            "trend": problems["trend"]["targets"],
            "classical_exact": problems["classical_exact"]["exact_weights"],
            "hybrid": receipt["weights"] if receipt else None if strict else problems["hybrid"]["targets"],
        }

    @staticmethod
    def blocked(db, week, issues):
        value = json.dumps(issues, sort_keys=True)
        with db:
            db.execute("""INSERT INTO execution_windows(week_end,last_blocker) VALUES(?,?)
                          ON CONFLICT(week_end) DO UPDATE SET last_blocker=excluded.last_blocker
                          WHERE closed IS NULL AND last_blocker IS NOT excluded.last_blocker""",(week,value))

    def expire(self, db, now):
        with db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("""SELECT p.week_end,p.known,p.inputs,p.problems,p.wallets,p.receipt,w.last_blocker
                                 FROM plans p LEFT JOIN execution_windows w USING(week_end)
                                 WHERE p.executed IS NULL AND w.closed IS NULL AND p.known+?<=?
                                 ORDER BY p.week_end""",(WEEK+SESSION,now)).fetchall()
            for week, known, raw, problems, saved, receipt, blocker in rows:
                problems, wallets, history = map(json.loads,(problems,saved,raw))
                targets = self.targets(db,week,problems,json.loads(receipt) if receipt else None)
                marks = [history[a][-1] for a in ASSETS]
                issues = json.loads(blocker) if blocker else {"all":"no_observation_in_window"}
                records = {}
                for name, target in targets.items():
                    records[name] = {}
                    if target is None:
                        continue
                    for j, delta in requested_units(wallets[name],marks,target).items():
                        reason = issues.get(PAIRS[j]) or (issues.get("USDCHF") if LEGS[j]==2 else None)
                        records[name][ASSETS[j]] = order_record(delta,D(0),reason or issues.get("all","incomplete_batch"))
                report = dict(status="expired", week_end=week, window_start=known+WEEK, window_end=known+WEEK+SESSION,
                              observed_at=now, blockers=issues, targets=targets, orders=records,
                              cash_chf={name:wallet[0] for name,wallet in wallets.items()})
                db.execute("""INSERT INTO execution_windows(week_end,closed,outcome) VALUES(?,?,?)
                              ON CONFLICT(week_end) DO UPDATE SET closed=excluded.closed,outcome=excluded.outcome""",
                           (week,now,json.dumps(report)))

    def execute(self, db, plan):
        week,known,raw,problems,wallets,_,receipt = plan
        expected = known+WEEK
        now = self.clock()
        if not expected <= now < expected+SESSION:
            return
        try:
            books = self.books()
        except (OSError,ValueError,KeyError,IndexError):
            self.blocked(db,week,{"all":"book_unavailable"})
            return
        try:
            rules = self.rules()
        except (OSError,ValueError,KeyError,IndexError):
            self.blocked(db,week,{"all":"market_rules_unavailable"})
            return
        now = self.clock()
        if not expected <= now < expected+SESSION:
            self.blocked(db,week,{"all":"observation_outside_window"})
            self.expire(db,now)
            return
        issues = {}
        for pair in PAIRS:
            book = books.get(pair)
            if pair not in rules:
                issues[pair] = "market_rules_unavailable"
            elif book is None:
                issues[pair] = "book_unavailable"
            elif not book.current(now) or book.received_at is None or book.received_at < expected:
                issues[pair] = "stale_book"
        if issues:
            self.blocked(db,week,issues)
            return
        history, problems, wallets = map(json.loads,(raw,problems,wallets))
        marks = [history[a][-1] for a in ASSETS]
        physical = json.loads(receipt) if receipt else None
        with db:
            db.execute("BEGIN IMMEDIATE")
            done = db.execute("""SELECT p.executed,w.closed FROM plans p LEFT JOIN execution_windows w USING(week_end)
                                 WHERE p.week_end=?""",(week,)).fetchone()
            if any(value is not None for value in done):
                return
            if self.wallets(db) != wallets:
                raise ValueError("La cartera cambió tras fijar los pesos")
            row = db.execute("SELECT evidence FROM weekly_marks WHERE week_end=?", (week+WEEK,)).fetchone()
            if row is None:
                self.blocked(db,week,{"all":"weekly_volume_unavailable"})
                return
            volumes = json.loads(row[0])["volumes"]
            strict = getattr(self.physical,"profile",None) == "hardware_required"
            targets = self.targets(db,week,problems,physical)
            fills, outcomes = {}, {name:{} for name in NAMES}
            for name,want in targets.items():
                if want is None:
                    fills[name] = []
                    continue
                wallet,fills[name] = trade_plan(wallets[name],marks,want,books,rules,volumes,outcomes=outcomes[name])
                db.execute("UPDATE wallets SET cash=?,units=? WHERE name=?", (wallet[0],json.dumps(wallet[1]),name))
            record = dict(week_end=week,known=known,executed_at=now,
                          decision_route="physical_commitment" if physical else "strict_abstention" if strict else "committee_fallback",
                          physical_decision=physical,targets=targets, fills=fills, orders=outcomes,
                          cash_chf={name:w[0] for name,w in self.wallets(db).items()},
                          books={k:b.record() for k,b in books.items()},minimums={k:list(map(str,x)) for k,x in rules.items()})
            db.execute("UPDATE plans SET executed=?,execution=? WHERE week_end=?", (now,json.dumps(record),week))

    def step(self):
        now = self.clock()
        week = int(now//WEEK)*WEEK
        with closing(sqlite3.connect(self.path)) as db:
            self.expire(db,now)
            last_missed = db.execute("SELECT outcome FROM execution_windows WHERE closed IS NOT NULL ORDER BY week_end DESC LIMIT 1").fetchone()
            self.status["last_expired_review"] = json.loads(last_missed[0]) if last_missed else None
            self.status["expired_reviews"] = db.execute("SELECT count(*) FROM execution_windows WHERE closed IS NOT NULL").fetchone()[0]
            # At the boundary, mark last week's ledger before trading on new books.
            try:
                self.observe(db,week,now)
            except (OSError,ValueError,KeyError,IndexError):
                attempts = db.execute("""SELECT week_end FROM plans WHERE executed IS NULL
                                         AND known+?<=? AND known+?>?""",(WEEK,now,WEEK+SESSION,now))
                for (key,) in attempts.fetchall():
                    self.blocked(db,key,{"all":"weekly_volume_unavailable"})
                raise
            current = db.execute("SELECT observed,evidence FROM weekly_marks WHERE week_end=?", (week,)).fetchone()
            if current and (self.regime is None or self.regime["week_end"] != week):
                h = json.loads(current[1])["history"]
                self.regime = dict(week_end=week,known=current[0],expires=week+WEEK,
                                   targets=allocation_problem(h,[0,0,0])["targets"])
            rows = db.execute("""SELECT week_end,known,inputs,problems,wallets,input_hash,receipt FROM plans
                                WHERE executed IS NULL AND known>? AND week_end NOT IN
                                (SELECT week_end FROM execution_windows WHERE closed IS NOT NULL)
                                ORDER BY week_end""",(now-WEEK-SESSION,)).fetchall()
            self.status = {**self.status,"status":"observando", "last_checked":stamp(now)}
            for plan in rows:
                t,known = plan[:2]
                if now < t+WEEK:
                    self.decision(db,plan,now)
                    self.status = {**self.status,"week_end":stamp(t), "observed_at":stamp(known),
                                   "execution_due":stamp(known+WEEK)}
                else:
                    self.execute(db,plan)
            observation = db.execute("SELECT week_end,executed,receipt,execution FROM plans ORDER BY week_end DESC LIMIT 1").fetchone()
            if observation:
                t, at, saved, execution = observation
                if saved:
                    evidence = json.loads(saved)
                    self.status = {**self.status,"job_id":evidence.get("job_id"),"hardware_weights":evidence["weights"],
                                   "hardware_status":"decision_fisica_fijada"}
                    if self.regime and self.regime["week_end"] == t:
                        self.regime = {**self.regime,"receipt":evidence}
            latest = db.execute("SELECT executed,execution FROM plans WHERE executed IS NOT NULL ORDER BY executed DESC LIMIT 1").fetchone()
            self.status["last_execution"] = stamp(latest[0]) if latest else None
            self.status["last_order_outcomes"] = json.loads(latest[1]).get("orders") if latest and latest[1] else None
            self.status["weekly_equity_chf"] = json.loads(db.execute("SELECT equity FROM weekly_marks ORDER BY week_end DESC LIMIT 1").fetchone()[0])
            self.status["completed_reviews"] = db.execute("SELECT count(*) FROM plans WHERE executed IS NOT NULL").fetchone()[0]
            if self.regime:
                self.status["weekly_targets"] = self.regime["targets"]

    def start(self):
        def run():
            while not self.stop.is_set():
                try:
                    self.step()
                except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, ArithmeticError, IndexError) as err:
                    self.status = {**self.status,"status":"esperando_datos","cause":type(err).__name__}
                self.stop.wait(60)
        self.thread = threading.Thread(target=run, daemon=True, name="qunbit-cartera-diversificada")
        self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join()
