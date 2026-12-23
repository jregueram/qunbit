"""15-minute paired shadow evaluations. No order interface, portfolio or FX assumptions.

Each independent case spends at most ten native quote units. The frozen controls
may buy that exact lot or hold cash. Cases overlap, so summed PnL is a diagnostic,
not the return of a reusable wallet. A later QPU reading needs a new entry book.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from decimal import Decimal as D, ROUND_HALF_EVEN
from functools import partial
from hashlib import sha256
import json
import logging
import math
from pathlib import Path
import sqlite3
import time
import zlib

from learning.hybrid_tournament_v93 import enc, fee, quote, top_ok
from learning.native_horizons95 import estimate
from learning import shadow_books

VERSION = "paired15-v1"
FILE = "hybrid-learning-v93.sqlite3"
NAMES = ("classic", "committee", "classic_ml", "classic_qpu", "hybrid", "cash")
MAX_LAG = 120
SCHEMA = """
CREATE TABLE IF NOT EXISTS paired15 (
 market TEXT NOT NULL, bar INTEGER NOT NULL, reread INTEGER NOT NULL,
 currency TEXT NOT NULL, cycle TEXT NOT NULL, entered REAL NOT NULL, due REAL NOT NULL,
 entry BLOB NOT NULL, commitment TEXT NOT NULL, tries INTEGER NOT NULL DEFAULT 0,
 attempted REAL, reason TEXT, measured REAL, outcome BLOB, digest TEXT, pnl TEXT,
 PRIMARY KEY(market,bar,reread));
