"""Screen a bounded shortlist with each spot market's own finalized five-minute candles."""

from concurrent.futures import ThreadPoolExecutor
from itertools import zip_longest
from contextlib import closing
from datetime import datetime
from decimal import Decimal as D
from paper_trading.native_currency import settlement_venue
import hashlib
import json
import math
import re
import sqlite3
from collections import OrderedDict
import threading
import time
from urllib.parse import urlencode
from urllib.request import build_opener, Request
from types import SimpleNamespace

from agents.analysts import technical
from agents.committee import without_stale_hardware
from agents.quantum_allocation import allocation
from backend.identity import Denied
from engines.quantum import belenos_decision, paper_limits
from engines.quantum.physical import (
    REQUIRED,
    ASYNC_PAPER,
    bar_hash,
    hardware_permission,
)
from paper_trading.v2_market import FixedEndpoint, stamp
from paper_trading.v2_opportunities import scan
from paper_trading.v2_sizing import MIN_TARGET_CENTS
from paper_trading.entry_fees import entry_reserve
from paper_trading.entry_fees import describe as describe_entry_fees
from paper_trading.qpu_forward import ForwardStudy
from paper_trading.qpu_study_version import source_digest
from paper_trading.entry_calibration import EntryCalibration
from paper_trading.weekly_veto_study import WeeklyVetoStudy
from paper_trading import campaign_limits
from paper_trading import weekly_budget

def add_rotation(first, markets, candidates, slots):
    """Count held and due symbols once, even when they are also eligible."""
    remaining = max(0, slots - sum(key in markets for key in first))
    for key in candidates:
        if not remaining:
            break
        if key not in first:
            first[key] = markets[key]
            remaining -= 1


