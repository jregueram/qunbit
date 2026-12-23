"""Qunbit autonomous spot portfolio. No custody, order transport or broker credentials."""

import hashlib
import json
import logging
import re
import sqlite3
import threading
import time
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace

from backend.authority import exclusive
from backend.identity import Denied
from agents.quantum_allocation import ALGORITHM, BACKEND, buy_cap
from engines.quantum.physical import REQUIRED, ASYNC_PAPER, bar_hash, hardware_permission, initial
from engines.quantum import belenos_decision, paper_limits
from paper_trading import campaign_limits, qwen_execution
from paper_trading import v2_history, v2_bars, v2_liquidity
from paper_trading import market_orders, portfolio_risk, weekly_budget
from paper_trading.core_qpu_study import CoreStudy
from paper_trading.v2_market import BAR_SECONDS, PAIRS, SCALE, Book, PublicBooks, stamp
from paper_trading.v2_opportunities import scan
from paper_trading.entry_fees import entry_reserve
from paper_trading.v2_risk import loss_limit, veto, recovery_policy, recovery_cash_cap
from paper_trading.v2_sizing import MIN_TARGET_CENTS, cents, value, size_order
from paper_trading.v2_stream import StreamingBooks

ASSETS = ("CHF", *PAIRS)
MAX_SIGNAL_AGE = 120
SCHEMA = """
CREATE TABLE IF NOT EXISTS wallet(asset TEXT PRIMARY KEY,units INTEGER NOT NULL CHECK(units>=0));
CREATE TABLE IF NOT EXISTS funding(id TEXT PRIMARY KEY, asset TEXT NOT NULL,units INTEGER NOT NULL,value_cents INTEGER NOT NULL, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS portfolio(id INTEGER PRIMARY KEY CHECK(id=1), halted INTEGER NOT NULL, peak INTEGER NOT NULL,
 day TEXT NOT NULL, day_open INTEGER NOT NULL, problem TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS cycles(id INTEGER PRIMARY KEY,at REAL NOT NULL, source TEXT NOT NULL, books TEXT NOT NULL,
 equity INTEGER NOT NULL, decisions TEXT NOT NULL, duration_ms REAL NOT NULL);
CREATE TABLE IF NOT EXISTS fills(id INTEGER PRIMARY KEY,cycle INTEGER NOT NULL,asset TEXT NOT NULL,side TEXT NOT NULL,
 units INTEGER NOT NULL,price TEXT NOT NULL,gross INTEGER NOT NULL,fee INTEGER NOT NULL,at REAL NOT NULL,book_key TEXT NOT NULL,
 UNIQUE(cycle,asset),UNIQUE(asset,book_key));
CREATE TABLE IF NOT EXISTS seed(asset TEXT PRIMARY KEY,history TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS watch(asset TEXT NOT NULL,address TEXT NOT NULL,PRIMARY KEY(asset,address));
CREATE TABLE IF NOT EXISTS observations(asset TEXT NOT NULL,address TEXT NOT NULL,payload TEXT NOT NULL,PRIMARY KEY(asset,address));
CREATE TABLE IF NOT EXISTS advice_used(cycle INTEGER PRIMARY KEY,signal_cycle INTEGER,signals TEXT NOT NULL,news TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS quantum_reports(signal_cycle INTEGER PRIMARY KEY,payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS committee_reports(signal_cycle INTEGER PRIMARY KEY,payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS automatic_signals(asset TEXT,bar_hash TEXT,side TEXT,cycle INTEGER NOT NULL,
 PRIMARY KEY(asset,bar_hash,side)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS advice_signal_cycle ON advice_used(signal_cycle);
CREATE INDEX IF NOT EXISTS cycles_time ON cycles(at);
CREATE INDEX IF NOT EXISTS fills_time ON fills(at);
CREATE INDEX IF NOT EXISTS fills_asset_time ON fills(asset,at);
CREATE TABLE IF NOT EXISTS scans(cycle INTEGER PRIMARY KEY,at REAL NOT NULL, candidates INTEGER NOT NULL,
 feasible INTEGER NOT NULL, report TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS scans_time ON scans(at);
"""


def canon(d):
    return json.dumps(d, sort_keys=True, separators=(",", ":"), allow_nan=False)