CREATE INDEX IF NOT EXISTS paired15_due ON paired15(due) WHERE measured IS NULL;
CREATE INDEX IF NOT EXISTS paired15_cohort ON paired15(entered);
"""
LOG = logging.getLogger(__name__)


def pack(data):
    raw = enc(data).encode()
    return zlib.compress(raw, 1), sha256(raw).hexdigest()


def unpack(blob, commitment):
    raw = zlib.decompress(blob)
    if sha256(raw).hexdigest() != commitment:
        raise ValueError("invalid_commitment")
    return json.loads(raw)


def physical(engine, s):
    """Reuse only verified, timely receipts matching the original decision input."""
    authority = getattr(getattr(engine, "native_runtime", None), "authority", None)
    if not authority or not s.get("closed_bars"):
        return []
    from backend.native_quantum import consult
    from paper_trading.native_cutover_preflight import fingerprint
    proposal = dict(bar_sha256=fingerprint(s["closed_bars"]),
                    allocation_trace={"effective_target": .10})
    rows, check = consult(authority, s["market"], "buy", proposal, s["at"], False)
    if check["status"] not in ("agree", "disagree"):
        return []
    # Job IDs and raw histograms stay in the restricted native journals.
    return [dict(provider=r["provider"], input_hash=r["input_hash"], received=r["received"],
                 expires=r["expires"], limit=r["target_pct"]) for r in rows
            if r["instrument"] == s["market"] and r["side"] == "buy"
            and r["input_hash"] == check["input_hash"]
            and r["received"] <= s["at"] < r["expires"] and 0 <= r["target_pct"] <= 100]


def factor(s):
    committee = s.get("committee")
    if not committee or committee.get("source_cycle") != str(s["signal_cycle"]):
        return None
    roles = committee.get("source_roles")
    if not roles or not 0 <= committee["factor"] <= 1:
        return None
    for role in roles:
        try:
            seen = datetime.fromisoformat(role["data_at"])
            if not role["applied"] or not seen.tzinfo or seen.timestamp() > s["at"]:
                return None
        except (ValueError, TypeError, KeyError, OverflowError):
            return None
    return 0. if committee["veto"] else committee["factor"]


def decisions(s, qty, spent, readings):
    """Fixed decisions, using only inputs present at the observed entry."""
    bars = s.get("closed_bars", [])[-40:]
    q = s["quote"]
    current = (len(bars) >= 6 and bars[-1][0] == s["bar"] and 0 <= s["at"]-s["bar"] < 300
               and all(b[0]-a[0] == 300 for a,b in zip(bars,bars[1:]))
               and all(t <= k <= s["at"] and math.isfinite(p) and p > 0 for t,p,k in bars))
    if not current:
        return dict(votes=[None]*5 + [False], reason="missing_bars")
    prices = [p for t,p,k in bars]
    multiplier = factor(s)
    prediction = estimate(prices, 3) if len(prices) == 40 else None
    momentum = prices[-1]/prices[-6]-1
    gross = qty*D(q["bid"])*(1-D(str(s["slippage"])))
    proceeds = gross-fee(gross, D(str(s["fee_fraction"])), D(str(s["minimum_fee"])))
    # Same initial loss guard, lot, top depth, fees and slippage for every arm.
    allowed = (qty <= D(q["bid_size"]) and gross >= D(s["min_notional"])
               and proceeds > spent*D(".97"))
    hurdle = 1.25*float(1-proceeds/spent)
    classic = allowed and momentum > hurdle
    committee = None if multiplier is None else classic and momentum*multiplier > hurdle
    ml = None if prediction is None else classic and (momentum+prediction)/2 > hurdle
    hybrid = None if ml is None or committee is None else ml and committee
    # Fixed ten-unit ticket on a 100-unit research sleeve. A cap can only withhold.
    cap = min((r["limit"] for r in readings), default=None)
    qpu = None if cap is None else classic and 100*spent <= D(100)*D(str(cap))
    return dict(votes=[classic,committee,ml,qpu,hybrid,False], momentum=momentum,
                ridge15=prediction, hurdle=hurdle, initial_guard=allowed, factor=multiplier)


def seal(db, s, qty, spent, inserted, readings=(), frozen_at=None):
    """An ordinary first observation and at most one fresh physical re-evaluation."""
    if s["currency"] not in ("USD", "USDT") or not s["market"].startswith(("kraken:", "mexc:", "gate:")):
        return
    if max(float(s["quote"][k]) for k in ("bid_at","ask_at")) > float(s["quote"]["received_at"]):
        return
    frozen_at = s["at"] if frozen_at is None else frozen_at
    if not 0 <= frozen_at-s["at"] <= 10:
        return
    if readings and any(not r["received"] <= s["at"] < r["expires"] or not 0 <= r["limit"] <= 100
                        for r in readings):
        readings = ()
    reread = int(not inserted)
    if reread:
        if not readings:
            return
        old = db.execute("SELECT entry,commitment FROM paired15 WHERE market=? AND bar=? AND reread=0",
                         (s["market"], s["bar"])).fetchone()
        if not old:
            return
        original = unpack(*old)
        if original["physical"] or original["at"] >= s["at"]:
            return
    evidence = {k:s[k] for k in ("at","market","currency","base","bar","signal_cycle",
                "quote","step","min_quantity","min_notional","fee_fraction","minimum_fee","slippage")}
    evidence.update(version=VERSION, frozen_at=frozen_at, quantity=str(qty), spent=str(spent),
                    closed_bars=s.get("closed_bars", [])[-40:],
                    committee=s.get("committee"), physical=readings, **decisions(s,qty,spent,readings))
    if not reread:
        from learning.entry_challenges19 import freeze
        evidence["challenges"] = freeze(evidence)
    db.execute("""INSERT OR IGNORE INTO paired15
           (market,bar,reread,currency,cycle,entered,due,entry,commitment)
           VALUES(?,?,?,?,?,?,?,?,?)""", (s["market"],s["bar"],reread,s["currency"],
                str(s["signal_cycle"]),s["at"],s["at"]+900,*pack(evidence)))


def payoff(entry, q, rules, measured, source):
    """Same native-currency bid and settlement constraints for all hypotheses."""
    if source==shadow_books.SOURCE:
        shadow_books.verify(entry,q,measured)
    elif "l2_proof" in q:
        raise ValueError("wrong_transport")
    target = entry["at"]+900
    if not (target <= float(q["bid_at"]) <= float(q["received_at"]) <= measured <= target+MAX_LAG
            and float(q["ask_at"]) <= float(q["received_at"]) and top_ok(q,measured)):
        raise ValueError("outside_window")
    qty = D(entry["quantity"])
    gross = qty*D(q["bid"])*(1-D(str(entry["slippage"])))
    if (qty > D(q["bid_size"]) or qty < D(rules["min_quantity"])
            or gross < D(rules["min_notional"]) or qty % D(rules["step"])):
        raise ValueError("depth_or_lot")
    charge = fee(gross, D(str(entry["fee_fraction"])), D(entry["minimum_fee"]))
    if gross <= charge:
        raise ValueError("exit_fee")
    proceeds = gross-charge
    net = int(((proceeds-D(entry["spent"]))*1_000_000).to_integral_value(rounding=ROUND_HALF_EVEN))
    return dict(at=measured, source=source, quote=q, rules=rules, proceeds=str(proceeds), fee=str(charge),
                pnl=[None if v is None else net if v else 0 for v in entry["votes"]])


def mark(db, market, currency, base, q, rules, now, source):
    rows = db.execute("""SELECT rowid,bar,reread,entry,commitment FROM paired15
        WHERE market=? AND currency=? AND due BETWEEN ? AND ? AND measured IS NULL""",
        (market,currency,now-MAX_LAG,now)).fetchall()
    for rid,bar,reread,blob,sha in rows:
        try:
            entry = unpack(blob,sha)
            if (entry["market"],entry["currency"],entry["base"],entry["bar"]) != (market,currency,base,bar):
                raise ValueError("wrong_instrument")
            result = payoff(entry,q,rules,now,source)
        except (ValueError, ArithmeticError, zlib.error) as exc:
            reason = str(exc) if str(exc) in ("wrong_instrument","outside_window","depth_or_lot","exit_fee") else "invalid_evidence"
            db.execute("UPDATE paired15 SET reason=? WHERE rowid=? AND measured IS NULL", (reason,rid))
            continue
        result["parent"] = sha
        db.execute("""UPDATE paired15 SET measured=?,outcome=?,digest=?,pnl=?,reason=NULL
                      WHERE rowid=? AND measured IS NULL""", (now,*pack(result),enc(result["pnl"]),rid))
        if not reread:
            db.execute("""UPDATE timed_probes SET exited=?,proceeds=? WHERE market=? AND bar=?
                          AND horizon=15 AND currency=? AND entered=? AND quantity=? AND spent=?
                          AND exited IS NULL""",
                       (now,result["proceeds"],market,bar,currency,entry["at"],entry["quantity"],entry["spent"]))

def fetch_one(row):
    # Use the public REST transport directly. Never consume the trading socket
    # pool, its timings or any quota for fallback snapshots or physical QPUs.
    from paper_trading.market_orders import request_json
    from paper_trading.native_l2_depth88 import fetch_l2
    book = fetch_l2(row, fetch=partial(request_json))
    now = time.time()
    if (book.market,book.currency,book.base) != (row["market_key"],row["quote"],row["base"]):
        raise ValueError("wrong_instrument")
    return (book.market,book.currency,book.base,quote(book.top(now),now),
            dict(step=row["quantity_step"],min_notional=row["min_quote"],min_quantity=row["min_quantity"]),
            now,"scheduled_l2")


class Collector:
    """Single background fetch in flight. Only the parent research worker writes."""
    def __init__(self, universe):
        self.universe = universe
        self.pool = ThreadPoolExecutor(max_workers=1,thread_name_prefix="probe15-read")
        self.busy = None
        self.next_poll = 0
        self.not_before = {}
        self.deferred = {}
        self.next_snapshot = 0
        self.batch = (0, ())

    def close(self):
        self.pool.shutdown(wait=False,cancel_futures=True)

    def _batch_missed(self, db, reason, delivered=()):
        # Attribute only to outstanding rows which were due at dispatch. Do
        # not replace observed insufficiency of depth, stale books or fills.
        at, markets = self.batch
        missed = [(reason,key,at-MAX_LAG+7,at-5) for key in markets if key not in delivered]
        if missed:
            with db:
                db.executemany("""UPDATE paired15 SET reason=? WHERE market=? AND measured IS NULL
                    AND due BETWEEN ? AND ? AND (reason IS NULL OR reason IN
                    ('rest_pressure','rest_stale_pressure','rest_probe_cooldown'))""",missed)

    def _admit(self, venue, now, due, tries):
        """Return (allowed, last_chance). A transport backoff is never bypassed."""
        from paper_trading.network141 import profile, only_stale
        if now >= self.not_before.get(venue,0):
            self.deferred.pop(venue,None)
            network = profile(venue)
            if (network["n"] < 4 or network["failures"] < 2
                    or network["failures"]*4 < network["n"]):
                return True,False
            self.not_before[venue] = now+25
            stale = venue=="kraken" and only_stale(venue,network)
            self.deferred[venue] = "rest_stale_pressure" if stale else "rest_pressure"
        if (self.deferred.get(venue)=="rest_stale_pressure" and not tries
                and 7 <= due+MAX_LAG-now <= 25 and only_stale(venue,profile(venue))):
            # Exactly one first attempt in the final cooldown. No exceptions
            # for retries, mixed failures, quota denial or a slow connection.
            return True,True
        return False,False

    def tick(self, db, now):
        if self.busy:
            future, rid, venue = self.busy
            if not future.done():
                return
            self.busy = None
            try:
                result = future.result()
                if rid is None:
                    delivered=set()
                    for reading in result:
                        if 0<=now-reading[-2]<=30:
                            with db:
                                mark(db,*reading)
                            delivered.add(reading[0])
                    self._batch_missed(db,"ws_missing_market" if result else "ws_empty",delivered)
                    return
                if not 0 <= now-result[-2] <= 30:
                    with db:
                        db.execute("UPDATE paired15 SET reason='collector_delay' WHERE rowid=? AND measured IS NULL",(rid,))
                    return
                with db:
                    mark(db,*result)
            except (ValueError, OSError, KeyError, TypeError, ArithmeticError) as exc:
                code = getattr(exc, "reason", type(exc).__name__)
                # URLError.reason can be an OSError, never bind it to SQLite
                # or store its potentially sensitive endpoint in a receipt.
                if not (isinstance(code,str) and code.isascii() and 0<len(code)<=80
                        and code.replace("_","").isalnum()):
                    code=type(exc).__name__
                if rid is None:
                    # Rate-limit denial means no connection was made. Keep trade priority.
                    if code=="snapshot_rate_limit":self.next_snapshot=now+15
                    self._batch_missed(db,"ws_rate_limit" if code=="snapshot_rate_limit" else "ws_unavailable")
                    logging.getLogger(__name__).debug("Shadow L2 batch deferred %s",code)
                    return
                with db:
                    db.execute("UPDATE paired15 SET reason=? WHERE rowid=? AND measured IS NULL", (code,rid))
                # Transport failures back off per venue rather than causing a retry storm.
                if isinstance(exc,OSError):
                    self.not_before[venue] = now+60
                    self.deferred[venue] = "rest_transport_backoff"
        if now < self.next_poll:
            return
        self.next_poll = now+1
        if now>=self.next_snapshot:
            pending=shadow_books.due(db,self.universe,now,MAX_LAG)
            self.next_snapshot=now+6
            if pending:
                self.batch=(now,tuple(row["market_key"] for row in pending))
                self.busy=(self.pool.submit(shadow_books.fetch,pending),None,"kraken")
                self.next_snapshot=now+65
                return
        # Select by deadline, never by the direction of the forecast or price.
        rows = db.execute("""SELECT rowid,market,currency,due,tries,reason FROM paired15 WHERE measured IS NULL
                         AND due BETWEEN ? AND ? AND tries<2 AND (attempted IS NULL OR attempted<=?)
                         ORDER BY tries,due,rowid LIMIT 96""",(now-MAX_LAG,now,now-25)).fetchall()
        for rid,market,currency,due,tries,reason in rows:
            venue = market.split(":",1)[0]
            allowed, isolated = self._admit(venue,now,due,tries)
            if not allowed:
                if reason is None and venue in self.deferred:
                    with db:
                        db.execute("UPDATE paired15 SET reason=? WHERE rowid=? AND measured IS NULL AND reason IS NULL",
                                   (self.deferred[venue],rid))
                continue
            row = self.universe.native_reference(market,now)
            if (not row or row.get("market_key") != market or row.get("quote") != currency
                    or row.get("venue") != venue or not all(row.get(k) for k in
                    ("quantity_step","min_quote","min_quantity","base"))):
                with db:
                    db.execute("UPDATE paired15 SET attempted=?,reason='catalog_unavailable' WHERE rowid=?",
                               (now,rid))
                continue
            with db:
                db.execute("UPDATE paired15 SET attempted=?,tries=tries+1 WHERE rowid=? AND measured IS NULL",
                           (now,rid))
            self.busy = (self.pool.submit(fetch_one,row),rid,venue)
            self.next_poll = now+1.6
            self.not_before[venue] = now+(25 if isolated else 5 if venue=="kraken" else 2)
            if isolated:
                self.deferred[venue] = "rest_probe_cooldown"
            break


def _reader(directory):
    path = Path(directory)/FILE
    return sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=.2)


def _installed(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='paired15'").fetchone()


def complete_through(now):
    return int((now-900-MAX_LAG-30)//900)*900


def chunks(directory, now, *, since=None):
    """Only immutable completed windows; the auxiliary node sees no trade IDs or quotes."""
    if not (Path(directory)/FILE).is_file():
        return
    end = complete_through(now)
    begin = end-86400 if since is None else max(end-86400,since)
    with closing(_reader(directory)) as db:
        if not _installed(db):
            return
        windows = db.execute("""SELECT DISTINCT CAST(entered/900 AS INTEGER)*900 AS window
                 FROM paired15 WHERE entered>=? AND entered<? AND measured IS NOT NULL
                 ORDER BY window DESC""",(begin,end)).fetchall()
        for (start,) in windows:
            groups = {}
            for currency,raw,receipt,digest,blob,sha in db.execute("""SELECT currency,pnl,outcome,digest,entry,commitment
                   FROM paired15 WHERE entered>=? AND entered<? AND measured IS NOT NULL
                   ORDER BY entered,market,bar,reread""", (start,start+900)).fetchall():
                outcome = unpack(receipt,digest)
                entry = unpack(blob,sha)
                pnl = outcome["pnl"]
                replay = payoff(entry, outcome["quote"],outcome["rules"],outcome["at"],outcome["source"])
                if (outcome["parent"] != sha or enc(pnl) != raw or replay["pnl"] != pnl
                        or entry["currency"] != currency or not start <= entry["at"] < start+900):
                    raise ValueError("unbound_outcome")
                prefix = "p15"
                if pnl[3] is None:
                    prefix = "p15b"
                    pnl = pnl[:3]+pnl[4:]
                if all(type(x) is int for x in pnl):
                    groups.setdefault((prefix,currency),[]).append(pnl)
            for (prefix,currency),values in sorted(groups.items()):
                for i in range(0,len(values),128):
                    yield f"{prefix}-{currency}-{start}-{i//128}", values[i:i+128]


def report(directory, now=None):
    """First-probe coverage only. Additional QPU observations are a separate cohort."""
    now = time.time() if now is None else now
    out = dict(version=VERSION,execution_authority=False,horizon_s=900,grace_s=MAX_LAG,
               overlap=True,units="native_quote_before_compute",hours=24,lanes={})
    if not (Path(directory)/FILE).is_file():
        return out
    try:
        with closing(_reader(directory)) as db:
            if not _installed(db):
                return out
            from learning.entry_challenges19 import summary
            out["challenges"] = summary(db, now)
            for currency in ("USD","USDT"):
                models = {name:dict(pairs=0,nonzero=0,pnl=0,delta_classic=0) for name in NAMES}
                six = {name:0 for name in NAMES}
                lane = dict(tracked=0,matured=0,priced=0,coverage_pct=None,complete_six=0,
                            extra_physical=0,pending=0,early_priced=0,missing={},models=models,six_pnl=six)
                out["lanes"][currency] = lane
                for due,reread,measured,raw,why in db.execute("""SELECT due,reread,measured,pnl,reason
                        FROM paired15 WHERE currency=? AND entered BETWEEN ? AND ?""",(currency,now-86400,now)):
                    if not reread:
                        lane["tracked"] += 1
                    else:
                        lane["extra_physical"] += 1
                    if due+MAX_LAG > now:
                        if not reread:
                            lane["pending"] += 1
                            lane["early_priced"] += int(measured is not None and measured<=now)
                        continue
                    priced = bool(measured is not None and due<=measured<=due+MAX_LAG)
                    if not reread:
                        lane["matured"] += 1
                        lane["priced"] += int(priced)
                        if not priced:
                            missing = lane["missing"]
                            reason = why or "missed_deadline"
                            missing[reason] = missing.get(reason,0)+1
                    if not priced:
                        continue
                    pnl = json.loads(raw)
                    if pnl[0] is None:
                        continue
                    lane["complete_six"] += int(None not in pnl)
                    for name,net in zip(NAMES,pnl):
                        if None not in pnl:
                            six[name] += net
                        if net is None or (reread and name!="classic_qpu"):
                            continue
                        m = models[name]
                        m["pairs"] += 1
                        m["nonzero"] += int(net != 0)
                        m["pnl"] += net
                        m["delta_classic"] += net-pnl[0]
                for m in models.values():
                    for k in ("pnl","delta_classic"):
                        m[k] = m[k]/1_000_000 if m["pairs"] else None
                for name in six:
                    six[name] = six[name]/1_000_000 if lane["complete_six"] else None
                if lane["matured"]:
                    lane["coverage_pct"] = round(100*lane["priced"]/lane["matured"],3)
    except (sqlite3.Error, ValueError, TypeError, ArithmeticError):
        return dict(out,lanes={},status="temporarily_unavailable")
    return out