def below_fee_bar(result, now):
    """Only deprioritize a flat forecast that even a zero spread cannot rescue."""
    import math
    forecast = result.get("forecast") or {}
    mean = forecast.get("forecast_used")
    fee = result.get("stress_per_leg")
    stamp = forecast.get("source_at")
    if (result.get("reason") == "allocation_unchanged"
            and forecast.get("target_fraction") == 0
            and all(type(v) in (float, int) and math.isfinite(v) for v in (mean, fee))
            and fee >= 0 and mean <= fee and stamp == int(now//300)*300):
        return stamp
    return None


def prioritize_fresh(rows, pinned, deferred, now):
    bar = int(now//300)*300
    return {k: rows[k] for k in sorted(rows, key=lambda k: k not in pinned and deferred.get(k) == bar)}


def negative_fx_bar(result, now):
    """Only cache an abstention on a completed FX bar with nonpositive mean."""
    forecast = result.get("forecast") or {}
    stamp = forecast.get("source_at")
    mean = forecast.get("forecast_used")
    if (result.get("reason") == "allocation_unchanged" and forecast.get("target_fraction") == 0
            and isinstance(mean, (float, int)) and mean <= 0
            and stamp == int(now//300)*300):
        return stamp
    return None


def owner_rotation(catalog, now, funded, skip, last, cooldown, cash_short, limit):
    """Use only the funded native spot routes. Never alias a token to its underlying."""
    from backend.markets import market_status
    if limit <= 0 or not hasattr(catalog, "by_key") or not hasattr(catalog, "lock"):
        return []
    with catalog.lock:
        candidates = [(k, r.get("asset_class")) for k,r in catalog.by_key.items()
                      if r.get("asset_class") in ("fiat", "gold_token", "tokenized_equity")
                      or r.get("base") in ("GLDON", "SLVON", "GLDX", "PAXG", "XAUT")]
    groups = {}
    for key,kind in candidates:
        if key in skip or cooldown.get(key,0)>now or last.get(key,0)>now-300:
            continue
        r = catalog.lookup(key,now)
        if (not r or r.get("market_key")!=key or r.get("venue") not in ENDPOINTS
                or (r["venue"],r.get("quote")) not in funded or r.get("quote") not in ("USD","USDT","EUR")
                or not r.get("manual_available") or market_status(r,now) not in ("candidate","below_cost")
                or r.get("comparison_s") is None or cash_short(r)):
            continue
        if r.get("base") == "SLVON":
            kind="silver_token"
        elif r.get("base") in ("GLDON","GLDX","PAXG","XAUT"):
            kind="gold_token"
        groups.setdefault(kind,[]).append(r)
    result=[]
    classes=["fiat","gold_token","silver_token","tokenized_equity"]
    offset=int(now//60)%len(classes)
    for kind in classes[offset:]+classes[:offset]:
        if groups.get(kind):
            result.append(min(groups[kind],key=lambda r:(last.get(r["market_key"],0),
                              -(r.get("quote_volume_24h") or 0),r["market_key"])))
    return result[:min(2,limit)]


ENDPOINTS = {
    "kraken": "https://api.kraken.com/0/public/OHLC",
    "gate": "https://api.gateio.ws/api/v4/spot/candlesticks",
    "mexc": "https://api.mexc.com/api/v3/klines",
}
from paper_trading import opportunity_recovery

SECONDARY_LIMIT = 24
QPU_BATCH = 8
from paper_trading import native_fx124 as spot124
SUPPORTED = frozenset((*ENDPOINTS, "alpaca_iex",*spot124.SOURCES))


def automatic_id(key, fingerprint, side):
    return "auto-" + hashlib.sha256(json.dumps([key, fingerprint, side]).encode()).hexdigest()[:48]


def diverse_markets(short, held, pinned, batch, research=()):
    """Reserve places for positions in queue order, hardware and market discovery."""
    groups = {}
    for r in short:
        if r["venue"] in SUPPORTED:
            groups.setdefault((r["venue"], r.get("asset_class", "crypto")), []).append(
                r["market_key"]
            )
    for group in groups.values():
        offset = (batch * 3) % len(group)
        group[:] = group[offset:] + group[:offset]
    balanced = [k for row in zip_longest(*groups.values()) for k in row if k]
    priorities = list(dict.fromkeys(pinned))
    holding_slots = SECONDARY_LIMIT // 2
    order = [
        *priorities[:QPU_BATCH],
        *held[:holding_slots],
        *research,
        *balanced,
        *priorities[QPU_BATCH:],
        *held[holding_slots:],
    ]
    return list(dict.fromkeys(order))[:SECONDARY_LIMIT]


def candles(row, clock=time.time, *, count=40):
    venue, market = row["venue"], row["market_id"]
    if venue == "alpaca_iex":
        from backend.cross_assets import closed_bars

        return closed_bars(row, clock(), count=count if count > 40 else 32)
    if (
        venue not in ENDPOINTS
        or row["market_key"] != venue + ":" + market
        or not re.fullmatch(r"[\w.-]{1,100}", market)
    ):
        raise ValueError("Mercado no compatible con velas verificables")
    args = {
        "kraken": dict(pair=market, interval=5),
        "gate": dict(currency_pair=market, interval="5m", limit=count),
        "mexc": dict(symbol=market, interval="5m", limit=count),
    }[venue]
    request = Request(
        ENDPOINTS[venue] + "?" + urlencode(args),
        headers={"User-Agent": "Qunbit/1.0 paper"},
    )
    with build_opener(FixedEndpoint()).open(request, timeout=4) as response:
        body = response.read(400_001)
    if len(body) > 400_000:
        raise ValueError("Respuesta de velas demasiado grande")
    return parse_bars(venue, json.loads(body), clock(), market, include_activity=True, count=count)


def parse_bars(venue, raw, known, market, *, include_activity=False, count=40):
    if venue == "kraken":
        if raw.get("error"):
            raise ValueError("Error de OHLC Kraken")
        series = raw["result"].get(market)
        if series is None:
            raise ValueError("Respuesta Kraken de otro mercado")
        records = [(int(r[0]) + 300, float(r[4]), (float(r[6]) > 0 and int(r[7]) > 0) if len(r) >= 8 else None)
                   for r in series[:-1]]
    elif venue == "gate":
        records = [
            (int(r[0]) + 300, float(r[2]), float(r[1]) > 0)
            for r in raw
            if len(r) >= 6 and (len(r) < 8 or str(r[7]).lower() == "true")
        ]
    elif venue == "mexc":
        records = [
            (int(r[0]) // 1000 + 300, float(r[4]), float(r[5]) > 0)
            for r in raw
            if int(r[0]) % 300000 == 0 and int(r[6])-int(r[0]) in (299999,300000) and int(r[6]) / 1000 <= known
        ]
    else:
        raise ValueError("Fuente no compatible")
    return [
        ((t, p, known, activity) if include_activity else (t,p,known))
        for t, p, activity in sorted(records, key=lambda row: row[0])[-count:]
        if 0 < t <= known and t % 300 == 0 and math.isfinite(p) and p > 0
    ]


class UniverseStrategy:
    def __init__(self, engine, *, fetch=candles, clock=time.time):
        self.engine, self.clock, self.fetch = engine, clock, fetch
        self.study_source_hash = source_digest()
        self.path = engine.directory / "universe-strategy.sqlite3"
        self.committee_history = OrderedDict()
        self.committee_lock = threading.Lock()
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.thread = None
        self.snapshot = {"status": "esperando_datos", "markets": {}}
        self.due = {}
        self.pinned = ()
        self.pin_until = 0
        self.native_focus=()
        self.native_focus_until=0
        self.native_retry={}
        self.native_cash_routes={}
        self.native_cooldown={}
        self.native_book_failures={}
        self.native_last_evaluated={}
        self.last_demand = {}
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(belenos_decision.SCHEMA)
            db.execute(paper_limits.SCHEMA)
            db.executescript("""CREATE TABLE IF NOT EXISTS bars(market TEXT NOT NULL,close_at INTEGER NOT NULL,
                close_price REAL NOT NULL,known REAL NOT NULL,PRIMARY KEY(market,close_at)) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS attempts(id TEXT PRIMARY KEY,market TEXT,job TEXT,side TEXT,
                at REAL,status TEXT,receipt TEXT);
                CREATE INDEX IF NOT EXISTS completed_attempt_time ON attempts(at) WHERE status='executed';
                CREATE TABLE IF NOT EXISTS physical_decisions(job TEXT,market TEXT,side TEXT,outcome TEXT,
                first_at REAL,last_at REAL,payload TEXT NOT NULL,PRIMARY KEY(job,market,side,outcome)) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS bar_activity(market TEXT NOT NULL,close_at INTEGER NOT NULL,
                close_price REAL NOT NULL,known REAL NOT NULL,traded INTEGER NOT NULL,
                PRIMARY KEY(market,close_at)) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS holding_rotation(market TEXT PRIMARY KEY,turn INTEGER NOT NULL)
                WITHOUT ROWID;""")
        self.forward = ForwardStudy(self.path, self.clock, lambda key: self.engine.market_orders.quote_book(key))
        self.calibration = EntryCalibration(self.path, engine.directory/"paper_v2.sqlite3")
        engine.entry_calibration = self.calibration
        self.forward.calibration = self.calibration
        self.weekly_study = WeeklyVetoStudy(self.path, self.calibration.wallet)
        self.forward.weekly_study = self.weekly_study
        self.reconcile()

    def holding_queue(self, held, attempted=()):
        """New positions join the tail. A completed attempt goes behind everyone waiting."""
        active = set(held)
        with closing(sqlite3.connect(self.path)) as db, db:
            turns = dict(
                db.execute("SELECT market,turn FROM holding_rotation ORDER BY turn,market")
            )
            removed = turns.keys() - active
            if removed:
                db.executemany(
                    "DELETE FROM holding_rotation WHERE market=?", [(k,) for k in removed]
                )
            tail = max(turns.values(), default=0)
            newcomers = sorted(active - turns.keys())
            completed = [k for k in attempted if k in active]
            updates = dict.fromkeys([*newcomers, *completed])
            if updates:
                db.executemany(
                    """INSERT INTO holding_rotation(market,turn) VALUES(?,?)
                    ON CONFLICT(market) DO UPDATE SET turn=excluded.turn""",
                    [(key, tail + index) for index, key in enumerate(updates, 1)],
                )
            return [k for k in turns if k in active and k not in updates] + list(updates)

    def reconcile(self):
        """Recover the local attempt journal if the shared portfolio committed first."""
        with closing(sqlite3.connect(self.path)) as journal, journal:
            opportunity_recovery.schema(journal)
            pending = journal.execute(
                "SELECT id,receipt FROM attempts WHERE status='pending'"
            ).fetchall()
            if not pending:
                return
            now = self.clock()
            with self.engine._conn() as db:
                for key, raw in pending:
                    row = db.execute(
                        "SELECT receipt FROM market_fills WHERE request_id=? AND origin='automatic'", (key,)
                    ).fetchone()
                    if row:
                        self._record_execution(journal, key, json.loads(row[0]))
                        continue
                    proof = json.loads(raw) if raw else {}
                    committee = proof.get("committee", proof) if isinstance(proof, dict) else {}
                    grant = committee.get("qwen_final") or {}
                    auth = grant.get("pretrade_consensus") or {}
                    if (auth.get("policy") == "hp-specialists-on-demand-v1"
                            and auth.get("request_id") == key and grant.get("action") == "pass"):
                        opportunity_recovery.restore(journal,key,grant.get("market"),grant.get("side"),
                            grant.get("at"),(grant.get("evidence") or {}).get("expires"),now,
                            revision=auth.get("proposal_hash") or "",seq=auth.get("seq"))
                    deadline = proof.get("expires_at") if isinstance(proof, dict) else None
                    if isinstance(deadline, (int, float)) and 0 < deadline <= now:
                        # Keep the evidence until the exact grant expires as well.
                        # This is observation only: the original quote remains unusable.
                        end = auth.get("expires")
                        if (auth.get("policy") == "hp-specialists-on-demand-v1"
                                and auth.get("request_id") == key and auth.get("status") == "timely"
                                and grant.get("action") == "pass"
                                and type(end) in (int, float) and math.isfinite(end)
                                and now < end):
                            continue
                        changed = journal.execute(
                            "UPDATE attempts SET status='expired' WHERE id=? AND status='pending' AND receipt=?",
                            (key, raw),
                        ).rowcount
                        if changed:
                            opportunity_recovery.record_outcome(
                                journal,key,grant,now,"expired",
                                "Se observo el vencimiento de la autorizacion sin asiento vinculado en la consulta.")

    @staticmethod
    def _record_execution(journal, key, receipt):
        proof = receipt.get("quantum") or receipt.get("committee")
        if proof:
            journal.execute(
                "UPDATE attempts SET job=?,at=?,receipt=?,status='executed' WHERE id=?",
                ((receipt.get("quantum") or {}).get("job_id"), datetime.fromisoformat(receipt["at"]).timestamp(),
                 json.dumps(proof), key),
            )
        else:
            # Preserve the original journal evidence for older fills without an embedded decision.
            journal.execute("UPDATE attempts SET status='executed' WHERE id=?", (key,))

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.stop.clear()
        self.engine.registry.physical.subscribe(self.wake)
        self.forward.start()

        def loop():
            while not self.stop.is_set():
                priority = self.wake.is_set()
                self.wake.clear()
                try:
                    self.step(urgent=priority)
                except Exception as exc:
                    self.snapshot = {
                        **self.snapshot,
                        "status": "error",
                        "error": type(exc).__name__,
                    }
                self.wake.wait(min(12, max(2, 301 - self.clock() % 300)))

        self.thread = threading.Thread(
            target=loop, name="qunbit-shortlist-paper", daemon=True
        )
        self.thread.start()

    def close(self):
        self.stop.set()
        self.wake.set()
        self.engine.registry.physical.unsubscribe(self.wake)
        if self.thread:
            self.thread.join()
        self.forward.close()

    def bars(self, row, *, include_activity=False):
        key = row["market_key"]
        now = self.clock()
        if row["venue"] in spot124.SOURCES:
            bars=spot124.history(row["venue"],row["market_id"],now)
            if not bars:
                from paper_trading.native_currency import NativeInputError
                raise NativeInputError("insufficient_consecutive_bars")
            # Activity is observed quote changes, never inferred traded volume.
            activity=[int(a[1]!=b[1]) for a,b in zip(bars[-6:],bars[-5:])]
            return (bars,activity) if include_activity else bars
        if row.get("session_end") and row["venue"]=="alpaca_iex" and self.fetch is candles:
            from paper_trading.native_iex import history
            bars=list(history(row["market_id"],now))
            if not bars:
                from paper_trading.native_currency import NativeInputError
                raise NativeInputError("insufficient_consecutive_bars")
            return (bars,[1]*5) if include_activity else bars
        if now >= self.due.get(key, 0):
            fetched = (self.fetch(row, self.clock, count=144)
                       if getattr(self.engine, "autonomous_paper", False) and self.fetch is candles
                       else self.fetch(row, self.clock))
            if row["venue"]=="alpaca_iex" and self.fetch is candles:
                # closed_bars accepts only nonzero trade count AND volume.
                fetched=[(*bar[:3],1) for bar in fetched]
            # Keep the first causal close per venue/market/bar; activity must match it.
            fetched=sorted((r for r in fetched if r[0]<=r[2]<=self.clock()),key=lambda r:r[2])
            with closing(sqlite3.connect(self.path)) as db, db:
                db.executemany(
                    "INSERT OR IGNORE INTO bars VALUES(?,?,?,?)",
                    [(key, *r[:3]) for r in fetched],
                )
                db.executemany("INSERT OR IGNORE INTO bar_activity SELECT ?,?,?,?,? WHERE EXISTS (SELECT 1 FROM bars WHERE market=? AND close_at=? AND close_price=?)",
                               [(key,*r[:3],int(r[3]),key,r[0],r[1]) for r in fetched if len(r)==4 and r[3] is not None])
                db.execute(
                    "DELETE FROM bars WHERE market=? AND close_at<?",
                    (key, now - 7 * 86400),
                )
                db.execute("DELETE FROM bar_activity WHERE market=? AND close_at<?",(key,now-7*86400))
            self.due[key] = now + (3 if now % 300 < 30 else 15)
            if fetched and max(r[0] for r in fetched) == int(now // 300) * 300:
                self.due[key] = (int(now // 300) + 1) * 300 + 1
        cutoff = self.clock()
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute(
                """SELECT b.close_at,b.close_price,b.known,a.traded FROM bars b LEFT JOIN bar_activity a
                   ON a.market=b.market AND a.close_at=b.close_at AND a.close_price=b.close_price AND a.known<=?
                   WHERE b.market=? AND b.close_at<=? AND b.known<=? ORDER BY b.close_at DESC LIMIT ?""",
                (cutoff,key, cutoff, cutoff, 142 if getattr(self.engine, "autonomous_paper", False) else 32),
            ).fetchall()[::-1]
        contiguous = []
        for r in rows:
            if contiguous and r[0] - contiguous[-1][0] != 300:
                contiguous.clear()
            contiguous.append(r)
        if len(contiguous) < 3 or cutoff - contiguous[-1][0] >= 330:
            from paper_trading.native_currency import NativeInputError
            reason = "insufficient_consecutive_bars" if len(contiguous) < 3 else "native_bars_stale"
            raise NativeInputError(reason)
        prices = [r[:3] for r in contiguous]
        activity = [r[3] for r in contiguous[-5:]]
        return (prices,activity) if include_activity else prices

    def native_rows(self,authority,now,*,limit=8,spare40=False):
        from paper_trading.native_currency import NativeInputError,decimal
        with authority.executor.transaction(write=False) as db:
            epoch,plan=authority.executor.epoch(db)
            if epoch!=authority.epoch_sha:raise NativeInputError("native_epoch_changed")
            held=[m for m, in db.execute("SELECT market FROM native_positions WHERE units>0 ORDER BY market")]
            balances={(v,c):decimal(a) for v,c,a in db.execute("SELECT venue,currency,amount FROM native_cash")}
            from paper_trading import usd139
            single=usd139.enabled(plan)
            if single:
                for pair in (("kraken","EUR"),("mexc","USDT"),("gate","USDT"),("kraken","USDT")):
                    balances[pair]=balances.get(usd139.USD,D(0))
            funded={pair for pair,amount in balances.items() if amount>0}
            owner_wallet=single and getattr(authority,"operational",False) and getattr(authority,"scope",None)=="owner"
            if owner_wallet:
                funded={p for p in funded if usd139.entry_allowed(plan,p[1])}
            if getattr(authority,"operational",False):
                # Even the smallest positive order needs more than the minimum fee.
                funded={p for p in funded if balances[p]>D(str(plan.get("fee_minima",{}).get(p[1],0)))}
        def cash_short(row):
            pair=(row["venue"],row["quote"])
            minimum=max(D(str(row.get("min_quote") or 0)),
                        D(str(row.get("min_quantity") or 0))*D(str(row.get("ask") or 0)))
            fee=D(str(plan.get("fee_minima",{}).get(pair[1],0)))
            return balances.get(pair,D(0)) < minimum+fee
        catalog=self.engine.universe
        rows={k:catalog.lookup(k,now) for k in held}
        operational=getattr(authority,"operational",False)
        if operational and hasattr(catalog,"native_reference"):
            for k,r in rows.items():
                if not r or not r.get("manual_available"):rows[k]=catalog.native_reference(k,now)
        if operational:
            from paper_trading.forward_capture import due_native_symbols
            priority=due_native_symbols(authority.directory/"forward-model-native-v94.sqlite3",now,limit=4)
            self.native_deadlines=frozenset(priority)
            if now>=self.native_focus_until:
                pool=catalog.shortlist(now,limit=12,funded=funded)+catalog.research_rotation(now,limit=6,funded=funded)
                pool=[r for r in pool if r.get("manual_available") and self.native_cooldown.get(r["market_key"],0)<=now]
                # Prefer actual liquidity instead of rotating illiquid books
                # every scan. Pin for at least one entry and exit window.
                pool=sorted(pool,key=lambda r:-(r.get("quote_volume_24h") or 0))
                self.native_focus=tuple(r["market_key"] for r in pool[:2])
                self.native_focus_until=now+660
            retries=[k for k,t in self.native_retry.items() if t>now][:2]
            # Held positions and prospective deadlines remain first, then
            # two pending forecasts. Leave capacity for fresh markets.
            alternates=[k for k,end in getattr(self,"native_cash_routes",{}).items() if end>now][:2]
            for k in dict.fromkeys(priority+alternates+retries):
                r=catalog.lookup(k,now)
                if r and r.get("manual_available") and ((r.get("venue"),r.get("quote")) in funded or k in priority) and (k in priority or self.native_cooldown.get(k,0)<=now):
                    rows.setdefault(k,r)
        followup=set()
        if operational:
            if getattr(authority,"scope",None)=="owner":
                from backend.native_quantum import returned_market
                returned=returned_market(authority,now,self.native_last_evaluated)
                if returned:
                    k,received=returned
                    r=catalog.lookup(k,now)
                    if (k not in held and r and r.get("manual_available") is True
                            and (r["venue"],r["quote"]) in funded
                            and self.native_cooldown.get(k,0)<=now and not cash_short(r)):
                        rows[k]=dict(r,readout_followup=received)
                        followup.add(k)
                # Keep capacity for venue rotation and give open orders priority.
                slots=min(2,limit-len(rows)-len(funded))
                for r in owner_rotation(catalog,now,funded,rows,self.native_last_evaluated,
                                        self.native_cooldown,cash_short,slots):
                    rows[r["market_key"]]=r
                from paper_trading.native_discovery import ClosingWatch,discover
                if not hasattr(self,"native_closing_watch"):
                    self.native_closing_watch=ClosingWatch()
                # A rotation on each funded venue remains available. Spend up
                # to two spare slots on rising liquid markets across the catalog.
                occupied={r["venue"] for r in rows.values() if r}
                reserved=len({v for v,c in funded}-occupied)
                for r in discover(catalog,now,funded,rows,self.native_last_evaluated,
                                  self.native_cooldown,cash_short,min(2,limit-len(rows)-reserved),self.native_closing_watch,
                                  research_root=authority.directory):
                    rows[r["market_key"]]=r
            # Allocate an exploration slot to each funded venue if capacity
            # permits. Prefer the least recently completed evaluation among
            # the already screened liquid candidates. Never skip held assets.
            pairs=sorted(funded)
            if getattr(authority,"scope",None)=="owner":
                # Visit each exchange before allocating additional quote currencies.
                groups={v:[p for p in pairs if p[0]==v] for v in sorted({p[0] for p in pairs})}
                pairs=[p for group in zip_longest(*groups.values()) for p in group if p]
            for pair in pairs:
                # Keep an explicit exploration path even when a short-term
                # ticker movement has already produced a shortlist. A prior
                # below-cost observation is not a forecast of the next bar.
                pool=catalog.shortlist(now,limit=20,funded={pair})
                pool+=catalog.research_rotation(now,limit=8,funded={pair})
                pool=list({r["market_key"]:r for r in pool}.values())
                pool=[r for r in pool if r.get("manual_available")
                      and r["market_key"] not in rows
                      and self.native_cooldown.get(r["market_key"],0)<=now]
                if pool:
                    deferred=getattr(self,"native_below_fee",{})
                    r=min(pool,key=lambda r:(cash_short(r),
                          deferred.get(r["market_key"])==int(now//300)*300,
                          self.native_last_evaluated.get(r["market_key"],0)))
                    rows[r["market_key"]]=r
            for k in self.native_focus:
                r=catalog.lookup(k,now)
                if r and r.get("manual_available") and ((r.get("venue"),r.get("quote")) in funded or k in priority) and self.native_cooldown.get(k,0)<=now:
                    rows.setdefault(k,r)
        for r in (catalog.shortlist(now,limit=12,funded=funded)
                    if operational else catalog.shortlist(now,limit=50)):
            if (r.get("venue"),r.get("quote")) in funded and r.get("manual_available") is True and (not operational or self.native_cooldown.get(r["market_key"],0)<=now):
                rows.setdefault(r["market_key"],r)
        if getattr(authority,"operational",False):
            for r in catalog.research_rotation(now,limit=4,funded=funded):
                if self.native_cooldown.get(r["market_key"],0)<=now:rows.setdefault(r["market_key"],r)
        if operational:
            # Keep held inventory and due observations first. Reassign vacant
            # entry slots to markets whose local wallet covers the quoted floor.
            pinned=set(held)|set(priority)
            rows={k:r for k,r in rows.items() if k in pinned or
                  (r and (r.get("venue"),r.get("quote")) in funded and not cash_short(r))}
        if operational:
            from paper_trading.native_iex import eligible,history
            stocks=eligible(authority,now)
            spot=spot124.eligible(authority,now)
            # Never displace a holding or a due follow-up. Exchange identity
            # stays on the instrument, only USD purchasing power is shared.
            rows={k:v for k,v in rows.items() if not k.startswith("alpaca_iex:")}
            first={k:(stocks.get(k) if k.startswith("alpaca_iex:") else rows.get(k)) for k in held}
            for k in held+list(priority):
                if k in spot:first[k]=spot[k]
            first.update({k:v for k,v in rows.items() if k in priority and k not in first})
            for k in priority:
                if k in stocks:first[k]=stocks[k]
            if balances.get(("kraken","USD"),D(0))>0:
                cash=balances["kraken","USD"]
                skipped=getattr(self,"native_negative_fx",{})
                liquid=[k for k,r in spot.items() if k not in first
                    and skipped.get(k)!=int(now//300)*300
                    and self.native_cooldown.get(k,0)<=now
                    and D(r["min_quantity"])*D(r["ask"])<cash
                    and spot124.history(r["venue"],r["market_id"],now)]
                liquid.sort(key=lambda k:(k not in self.native_retry,self.native_last_evaluated.get(k,0),k))
                add_rotation(first,spot,liquid,2)
                choices=[k for k in stocks if stocks[k].get("entry_enabled",True) and k not in first and self.native_cooldown.get(k,0)<=now
                         and history(stocks[k]["market_id"],now) and now<stocks[k]["session_end"]-900]
                from backend.alpaca_paper99 import recent_ask
                def affordable(k):
                    ask=recent_ask(stocks[k]["market_id"],now)
                    if ask is None:return True
                    from paper_trading.native_signal_pipeline import policy_for
                    policy=policy_for(plan,stocks[k],None,now,operational=True)
                    gross=ask*(1+policy.slippage)
                    return gross+max(policy.minimum,gross*policy.fraction)<=cash
                choices=[k for k in choices if affordable(k)]
                choices.sort(key=lambda k:(k not in self.native_retry,self.native_last_evaluated.get(k,0),k))
                if choices and owner_wallet:
                    from agents.issuer34 import rotate
                    rotate(first,stocks,choices,getattr(self.engine,"registry",None),self.native_retry,
                           self.native_last_evaluated,now,add_rotation)
                else:add_rotation(first,stocks,choices,2)
            if ("kraken","EUR") in funded:
                for k,r in rows.items():
                    if r and r.get("quote")=="EUR" and k not in first:
                        first[k]=r
                        break
            rows={**first,**{k:v for k,v in rows.items() if k not in first}}
            from paper_trading import native_eur124 as eur
            if eur.KEY[1] in rows and eur.KEY[1] not in held:
                with authority.executor.transaction(write=False) as db:
                    if single or eur.receipt(db):rows.pop(eur.KEY[1])
            if single:rows.pop("kraken:USDTZUSD",None)
            if owner_wallet:
                # A watchlist, a pending forecast or a catalogue fallback must not
                # turn a legacy conversion route into a new entry candidate.
                rows={key:r for key,r in rows.items() if key in held or
                      (r and usd139.entry_allowed(plan,r.get("quote")))}
            from paper_trading.network141 import prioritize
            rows=prioritize(rows,pinned|followup|set(retries)|set(alternates)|set(getattr(self,"native_below_fee",{})),
                            getattr(catalog,"_native_depth_cache",{}),now)
            protected=pinned|followup|set(retries)|set(alternates)|set(stocks)|set(spot)
            # A changed book can rescue an entry. Recheck such cases, but let
            # unseen research through first instead of hitting it every tick.
            if getattr(authority,"scope",None)=="owner":
                last=self.native_last_evaluated
                bar=int(now//300)*300
                rows={k:rows[k] for k in sorted(rows,key=lambda k:
                      k not in protected and last.get(k,-1)>=max(bar,now-60))}
            rows=prioritize_fresh(rows,protected,getattr(self,"native_below_fee",{}),now)
            # Research never displaces an exit. Keep alternate settlement and entry
            # deadlines in their precomputed order even across venue selectors.
            rows={k:rows[k] for k in dict.fromkeys([*held,*priority,*rows]) if k in rows}
            rows={k:dict(row,forward_deadline=True) if k in priority and row else row
                  for k,row in rows.items()}
        primary=dict(list(rows.items())[:limit])
        if operational and owner_wallet and not held and limit==8:
            from paper_trading.entry_search40 import extend
            try:
                return extend(self,catalog,now,primary,funded,protected,cash_short,
                              spare40 is True and len(primary)==8,plan.get("fee_minima"))
            except (ArithmeticError,TypeError,AttributeError,KeyError,ValueError):
                # Failure of optional catalog routing must never block the primary batch.
                return primary
        return primary

    def native_rehearsal_cycle(self, authority, *, signal_cycle, news_fresh, execute=False, limit=8):
        """One bounded native cycle on the isolated account ledger."""
        from pathlib import Path
        from paper_trading.native_epoch_authorization import NativeRehearsalAuthority
        from paper_trading.native_currency import NativeInputError, decimal
        if not isinstance(authority,NativeRehearsalAuthority) or Path(self.engine.directory).resolve()!=authority.directory:
            raise NativeInputError("native_isolated_engine_required")
        if type(limit) is not int or not 1<=limit<=SECONDARY_LIMIT or type(execute) is not bool or type(news_fresh) is not bool:
            raise NativeInputError("native_cycle_budget")
        old=getattr(self,"thread",None)
        owner=getattr(self.engine,"_worker",None)
        if (old is not None and old.is_alive()) or (owner is not None and owner.is_alive() and owner is not threading.current_thread()):
            raise NativeInputError("native_legacy_worker_active")
        now=authority.clock()
        expired=authority.executor.observe_expired()
        operational=getattr(authority,"operational",False)
        pinned=getattr(self,"native_committee_rows",None)
        rows=pinned[1] if operational and pinned and pinned[0]==str(signal_cycle) else self.native_rows(authority,now,limit=limit)
        epoch=authority.epoch_sha
        results=[]
        watch=getattr(self.engine,"owner_exit_watch",None) if operational and execute else None
        visited=set()
        interrupted="cycle_capacity"
        for key,row in list(rows.items())[:limit]:
            if self.stop.is_set():
                interrupted="stopping"
                break
            if watch:
                fill=watch.pulse()
                if fill:
                    results.append(fill)
                    interrupted="protective_exit"
                    break
            if (row and row.get("search40") and
                    (authority.clock()-now>8 or any(r.get("status")=="native_rehearsal_fill" for r in results))):
                interrupted="optional_scan_deferred"
                break
            visited.add(key)
            if not row or row.get("market_key")!=key or row.get("venue") not in SUPPORTED or row.get("quote") not in ("USD","USDT","EUR") or row.get("manual_available") is not True:
                results.append(dict(market=key,status="native_catalog_unavailable"))
                continue
            begin=time.monotonic()
            try:
                result=self.native_rehearsal_step(authority,row,signal_cycle=signal_cycle,news_fresh=news_fresh,execute=execute)
            except NativeInputError as exc:
                if exc.reason not in {"native_conversion_stale","native_conversion_identity","native_catalog_identity","native_catalog_stale","native_market_not_executable","native_bars_invalid","insufficient_consecutive_bars","native_bars_stale","missing_usdt_usd","missing_depth","stale","native_stale","provider_depth_missing","provider_depth_invalid","future_timestamp","native_quote_expired","native_quote_expired_or_used","native_signal_stale","native_requote","native_depth_consumed_or_insufficient_l2","emergency_stop","snapshot_unavailable","snapshot_rate_limit","snapshot_timestamp","snapshot_subscription","snapshot_checksum","snapshot_identity","native_book_regression"}:raise
                result=dict(status="native_market_unavailable",reason=exc.reason)
            except (OSError,ValueError,TypeError,KeyError,sqlite3.Error) as exc:
                # Persist the failing code location without serializing provider payloads.
                frame = exc.__traceback__
                while frame.tb_next is not None:
                    frame = frame.tb_next
                result = dict(status="native_market_unavailable", reason=type(exc).__name__,
                              error_module=frame.tb_frame.f_globals.get("__name__"),
                              error_function=frame.tb_frame.f_code.co_name, error_line=frame.tb_lineno)
            if operational:
                from paper_trading.network141 import profile
                if row.get("issuer_review34") and key.startswith("alpaca_iex:"):
                    result["issuer_review34"]=row["issuer_review34"]
                result["step_ms"]=round((time.monotonic()-begin)*1000,2)
                result["network141"]=profile(row["venue"])
                status=result.get("status")
                if watch and status=="native_rehearsal_fill":watch.track(signal_cycle)
                if not hasattr(self,"native_below_fee"):self.native_below_fee={}
                stamp=below_fee_bar(result,now)
                if stamp is not None:self.native_below_fee[key]=stamp
                else:self.native_below_fee.pop(key,None)
                if row["venue"] in spot124.SOURCES:
                    if not hasattr(self,"native_negative_fx"):self.native_negative_fx={}
                    self.native_negative_fx[key]=stamp if stamp is not None else negative_fx_bar(result,now)
                if result.get("reason")=="entry_venue_cash_below_minimum" and hasattr(self.engine.universe,"alternate_native_routes"):
                    routes=self.engine.universe.alternate_native_routes(row["base"],row["venue"],now)
                    for route in routes:
                        self.native_cash_routes[route["market_key"]]=now+90
                if status=="native_forecast_wait":
                    # Retain this market until the result is available, but
                    # never reuse an old execution book.
                    if key not in self.native_retry:self.native_retry[key]=now+90
                else:
                    self.native_retry.pop(key,None)
                    self.native_last_evaluated[key]=now
                if getattr(authority,"scope",None)=="owner":
                    from paper_trading.entry_search40 import remember
                    if "search40" in row:result["search40"]=row["search40"]
                    if not hasattr(self,"route_queue40"):self.route_queue40={}
                    remember(self.route_queue40,row,result,now)
                    from paper_trading.early42 import watch as watch_next_bar
                    watch_next_bar(self,row,result,now)
                if "discovery_ratio" in row:
                    result["discovery_ratio"]=row["discovery_ratio"]
                    if "previous_move_bps" in row:
                        result["previous_move_bps"]=row["previous_move_bps"]
                if "readout_followup" in row:
                    result["readout_followup"]=row["readout_followup"]
                if getattr(authority,"scope",None)=="owner":
                    from backend.quant_context import consult
                    quant=row.get("quant_research") or consult(authority.directory,row,now)
                    if quant:
                        result["quant_research"]=quant
                from paper_trading.native_discovery import cool_down
                if not hasattr(self,"native_book_failures"):self.native_book_failures={}
                wait=cool_down(self.native_book_failures,key,now,result)
                if wait:self.native_cooldown[key]=now+wait
                elif status!="native_market_unavailable":self.native_cooldown.pop(key,None)
            results.append(dict(market=key,**result))
        if operational:
            self.native_below_fee={k:t for k,t in getattr(self,"native_below_fee",{}).items() if t==int(now//300)*300}
            self.native_retry={k:t for k,t in self.native_retry.items() if t>now}
            self.native_cash_routes={k:t for k,t in getattr(self,"native_cash_routes",{}).items() if t>now}
            self.native_cooldown={k:t for k,t in self.native_cooldown.items() if t>now}
            self.native_book_failures={k:v for k,v in getattr(self,"native_book_failures",{}).items() if now-v[0]<3600}
            self.native_last_evaluated={k:t for k,t in self.native_last_evaluated.items() if now-t<86400}
        return dict(kind="native_rehearsal_cycle",epoch_sha256=epoch,account_scope=authority.scope,
                    signal_cycle=str(signal_cycle),started_at=now,finished_at=authority.clock(),
                    expired_observed=expired,execute=execute,results=results,candidates=len(rows),
                    not_evaluated=[dict(market=k,reason=interrupted) for k in rows if k not in visited])

    def native_rehearsal_step(self, authority, row, *, signal_cycle, news_fresh, marks=None,
                              usdt_usd=None, execute=False, depth_marks=None):
        """Use this scanner's real bar source in an isolated native epoch."""
        from paper_trading.native_l2_depth88 import fetch_l2
        from paper_trading.native_signal_pipeline import run_native_signal
        if getattr(authority,"operational",False):
            with authority.executor.transaction(write=False) as db:
                held=db.execute("SELECT units FROM native_positions WHERE venue=? AND market=?",
                                (row["venue"],row["market_key"])).fetchone()
                from paper_trading import usd139
                balance=db.execute("SELECT amount FROM native_cash WHERE venue='kraken' AND currency='USD'").fetchone() if usd139.active(db) else db.execute("SELECT amount FROM native_cash WHERE venue=? AND currency=?",
                                   (settlement_venue(row["venue"],row["quote"]),row["quote"])).fetchone()
            from decimal import Decimal
            cash=Decimal(balance[0]) if balance else Decimal(0)
            if not (held and held[0]) and cash<=Decimal(str(row["min_quote"])):
                return {"status":"native_no_feasible_order","reason":"entry_venue_cash_below_minimum",
                        "venue_cash":str(cash)}
        try:
            batch=getattr(self,"native_history_batch",None)
            if (getattr(authority,"operational",False) and execute and batch
                    and batch[0]==str(signal_cycle) and row["market_key"] in batch[1]):
                data=batch[1][row["market_key"]]
                if not data:
                    if not (held and held[0]):return dict(status="native_market_unavailable",reason="history_unavailable")
                    bars,activity=[],[]
                else:bars,activity=data
            else:
                bars,activity=self.bars(row,include_activity=True)
        except (OSError,ValueError,sqlite3.Error):
            # A failing history endpoint must not prevent pricing a held lot on L2.
            if not (getattr(authority,"operational",False) and execute and held and held[0]):raise
            bars,activity=[],[]
        if marks is None:
            from paper_trading.native_market_context import market_context
            row,depth,marks,usdt_usd,depth_marks=market_context(authority,self.engine.universe,row)
        else:
            depth=fetch_l2(row,clock=authority.clock)
        if getattr(authority,"operational",False):
            from learning.hybrid_tournament_v93 import capture
            from learning.hybrid_tournament_v93 import quote as shadow_quote
            at=authority.clock()
            fx=shadow_quote(usdt_usd.book,at) if usdt_usd is not None and row["quote"]=="USDT" else None
            if bars:capture(getattr(self.engine,"hybrid_research",None),row,bars,depth,
                    self.engine.registry,signal_cycle,at,fx=fx)
        result=run_native_signal(authority,row,bars,depth,registry=self.engine.registry,
                                 signal_cycle=signal_cycle,news_fresh=news_fresh,marks=marks,
                                 usdt_usd=usdt_usd,traded=activity,execute=execute,depth_marks=depth_marks)
        if getattr(authority,"operational",False) and getattr(depth,"proof",None):
            result["depth_source"]=depth.proof.get("source")
        if getattr(authority,"operational",False) and row["quote"] in ("USDT","EUR"):
            from paper_trading.native_eur124 import cross
            fx_quote=cross(row["quote"],marks,usdt_usd)
            if fx_quote is not None:
                result["conversion_age_s"]=round(at-min(fx_quote.book.bid_at,fx_quote.book.ask_at),3)
        if bars and getattr(authority,"operational",False):
            observer=getattr(self.engine,"native_shadow",None)
            if execute:
                from learning.discard_followup import eligible,entry
                if eligible(result):
                    stamp=authority.clock()
                    try:
                        result["discard_probe"]=entry(row,depth,result,stamp)
                        from strategies.intraday import capture as capture_intraday
                        probe=result["discard_probe"]
                        probe["intraday"]=capture_intraday(row,bars,depth,probe,stamp)
                        if row["venue"] in ("dukascopy","alpaca_iex"):
                            from strategies.market_terms import capture as broker_trial
                            try:
                                lot=broker_trial(row,bars,depth,probe,stamp)
                                if lot:
                                    probe["market129"]=lot
                            except (ValueError,TypeError,KeyError,IndexError,ArithmeticError) as fault:
                                probe["lot_error"]=type(fault).__name__
                        from strategies.cost_edge import capture as capture_costs
                        try:
                            compare=capture_costs(row,bars,depth,probe,stamp)
                            if compare:
                                probe["cost128"]=compare
                        except (ValueError,TypeError,KeyError,IndexError,ArithmeticError) as fault:
                            probe["cost_error"]=type(fault).__name__
                    except (ValueError,TypeError,KeyError,ArithmeticError) as exc:
                        result["discard_probe"]={"at":stamp,"error":type(exc).__name__}
            if execute:
                from learning.quote_forecast138 import observe as quote_projection
                paired = quote_projection(bars, depth, result, authority.clock())
                if paired:
                    result["quote_forecast138"] = paired
            if observer and execute:
                observer.submit(str(signal_cycle),row,bars,depth,at,authority.clock(),result)
            from learning.hybrid_tournament_v93 import observe_result
            observe_result(getattr(self.engine,"hybrid_research",None),row,bars,signal_cycle,result,authority.clock())
        return result

    def sample(self, row):
        key = row["market_key"]
        try:
            bars, activity = self.bars(row,include_activity=True)
            meta, book = self.engine.market_orders.quote_book(key)
            nd = meta["native_depth"]
            if not book.current(self.clock()):
                raise ValueError("Precio CHF caducado")
            native = (D(str(nd["bid"])) + D(str(nd["ask"]))) / 2
            source = (
                f"{row['venue']} · {row['market_id']} · cierres 5 min en {row['quote']}"
            )
            return key, dict(
                bars=bars[-32:], allocation_bars=bars, book=book, native=native, source=source, row=row, audit_depth=meta,
                trade_activity=activity
            )
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            IndexError,
            RuntimeError,
            Denied,
        ) as exc:
            result=dict(error=type(exc).__name__ + ": " + str(exc)[:100])
            from paper_trading.valuation_marks import StaleValuationInput
            if isinstance(exc,StaleValuationInput) and exc.failures:
                result["quote_failures"]=dict(exc.failures)
                result["native_fresh"]=exc.native_fresh
            return key,result

    def step(self, *, urgent=False):
        engine = self.engine
        physical = engine.registry.physical
        if physical.profile not in (REQUIRED, ASYNC_PAPER):
            return
        now = self.clock()
        held = list(engine.market_orders.held_keys())
        short = engine.universe.shortlist(now, limit=50)
        rotation = (engine.universe.research_rotation(now) if not urgent and getattr(engine,"autonomous_paper",False)
                    and hasattr(engine.universe,"research_rotation") else [])
        by_key = {r["market_key"]: r for r in (*rotation,*short)}
        measured = physical.recent_markets(now)
        priority = list(
            sorted(
                measured,
                key=lambda k: (not measured[k]["accepted"], -measured[k]["known_at"]),
            )
        )
        if physical.profile == ASYNC_PAPER:
            priority = list(dict.fromkeys([*paper_limits.active_markets(engine.directory,now),*priority]))
        if now >= self.pin_until:
            self.pinned = ()
        for key in set(held) | set(self.pinned) | set(priority):
            row = engine.universe.lookup(key, now)
            if row and row.get("manual_available") and row["venue"] in SUPPORTED:
                by_key[key] = row
            else:
                by_key.pop(key, None)
        queued = [k for k in self.holding_queue(held) if k in by_key]
        priorities = [k for k in (*self.pinned, *priority) if k in by_key]
        candidates = [] if urgent and priorities else short
        keys = diverse_markets(
            [row for row in candidates if row["market_key"] in by_key],
            queued,
            priorities,
            int(now // 60),
            [r["market_key"] for r in rotation if r["venue"] in SUPPORTED and r["market_key"] in by_key],
        )
        with ThreadPoolExecutor(max_workers=4) as pool:
            samples = dict(pool.map(self.sample, [by_key[k] for k in keys]))
        reports = {
            k: dict(status="sin_datos", reason=v["error"],
                    **({a:v[a] for a in ("quote_failures","native_fresh") if a in v}))
            for k, v in samples.items()
            if "error" in v
        }
        clean = {k: v for k, v in samples.items() if "bars" in v}
        if clean:
            self.evaluate(clean, reports, measured)
        if getattr(engine,"autonomous_paper",False) and not self.stop.is_set():
            try:
                self.revisit_displaced(set(samples),reports,measured)
            except (OSError,RuntimeError,sqlite3.Error,ValueError,KeyError,Denied):
                import logging
                logging.getLogger(__name__).exception("Reexamen de oportunidades temporalmente no disponible")
        regime=getattr(engine,"diversified",None)
        if regime and physical.profile==ASYNC_PAPER:
            at=self.clock()
            missing=[]
            for key, sample in samples.items():
                if "error" in sample:
                    row=by_key[key]
                    policy=regime.buy_policy(row["base"],row.get("asset_class"),at)
                    if not policy["allow"] and policy.get("source")=="weekly_crypto_regime":
                        missing.append((key,sample["error"][:100]))
            try:
                self.weekly_study.missing(missing,at)
            except sqlite3.Error as err:
                self.forward.failed(err,at)
        held_set = set(held)
        attempted = [k for k in samples if k in held_set]
        if attempted:
            self.holding_queue(held, attempted)
        inspected = self.audit_measurements(measured, clean, reports)
        self.snapshot = dict(
            status="activo",
            asof=stamp(self.clock()),
            markets=reports,
            shortlist_seen=len(short),
            rotation_researched=[r["market_key"] for r in rotation if r["market_key"] in samples],
            positions_seen=len(held),
            positions_eligible=len(queued),
            positions_attempted=len(attempted),
            positions_with_inputs=len(held_set.intersection(clean)),
            evaluated=len(clean),
            secondary_limit=SECONDARY_LIMIT,
            qpu_batch_limit=QPU_BATCH,
            physical_batch=list(self.pinned),
            physical_decisions=inspected,
            physical_forward=self.forward.activity,
            entry_calibration=self.calibration.state,
        )

    def revisit_displaced(self, normal, reports, measured):
        """Finish the normal market pass first, then resample a displaced, still-live thesis."""
        from backend.qwen_peer import pretrade_enabled
        if not pretrade_enabled(self.engine.directory):
            return
        rechecks=opportunity_recovery.claim(self.path,self.engine._conn,self.clock(),normal)
        samples={}
        for key,(ticket,side,deadline,revision) in rechecks.items():
            now=self.clock()
            if self.stop.is_set() or now >= deadline:
                continue
            row=self.engine.universe.lookup(key,now)
            if not row or not row.get("manual_available") or row.get("venue") not in SUPPORTED:
                continue
            _,sample=self.sample(row)
            if "bars" not in sample:
                continue
            observed=automatic_id(key,self._bar_hash(key,sample["source"],sample["bars"]),side)
            if observed!=ticket:
                opportunity_recovery.forget(self.path,ticket,revision)
                continue
            if self.clock()<deadline:
                samples[key]=dict(sample,recheck_id=ticket,recheck_deadline=deadline,recheck_revision=revision)
        if samples:
            self.evaluate(samples,reports,measured)

    def audit_measurements(self, measured, samples, reports):
        at = self.clock()
        with closing(sqlite3.connect(self.path)) as db, db:
            pending=db.execute("""SELECT DISTINCT market FROM physical_forward WHERE close_at BETWEEN ? AND ?
                               AND (entry_at IS NULL OR exit_at IS NULL)""",(at-60,at+300)).fetchall()
            due_probes = self.calibration.pending(db,at)
            weekly_due = self.weekly_study.pending(db,at)
            for key in ({r[0] for r in pending} | due_probes | weekly_due) & samples.keys():
                sample=samples[key]
                if sample.get("audit_depth"):
                    try:
                        self.forward.observe(db, key, sample["audit_depth"], sample["book"], at)
                        if key in due_probes:
                            self.calibration.observe(db,key,sample["audit_depth"],sample["book"],at)
                        if key in weekly_due:
                            self.weekly_study.observe(db,key,sample["audit_depth"],sample["book"],at)
                    except (ValueError, KeyError, TypeError, ArithmeticError, sqlite3.Error) as err:
                        self.forward.failed(err,at)
            for k, reading in measured.items():
                if k not in reports:
                    continue
                report = reports[k]
                sample = samples.get(k)
                input_hash = self._bar_hash(k, sample["source"], sample["bars"]) if sample else None
                same = bool(sample and input_hash == reading["hash"] and at < reading["expires"])
                facts = dict(
                    job_id=reading["job_id"],
                    market_key=k,
                    side=report.get("side") or "hold",
                    backend=reading["backend"],
                    known_at=stamp(reading["known_at"]),
                    expires_at=stamp(reading["expires"]),
                    same_input=same,
                    input_hash=input_hash,
                    accepted=reading["accepted"],
                    target_pct=reading["target_pct"],
                    quality_reason=reading["reason"],
                    outcome=report["status"],
                    signal_cycle=report.get("signal_cycle"),
                    quantity_before_qpu=report.get("quantity_before_qpu"),
                    quantity_after_qpu=report.get("quantity_after_qpu"),
                    quantity_without_qpu=report.get("quantity_without_qpu"),
                    order_id=report.get("request_id")
                    if report.get("job_id") == reading["job_id"]
                    else None,
                )
                if not same:
                    facts["outcome"] = "entrada_cambiada_o_no_disponible"
                elif not reading["accepted"]:
                    facts["outcome"] = "lectura_inconclusa"
                elif report["status"] in ("ejecutada","objetivo_fisico_alcanzado","qpu_objetivo_cero"):
                    if report.get("decision_job_id") != reading["job_id"]:
                        facts.update(outcome="dictamen_no_aplicado", quantity_without_qpu=None,
                                     quantity_after_qpu=None, order_id=None)
                    elif facts["quantity_without_qpu"] is not None:
                        facts["baseline_sizing_version"] = 2
                        facts["study_source_hash"] = self.study_source_hash
                        facts["study_policy"] = {
                            "profile": getattr(self.engine.registry,"quantum_profile",None),
                            "cost_guard": bool(getattr(self.engine,"cost_guard",False)),
                            "venue_fee_reserve": bool(getattr(self.engine,"reserve_entry_fees",False)),
                        }
                report["physical_evaluation"] = facts
                if report.get("provider_measurements"):
                    # The IBM-only control omits the photonic constraint on this cohort.
                    facts.update(outcome="varios_proveedores",quantity_without_qpu=None)
                try:
                    self.forward.record(db, facts, sample, at)
                except (ValueError, KeyError, TypeError, ArithmeticError, sqlite3.Error) as err:
                    self.forward.failed(err,at)
                db.execute(
                    """INSERT INTO physical_decisions VALUES(?,?,?,?,?,?,?)
                    ON CONFLICT(job,market,side,outcome) DO UPDATE SET last_at=excluded.last_at,payload=excluded.payload""",
                    (
                        reading["job_id"],
                        k,
                        facts["side"],
                        facts["outcome"],
                        at,
                        at,
                        json.dumps(facts),
                    ),
                )
            self.forward.coverage(db,at)
            return [
                dict(json.loads(row[0]), at=stamp(row[1]))
                for row in db.execute(
                    "SELECT payload,last_at FROM physical_decisions ORDER BY last_at DESC,job,market LIMIT 16"
                )
            ]

    def evaluate(self, samples, reports, measured):
        engine = self.engine
        state = engine.state()
        now = self.clock()
        self._admission_reviewed=False
        self._evaluate(samples,reports,measured,state,now)
        if self._admission_reviewed and engine.registry.quantum_profile==ASYNC_PAPER:
            self.study_weekly_blocks(samples,reports,state)

    def _evaluate(self,samples,reports,measured,state,now):
        engine=self.engine
        signals = (
            engine.registry.signals(str(state["signal_cycle"]))
            if state.get("signal_cycle")
            else {}
        )
        # Role suspension applies equally to the extended universe.
        core_op = (
            engine.registry.quantum(str(state["signal_cycle"]))
            if state.get("signal_cycle")
            else {}
        )
        cutoff = state.get("signal_asof")
        if (
            not signals
            or (not core_op and engine.registry.quantum_profile == REQUIRED)
            or not cutoff
            or not 0 <= now - datetime.fromisoformat(cutoff).timestamp() <= 120
        ):
            reports.update({k: dict(status="esperando_agentes") for k in samples})
            return
        if (
            state["halted"]
            or not state.get("asof")
            or not 0 <= now - datetime.fromisoformat(state["asof"]).timestamp() <= 120
        ):
            reports.update(
                {k: dict(status="riesgo_o_cartera_caducada") for k in samples}
            )
            return
        proposals, watch = {}, {}
        prefetch = engine.registry.quantum_profile == ASYNC_PAPER and getattr(engine.registry.physical, "enabled", False)
        for key, sample in samples.items():
            try:
                context, report = self.screen(
                    key, sample, state, now, measured.get(key),
                    **({"watch": watch} if prefetch else {}),
                )
                reports[key] = report
                if context:
                    proposals[key] = context
            except (OSError, ValueError, TypeError, KeyError, Denied) as exc:
                reports[key] = dict(status="aplazada", reason=str(exc)[:100])
        watch=self.admit_entries(samples,proposals,reports,watch,now,state)
        if self.pinned and engine.registry.quantum_profile == REQUIRED:
            group = [k for k in self.pinned if k in samples]
            if len(group) != len(self.pinned):
                return
        else:
            # Revisit providers whose physical result is about to expire before ordinary
            # research. consider() still verifies proposal, direction and input fingerprint.
            active_providers = set()
            if proposals and engine.registry.quantum_profile == ASYNC_PAPER:
                active_providers.update(paper_limits.active_markets(engine.directory, now))
            group = sorted(
                proposals,
                key=lambda k: (
                    not (k in active_providers or measured.get(k, {}).get("accepted", False)),
                    proposals[k]["side"] != "sell",
                    -proposals[k]["net"],
                    k,
                ),
            )[:QPU_BATCH]
        research, requested, early_op = [], set(), None
        if prefetch and (watch or proposals):
            try:
                research, requested, early_op = self.prime(samples, proposals, watch, measured, now)
            except (OSError, sqlite3.Error, ValueError, KeyError):
                # Retain the normal actionable path if an unrelated watch candidate loses data.
                prefetch = False
        if not group:
            return
        op = early_op if research == group else self.opinion(group, samples, now)
        dispatched = False
        for key in group:
            if key not in proposals:
                continue
            try:
                reports[key] = self.consider(
                    key, samples[key], op, state, now, proposals[key], reports[key],
                    prefetched=key in requested if prefetch else None,
                )
                dispatched |= bool(reports[key].get("qpu_requested"))
            except (OSError, RuntimeError, ValueError, KeyError, Denied) as exc:
                reports[key] = dict(
                    reports[key],status="aplazada", reason=type(exc).__name__ + ": " + str(exc)[:100]
                )
        if dispatched and not prefetch:
            self.pinned = tuple(group)
            self.pin_until = min(samples[k]["bars"][-1][0] for k in group) + 300

    def admit_entries(self,samples,proposals,reports,watch,now,state=None):
        try:
            admission=self.calibration.policy(now)
        except sqlite3.Error as err:
            self.forward.failed(err,now)
            admission={**self.calibration.state,"buys_allowed":False,"status":"calibracion_no_disponible"}
        else:
            self._admission_reviewed=True
        buys=sorted(k for k,context in proposals.items() if context["side"]=="buy")
        if buys:
            from backend.verdicts import readonly
            try:
                with closing(sqlite3.connect(self.path,timeout=.25)) as journal,journal,closing(readonly(self.calibration.wallet)) as wallet:
                    for k in buys:
                        try:
                            s=samples[k]
                            fingerprint=self._bar_hash(k,s["source"],s["bars"])
                            from backend.qwen_peer import source_roles
                            prospect=dict(reports[k],forward_source_roles=source_roles(proposals[k].get("verdict")))
                            self.calibration.record(journal,wallet,k,automatic_id(k,fingerprint,"buy"),s,prospect,admission,now)
                        except (ValueError,TypeError,KeyError,ArithmeticError) as err:
                            self.forward.failed(err,now)
            except (OSError,ValueError,TypeError,KeyError,ArithmeticError,sqlite3.Error) as err:
                self.forward.failed(err,now)
        if not admission["buys_allowed"]:
            for k in buys:
                del proposals[k]
                reports[k] = dict(reports[k],status="proteccion_calibracion",calibration_block=admission.get("block"),
                                  calibration_state=admission["status"],calibration_shadow_quantity=reports[k].get("quantity_before_qpu"),
                                  quantity_before_qpu=None)
            watch={k:v for k,v in watch.items() if v[0]!="buy"}
        elif admission.get("max_asset_pct") is not None and not getattr(self.engine, "autonomous_paper", False):
            watch={k:v for k,v in watch.items() if v[0]!="buy"}
            pilot_buys = [key for key in buys if (reports[key].get("weekly_policy") or {}).get("budget_mode") != "validated"]
            if pilot_buys:
                self._size_pilot(samples,proposals,reports,pilot_buys,state or self.engine.state(),admission)
        return watch

    def _size_pilot(self,samples,proposals,reports,buys,state,admission):
        cap=admission["max_asset_pct"]
        limit=D(str(state["equity_chf"]))*D(str(cap))/100
        used={}
        for balance in state["balances"]:
            base=balance["asset"]
            used[base]=used.get(base,D(0))+D(str(balance["value_chf"]))
        for key in sorted(buys,key=lambda k:(-proposals[k]["net"],k)):
            context=proposals[key]
            row,book=samples[key]["row"],samples[key]["book"]
            base=row["base"]
            room=max(D(0),limit-used.get(base,D(0)))
            args,decision=self._pilot_order(key,context,book,cap,room)
            reports[key].update(calibration_shadow_quantity=reports[key]["quantity_before_qpu"],
                                quantity_before_qpu=decision["quantity"] if decision else None,
                                calibration_max_asset_pct=cap,calibration_block=admission.get("block"))
            if not decision:
                reports[key]["status"]="limite_piloto_calibracion"
                del proposals[key]
                continue
            comparison=context.get("comparison_candidate")
            if comparison is not None:
                # The budget left by higher-ranked instruments is common to the pair.
                try:
                    _, baseline=self._pilot_order(key,comparison,book,cap,room)
                    context["comparison_quantity"]=baseline["quantity"] if baseline else "0"
                except (ValueError,KeyError,TypeError,ArithmeticError,Denied) as err:
                    self.forward.failed(err,self.clock())
                    context["comparison_quantity"]=None
            strength=abs(decision.get("adjusted_edge_pct",decision["edge_pct"]))/100
            cost=decision["roundtrip_cost_pct"]/100
            context.update(args=args,pilot_cap_pct=cap,strength=strength,cost=cost,
                           net=100*(strength-(1.25 if args["cost_guard"] else 1)*cost))
            used[base]=used.get(base,D(0))+D(decision["quantity"])*book.mid

    @staticmethod
    def _pilot_order(key,context,book,cap,room):
        args={**context["args"],"cash_chf":min(D(str(context["args"]["cash_chf"])),room)}
        ceiling=min(cap,context["weekly_cap_pct"]) if context.get("weekly_cap_pct") is not None else cap
        order=scan(key,context["series"],book,**args,max_buy_target_pct=ceiling)["selected"] if room else None
        return args,order

    def study_weekly_blocks(self,samples,reports,state):
        # All live consideration, IBM requests and order writes finish before research starts.
        eligible=[k for k,r in reports.items() if k in samples and r.get("side")=="buy" and
                  r.get("status")=="weekly_regime_protection" and (r.get("weekly_policy") or {}).get("source")=="weekly_crypto_regime"]
        if not eligible:
            return
        from backend.verdicts import readonly
        try:
            with closing(sqlite3.connect(self.path,timeout=.25)) as journal,journal,closing(readonly(self.calibration.wallet)) as wallet:
                for key in eligible:
                    sample=samples[key]
                    source=reports[key]
                    at=self.clock()
                    fp=self._bar_hash(key,sample["source"],sample["bars"])
                    try:
                        review=self._weekly_comparison(key,sample,state,at,source["weekly_policy"],source)
                    except (OSError,ValueError,TypeError,KeyError,ArithmeticError,sqlite3.Error,Denied):
                        review={"status":"datos_no_verificables"}
                    self.weekly_study.assess(journal,wallet,self.engine.market_orders,key,automatic_id(key,fp,"buy"),sample,review,self.calibration.state,self.clock())
        except (OSError,ValueError,TypeError,KeyError,ArithmeticError,sqlite3.Error) as err:
            self.forward.failed(err,self.clock())

    def _bar_hash(self, key, source, bars):
        return bar_hash(key, source, bars, autonomous=getattr(self.engine, "autonomous_paper", False))

    def opinion(self, group, samples, now):
        histories = {k: samples[k]["bars"] for k in group}
        _, metrics = allocation(dict(
            model_version=3 if getattr(self.engine, "autonomous_paper", False) else 2,
            asof=stamp(now), bars=histories, source="Mercados spot · retorno nativo",
            sources={k: samples[k]["source"] for k in group},
        ))
        return self.engine.registry.physical.prepare(metrics["allocation"], histories)

    def prime(self, samples, proposals, watch, measured, now):
        """Queue one batch from closed bars before any actionable order goes to preview."""
        with closing(sqlite3.connect(self.path)) as db:
            previous = db.execute(
                """SELECT market,id,at FROM attempts WHERE status='executed'
                AND at BETWEEN ? AND ? ORDER BY at""", (now - 3 * 300, now),
            ).fetchall()
        completed = {request_id for _, request_id, _ in previous}
        recent = {k: at for k, at in self.last_demand.items() if now - 900 <= at <= now}
        for key, _, at in previous:
            recent[key] = max(recent.get(key, 0), at)
        self.last_demand = {**recent, **dict.fromkeys(proposals, now)}
        demand = dict(watch)
        for key, p in proposals.items():
            demand[key] = (p["side"], p["strength"], p["cost"], False)
        for key in list(demand):
            reading = measured.get(key, {})
            s = samples[key]
            fingerprint = self._bar_hash(key, s["source"], s["bars"])
            if (s["bars"][-1][0] + 300 <= now
                    or automatic_id(key, fingerprint, demand[key][0]) in completed
                    or (reading.get("known_at", math.inf) <= now < reading.get("expires", 0)
                        and reading.get("hash") == fingerprint)):
                # The grace period is for using completed results, not starting anticipatory jobs.
                # A matching inconclusive measurement also consumes this research opportunity.
                del demand[key]
        if not demand:
            return [], set(), None
        if self.pinned and now < self.pin_until:
            # Keep the in-flight cohort stable even if the discovery ranking changes.
            if not all(k in samples for k in self.pinned):
                return [], set(), None
            group = list(self.pinned)
        else:
            def priority(k):
                side, strength, cost, conditional = demand[k]
                return (side != "sell", k not in recent, conditional,
                        -recent.get(k, 0), -strength / max(cost, 1e-8), k)
            ordered = sorted(demand, key=priority)
            group = ordered[:QPU_BATCH]
            if all(demand[k][3] for k in group):
                actual = next((k for k in ordered if not demand[k][3]), None)
                if actual is not None:
                    group[-1] = actual
        op = self.opinion(group, samples, now)
        physical = self.engine.registry.physical
        requested = set()
        for key in group:
            if key not in demand or op["assets"][key].get("physical_state") == "inconcluso":
                continue
            side, strength, cost, conditional = demand[key]
            if physical.request(op["proposal_batch_hash"], key, side, strength, cost,
                                speculative=conditional):
                requested.add(key)
        if requested:
            self.pinned = tuple(group)
            self.pin_until = min(samples[k]["bars"][-1][0] for k in group) + 300
        return group, requested, op

    def screen(self, key, sample, state, now, reading=None, *, watch=None):
        row, book, native, hist = (sample[k] for k in ("row", "book", "native", "bars"))
        # Multiplying all historical native prices by today's common conversion
        # leaves every native return invariant; it does not invent historical FX.
        series = [r[1] for r in hist]
        technique = technical({"history": {key: series + [float(native)]}})[1]
        side = technique["signals"][key]
        conditional = side == "hold"
        report = dict(
            status="espera",
            side=side,
            source=sample["source"],
            close_at=stamp(hist[-1][0]),
            bars=len(series),
            source_price=row["quote"],
            account_currency="CHF",
            snapshot_research_rotation=bool(row.get("research_only_screen")),
        )
        if getattr(self.engine, "autonomous_paper", False):
            held = self.engine.market_orders.position_units(key)
            side, evidence = self.engine.hybrid_direction(
                key, sample.get("allocation_bars", hist), book, now, side,
                state["equity_chf"], state["cash_chf"], held, legs=1 if row["quote"] == "CHF" else 2
            )
            report.update(technical_signal=technique["signals"][key], side=side,
                          hybrid_allocation=dict(evidence, quote_currency=row["quote"]))
            if side == "hold":
                return None, report
            conditional = False
        if conditional:
            if watch is None or len(series) < 6 or not book.current(now):
                return None, report
            # Only the direction is conditional. Economics use the observed touch and real funds.
            move = technique["change"][key]
            held = self.engine.market_orders.position_units(key)
            if held > 0 and (move <= 0 or series[-1] < series[-2]):
                side = "sell"
            elif move >= 0 and series[-1] > series[-2]:
                side = "buy"
            else:
                return None, report
        slow = None if getattr(self.engine, "autonomous_paper", False) else getattr(self.engine,"diversified",None)
        regime = independent_regime = None
        measured = bool(reading and reading.get("accepted") and reading["known_at"] <= now < reading["expires"]
                        and reading["hash"] == self._bar_hash(key, sample["source"], hist))
        verdict = None
        if measured or (slow and side == "buy"):
            verdict = self.engine.registry.committee_for_external(str(state["signal_cycle"]), key, side,
                                                                  now=now, base=row["base"], venue=row["venue"])
        independent = without_stale_hardware(verdict) if measured and verdict else verdict
        # A neutral hardware vote usually leaves the paper size identical. Removing
        # the only active vote can also remove eligibility for the weekly pilot.
        changed_vote = independent is not verdict and (independent["factor"] != verdict["factor"]
                                                        or not independent["applied"])
        compare = measured and (side == "sell" or changed_vote)
        comparison_available = True
        if slow and side=="buy":
            if compare:
                prior = slow.buy_policy(row["base"], row.get("asset_class"), now)
                slow = SimpleNamespace(buy_policy=lambda *unused: prior)
            with self.engine._conn() as db:
                regime = weekly_budget.effective(db, slow, row["base"], row.get("asset_class"), now, verdict, key,
                                                 market=row, book=book)
                if compare:
                    try:
                        independent_regime = weekly_budget.effective(db, slow, row["base"], row.get("asset_class"),
                                                                     now, independent, key, market=row, book=book)
                    except (ValueError,KeyError,TypeError,ArithmeticError,sqlite3.Error) as err:
                        self.forward.failed(err,now)
                        comparison_available = False
        if regime:
            report["weekly_policy"] = regime
            if not regime["allow"]:
                return None, dict(report,status="weekly_regime_protection")
        candidate, report = self._candidate(key,sample,state,now,reading,watch,side,conditional,regime,report,verdict)
        if candidate and measured:
            candidate["comparison_job_id"] = reading["job_id"]
            if not comparison_available:
                candidate["comparison_quantity"] = None
            elif compare:
                candidate["comparison_quantity"] = "0"
                if not independent_regime or independent_regime["allow"]:
                    try:
                        shadow, result = self._candidate(key,sample,state,now,None,None,side,False,independent_regime,
                            {},independent,held=candidate["args"]["held_units"])
                        candidate["comparison_candidate"] = shadow
                        candidate["comparison_quantity"] = result.get("quantity_before_qpu") or "0"
                    except (ValueError,KeyError,TypeError,ArithmeticError,sqlite3.Error,Denied) as err:
                        self.forward.failed(err,now)
                        candidate["comparison_quantity"] = None
        return candidate, report

    def _weekly_comparison(self,key,sample,state,now,regime,report):
        row, hist = sample["row"], sample["bars"]
        if (not regime["known"]<=now<regime["expires"] or
                any(not close<=known<=now for close,_,known in hist)):
            return {"status":"procedencia_temporal_no_verificada"}
        news=state.get("news_gate") or {}
        if not news.get("fresh"):
            return {"status":"noticias_caducadas"}
        _,study=self._candidate(key,sample,state,now,None,None,"buy",False,None,dict(report))
        deadlines=[regime["expires"],*(datetime.fromisoformat(state[k]).timestamp()+120 for k in ("asof","signal_asof"))]
        if news.get("received_at") and news.get("max_age_s") is not None:
            deadlines.append(datetime.fromisoformat(news["received_at"]).timestamp()+news["max_age_s"])
        study["study_facts"]={"weekly":regime,"check_market_minimum":True,"expires_at":min(deadlines),
                              "committee_factor":study.get("factor"),"close_at":hist[-1][0],
                              "closes_known_at":max(r[2] for r in hist),"decision_at":now,
                              "quantity_step":row.get("quantity_step"),"min_quantity":row.get("min_quantity"),"min_quote":row.get("min_quote")}
        if study["status"]=="espera" and study.get("rejected"):
            study["status"]="sin_orden_tras_costes_y_tamano"
        return study

    def record_committee(self, market, side, cycle, at, verdict, readings=None):
        """Keep a bounded record of actual committee calls, including rejected proposals."""
        if not verdict or not verdict.get("contributors"):
            return
        key = (market, side, cycle)
        with self.committee_lock:
            previous = self.committee_history.get(key)
            item = dict(market=market, side=side, signal_cycle=cycle, at=at, verdict=verdict)
            if readings is not None:
                item["provider_measurements"] = readings
            elif previous and previous["at"] == at:
                item["provider_measurements"] = previous.get("provider_measurements", [])
            self.committee_history[key] = item
            self.committee_history.move_to_end(key)
            if len(self.committee_history) > 48:
                self.committee_history.popitem(last=False)

    def recent_committees(self):
        with self.committee_lock:
            return list(reversed(self.committee_history.values()))

    def _candidate(self,key,sample,state,now,reading,watch,side,conditional,regime,report,verdict=None,*,held=None):
        row, book, native, hist = (sample[k] for k in ("row","book","native","bars"))
        series=[r[1] for r in hist]
        if side=="buy" and row["venue"] in ENDPOINTS and getattr(self.engine,"cost_guard",False):
            recent=sample.get("trade_activity") or []
            if hist[-1][0]!=int(now//300)*300:
                return None, dict(report,status="esperando_ultimo_cierre_de_plaza")
            if not recent or recent[-1] != 1 or sum(x == 1 for x in recent) < 2:
                # The last-traded price can repeat for several empty venue intervals.
                # Preserve all calendar bars for risk reductions and for QPU fingerprints.
                return None, dict(report,status="velas_sin_negociacion_confirmada",
                                  recent_traded_bars=sum(x==1 for x in recent),last_bar_traded=bool(recent and recent[-1]==1))
        verdict = verdict or self.engine.registry.committee_for_external(
            str(state["signal_cycle"]),
            key,
            side,
            now=now,
            base=row["base"],
            venue=row["venue"],
        )
        self.record_committee(key, side, state["signal_cycle"], now, verdict)
        if not verdict or verdict["veto"]:
            if conditional:
                return None, report
            return None, dict(
                report, status="veto_comite", signal_cycle=state["signal_cycle"]
            )
        if held is None:
            held = self.engine.market_orders.position_units(key)
        cash = state["cash_chf"]
        if side=="buy":
            limits=campaign_limits.allowance(state.get("campaign_exposure"),row["base"],row["venue"])
            if limits:cash=min(D(str(cash)),D(limits["permitted_cents"])/100)
        risk = state.get("aggregate_risk") or {}
        if side=="buy" and risk.get("recovery_cash_cap_minor") is not None:
            cash=min(D(str(cash)),D(risk["recovery_cash_cap_minor"])/100)
        if side == "buy" and "spendable_chf" in risk and not getattr(self.engine, "autonomous_paper", False):
            cash = min(D(str(cash)), D(str(risk["spendable_chf"])))
        if regime and regime.get("budget_mode") and regime.get("cap_pct") is not None:
            maximum = D(str(state["equity_chf"])) * D(str(regime["cap_pct"])) / 100
            used = sum(D(str(b["value_chf"])) for b in state.get("balances", ()) if b["asset"] == row["base"])
            cash = min(D(str(cash)), max(D(0), maximum - used))
        if regime and regime.get("crypto_cap_pct") is not None:
            limit_chf = D(str(state["equity_chf"])) * D(str(regime["crypto_cap_pct"])) / 100
            # Older account snapshots only identify total non-cash exposure.
            noncash = D(str(state["equity_chf"])) - D(str(state["cash_chf"]))
            used_chf = D(str(risk.get("directional_crypto_chf", noncash)))
            cash = min(D(str(cash)), max(D(0), limit_chf - used_chf))
        if regime and regime.get("budget_mode"):
            report["weekly_available_chf"] = float(cash)
            report["weekly_min_gap_chf"] = MIN_TARGET_CENTS / 100
        if regime and (regime.get("crypto_cap_pct") is not None or regime.get("cap_pct") is not None) and not cash:
            return None, dict(report, status="weekly_regime_protection")
        args = dict(
            now=now,
            signal=side,
            cash_chf=cash,
            equity_chf=state["equity_chf"],
            held_units=held,
            can_buy=bool(state.get("news_gate", {}).get("fresh")),
            committee_factor=verdict["factor"],
            cost_guard=getattr(self.engine, "cost_guard", False),
            tactical_buy_target_pct=regime.get("cap_pct") if regime and regime.get("budget_mode") else None,
            confirm_signal_cost=True,
            cost_reserve=entry_reserve(row) if side=="buy" and getattr(self.engine,"reserve_entry_fees",False) else None,
            market_lot=sample.get("audit_depth"),
            legs=1 if row["quote"] == "CHF" else 2,
            quantity_step=row.get("quantity_step")
            or ("1" if row["venue"] == "alpaca_iex" else None),
        )
        if getattr(self.engine, "autonomous_paper", False):
            evidence, fraction = self.engine.hybrid_proposal(
                key, sample.get("allocation_bars", hist), book, now, side, verdict, state["equity_chf"], cash, held, legs=args["legs"]
            )
            report["hybrid_allocation"] = dict(evidence, quote_currency=row["quote"])
            args.update(autonomous=True, allocation_fraction=fraction)
        series = [p * float(book.mid / native) for p in series]
        reduction = {}
        if (side == "sell" and reading and reading.get("accepted")
                and reading["known_at"] <= now < reading["expires"]
                and reading["hash"] == self._bar_hash(key, sample["source"], hist)):
            reduction["physical_target_pct"] = reading["target_pct"]
        def observe(side, strength, cost):
            old = watch.get(key)
            if not old or strength / cost > old[1] / old[2]:
                watch[key] = (side, strength, cost, True)

        slow_cap = regime.get("cap_pct") if regime else None
        potential = scan(key, series, book, **args, **reduction, max_buy_target_pct=slow_cap,
                         observe_cost_margin=observe if watch is not None else None)
        if args["cost_reserve"]:
            report["entry_fee_reserve"] = describe_entry_fees(args["cost_reserve"])
        if potential.get("lot_blockers"):
            report["lot_blockers"] = potential["lot_blockers"]
        order = potential["selected"]
        if order and side == "buy" and args["cost_guard"]:
            from backend.verdicts import readonly
            from paper_trading.market_orders import check_exit_capacity
            from paper_trading.v2_market import SCALE

            whole_position = int((D(str(held)) + D(order["quantity"])) * SCALE)
            try:
                with closing(readonly(self.calibration.wallet)) as wallet:
                    check_exit_capacity(wallet, sample["audit_depth"], whole_position)
            except Denied as exc:
                if watch is not None:
                    watch.pop(key, None)
                return None, dict(report, status="exit_depth", reason=exc.reason)
        if order:
            strength = abs(order.get("adjusted_edge_pct", order["edge_pct"])) / 100
            cost = order["roundtrip_cost_pct"] / 100
        if conditional:
            if order:
                observe(side, strength, cost)
            return None, report
        report.update(
            signal_cycle=state["signal_cycle"],
            factor=verdict["factor"],
            candidates=potential["candidates"],
            feasible=potential["unique_feasible"],
            rejected=potential["rejected"],
            quantity_before_qpu=order["quantity"] if order else None,
        )
        if not order:
            if potential.get("lot_blockers"):
                return None, dict(report,status="Lotes descartados. "+" / ".join(sorted(potential["lot_blockers"])))
            return None, report
        return dict(
            side=side,
            strength=strength,
            cost=cost,
            series=series,
            args=args,
            weekly_cap_pct=slow_cap,
            verdict=verdict,
            net=abs(order.get("adjusted_edge_pct", order["edge_pct"])) -
                (1.25 if args["cost_guard"] and side == "buy" else 1) * order["roundtrip_cost_pct"],
        ), dict(report, status="preseleccion")

    def consider(self, key, sample, op, state, now, context, report, *, prefetched=None):
        book, side = sample["book"], context["side"]
        asset = op["assets"][key]
        physical = self.engine.registry.physical
        asynchronous = physical.profile == ASYNC_PAPER
        fp = self._bar_hash(key, sample["source"], sample["bars"])
        valid = hardware_permission(op, key, now, fp)
        qstatus = "dictamen_fisico" if valid else "sin_dictamen_qpu"
        report = dict(
            report,
            batch_hash=op["proposal_batch_hash"],
            quantum_status=qstatus,
            physical_state=asset.get("physical_state"),
        )
        request_id = automatic_id(key, fp, side)
        recheck=sample.get("recheck_id")
        if recheck and (recheck!=request_id or self.clock()>=sample["recheck_deadline"]):
            opportunity_recovery.forget(self.path,recheck,sample["recheck_revision"])
            return dict(report,status="oportunidad_sustituida_o_caducada")
        with closing(sqlite3.connect(self.path)) as db:
            done = db.execute(
                "SELECT status FROM attempts WHERE id=?", (request_id,)
            ).fetchone()
        if done and done[0] == "executed":
            return dict(report, status="ya_ejecutada")
        if done:
            fill=opportunity_recovery.committed_fill(self.engine._conn,request_id,key,side)
            if fill is not None:
                with closing(sqlite3.connect(self.path)) as journal,journal:
                    self._record_execution(journal,request_id,fill)
                opportunity_recovery.completed(self.path,request_id)
                return dict(report,status="ya_ejecutada")
        if valid:
            report["decision_job_id"] = asset["physical_job_id"]
            if context.get("comparison_job_id") == report["decision_job_id"]:
                report["quantity_without_qpu"] = context.get("comparison_quantity",report.get("quantity_before_qpu"))
        ibm_reading = [dict(provider="IBM Quantum", backend=op.get("hardware", {}).get("backend"), job_id=asset["physical_job_id"],
                            target_pct=asset["physical_target_pct"], input_hash=fp, instrument=key, side=side,
                            received=asset["physical_known_at"], expires=asset["physical_expires_at"])] if valid else []
        self.record_committee(key, side, state["signal_cycle"], now, context["verdict"], ibm_reading)
        ceiling = asset["max_buy_target_pct"] if valid else 12 if asynchronous else asset.get("local_buy_target_pct", 0)
        if getattr(self.engine, "autonomous_paper", False) and not valid and asynchronous:
            ceiling = None
        caps = (ceiling, context.get("weekly_cap_pct"), context.get("pilot_cap_pct"))
        ceiling = min((cap for cap in caps if cap is not None), default=None)
        scan_args = dict(
            **context["args"],
            max_buy_target_pct=ceiling,
            **({"physical_target_pct": asset["physical_target_pct"]} if valid else {}),
        )
        potential = scan(
            key,
            context["series"],
            book,
            **scan_args,
        )
        readings = []
        if asynchronous:
            opportunity = belenos_decision.opportunity(op,key,side,fp,now)
            if potential["selected"] or paper_limits.strict(self.engine):
                belenos_decision.offer(self.engine.directory,opportunity,key,side,now,potential["selected"] is None,
                                       context["strength"],context["cost"])
            readings = paper_limits.readings(self.engine.directory,opportunity,key,side,now)
            if readings:
                from backend.verdicts import readonly
                with closing(readonly(self.engine.db)) as wallet:
                    def admissible(order):
                        try:
                            self.engine.market_orders._terms(wallet,sample["audit_depth"],book,side,
                                self.engine.market_orders._digest_inputs(side,order["quantity"]),now,automatic=True,
                                persist_observations=False,committee=context["verdict"])
                            return order["quantity"]
                        except Denied:
                            return "0"
                    potential, readings = paper_limits.compare(readings,side,potential,
                        lambda target: scan(key,context["series"],book,**scan_args,provider_target_pct=target),admissible)
                report["provider_measurements"] = readings
                self.record_committee(key, side, state["signal_cycle"], now, context["verdict"], [*ibm_reading,*readings])
                for reading in readings:
                    if reading["provider"] == paper_limits.QUANDELA:
                        report["belenos"] = reading
        if paper_limits.strict(self.engine):
            quorum = paper_limits.quorum(readings, valid)
            report["provider_quorum"] = quorum
            if quorum["missing"] and potential["selected"] is not None:
                requested = prefetched or (not valid and getattr(physical,"enabled",False)
                    and physical.request(op["proposal_batch_hash"],key,side,context["strength"],context["cost"]))
                return dict(report,status="esperando_cuatro_qpu",qpu_requested=bool(requested))
        order = potential["selected"]
        report["quantity_after_qpu"] = order["quantity"] if order and valid else None
        if not order:
            if readings:
                with closing(sqlite3.connect(self.path)) as db, db:
                    for reading in readings:
                        paper_limits.record(db,reading,self.clock(),"0")
                return dict(report,status="objetivo_belenos_alcanzado" if len(readings)==1 and
                            readings[0]["provider"]==paper_limits.QUANDELA else "objetivo_qpu_alcanzado")
            return dict(
                report,
                status="qpu_objetivo_cero"
                if valid and asset["physical_target_pct"] == 0 and side == "buy"
                else "objetivo_fisico_alcanzado"
                if valid
                else "sin_orden_viable",
            )
        orders = self.engine.market_orders
        preview_options = {"automatic": True} if getattr(self.engine, "autonomous_paper", False) else {}
        preview = orders.preview(key, side, order["quantity"], **preview_options)
        if (
            side == "buy"
            and preview["gross_chf"] + preview["fee_chf"]
            > order["gross_chf"] + order["fee_chf"]
            or side == "sell"
            and preview["gross_chf"] - preview["fee_chf"]
            < order["gross_chf"] - order["fee_chf"]
        ):
            return dict(report, status="precio_cambiado")
        signal_deadline = datetime.fromisoformat(state["signal_asof"]).timestamp() + 120
        deadline = min(
            signal_deadline, datetime.fromisoformat(state["asof"]).timestamp() + 120
        )
        if recheck:
            deadline=min(deadline,sample["recheck_deadline"])
        # Apply the same deadline at preview, authorization and atomic ledger commit.
        for reading in [*ibm_reading, *readings]:
            deadline = min(deadline, reading["expires"])
        if side == "buy":
            latest_news = self.engine.registry.news(now=self.clock())
            if not latest_news.get("fresh"):
                return dict(report, status="noticias_caducadas")
            if latest_news.get("received_at"):
                deadline = min(
                    deadline,
                    datetime.fromisoformat(latest_news["received_at"]).timestamp()
                    + latest_news["max_age_s"],
                )
        at = self.clock()
        if at >= deadline or not book.current(at):
            return dict(report, status="caducada")
        requested = prefetched
        if prefetched is None:
            requested = (
                not valid and asset.get("physical_state") != "inconcluso" and physical.enabled
                and physical.request(op["proposal_batch_hash"], key, side,
                                     context["strength"], context["cost"])
            )
        if not valid and not asynchronous:
            return dict(
                report,
                status="qpu_inconclusa"
                if asset.get("physical_state") == "inconcluso"
                else "esperando_qpu",
                qpu_requested=requested,
            )
        committee = dict(
            context["verdict"],
            asset=key,
            side=side,
            profile=physical.profile,
            quantum_status=qstatus,
            signal_cycle=state["signal_cycle"],
            data_at=signal_deadline - 120,
            decision_at=at,
            expires_at=deadline,
            input_hash=fp,
            raw_target_pct=order["raw_target_pct"],
            target_pct_after_committee=order["target_pct_after_committee"],
        )
        if "hybrid_allocation" in report:
            committee["hybrid_allocation"] = report["hybrid_allocation"]
        if readings:
            committee["provider_measurements"] = readings
            if "belenos" in report:
                committee["belenos"] = report["belenos"]
            committee["expires_at"] = min(committee["expires_at"],*(r["expires"] for r in readings))
        if "provider_quorum" in report:
            committee["provider_quorum"] = report["provider_quorum"]
        native_depth = sample.get("audit_depth", {}).get("native_depth")
        if report.get("weekly_policy"):
            committee["weekly_policy"] = report["weekly_policy"]
        if report.get("calibration_max_asset_pct") is not None:
            committee["calibration_sizing"]={k:report.get(k) for k in (
                "calibration_shadow_quantity","quantity_before_qpu","calibration_max_asset_pct","calibration_block")}
        if native_depth:
            history = sample["bars"]
            committee["signal_evidence"] = {
                "source": sample["source"], "quote_currency": sample["row"]["quote"],
                "native_book": {k:native_depth[k] for k in ("bid","ask","bid_at","ask_at","received_at")},
                "last_closes": [{"close_at":t,"known_at":known,"price":p} for t,p,known in history[-5:]],
                "recent_traded_bars":sample.get("trade_activity"),
                "signal_change_pct":100*(float(sample["native"])/history[-min(5,len(history))][1]-1),
                "rule":order["rule"],"window":order["window"],"rule_edge_pct":order["edge_pct"],
                "roundtrip_cost_pct":order["roundtrip_cost_pct"],
                **({"entry_fee_reserve":order["entry_fee_reserve"],"paper_roundtrip_cost_pct":order["paper_roundtrip_cost_pct"]}
                   if "entry_fee_reserve" in order else {}),
                "execution_legs":context["args"].get("legs",1),
            }
        receipt = (
            dict(
                job_id=asset["physical_job_id"],
                backend=asset["physical_backend"],
                input_hash=fp,
                asset=key,
                decision_at=at,
                expires_at=min(asset["physical_expires_at"], deadline),
                target_pct=asset["physical_target_pct"],
                model_version=op["model_version"],
                profile=physical.profile,
                physical=True,
                committee=committee,
            )
            if valid
            else None
        )
        if valid and not hardware_permission(op, key, at, fp):
            return dict(report, status="caducada")
        revision=None
        if getattr(self.engine, "autonomous_paper", False):
            from learning.qwen_rules import final_decision, record_decision
            decision = final_decision(key,side,at,order["quantity"],ibm_reading+list(readings or []))
            decision["evidence"]=dict(route="extended",book=book.record(),expires=committee["expires_at"],
                                      edge_pct=order["edge_pct"],roundtrip_cost_pct=order["roundtrip_cost_pct"],
                                      target_pct=order["target_pct_after_committee"],
                                      equity_chf=str(state["equity_chf"]), cash_chf=str(state["cash_chf"]),
                                      gross_chf=str(preview["gross_chf"]), fee_chf=str(preview["fee_chf"]))
            if preview.get("campaign_limits") and decision["action"] == "pass":
                from learning.local_python_cycles import veto
                if veto(self.engine.directory, key, side, at):
                    decision.update(action="wait", authority="local_python_forward", rule=key,
                                    reason="El ensayo local de siete días validó esperar antes de volver a comprar en este mercado.")
            if preview.get("campaign_limits"):
                decision["evidence"]["campaign_limits"]=preview["campaign_limits"]
                committee["campaign_limits"]=preview["campaign_limits"]
            from backend.qwen_peer import await_pretrade, pretrade_enabled, source_roles
            decision["evidence"].update(source_roles=source_roles(context["verdict"]),
                                        signal_cycle=state["signal_cycle"],context_id=fp,base=sample["row"].get("base"))
            if pretrade_enabled(self.engine.directory):
                from backend.qwen_peer import proposal_hash
                revision=proposal_hash(request_id,decision)
                opportunity_recovery.remember(self.path,request_id,key,side,at,deadline,revision=revision)
                decision=await_pretrade(self.engine.directory,request_id,decision,self.clock)
                opportunity_recovery.remember(self.path,request_id,key,side,at,deadline,revision=revision,
                    seq=(decision.get("pretrade_consensus") or {}).get("seq"))
                if (decision["action"]!="pass" and (decision.get("pretrade_consensus") or {}).get("status")
                        not in ("expired","journal_unavailable","unavailable")):
                    opportunity_recovery.forget(self.path,request_id,revision)
                if decision["action"] == "pass":
                    grant=decision["pretrade_consensus"]
                    committee["expires_at"]=min(committee["expires_at"],grant["expires"])
                    if self.clock() >= committee["expires_at"]:
                        opportunity_recovery.before_attempt_outcome(self.path,request_id,decision,self.clock(),
                            "rejected" if self.clock()>=deadline else "requote",
                            "La vigencia de la propuesta terminó antes de emitir la orden.")
                        return dict(report,status="caducada",qwen_final=decision)
                    if side=="buy" and not self.engine.registry.news(now=self.clock()).get("fresh"):
                        opportunity_recovery.forget(self.path,request_id,revision)
                        opportunity_recovery.before_attempt_outcome(self.path,request_id,decision,self.clock(),"rejected",
                            "La información de noticias caducó antes de ejecutar la compra.")
                        return dict(report,status="noticias_caducadas",qwen_final=decision)
                    try:
                        if not opportunity_recovery.current_ticket(preview,self.clock()):
                            preview=orders.preview(key,side,order["quantity"],**preview_options)
                    except Denied as exc:
                        opportunity_recovery.before_attempt_outcome(self.path,request_id,decision,self.clock(),
                            opportunity_recovery.denial_state(exc),exc.reason)
                        if not opportunity_recovery.transient_denial(exc):
                            opportunity_recovery.forget(self.path,request_id,revision)
                        raise
            else:
                record_decision(self.engine.directory, request_id, decision)
            committee["qwen_final"] = decision
            if decision["action"] != "pass":
                return dict(report,status="abstencion_control_paper",qwen_final=decision)
        job_id = receipt["job_id"] if receipt else None
        proof = receipt or committee
        encoded = json.dumps(proof)
        with closing(sqlite3.connect(self.path)) as db, db:
            if not opportunity_recovery.track_attempt(db,request_id,key,job_id,side,at,encoded):
                if revision is not None:
                    opportunity_recovery.record_outcome(db,request_id,decision,self.clock(),"superseded",
                        "El diario ya contiene una revisión posterior o una orden ejecutada para esta señal.")
                return dict(report,status="propuesta_sustituida_o_ejecutada")
        # A rejected quote leaves no wallet fill. Preserve the actual reason for the operator.
        try:
            execution = orders.execute(
                key, side, order["quantity"], request_id, preview["quote_id"],
                quantum_receipt=receipt, committee_receipt=committee,
            )
        except Denied as exc:
            winner=opportunity_recovery.committed_fill(self.engine._conn,request_id,key,side)
            if winner is not None:
                with closing(sqlite3.connect(self.path)) as journal,journal:
                    self._record_execution(journal,request_id,winner)
                    grant_of_winner=(winner.get("committee") or (winner.get("quantum") or {}).get("committee") or {}).get("qwen_final") or {}
                    if revision is not None and (grant_of_winner.get("pretrade_consensus") or {}).get("proposal_hash")!=revision:
                        opportunity_recovery.record_outcome(journal,request_id,decision,self.clock(),"superseded",
                            "La cartera confirmó otra revisión de esta misma señal.")
                opportunity_recovery.completed(self.path,request_id)
                return dict(report,status="ya_ejecutada")
            if not opportunity_recovery.transient_denial(exc) and revision is not None:
                opportunity_recovery.forget(self.path,request_id,revision)
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                failed_at=self.clock()
                if revision is not None:
                    opportunity_recovery.record_outcome(db,request_id,decision,failed_at,
                        opportunity_recovery.denial_state(exc),exc.reason)
                # The wallet refused the stale weekly approval. The next pass must screen
                # the same bar again and obtain a fresh committee and risk decision.
                attempt_state = "pending" if isinstance(exc, weekly_budget.PolicyChanged) else "rejected"
                db.execute(
                    """UPDATE attempts SET status=?,receipt=?
                       WHERE id=? AND status='pending' AND receipt=?""",
                    (attempt_state, json.dumps(dict(proof, execution_rejection=dict(at=failed_at, reason=exc.reason))),
                     request_id, encoded),
                )
            raise
        with closing(sqlite3.connect(self.path)) as db, db:
            self._record_execution(db, request_id, execution)
        opportunity_recovery.completed(self.path,request_id)
        return dict(
            report,
            status="ejecutada",
            job_id=job_id,
            request_id=request_id,
            qpu_requested=requested,
        )