class Engine:
    def __init__(
        self, directory, registry=None, *, interval=10, feed=None, clock=time.time, autonomous_paper=False
    ):
        from agents.registry import Registry

        self.autonomous_paper = autonomous_paper
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.db = self.directory / "paper_v2.sqlite3"
        self.market_orders = market_orders.MarketOrders(self)
        self.registry = (
            registry
            if registry is not None
            else Registry(self.directory / "agents_v2.sqlite3")
        )
        self.feed = feed if feed is not None else StreamingBooks()
        if hasattr(self.registry,"enable_public_quantum") and isinstance(self.feed, PublicBooks):
            self.registry.enable_public_quantum()
        self.interval = max(1, float(interval))
        self.clock = clock
        self._stop = threading.Event()
        self._guard = threading.Lock()
        self._lifecycle = threading.Lock()
        self._worker = None
        self._adviser = None
        self._pending = threading.Event()
        self._advice = (None, 0)
        self._lease = None
        self._bars_due = 0
        self._scan_inputs = {}
        self._rotation_until = {}
        self._committee_cycle = None
        self._committee_view = {}
        self._qpu_update=threading.Event()
        from paper_trading.native_owner_runtime import has_epoch, NativeOwnerRuntime
        self.native_runtime=None
        if has_epoch(self.db):
            self.native_runtime=NativeOwnerRuntime(self)
            return
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(market_orders.SCHEMA)
            db.execute(belenos_decision.SCHEMA)
            db.execute(paper_limits.SCHEMA)
            db.executescript(portfolio_risk.SCHEMA + weekly_budget.SCHEMA)
            db.executescript(SCHEMA + v2_history.SCHEMA + v2_bars.SCHEMA + v2_liquidity.SCHEMA)
        with self._conn(True) as db:
            if "quantum_cycle" not in {r[1] for r in db.execute("PRAGMA table_info(advice_used)")}:
                db.execute("ALTER TABLE advice_used ADD COLUMN quantum_cycle INTEGER")
            db.execute("CREATE INDEX IF NOT EXISTS advice_quantum_cycle ON advice_used(quantum_cycle)")
            v2_history.migrate(db)
            v2_bars.migrate(db)
            v2_liquidity.migrate(db)
            if db.execute("SELECT id FROM portfolio").fetchone() is None:
                seed_file=self.directory/"paper-campaign-seed.json"
                campaign=json.loads(seed_file.read_text(encoding="utf-8")) if seed_file.is_file() else {}
                capital=campaign.get("initial_chf_cents",1_000_000)
                cycle_floor=campaign.get("previous_cycle",0)
                if type(capital) is not int or not 1<=capital<=10**12 or type(cycle_floor) is not int or not 0<=cycle_floor<2**62:
                    raise ValueError("Invalid paper campaign genesis")
                if cycle_floor:
                    db.execute("CREATE TABLE paper_campaign(previous_cycle INTEGER NOT NULL)")
                    db.execute("INSERT INTO paper_campaign VALUES(?)",(cycle_floor,))
                db.executemany(
                    "INSERT INTO wallet VALUES(?,?)",
                    [(a, capital if a == "CHF" else 0) for a in ASSETS],
                )
                db.execute("INSERT INTO portfolio VALUES(1,0,?,'',?,'')",(capital,capital))
                db.execute(
                    "INSERT INTO funding VALUES('genesis','CHF',?,?,?)",
                    (capital,capital,stamp(self.clock())),
                )
        self.core_study = CoreStudy(self.db,self.clock)

    @contextmanager
    def _conn(self, write=False):
        with closing(sqlite3.connect(self.db, timeout=12, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise

    def _verify(self):
        if getattr(self,'native_runtime',None) is not None:return self.native_runtime.authority.executor.verify()
        with self._conn() as db:
            if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise RuntimeError("SQLite no íntegro")
            expected = {a: 0 for a in ASSETS}
            for f in db.execute("SELECT asset,units FROM funding"):
                expected[f["asset"]] += f["units"]
            for f in db.execute("SELECT * FROM fills ORDER BY id"):
                sign = 1 if f["side"] == "buy" else -1
                expected[f["asset"]] += sign * f["units"]
                expected["CHF"] -= sign * f["gross"] + f["fee"]
            for f in db.execute("SELECT wallet_asset,side,units,gross,fee FROM market_fills"):
                sign = 1 if f["side"] == "buy" else -1
                expected[f["wallet_asset"]] = expected.get(f["wallet_asset"],0) + sign*f["units"]
                expected["CHF"] -= sign*f["gross"] + f["fee"]
            if expected != dict(db.execute("SELECT asset,units FROM wallet")):
                raise RuntimeError(
                    "Descuadre entre saldos y diario. Ejecución bloqueada."
                )

    def start(self):
        with self._lifecycle:
            if self._worker and self._worker.is_alive():
                return
            lease = exclusive(self.directory / "automatic-authority")
            lease.__enter__()
            try:
                self._verify()
                self._stop.clear()
                if getattr(self,'native_runtime',None) is not None:
                    self.native_runtime.prepare()
                    self._worker=threading.Thread(target=self.native_runtime.run,name="qunbit-native-paper",daemon=True)
                    self._lease=lease
                    self._worker.start()
                    return
                self._scan_inputs.clear()
                self._rotation_until.clear()
                self._advice = (None, 0)
                if hasattr(self.registry,"physical"):self.registry.physical.subscribe(self._qpu_update)
                if hasattr(self.feed, "begin"):
                    self.feed.begin()
                self._adviser = threading.Thread(
                    target=self._analyse, name="qunbit-research", daemon=True
                )
                self._adviser.start()
                self._worker = threading.Thread(
                    target=self._loop, name="qunbit-paper", daemon=True
                )
                self._worker.start()
                self._lease = lease
            except BaseException:
                lease.__exit__(None, None, None)
                raise

    def close(self):
        with self._lifecycle:
            self._stop.set()
            if getattr(self,'native_runtime',None) is not None:
                if self._worker:self._worker.join()
                self._worker=None
                if self._lease:self._lease.__exit__(None,None,None);self._lease=None
                return
            if hasattr(self.registry,"physical"):self.registry.physical.unsubscribe(self._qpu_update)
            self._pending.set()
            if self._worker:
                self._worker.join()
            if self._adviser:
                self._adviser.join()
            if hasattr(self.feed, "close"):
                self.feed.close()
            self._worker = None
            if self._lease:
                self._lease.__exit__(None, None, None)
                self._lease = None

    def _loop(self):
        next_rest = 0
        next_check = 0
        while not self._stop.is_set():
            try:
                sample = None
                clock_only = False
                if hasattr(self.feed, "latest"):
                    changed = self.feed.changed.wait(0.25)
                    if changed:
                        self.feed.changed.clear()
                    if self._qpu_update.is_set():
                        self._qpu_update.clear()
                        changed=True
                    wall = time.monotonic()
                    if not changed and wall < next_check:
                        continue
                    next_check = wall + 1
                    # Read only after observing the notification. The frame that
                    # woke the worker is now eligible for this very evaluation.
                    sample = self.feed.latest()
                    if sample is None:
                        if wall < next_rest:
                            self._stop.wait(0.12)
                            continue
                        next_rest = wall + max(10, self.interval)
                    else:
                        clock_only = not changed
                self._tick(async_advice=True, sample=sample, clock_only=clock_only)
            except Exception as exc:  # noqa: BLE001 - supervise the autonomous worker and persist the incident
                # Keep diagnostics running during an outage. Previously observed books
                # are not offered as current input, and these cycles cannot place trades.
                try:
                    self._record_issue(f"Ciclo suspendido: {type(exc).__name__}: {str(exc)[:120]}")
                    self._diagnose_outage()
                except Exception as diagnostic:  # noqa: BLE001 - supervising a failure must never stop the worker
                    logging.getLogger(__name__).warning("Diagnóstico del motor pendiente (%s)", type(diagnostic).__name__)
            if self._stop.wait(0.12 if hasattr(self.feed, "latest") else self.interval):
                break

    def _analyse(self):
        while not self._stop.is_set():
            if not self._pending.wait(0.5):
                continue
            self._pending.clear()
            if self._stop.is_set():
                break
            try:
                self._refresh_bars()
                state = self._state(history=True)
                if state["cycle"]:
                    self.registry.cycle(state, cycle_id=str(state["cycle"]))
                    self._advice = (
                        state["cycle"],
                        datetime.fromisoformat(state["asof"]).timestamp(),
                    )
            except Exception as exc:  # noqa: BLE001 - an analyst failure invalidates its signal
                self._advice = (None, 0)
                self._record_issue(f"Análisis suspendido: {type(exc).__name__}. Sin señal vigente.")
            self._stop.wait(min(3, self.interval))

    def _record_issue(self, message):
        try:
            with self._conn(True) as db:
                db.execute("UPDATE portfolio SET problem=? WHERE id=1", (message,))
        except sqlite3.Error as exc:
            # Keep a process-level diagnostic until the journal is writable again.
            logging.getLogger(__name__).warning("No se pudo guardar el incidente del motor (%s)", type(exc).__name__)

    def _latched(self, halted):
        if getattr(self,'native_runtime',None) is not None:
            self.native_runtime.authority.executor.set_halted(halted)
            return self.state()
        with self._conn(True) as db:
            db.execute("UPDATE portfolio SET halted=? WHERE id=1", (int(halted),))
        return self.state()

    def _diagnose_outage(self):
        state = self._state()
        state["books"] = {}
        state["history"] = {}
        state["asof"] = stamp(self.clock())
        state["balances"] = [b for b in state["balances"] if b["price_chf"] is not None]
        try:
            self.registry.cycle(state, cycle_id=f"offline-{int(self.clock() // 60)}")
        except Exception as exc:  # noqa: BLE001 - report failure of the independent outage diagnostic
            with self._conn(True) as db:
                db.execute(
                    "UPDATE portfolio SET problem=problem||? WHERE id=1",
                    (f" · Diagnóstico: {type(exc).__name__}",),
                )

    def halt(self):
        return self._latched(True)

    def resume(self):
        self._verify()
        return self._latched(False)

    def step(self):
        """One isolated cycle for verification. The autonomous runner owns the same lease."""
        with exclusive(self.directory / "automatic-authority"):
            self._verify()
            if getattr(self,'native_runtime',None) is not None:
                self.native_runtime.prepare()
                return self.native_runtime.tick()
            return self._tick()

    def _refresh_bars(self):
        if self.autonomous_paper:
            from learning.physical_histograms import schedule
            schedule(self.directory)
        now = self.clock()
        if now < self._bars_due or not hasattr(self.feed, "warmup"):
            return
        self._bars_due = now + 15
        try:
            histories = (
                self.feed.warmup(count=142) if self.autonomous_paper and type(self.feed).warmup is PublicBooks.warmup
                else self.feed.warmup()
            )
            known = self.clock()
            source = getattr(self.feed, "bar_source", self.feed.source)
            with self._conn(True) as db:
                latest = v2_bars.store(db, source, histories, known)
            if latest == int(known // BAR_SECONDS) * BAR_SECONDS:
                self._bars_due = latest + BAR_SECONDS + 1
            elif known%BAR_SECONDS<30:
                self._bars_due=known+3
        except OSError, ValueError, KeyError, IndexError, TypeError:
            return

    def _tick(self, async_advice=False, sample=None, clock_only=False):
        with self._guard:
            start = time.perf_counter()
            if not async_advice:
                self._refresh_bars()
            # Retry a missing diagnostic cycle after a crash. Each agent cycle is idempotent.
            with self._conn() as db:
                last = db.execute(
                    "SELECT id,at FROM cycles ORDER BY id DESC LIMIT 1"
                ).fetchone()
            if last and not async_advice:
                self._evaluate(last["id"])
            signal_cycle, signal_at = (
                self._advice
                if async_advice
                else ((last["id"], last["at"]) if last else (None, 0))
            )
            signals = (
                self.registry.signals(str(signal_cycle))
                if signal_cycle is not None
                else {}
            )
            quantum = self.registry.quantum(str(signal_cycle)) if signal_cycle is not None else {}
            has_committee = hasattr(self.registry,"committees")
            if has_committee and signal_cycle is not None and signal_cycle != self._committee_cycle:
                self._committee_view = self.registry.committees(str(signal_cycle))
                self._committee_cycle = signal_cycle
            committees = self._committee_view if signal_cycle is not None and has_committee else {}
            # Opening risk requires a recent successful fetch of a primary news
            # source. Headline wording is never converted into a trade signal.
            books = self.feed.snapshot() if sample is None else sample
            if set(books) != set(PAIRS) or not all(
                isinstance(b, Book) for b in books.values()
            ):
                raise ValueError("Instantánea de libros incompleta")
            marks = {a: b.mid for a, b in books.items()}
            source = self.feed.source
            with self._conn(True) as db:
                now = self.clock()
                if last and now < last["at"]:
                    raise ValueError("El reloj local retrocedió respecto al último ciclo confirmado")
                news = (
                    self.registry.news(now=now)
                    if hasattr(self.registry, "news")
                    else {}
                )
                if not last or not 0 <= now - signal_at <= MAX_SIGNAL_AGE:
                    signals = {}
                    quantum = {}
                    committees = {}
                previous = db.execute("SELECT max(id) FROM cycles").fetchone()[0] or 0
                if previous != (last["id"] if last else 0):
                    raise RuntimeError("Conflicto de autoridad")
                if last is None and db.execute("SELECT 1 FROM sqlite_master WHERE name='paper_campaign'").fetchone():
                    previous=db.execute("SELECT previous_cycle FROM paper_campaign").fetchone()[0]
                number = previous + 1
                account = dict(
                    db.execute("SELECT * FROM portfolio WHERE id=1").fetchone()
                )
                holdings = dict(db.execute("SELECT asset,units FROM wallet"))
                market_orders.mark_wallet(db, marks)
                equity = self._equity(holdings, marks)
                day = stamp(now)[:10]
                if day != account["day"]:
                    account["day_open"] = equity
                # Sells precede buys so proceeds from all four currencies are available in CHF.
                order = sorted(PAIRS, key=lambda a: (signals.get(a) != "sell", a))
                decisions = {}
                reports = {}
                demand=[]
                inputs = {}
                retries = {}
                bar_source = getattr(self.feed, "bar_source", source)
                full_series = v2_bars.windows(db, bar_source, now, count=142 if self.autonomous_paper else 32)
                histories = {key: values[-32:] for key, values in full_series.items()}
                bad_mark = any(
                    holdings[a] and not b.current(now) for a, b in books.items()
                )
                session = portfolio_risk.current(db, now, equity, account)
                if not bad_mark:
                    session = session.observe(equity, now)
                    session.save(db)
                account["risk_session"] = session
                account["current_core_marks"] = not bad_mark
                v2_liquidity.observe(db, books, now)
                slow = None if self.autonomous_paper else getattr(self, "diversified", None)
                universe = getattr(self,"universe",None)
                self.core_study.observe(db,books,source,universe,now)
                technical_signals = signals
                direction_evidence = {}
                if self.autonomous_paper and signals:
                    signals = dict(signals)
                    for asset in PAIRS:
                        if asset not in signals:
                            continue
                        suggested_side, direction_evidence[asset] = self.hybrid_direction(
                            "kraken:" + PAIRS[asset], full_series[asset], books[asset], now,
                            signals[asset], D(equity)/100, D(holdings["CHF"])/100, D(holdings[asset])/SCALE,
                        )
                        signals[asset] = suggested_side
                    order = sorted(PAIRS, key=lambda a: (signals.get(a) != "sell", a))
                for a in order:
                    intent = signals.get(a, "hold")
                    profile=getattr(self.registry,"quantum_profile",None)
                    verdict = committees.get(a,{}).get(intent,{})
                    committee_gate = (has_committee or profile in (REQUIRED,ASYNC_PAPER)) and intent in ("buy","sell")
                    series = histories[a]
                    cap = buy_cap(quantum, a, now)
                    marked = self._equity(holdings, marks)
                    mandatory=profile==REQUIRED
                    asynchronous=profile==ASYNC_PAPER
                    fingerprint=bar_hash(a,bar_source,series,autonomous=self.autonomous_paper) if mandatory or asynchronous else None
                    real=hardware_permission(quantum,a,now,fingerprint) if fingerprint else False
                    if (asynchronous or mandatory) and not real and verdict and any(c["id"]==7 and c["applied"] for c in verdict["contributors"]):
                        from agents.committee import without_stale_hardware
                        verdict=without_stale_hardware(verdict)
                    committee_factor = verdict.get("factor",0) if committee_gate else None
                    committee_veto = bool(verdict.get("veto",True)) if committee_gate else False
                    if self.autonomous_paper and not real:
                        cap = None
                    elif asynchronous and not real:
                        cap = 12
                    decision_slow = slow
                    if real and asynchronous and slow and intent == "buy":
                        # Both arms use the same published weekly regime, even if the
                        # separate slow worker receives another publication mid-cycle.
                        prior = slow.buy_policy(a,"crypto" if a in ("BTC","ETH") else "fiat",now)
                        decision_slow = SimpleNamespace(buy_policy=lambda *_, prior=prior: prior)
                    regime, cash_budget, weekly_room, basket_room = self._decision_budget(
                        db,decision_slow,a,intent,now,verdict,books[a],marked,holdings,marks)
                    weekly_cap = regime.get("cap_pct") if regime else None
                    crypto_cap = regime.get("crypto_cap_pct") if regime else None
                    if weekly_cap is not None:
                        cap = min(cap if cap is not None else 100, weekly_cap)
                    physical_target=(quantum["assets"][a]["physical_target_pct"] if real else None)
                    gate=physical_target if real else -1 if mandatory else None
                    proposed=quantum.get("assets",{}).get(a,{})
                    local_ceiling=proposed.get("local_buy_target_pct") if proposed.get("proposal_hash")==fingerprint else None
                    settled=asynchronous and bool(db.execute("SELECT 1 FROM automatic_signals WHERE asset=? AND bar_hash=? AND side=?",
                                                                (a,fingerprint,intent)).fetchone())
                    stop_reason = self._preflight_stop(intent,account,bad_mark,marked,holdings["CHF"],
                                                       regime,weekly_room,basket_room)
                    readings = []
                    if asynchronous:
                        opportunity = belenos_decision.opportunity(quantum, a, intent, fingerprint, now)
                        readings = paper_limits.readings(self.directory, opportunity, a, intent, now)
                        if not settled and not stop_reason and not committee_veto and books[a].current(now) and (
                            value(holdings[a],marks[a]) >= MIN_TARGET_CENTS if intent == "sell"
                            else news.get("fresh") and cash_budget >= MIN_TARGET_CENTS
                        ):
                            belenos_decision.offer(self.directory, opportunity, a, intent, now, True)
                    context = (source, books[a], books[a].current(now), intent, cap,
                               gate, settled, tuple((r["provider"],r["job_id"]) for r in readings), proposed.get("physical_state"),committee_factor, committee_veto,
                               (regime["allow"],regime.get("job_id"),regime.get("week_end"),weekly_room,cash_budget) if regime else None,
                               local_ceiling,quantum.get("proposal_batch_hash") if mandatory else None,
                               tuple(series), bar_source, holdings[a], holdings["CHF"], marked,
                               bool(news.get("fresh")), bad_mark, account["halted"],
                               account["peak"], account["day_open"], session.day, session.stopped_at, session.high)
                    retry = self._rotation_until.get(a)
                    if (async_advice and self._scan_inputs.get(a) == context
                            and (retry is None or now < retry)):
                        decisions[a] = "unchanged_book"
                        continue
                    inputs[a] = context
                    scan_args = dict(
                        now=now,
                        signal=intent,
                        cash_chf=str(D(cash_budget) / 100),
                        equity_chf=str(D(marked) / 100),
                        held_units=str(D(holdings[a]) / SCALE),
                        can_buy=bool(news.get("fresh")) and (not regime or regime["allow"])
                        and not bad_mark
                        and not account["halted"],
                        max_buy_target_pct=cap,
                        tactical_buy_target_pct=weekly_cap if regime and regime.get("budget_mode") else None,
                        cost_guard=getattr(self, "cost_guard", False),
                        confirm_signal_cost=bool(intent == "buy" and regime and regime.get("budget_mode")),
                        cost_reserve=entry_reserve({"venue":"kraken","base":a,"quote":"CHF"})
                            if getattr(self,"reserve_entry_fees",False) and intent=="buy" else None,
                        **({"committee_factor":committee_factor,"committee_veto":committee_veto}
                           if committee_gate else {}),
                        **({"physical_target_pct":gate} if gate is not None else {}),
                        **({"proposal_cap_pct":local_ceiling} if mandatory and local_ceiling is not None else {}),
                    )
                    allocation = None
                    if self.autonomous_paper:
                        allocation, fraction = self.hybrid_proposal(
                            "kraken:" + PAIRS[a], full_series[a], books[a], now, intent, verdict, D(marked) / 100,
                            D(holdings["CHF"]) / 100, D(holdings[a]) / SCALE,
                        )
                        if intent == "hold" and a in direction_evidence:
                            allocation = direction_evidence[a]
                        scan_args.update(autonomous=True, allocation_fraction=fraction)
                    prices = [bar[1] for bar in series]
                    found = scan(a,prices,books[a],**scan_args)
                    baseline_choice = found["selected"]
                    if readings:
                        def admissible(order):
                            admitted = self._consider(db,a,intent,number,now,books[a],holdings,marks,account,
                                order["target_fraction"],dry_run=True,cash_budget=cash_budget,weekly_cap=weekly_cap,
                                crypto_cap=crypto_cap)
                            return order["quantity"] if admitted == "eligible" else "0"
                        found, readings = paper_limits.compare(readings,intent,found,
                            lambda target: scan(a,prices,books[a],**scan_args,provider_target_pct=target),admissible)
                        found["provider_measurements"] = readings
                        for receipt in readings:
                            if receipt["provider"] == paper_limits.QUANDELA:
                                found["belenos"] = receipt
                    quorum = paper_limits.quorum(readings,real) if paper_limits.strict(self) else None
                    if quorum:
                        found["provider_quorum"] = quorum
                    if allocation is not None:
                        found["hybrid_allocation"] = dict(allocation, technical_signal=technical_signals.get(a), side=intent)
                    found["quantum_buy_cap_pct"] = cap
                    if regime:
                        found["weekly_policy"] = regime
                        if regime.get("budget_mode"):
                            found["weekly_available_chf"] = cash_budget / 100
                            found["weekly_min_gap_chf"] = MIN_TARGET_CENTS / 100
                        if basket_room is not None:
                            found["weekly_crypto_headroom_chf"] = basket_room / 100
                    if asynchronous:
                        found["quantum_status"]="dictamen_fisico" if real else "sin_dictamen_qpu"
                        found["quantum_reason"]=proposed.get("physical_reason") or proposed.get("physical_state")
                    if committee_gate:
                        found["committee"] = dict(signal_cycle=signal_cycle,side=intent,factor=committee_factor,veto=committee_veto)
                        if real and proposed.get("physical_job_id"):
                            found["committee_hardware"] = dict(provider="IBM Quantum", backend=quantum.get("hardware", {}).get("backend"),
                                                               job_id=proposed["physical_job_id"], target_pct=physical_target)
                        if verdict is not committees.get(a,{}).get(intent):
                            found["committee_effective"]=verdict
                    found["history"] = {
                        "interval_s": BAR_SECONDS,
                        "source": bar_source,
                        "bars": len(series),
                        "first_close_at": stamp(series[0][0]) if series else None,
                        "last_close_at": stamp(series[-1][0]) if series else None,
                        "latest_received_at": stamp(max(bar[2] for bar in series))
                        if series
                        else None,
                    }
                    reports[a] = found
                    prospect=found.get("hardware_candidate")
                    if (asynchronous and not real and not settled and baseline_choice and
                            proposed.get("physical_state")!="inconcluso" and proposed.get("proposal_hash")==fingerprint):
                        choice=baseline_choice
                        prospect=dict(target_fraction=choice["target_fraction"],edge=choice.get("adjusted_edge_pct",abs(choice["edge_pct"]))/100,cost=choice["roundtrip_cost_pct"]/100)
                        found["hardware_candidate"]=prospect
                    if prospect and (not bad_mark or intent == "sell") and not account["halted"] and proposed.get("physical_state")!="inconcluso":
                        check=self._consider(db,a,intent,number,now,books[a],holdings,marks,account,
                                             prospect["target_fraction"],dry_run=True,
                                             cash_budget=cash_budget,weekly_cap=weekly_cap,crypto_cap=crypto_cap)
                        found["hardware_candidate"]["preflight"]=check
                        if check=="eligible":
                            demand.append((quantum["proposal_batch_hash"],a,intent,prospect["edge"],prospect["cost"]))
                            if asynchronous and not settled:
                                belenos_decision.offer(self.directory, opportunity, a, intent, now, False,
                                                       prospect["edge"],prospect["cost"])
                    pair = None
                    if (asynchronous and real and intent in ("buy","sell") and proposed.get("physical_job_id")
                            and proposed.get("physical_backend")
                            and self.core_study.due(db,proposed["physical_job_id"],a,intent,now)):
                        try:
                            pair = self._classical_control(db,a,intent,number,now,prices,books[a],holdings,marks,
                                marked,account,bad_mark,settled,decision_slow,verdict,
                                {**scan_args,"provider_target_pct":paper_limits.bound(readings,intent)},news)
                        except (ValueError,TypeError,KeyError,ArithmeticError,sqlite3.Error) as err:
                            self.core_study.forward.failed(err,now)
                            pair = dict(quantity_without_qpu=None,control_reason=type(err).__name__)
                        pair.update(signal_cycle=signal_cycle,signal_at=stamp(signal_at),decision_at=stamp(now),
                                    cash_before_cents=holdings["CHF"],asset_before_units=holdings[a],
                                    equity_before_cents=marked)
                    if stop_reason:
                        decisions[a] = stop_reason
                    elif asynchronous and not real and self.registry.physical.accepted_job(a,fingerprint,now):
                        decisions[a]="actualizando_dictamen"
                    elif committee_veto or committee_factor == 0:
                        decisions[a] = "committee_veto"
                    elif settled:
                        decisions[a]="senal_ya_ejecutada"
                    elif (quorum and quorum["missing"] and found["selected"] is not None
                          and intent in ("buy","sell") and (intent != "buy" or news.get("fresh"))):
                        decisions[a]="esperando_cuatro_qpu"
                    elif intent=="buy" and real and physical_target==0:
                        decisions[a]="qpu_objetivo_cero"
                    elif mandatory and not real and proposed.get("physical_state")=="inconcluso":
                        decisions[a]="qpu_inconclusa"
                    elif mandatory and not real:
                        decisions[a] = "esperando_qpu"
                    elif intent == "buy" and not news.get("fresh"):
                        decisions[a] = "news_feed_unavailable"
                    elif found["selected"] is None:
                        decisions[a] = (
                            "hold" if intent == "hold" else "no_eligible_candidate"
                        )
                    else:
                        decisions[a] = self._consider(
                            db,
                            a,
                            intent,
                            number,
                            now,
                            books[a],
                            holdings,
                            marks,
                            account,
                            found["selected"]["target_fraction"],
                            cash_budget=cash_budget,
                            weekly_cap=weekly_cap,
                            crypto_cap=crypto_cap,
                            review_fingerprint=fingerprint or bar_hash(a,bar_source,series,autonomous=self.autonomous_paper),
                            review_expires=signal_at+MAX_SIGNAL_AGE,
                            source_committee=verdict, signal_cycle=signal_cycle,
                            final_readings=list(readings or [])+([{"provider":"IBM Quantum","job_id":proposed["physical_job_id"],"target_pct":physical_target,"expires":proposed.get("physical_expires_at")}]
                                if real and proposed.get("physical_job_id") else []),
                        )
                        if decisions[a]=="filled" and asynchronous:
                            db.execute("INSERT INTO automatic_signals VALUES(?,?,?,?)",(a,fingerprint,intent,number))
                    if pair is not None:
                        self.core_study.record(db,number,a,intent,proposed,fingerprint,now,books[a],source,
                                               universe,pair,decisions[a])
                    if readings:
                        fill = db.execute("SELECT id,units FROM fills WHERE cycle=? AND asset=? AND side=?",
                                          (number,a,intent)).fetchone() if decisions[a]=="filled" else None
                        actual = str(D(fill["units"])/SCALE) if fill else "0"
                        if not fill and (stop_reason or committee_veto or not committee_factor or settled
                                        or decisions[a] != "no_eligible_candidate"):
                            actual = None
                        for receipt in readings:
                            paper_limits.record(db,receipt,now,actual,str(fill["id"]) if fill else None)
                    retries[a] = None
                    if allocation and allocation.get("target_fraction") is None and intent in ("buy", "sell"):
                        retries[a] = now + 5
                    if decisions[a]=="propuesta_requiere_nueva_revision":
                        retry_at=self.clock()+2
                        if retry_at < signal_at+MAX_SIGNAL_AGE and books[a].current(retry_at):
                            retries[a]=retry_at
                    if decisions[a] == "rotation_limit":
                        last_fill = db.execute("SELECT at FROM fills WHERE asset=? ORDER BY id DESC LIMIT 1", (a,)).fetchone()
                        retries[a] = last_fill["at"] + 15
                if clock_only and not reports:
                    # A timer alone is neither a market event nor a counted
                    # evaluation. Research can still check for a closed OHLC bar.
                    self._pending.set()
                    return
                equity = self._equity(holdings, marks)
                if not bad_mark:
                    account["risk_session"].observe(equity, now).save(db)
                db.executemany(
                    "UPDATE wallet SET units=? WHERE asset=?",
                    [(u, a) for a, u in holdings.items()],
                )
                db.execute(
                    "INSERT INTO cycles VALUES(?,?,?,?,?,?,?)",
                    (
                        number,
                        now,
                        source,
                        canon({a: b.record() for a, b in books.items()}),
                        equity,
                        canon(decisions),
                        (time.perf_counter() - start) * 1000,
                    ),
                )
                news_evidence = {
                    k: news.get(k)
                    for k in (
                        "fresh",
                        "received_at",
                        "source",
                        "source_url",
                        "status",
                        "age_s",
                        "max_age_s",
                    )
                }
                if news.get("items"):
                    news_evidence["latest_published"] = news["items"][0].get(
                        "published_at"
                    )
                if quantum:
                    db.execute("INSERT OR IGNORE INTO quantum_reports VALUES(?,?)",
                               (signal_cycle, canon(quantum)))
                if committees and not db.execute("SELECT 1 FROM committee_reports WHERE signal_cycle=?",(signal_cycle,)).fetchone():
                    db.execute("INSERT INTO committee_reports VALUES(?,?)",(signal_cycle,canon(committees)))
                db.execute(
                    "INSERT INTO advice_used(cycle,signal_cycle,signals,news,quantum_cycle) VALUES(?,?,?,?,?)",
                    (number, signal_cycle, canon(signals), canon(news_evidence), signal_cycle if quantum else None),
                )
                candidates = sum(x["candidates"] for x in reports.values())
                feasible = sum(x["unique_feasible"] for x in reports.values())
                db.execute(
                    "INSERT INTO scans VALUES(?,?,?,?,?)",
                    (number, now, candidates, feasible, canon(reports)),
                )
                v2_history.record(
                    db,
                    now,
                    source,
                    candidates,
                    feasible,
                    sum(
                        v == "filled" and signals.get(a) == "buy"
                        for a, v in decisions.items()
                    ),
                    sum(
                        v == "filled" and signals.get(a) == "sell"
                        for a, v in decisions.items()
                    ),
                    equity,
                )
                if "filled" not in decisions.values():
                    db.execute("INSERT INTO detail_expiry VALUES(?,?)", (number, now))
                if number % 128 == 0:
                    v2_history.compact(db, now, number)
                db.execute(
                    "UPDATE portfolio SET peak=?,day=?,day_open=?,problem='' WHERE id=1",
                    (
                        account["peak"] if bad_mark else max(account["peak"], equity),
                        account["day"] if bad_mark else day,
                        account["day_open"]
                        if not bad_mark
                        else db.execute(
                            "SELECT day_open FROM portfolio WHERE id=1"
                        ).fetchone()[0],
                    ),
                )
                at_commit = self.clock()
                increasing = any(decisions[a] == "filled" and signals.get(a) == "buy" for a in PAIRS)
                used_books = [
                    books[a]
                    for a in PAIRS
                    if decisions[a] == "filled" or (increasing and holdings[a] > 0)
                ]
                if "filled" in decisions.values() and (
                    at_commit < now or any(not b.current(at_commit) for b in used_books)
                ):
                    raise ValueError(
                        "Cotización caducada durante el commit. Transacción revertida."
                    )
                for a in PAIRS:
                    profile=getattr(self.registry,"quantum_profile",None)
                    used = reports.get(a,{}).get("provider_measurements",())
                    if decisions[a]=="filled" and paper_limits.strict(self) and paper_limits.quorum(
                            used,hardware_permission(quantum,a,at_commit,bar_hash(a,bar_source,histories[a],autonomous=self.autonomous_paper)))["missing"]:
                        raise ValueError("Falta un dictamen físico obligatorio para confirmar la orden paper.")
                    if decisions[a]=="filled" and any(at_commit >= r["expires"] for r in used):
                        raise ValueError("Caducó una medición física antes de confirmar la orden paper.")
                    if decisions[a] == "filled" and signals.get(a) == "buy" and slow:
                        vote = reports[a].get("committee_effective") or committees.get(a, {}).get("buy", {})
                        current_weekly = weekly_budget.effective(db, slow, a, "crypto" if a in ("BTC", "ETH") else "fiat",
                                                                at_commit, vote, "core/" + a, book=books[a],
                                                                market={"venue":"kraken","base":a,"quote":"CHF"})
                        if not current_weekly["allow"] or current_weekly != reports[a]["weekly_policy"]:
                            raise ValueError("Cambió la política semanal durante el commit. Se reevaluará la compra.")
                    using_hardware=profile==REQUIRED or (profile==ASYNC_PAPER and reports.get(a,{}).get("quantum_status")=="dictamen_fisico")
                    if (decisions[a]=="filled" and profile==ASYNC_PAPER and not using_hardware and
                            self.registry.physical.accepted_job(a,bar_hash(a,bar_source,histories[a],autonomous=self.autonomous_paper),at_commit)):
                        self._qpu_update.set()
                        raise ValueError("Llegó un dictamen físico durante el commit. Se reevaluará la señal.")
                    if decisions[a]=="filled" and profile==ASYNC_PAPER and not 0<=at_commit-signal_at<=MAX_SIGNAL_AGE:
                        raise ValueError("Caducó la evaluación del comité durante el commit")
                    if decisions[a]=="filled" and using_hardware and (
                        not hardware_permission(quantum,a,at_commit,bar_hash(a,bar_source,histories[a],autonomous=self.autonomous_paper))
                        or not 0 <= at_commit-signal_at <= MAX_SIGNAL_AGE
                    ):
                        raise ValueError("El dictamen de la QPU física caducó durante el commit")
                    if decisions[a] == "filled" and signals.get(a) == "buy" and (
                        at_commit - signal_at > MAX_SIGNAL_AGE or
                        (not self.autonomous_paper or using_hardware) and reports[a]["selected"]["target_pct"] > (12 if profile==ASYNC_PAPER and not using_hardware else buy_cap(quantum, a, at_commit))
                    ):
                        raise ValueError("El dictamen de exposición caducó durante el commit")
                if any(
                    decisions[a] == "filled" and signals.get(a) == "buy" for a in PAIRS
                ) and news.get("received_at"):
                    age = (
                        at_commit
                        - datetime.fromisoformat(news["received_at"]).timestamp()
                    )
                    if not 0 <= age < news["max_age_s"]:
                        raise ValueError("El boletín caducó durante el commit")
            # A rolled back transaction cannot suppress its next eligible retry.
            self._scan_inputs.update(inputs)
            self._rotation_until.update(retries)
            for candidate in demand:
                self.registry.physical.request(*candidate)
            if async_advice:
                self._pending.set()
                return
            self._evaluate(number)
            return self.state()

    @staticmethod
    def _equity(holdings, marks):
        return holdings["CHF"] + sum(value(units, marks[a]) for a, units in holdings.items() if a!="CHF" and units)

    @staticmethod
    def _asset_exposure(db, asset, holdings, marks):
        related = db.execute(
            "SELECT wallet_asset FROM market_instruments WHERE label=? AND wallet_asset<>?", (asset, asset)
        )
        return value(holdings[asset], marks[asset]) + sum(
            value(holdings[key], marks[key]) for (key,) in related if holdings.get(key, 0)
        )

    def hybrid_direction(self, symbol, bars, book, now, technical_side, equity, cash, held, *, legs=1):
        """Use the forecast target before asking the committee about a particular side."""
        probe = dict(source="technical_side", confidence=None, as_of=now, rule="forecast_target_vs_position")
        if type(technical_side) is not str or technical_side not in ("buy", "sell", "hold"):
            return "hold", dict(target_fraction=None, reason="invalid_technical_signal",
                                technical_probe=dict(probe, label="invalid"))
        evidence, _ = self.hybrid_proposal(symbol, bars, book, now, technical_side, {}, equity, cash, held,
                                           legs=legs, probe_only=True)
        evidence = dict(evidence, technical_probe=dict(probe, label=technical_side))
        target = evidence.get("target_fraction")
        if target is None:
            return "hold", evidence
        current = D(str(held)) * book.mid
        desired = D(str(target)) * D(str(equity))
        return ("buy" if desired > current else "sell" if desired < current else "hold"), evidence

    def hybrid_proposal(self, symbol, bars, book, now, side, verdict, equity_chf, cash_chf, held_units, *, legs=1, probe_only=False):
        """One proposal on time-stamped native returns and the current CHF balance sheet."""
        from paper_trading.hybrid_allocation import propose
        from paper_trading.v2_sizing import FEE

        equity = D(str(equity_chf))
        if equity <= 0 or (side not in ("buy", "sell") and not (probe_only is True and side == "hold")):
            return {"target_fraction": None, "reason": "sin_capital_o_senal", "method": None}, 0.0
        weight = float(D(str(held_units)) * book.mid / equity)
        closes = [(float(end), float(price)) for end, price, known in bars if end <= now and known <= now]
        evidence = propose(
            symbol=symbol, closes=closes, as_of=now, position_fraction=weight,
            cash_fraction=float(D(str(cash_chf)) / equity),
            spread_fraction=float((book.ask - book.bid) / book.mid),
            fee_fraction=float(FEE) * legs, committee=verdict, side=side,
            arbiter_path=self.directory / "forward-model-comparison.sqlite3",
            capture_quote={
                "equity": float(equity), "source": symbol,
                "book": {"bid": float(book.bid), "ask": float(book.ask), "bid_size": float(book.bid_size),
                         "ask_size": float(book.ask_size), "bid_at": book.bid_at, "ask_at": book.ask_at,
                         "observed_at": now},
            } if self.autonomous_paper and book.current(now) else None,
        )
        evidence = {
            **evidence, "observation_count": len(closes),
            "source_at": closes[-1][0] if closes else None,
            "spread_fraction": float((book.ask - book.bid) / book.mid),
            "fee_fraction": float(FEE) * legs,
            "estimated_one_way_cost": float(FEE)*legs + float((book.ask - book.bid) / (2*book.mid)),
        }
        target = evidence.get("target_fraction")
        if target is None:
            return evidence, 0.0
        if not 0 <= target <= 1:
            raise ValueError("Objetivo híbrido fuera del intervalo de la cartera")
        if probe_only:
            return evidence, 0.0
        fraction = float(target) if side == "buy" else max(0.0, weight - float(target))
        return evidence, min(1.0, fraction)

    def _decision_budget(self, db, slow, asset, side, now, verdict, book, equity, holdings, marks):
        cash = holdings["CHF"]
        if side != "buy" or self.autonomous_paper:
            return None,cash,None,None
        cash = portfolio_risk.spendable_cash(equity,cash)
        regime = weekly_budget.effective(db,slow,asset,"crypto" if asset in ("BTC","ETH") else "fiat",
                    now,verdict,"core/"+asset,book=book,market={"venue":"kraken","base":asset,"quote":"CHF"}) if slow else None
        asset_room = basket_room = None
        if regime and regime.get("cap_pct") is not None:
            maximum = int(D(equity)*D(str(regime["cap_pct"]))/100)
            asset_room = max(0,maximum - self._asset_exposure(db,asset,holdings,marks))
            cash = min(cash,asset_room)
        if regime and regime.get("crypto_cap_pct") is not None:
            maximum = int(D(equity)*D(str(regime["crypto_cap_pct"]))/100)
            basket_room = max(0,maximum - portfolio_risk.directional_crypto(db,holdings,marks))
            cash = min(cash,basket_room)
        return regime,cash,asset_room,basket_room

    def _preflight_stop(self,side,account,bad_mark,equity,cash,regime,asset_room,basket_room):
        if bad_mark and side!="sell":
            return "stale_portfolio_valuation"
        if account["halted"]:
            return "emergency_stop"
        if regime and (not regime["allow"] or asset_room == 0 or basket_room == 0):
            return "weekly_regime_protection"
        if side == "buy":
            if reason := loss_limit(equity,account["peak"],account["day_open"],policy=recovery_policy(self.directory) if self.autonomous_paper else None):
                return reason
            if account["risk_session"].stopped_at is not None:
                return "session_loss_stop"
            if self.autonomous_paper:
                # Preserve autonomous capital allocation without defeating hard stops.
                return "insufficient_cash" if cash <= 0 else None
            if portfolio_risk.spendable_cash(equity,cash) == 0:
                return "portfolio_exposure_limit"
        return None

    def _classical_control(self,db,asset,side,cycle,now,prices,book,holdings,marks,equity,account,
                           bad_mark,settled,slow,verdict,scan_args,news):
        from agents.committee import without_stale_hardware
        independent = without_stale_hardware(verdict)
        regime,cash,asset_room,basket_room = self._decision_budget(
            db,slow,asset,side,now,independent,book,equity,holdings,marks)
        reason = self._preflight_stop(side,account,bad_mark,equity,holdings["CHF"],regime,asset_room,basket_room)
        if not reason and (independent.get("veto",True) or not independent.get("factor")):
            reason = "committee_veto"
        if not reason and settled:
            reason = "senal_ya_ejecutada"
        if not reason and side=="buy" and not news.get("fresh"):
            reason = "news_feed_unavailable"
        limit = regime.get("cap_pct") if regime else None
        basket = regime.get("crypto_cap_pct") if regime else None
        quantity = "0"
        if not reason:
            tactical = bool(regime and regime.get("budget_mode"))
            options = {**scan_args,"cash_chf":str(D(cash)/100),"physical_target_pct":None,
                       "max_buy_target_pct":None if self.autonomous_paper else min(12,limit) if limit is not None else 12,
                       "tactical_buy_target_pct":limit if tactical else None,"confirm_signal_cost":side=="buy" and tactical,
                       "can_buy":bool(news.get("fresh")) and not bad_mark and not account["halted"] and (not regime or regime["allow"]),
                       "committee_factor":independent["factor"],"committee_veto":False}
            control = scan(asset,prices,book,**options)["selected"]
            reason = "no_eligible_candidate"
            if control:
                reason = self._consider(db,asset,side,cycle,now,book,holdings,marks,account,
                                        control["target_fraction"],dry_run=True,cash_budget=cash,weekly_cap=limit,crypto_cap=basket)
                if reason=="eligible":
                    quantity = control["quantity"]
        return dict(quantity_without_qpu=quantity,control_reason=reason,control_factor=independent.get("factor"),
                    control_weekly=regime,control_cash_budget_cents=cash)

    def _consider(
        self,
        db,
        asset,
        signal,
        cycle,
        now,
        book,
        holdings,
        marks,
        account,
        target_fraction,
        *, dry_run=False, cash_budget=None, weekly_cap=None, crypto_cap=None, final_readings=(), review_fingerprint=None, review_expires=None, source_committee=None, signal_cycle=None,
    ):
        if signal not in ("buy", "sell"):
            return "hold"
        equity = self._equity(holdings, marks)
        holding = holdings[asset]
        limits=None
        if signal=="buy":
            recovery=recovery_cash_cap(equity,account["peak"],recovery_policy(self.directory) if self.autonomous_paper else None)
            if recovery is not None:
                cash_budget=min(holdings["CHF"] if cash_budget is None else cash_budget,recovery)
            limits=campaign_limits.allowance(campaign_limits.snapshot(db,holdings,marks,equity),asset,"kraken")
            if limits:
                cash_budget=min(holdings["CHF"] if cash_budget is None else cash_budget,limits["permitted_cents"])
        plan = size_order(
            book,
            signal,
            target_fraction,
            cash=cash_budget if cash_budget is not None else (
                portfolio_risk.spendable_cash(equity, holdings["CHF"], autonomous=self.autonomous_paper) if signal == "buy" else holdings["CHF"]
            ),
            equity=equity,
            held=holding,
            require_exit_depth=getattr(self, "cost_guard", False),
            autonomous=self.autonomous_paper,
        )
        if plan.reason:
            return plan.reason
        qty, price, gross, fee = plan.qty, plan.price, plan.gross, plan.fee
        if limits:
            limits["order_cost_cents"]=gross+fee
            if gross+fee>limits["permitted_cents"]:
                return "campaign_concentration"
        side_mark = (
            (book.ask, book.ask_size, book.ask_at)
            if signal == "buy"
            else (book.bid, book.bid_size, book.bid_at)
        )
        key = hashlib.sha256(canon([signal, *map(str, side_mark)]).encode()).hexdigest()
        if db.execute(
            "SELECT 1 FROM fills WHERE asset=? AND book_key=?", (asset, key)
        ).fetchone():
            return "depth_already_used"
        # A BBO message may merely repeat the executable side because the other
        # side moved. Ignore repeated displayed liquidity at the same touch.
        prior = db.execute(
            "SELECT side,at FROM fills WHERE asset=? ORDER BY id DESC LIMIT 1",
            (asset,),
        ).fetchone()
        if not self.autonomous_paper and prior and prior["side"] != signal and now - prior["at"] < 15:
            return "rotation_limit"
        depth_route = {"market_key":"kraken:" + PAIRS[asset], "native_depth":book.record()}
        try:
            market_orders.remaining_levels(db, depth_route, signal, qty, persist_observations=not dry_run)
        except Denied:
            return "waiting_new_liquidity"
        if signal == "buy" and getattr(self, "cost_guard", False):
            try:
                market_orders.remaining_levels(db, depth_route, "sell", holding + qty, persist_observations=False)
            except Denied:
                return "exit_depth"
        sign = 1 if signal == "buy" else -1
        future = dict(holdings)
        future["CHF"] -= sign * gross + fee
        future[asset] += sign * qty
        projected = self._equity(future, marks)
        exposure = self._asset_exposure(db, asset, future, marks)
        session = account.get("risk_session") or portfolio_risk.current(db, now, equity, account)
        block = veto(
            book=book,
            now=now,
            side=signal,
            quantity=qty,
            held=holding,
            gross=gross,
            fee=fee,
            cash=holdings["CHF"],
            equity=equity,
            projected=projected,
            peak=account["peak"],
            day_open=account["day_open"],
            exposure=exposure,
            halted=account["halted"],
            autonomous=self.autonomous_paper,
            policy=recovery_policy(self.directory) if self.autonomous_paper else None,
        )
        if block:
            return block
        if signal == "buy" and weekly_cap is not None and 100 * exposure > D(projected) * D(str(weekly_cap)):
            return "weekly_regime_protection"
        if signal == "buy" and crypto_cap is not None:
            basket = portfolio_risk.directional_crypto(db, future, marks)
            if 100 * basket > D(projected) * D(str(crypto_cap)):
                return "weekly_regime_protection"
        global_block = session.gate(signal, projected, future["CHF"], autonomous=self.autonomous_paper)
        if global_block:
            return global_block
        if dry_run:return "eligible"
        proof={}
        if self.autonomous_paper:
            from learning.qwen_rules import final_decision,record_decision
            decision=final_decision("kraken:"+PAIRS[asset],signal,now,str(D(qty)/SCALE),final_readings,eligible_scope=False)
            decision["evidence"]=dict(route="core",book=book.record(),target_fraction=str(target_fraction),
                                      price=str(price),gross_chf_cents=gross,fee_chf_cents=fee)
            if limits:decision["evidence"]["campaign_limits"]=limits
            ledger_id=f"core/{asset}/{cycle}/{signal}"
            from backend.qwen_peer import pretrade_enabled, source_roles, await_pretrade
            if decision["action"] == "pass" and pretrade_enabled(self.directory):
                decision["evidence"].update(bar_hash=review_fingerprint,context_id=review_fingerprint,
                    source_roles=source_roles(source_committee),signal_cycle=signal_cycle,base=asset,expires=review_expires)
                decision=await_pretrade(self.directory,ledger_id+"/proposal",decision,self.clock)
                if decision["action"] != "pass":
                    if (decision.get("pretrade_consensus") or {}).get("status")=="expired":
                        return "propuesta_requiere_nueva_revision"
                    return "abstencion_control_paper"
                at_commit=self.clock()
                if not (book.current(at_commit) and (review_expires is None or at_commit < review_expires)
                        and qwen_execution.current(decision,"kraken:"+PAIRS[asset],signal,str(D(qty)/SCALE),
                                                   gross,fee,at_commit)):
                    return "propuesta_requiere_nueva_revision"
                proof=decision["pretrade_consensus"]
                if not qwen_execution.journal_matches(self.directory,proof["request_id"],decision):
                    return "autorizacion_no_verificada"
                at_commit=self.clock()
                if not (book.current(at_commit) and at_commit < proof["expires"]
                        and (review_expires is None or at_commit < review_expires)):
                    return "propuesta_requiere_nueva_revision"
                # Activity joins by the fill timestamp. Keep the original proposal time separately.
                now=at_commit
                decision=dict(decision,proposed_at=decision["at"],at=now)
            elif decision["action"] != "pass" and pretrade_enabled(self.directory):
                from backend.qwen_peer import previous_veto
                decision=previous_veto(ledger_id,decision)
            record_decision(self.directory,ledger_id,decision)
            if decision["action"] != "pass":
                return "abstencion_control_paper"
        from paper_trading.order_contract import commit_error
        commit_at=self.clock()
        error=commit_error(book,commit_at,signal_expires=review_expires,grant_issued=proof.get("finished"),grant_expires=proof.get("expires"))
        if error=="stale_quote":
            raise ValueError("La cotización venció dentro de la transacción paper")
        if error:
            return "propuesta_requiere_nueva_revision"
        now=commit_at
        db.execute(
            "INSERT INTO fills(cycle,asset,side,units,price,gross,fee,at,book_key) VALUES(?,?,?,?,?,?,?,?,?)",
            (cycle, asset, signal, qty, str(price), gross, fee, now, key),
        )
        weekly_budget.record_fill(db, asset=asset, route="core/" + asset, side=signal, prior_units=holding,
                                  units=qty, gross=gross, fee=fee, now=now,
                                  market={"venue":"kraken","base":asset,"quote":"CHF"})
        v2_liquidity.spend(db, asset, signal, side_mark[0], now)
        holdings.update(future)
        if account.get("current_core_marks", True):
            account["risk_session"] = session.observe(projected, now)
            account["risk_session"].save(db)
        return "filled"

    def _evaluate(self, number):
        # Recover an interrupted handoff without duplicating a paper transaction.
        state = self._state(history=True)
        if state["cycle"] != number:
            raise RuntimeError("Ciclo de agentes fuera de secuencia")
        self.registry.cycle(state, cycle_id=str(number))

    def _native_orders(self, db, limit, *, oldest_first=False):
        direction = "ASC" if oldest_first else "DESC"
        for row in db.execute(
            """SELECT f.*,c.books,c.source,u.signal_cycle,q.payload AS quantum,
            json_extract(m.payload,'$.'||f.asset||'.'||f.side) AS committee,
            json_extract(s.report,'$.'||f.asset||'.selected') AS selected,
            json_extract(s.report,'$.'||f.asset||'.hybrid_allocation') AS hybrid_allocation,
            json_extract(s.report,'$.'||f.asset||'.quantum_status') AS qstatus,
            json_extract(s.report,'$.'||f.asset||'.committee_effective') AS effective,
            json_extract(s.report,'$.'||f.asset||'.belenos') AS photonic,
            json_extract(s.report,'$.'||f.asset||'.provider_measurements') AS additional,
            json_extract(s.report,'$.'||f.asset||'.weekly_policy') AS budget FROM fills f
            JOIN cycles c ON c.id=f.cycle LEFT JOIN advice_used u ON u.cycle=c.id
            LEFT JOIN committee_reports m ON m.signal_cycle=u.signal_cycle LEFT JOIN scans s ON s.cycle=c.id
            LEFT JOIN quantum_reports q ON q.signal_cycle=u.quantum_cycle ORDER BY f.at """
            + direction
            + ", f.id "
            + direction
            + " LIMIT ?",
            (limit,),
        ):
            book = json.loads(row["books"])[row["asset"]]
            bid, ask = D(book["bid"]), D(book["ask"])
            units = D(row["units"]) / SCALE
            q_data = json.loads(row["quantum"]) if row["quantum"] else {}
            q_asset = q_data.get("assets", {}).get(row["asset"], {})
            hard = q_data.get("hardware", {})
            photonic = json.loads(row["photonic"]) if row["photonic"] else None
            additional = json.loads(row["additional"] or "[]")
            measured = (
                q_asset.get("exposure_source") == "qpu"
                and row["qstatus"] != "sin_dictamen_qpu"
            )
            job_id = backend = input_hash = None
            if measured:
                job_id = q_asset.get("physical_job_id", hard.get("job_id"))
                backend = q_asset.get("physical_backend", hard.get("backend"))
                input_hash = q_asset.get("input_hash")
            elif additional:
                sample = additional[0]
                job_id, backend, input_hash = sample["job_id"], sample["backend"], sample["input_hash"]
            elif photonic:
                job_id, backend, input_hash = photonic["job_id"], "qpu:belenos", photonic["input_hash"]
            raw_committee = row["effective"] or row["committee"]
            committee = json.loads(raw_committee) if raw_committee else None
            if committee is not None:
                selected = json.loads(row["selected"] or "{}")
                committee = {
                    **committee,
                    **({"weekly_policy": json.loads(row["budget"])} if row["budget"] else {}),
                    "signal_cycle": row["signal_cycle"],
                    "raw_target_pct": selected.get("raw_target_pct"),
                    "target_pct_after_committee": selected.get(
                        "target_pct_after_committee"
                    ),
                }
            touch = ask if row["side"] == "buy" else bid
            yield {
                "id": str(row["id"]),
                **({"hybrid_allocation": json.loads(row["hybrid_allocation"])} if row["hybrid_allocation"] else {}),
                "cycle": row["cycle"],
                "side": row["side"],
                "asset": row["asset"],
                "quantity": str(D(row["units"]) / SCALE),
                "price_chf": float(row["price"]),
                "origin": "automatic",
                "gross_chf": row["gross"] / 100,
                "fee_chf": row["fee"] / 100,
                "at": stamp(row["at"]),
                "source": row["source"],
                "execution": "simulada",
                "status": "filled",
                "signal_cycle": row["signal_cycle"],
                "committee": committee,
                "quantum_buy_cap_pct": buy_cap(q_data, row["asset"], row["at"])
                if row["quantum"] and row["qstatus"] != "sin_dictamen_qpu"
                else None,
                **({"belenos": photonic} if photonic else {}),
                "provider_measurements": additional,
                "quantum_source": "qpu" if additional or photonic else "comite"
                if row["qstatus"] == "sin_dictamen_qpu"
                else q_asset.get("exposure_source"),
                "quantum_status": "dictamen_fisico" if additional or photonic else row["qstatus"]
                or (
                    "dictamen_fisico"
                    if q_asset.get("exposure_source") == "qpu"
                    else "sin_dictamen_qpu"
                ),
                "quantum_job_id": job_id,
                "quantum_backend": backend,
                "quantum_input_hash": input_hash,
                "bid": float(bid),
                "ask": float(ask),
                "bid_at": stamp(book["bid_at"]),
                "ask_at": stamp(book["ask_at"]),
                "received_at": stamp(book["received_at"])
                if book.get("received_at") is not None
                else None,
                "spread_chf": float(units * (ask - bid) / 2),
                "slippage_chf": float(units * abs(D(row["price"]) - touch)),
            }

    def _iter_orders(self, db, limit=-1, *, oldest_first=False):
        from heapq import merge
        from itertools import islice

        direction = "ASC" if oldest_first else "DESC"
        native = self._native_orders(db, limit, oldest_first=oldest_first)
        query = (
            "SELECT receipt FROM market_fills ORDER BY at "
            + direction
            + ",rowid "
            + direction
            + " LIMIT ?"
        )
        market = (json.loads(r[0]) for r in db.execute(query, (limit,)))

        def ordering(row):
            return datetime.fromisoformat(row["at"]).timestamp()

        merged = merge(native, market, key=ordering, reverse=not oldest_first)
        yield from (merged if limit < 0 else islice(merged, limit))

    def _recent_agent_receipts(self, db):
        # The financial agents use amounts and times. Reading full QPU reports for
        # each past fill would slow every new signal as the history accumulates.
        rows = db.execute(
            """SELECT at,gross,fee FROM (SELECT at,gross,fee FROM fills ORDER BY at DESC LIMIT 100)
            UNION ALL SELECT at,gross,fee FROM (SELECT at,gross,fee FROM market_fills ORDER BY at DESC LIMIT 100)
            ORDER BY at DESC LIMIT 100"""
        )
        return [
            dict(
                at=stamp(r["at"]),
                gross_chf=r["gross"] / 100,
                fee_chf=r["fee"] / 100,
                status="filled",
            )
            for r in rows
        ]

    def _orders(self, db, limit):
        return list(self._iter_orders(db, limit))

    def orders(self, limit=100):
        if getattr(self,'native_runtime',None) is not None:return self.native_runtime.orders(limit)
        with self._conn() as db:
            return self._orders(db, max(1, min(5000, int(limit))))

    def _state(self, *, history=False, connection=None, include_orders=True):
        if getattr(self,'native_runtime',None) is not None:return self.native_runtime.state(include_orders=include_orders)
        with self._conn() if connection is None else nullcontext(connection) as db:
            row = db.execute("SELECT * FROM cycles ORDER BY id DESC LIMIT 1").fetchone()
            books = json.loads(row["books"]) if row else {}
            prices = {a: (D(b["bid"]) + D(b["ask"])) / 2 for a, b in books.items()}
            prices["CHF"] = D(1)
            market_orders.mark_wallet(db, prices)
            holdings = dict(db.execute("SELECT asset,units FROM wallet"))
            instruments={r["wallet_asset"]:dict(r) for r in db.execute("SELECT * FROM market_instruments")}
            valuation_receipts=market_orders.valuation_marks.receipts_for_balances(db)
            amounts = {
                a: holdings[a]
                if a == "CHF"
                else value(holdings[a], prices[a])
                if a in prices
                else 0
                for a in holdings
            }
            equity = sum(amounts.values())
            account = dict(db.execute("SELECT * FROM portfolio WHERE id=1").fetchone())
            capital = db.execute("SELECT sum(value_cents) FROM funding").fetchone()[0]
            fills, fees = db.execute(
                "SELECT count(*),coalesce(sum(fee),0) FROM fills"
            ).fetchone()
            market_count,market_fees=db.execute("SELECT count(*),coalesce(sum(fee),0) FROM market_fills").fetchone()
            fills+=market_count
            fees+=market_fees
            balances = [
                {
                    "asset": instruments.get(a,{}).get("label",a),
                    "market_key": instruments.get(a,{}).get("market_key"),
                    "marked_at": stamp(instruments[a]["marked_at"]) if a in instruments else None,
                    **({"valuation":valuation_receipts.get(a,{"usage":"solo_valoracion","source":"marca contable previa","oldest_at":None,"snapshots":{},"legs":{}})}
                       if a.startswith("@") and a in instruments else {}),
                    "kind": instruments.get(a,{}).get("kind","crypto" if a in ("BTC", "ETH") else "fiat"),
                    "quantity": str(D(holdings[a]) / (100 if a == "CHF" else SCALE)),
                    "value_chf": amounts[a] / 100,
                    "price_chf": float(prices[a]) if a in prices else None,
                    "weight_pct": round(100 * amounts[a] / equity, 3) if equity else 0,
                }
                for a in holdings if a in ASSETS or holdings[a]
            ]
            risk_session = db.execute("SELECT * FROM risk_sessions ORDER BY day DESC LIMIT 1").fetchone()
            out = {
                "mode": "paper",
                "automation": "automatic",
                "source": row["source"] if row else self.feed.source,
                "asof": stamp(row["at"]) if row else None,
                "halted": bool(account["halted"]),
                "running": bool(self._worker and self._worker.is_alive()),
                "cycle": row["id"] if row else 0,
                "cash_chf": holdings["CHF"] / 100,
                "equity_chf": equity / 100,
                "campaign_exposure":campaign_limits.snapshot(db,holdings,prices,equity),
                "pnl_chf": (equity - capital) / 100,
                "fees_chf": fees / 100,
                "fill_count": fills,
                "capital_chf": capital / 100,
                "aggregate_risk": {
                    "paper_recovery_policy": recovery_policy(self.directory) if self.autonomous_paper else None,
                    "recovery_cash_cap_minor": recovery_cash_cap(equity,account["peak"],recovery_policy(self.directory)) if self.autonomous_paper else None,
                    "non_chf_chf": (equity - holdings["CHF"]) / 100,
                    "directional_crypto_chf": sum(
                        b["value_chf"] for b in balances if b["kind"] in {"crypto", "meme"}
                        and b["asset"] not in {"PAXG", "XAUT"}
                    ),
                    "autonomous_paper": self.autonomous_paper,
                    "max_non_chf_pct": None if self.autonomous_paper else portfolio_risk.MAX_EXPOSURE_PERCENT,
                    "spendable_chf": portfolio_risk.spendable_cash(equity, holdings["CHF"], autonomous=self.autonomous_paper) / 100,
                    "session_drawdown_limit_pct": None if self.autonomous_paper else portfolio_risk.SESSION_DRAWDOWN_PERCENT,
                    "session_day_utc": risk_session["day"] if risk_session else None,
                    "stopped_at": stamp(risk_session["stopped_at"]) if not self.autonomous_paper and risk_session and risk_session["stopped_at"] is not None else None,
                },
                "balances": balances,
                "market_positions":[b for b in balances if b["market_key"]],
                "orders": (self._recent_agent_receipts(db) if history else self._orders(db,100)) if include_orders else [],
                "last_error": account["problem"] or None,
                "decisions": json.loads(row["decisions"]) if row else {},
                "data_utc": stamp(row["at"]) if row else None,
                "prices": {a: float(p) for a, p in prices.items()},
                "last_cycle_ms": row["duration_ms"] if row else None,
                "equity_peak_chf": account["peak"] / 100,
                "day_open_chf": account["day_open"] / 100,
                "books": {
                    a: {
                        "bid": float(b["bid"]),
                        "ask": float(b["ask"]),
                        "bid_size": float(b["bid_size"]),
                        "ask_size": float(b["ask_size"]),
                        "bid_at": stamp(b["bid_at"]),
                        "ask_at": stamp(b["ask_at"]),
                        "age_s": round(self.clock() - min(b["bid_at"], b["ask_at"]), 3),
                    }
                    for a, b in books.items()
                },
            }
            if not history:
                out["executions_by_market"] = market_orders.executions_by_market(db)
            if history:
                asof = row["at"] if row else self.clock()
                bar_source = getattr(self.feed, "bar_source", out["source"])
                closed = v2_bars.windows(db, bar_source, asof)
                out["closed_bars"] = closed
                out["quantum_model_version"] = 3 if self.autonomous_paper else 2
                series = {a: [bar[1] for bar in items] for a, items in closed.items()}
                for a, b in books.items():
                    times = (b["ask_at"], b["bid_at"], b.get("received_at", row["at"]))
                    if all(asof - 60 <= t <= asof for t in times):
                        series[a].append(float(prices[a]))
                out["history"] = series
                out["history_source"] = bar_source
                out["history_interval_s"] = BAR_SECONDS
                out["positions"] = balances
            if hasattr(self.feed, "health"):
                out["feed_health"] = self.feed.health()
            used = db.execute(
                """SELECT u.signal_cycle,u.signals,u.news,q.payload,m.payload,sc.at FROM advice_used u
                LEFT JOIN cycles sc ON u.signal_cycle=sc.id
                LEFT JOIN committee_reports m ON m.signal_cycle=u.signal_cycle
                LEFT JOIN quantum_reports q ON q.signal_cycle=u.quantum_cycle WHERE u.cycle=?""",
                (out["cycle"],),
            ).fetchone()
            out.update(
                signal_cycle=used[0] if used else None,
                signal_asof=stamp(used[5]) if used and used[5] is not None else None,
                signals=json.loads(used[1]) if used else {},
                news_gate=json.loads(used[2]) if used else {},
            )
            out["quantum"] = dict(
                json.loads(used[3]) if used and used[3] else
                dict(algorithm=ALGORITHM, backend=BACKEND, assets={}),
                signal_cycle=used[0] if used and used[3] else None,
            )
            out["quantum"].setdefault("profile",getattr(self.registry,"quantum_profile","local_research"))
            out["committee"]=dict(signal_cycle=used[0] if used and used[4] else None,
                                  assets=json.loads(used[4]) if used and used[4] else {})
            out["quantum"].setdefault("hardware",getattr(getattr(self.registry,"physical",None),"last",initial()))
            if hasattr(getattr(self.registry,"physical",None),"health"):
                out["quantum"]["hardware"]={**out["quantum"]["hardware"],"connection":self.registry.physical.health.copy()}
            scanned = db.execute(
                "SELECT report FROM scans WHERE cycle=?", (out["cycle"],)
            ).fetchone()
            out["screen"] = json.loads(scanned[0]) if scanned else {}
            if hasattr(self,"universe_strategy"):
                out["universe_strategy"]=self.universe_strategy.snapshot
            return out

    def native_rehearsal_cycle(self, authority, **kwargs):
        from paper_trading.native_epoch_authorization import NativeRehearsalAuthority
        from paper_trading.native_currency import NativeInputError
        if not isinstance(authority,NativeRehearsalAuthority) or authority.scope!="owner":
            raise NativeInputError("native_owner_scope_required")
        if self.directory.resolve()!=authority.directory or not hasattr(self,"universe_strategy"):
            raise NativeInputError("native_isolated_engine_required")
        if not self._guard.acquire(blocking=False):raise NativeInputError("native_cycle_busy")
        try:return self.universe_strategy.native_rehearsal_cycle(authority,**kwargs)
        finally:self._guard.release()

    def native_rehearsal_state(self, authority, *, marks, usdt_usd=None):
        # The owner runtime never reads a member epoch, and this projection
        # cannot switch the legacy production writer or activate a cutover.
        from paper_trading.native_epoch_authorization import NativeRehearsalAuthority
        from paper_trading.native_currency import NativeInputError
        if not isinstance(authority,NativeRehearsalAuthority):
            raise NativeInputError("native_authority_required")
        return authority.portfolio_view(account_scope="owner",marks=marks,usdt_usd=usdt_usd)

    def state(self):
        return self._state()

    def stats(self):
        if getattr(self,'native_runtime',None) is not None:return self.native_runtime.stats()
        with self._conn() as db:
            rows = v2_history.equity_series(db)
            from backend.paper_display import historical_usd_points
            usd_rows=historical_usd_points(db,rows)
            counts = {a: {"asset": a, "buys": 0, "sells": 0} for a in PAIRS}
            for a, side, n in db.execute(
                "SELECT asset,side,count(*) FROM fills GROUP BY asset,side"
            ):
                counts[a]["buys" if side == "buy" else "sells"] = n
            state = self._state(connection=db, include_orders=False)
            lifetime = v2_history.lifetime(db, state)
            for a,side,n in db.execute("SELECT i.label,f.side,count(*) FROM market_fills f JOIN market_instruments i ON i.wallet_asset=f.wallet_asset GROUP BY i.label,f.side"):
                kind="buys" if side=="buy" else "sells"
                counts.setdefault(a,{"asset":a,"buys":0,"sells":0})[kind]+=n
                lifetime[kind]+=n
                lifetime["fills"]+=n
            now = self.clock()
            first = db.execute(
                "SELECT min(first_at) FROM history WHERE bucket=-1 HAVING count(*)>0"
            ).fetchone()
            window = min(60, max(1, now - first[0])) if first else 1

            def volume(table, factor):
                bins = dict(
                    db.execute(
                        "SELECT CAST(at AS INTEGER),count(*) FROM "
                        + table
                        + " WHERE at>=? AND at<=? GROUP BY CAST(at AS INTEGER)",
                        (now - 60, now),
                    )
                )
                return sum(bins.values()) * factor, max(
                    bins.values(), default=0
                ) * factor

            dec, dpeak = volume("cycles", len(PAIRS))
            counts_per_second = db.execute(
                """SELECT count(*) FROM (SELECT at FROM fills WHERE at BETWEEN ? AND ?
                   UNION ALL SELECT at FROM market_fills WHERE at BETWEEN ? AND ?) GROUP BY CAST(at AS INTEGER)""",
                (now-60,now,now-60,now),
            )
            seconds=[r[0] for r in counts_per_second]
            fills, fpeak = sum(seconds),max(seconds,default=0)
            speed = {
                "window_s": round(window, 3),
                "decision_count": dec,
                "fill_count": fills,
                "decisions_per_s": round(dec / window, 3),
                "fills_per_s": round(fills / window, 3),
                "peak_fills_per_s": fpeak,
                "peak_decisions_per_s": dpeak,
            }
            totals = db.execute(
                "SELECT sum(candidates),sum(feasible) FROM scans WHERE at>=? AND at<=?",
                (now - 60, now),
            ).fetchone()
            peak = db.execute(
                "SELECT sum(candidates) n FROM scans WHERE at>=? AND at<=? GROUP BY CAST(at AS INTEGER) ORDER BY n DESC LIMIT 1",
                (now - 60, now),
            ).fetchone()
            speed.update(
                opportunity_count=totals[0] or 0,
                tradable_count=totals[1] or 0,
                opportunities_per_s=round((totals[0] or 0) / window, 2),
                peak_opportunities_per_s=peak[0] if peak else 0,
            )
        return {
            "equity": [
                {"at": stamp(t), "value_chf": v / 100} for t, v in rows
            ],
            "equity_usd":usd_rows,
            "allocation": [
                {"asset": b["asset"], "value_chf": b["value_chf"]}
                for b in state["balances"]
            ],
            "activity": list(counts.values()),
            "fills": state["fill_count"],
            "cycles": state["cycle"],
            "fees_chf": state["fees_chf"],
            "pnl_chf": state["pnl_chf"],
            "throughput": speed,
            "lifetime": lifetime,
        }

    def fund(self, asset, quantity, request_id):
        if getattr(self,"native_runtime",None) is not None:
            from backend.identity import Denied
            raise Denied(409,"La campaña USD de 100 dólares tiene un capital sellado; no se modifica el histórico.")
        if (
            asset not in ASSETS
            or not isinstance(quantity, str)
            or not re.fullmatch(r"[0-9]{1,9}(\.[0-9]{1,8})?", quantity)
        ):
            raise ValueError("Activo o cantidad virtual inválidos")
        if not isinstance(request_id, str) or not re.fullmatch(
            "[a-zA-Z0-9_-]{8,80}", request_id
        ):
            raise ValueError("Identificador de aportación inválido")
        d = D(quantity)
        exact = d * (100 if asset == "CHF" else SCALE)
        if d <= 0 or exact != int(exact):
            raise ValueError("Precisión o cantidad inválida")
        units = int(exact)
        with self._conn(True) as db:
            old = db.execute(
                "SELECT asset,units FROM funding WHERE id=?", (request_id,)
            ).fetchone()
            if old:
                if tuple(old) != (asset, units):
                    raise ValueError("Identificador reutilizado")
            else:
                if asset == "CHF":
                    credited = units
                else:
                    row = db.execute(
                        "SELECT books FROM cycles ORDER BY id DESC LIMIT 1"
                    ).fetchone()
                    if not row:
                        raise ValueError("Falta cotización para valorar la aportación")
                    b = json.loads(row["books"])[asset]
                    now = self.clock()
                    if not all(
                        now - 60 <= t <= now
                        for t in (b["bid_at"], b["ask_at"], b.get("received_at", now))
                    ):
                        raise ValueError("Cotización obsoleta")
                    credited = value(units, (D(b["bid"]) + D(b["ask"])) / 2)
                if not 1 <= credited <= 100_000_000:
                    raise ValueError("Aportación virtual fuera de límites")
                if (
                    db.execute("SELECT SUM(value_cents) FROM funding").fetchone()[0]
                    + credited
                    > 10**10
                ):
                    raise ValueError("Límite de capital virtual")
                db.execute(
                    "INSERT INTO funding VALUES(?,?,?,?,?)",
                    (request_id, asset, units, credited, stamp(self.clock())),
                )
                db.execute(
                    "UPDATE wallet SET units=units+? WHERE asset=?", (units, asset)
                )
                db.execute(
                    "UPDATE portfolio SET peak=peak+?,day_open=day_open+?",
                    (credited, credited),
                )
        return self.state()

    def watch(self, asset, address):
        from paper_trading.v2_watch import public_address

        address = public_address(asset, address)
        with self._conn(True) as db:
            db.execute("INSERT OR IGNORE INTO watch VALUES(?,?)", (asset, address))
        return self.watched()

    def watched(self):
        with self._conn() as db:
            return [
                {"asset": a, "address": b, "observation": json.loads(p) if p else None}
                for a, b, p in db.execute(
                    "SELECT w.asset,w.address,o.payload FROM watch w LEFT JOIN observations o USING(asset,address) ORDER BY w.asset,w.address"
                )
            ]

    def refresh_watch(self, asset, address):
        from paper_trading.v2_watch import observe, public_address

        address = public_address(asset, address)
        with self._conn() as db:
            if not db.execute(
                "SELECT 1 FROM watch WHERE asset=? AND address=?", (asset, address)
            ).fetchone():
                raise ValueError("Registre primero la dirección pública")
        try:
            result = observe(asset, address)
        except (OSError, KeyError, TypeError, ArithmeticError) as exc:
            raise ValueError("El nodo local no ha verificado el saldo") from exc
        result["observed_utc"] = stamp(self.clock())
        with self._conn(True) as db:
            db.execute(
                "INSERT OR REPLACE INTO observations VALUES(?,?,?)",
                (asset, address, canon(result)),
            )
        return result
