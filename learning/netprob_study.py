"""Independent BTC/USD forward study. No wallet, order, or production-model writes.

The historical CHF v2 protocol, data and scheduler are not imported or updated.
Reservations and the economic controls never depend on the Ollama compute slot.
"""
from contextlib import closing
from decimal import Decimal as D
from hashlib import sha256
import json
import logging
import math
from pathlib import Path
import sqlite3
from statistics import fmean
import time

from backend.authority import exclusive
from paper_trading.v2_market import Book, PublicBooks, SCALE
from paper_trading.v2_sizing import amount, reserved_fee_cents

ROOT = "netprob-btcusd-v3"
FILE = "forward.sqlite3"
PAIR = "XXBTZUSD"
PERIOD, HORIZON, GRACE = 1800, 900, 150
STAKE_CENTS, RATE = 2500, 80
MODELS = {
    "qwen3.5:4b": "d8b0f5e9760cd1682034f292d7ef72ec46f432149be0df7574bf2d6e92e38c04",
    "qwen3.5:9b": "56671c2ab9385f9cfcb404638e32cd62d88e3501d44822208363c010179a3c90",
}
PROTOCOL = dict(study=ROOT, mode="shadow", market="kraken:XXBTZUSD", currency="USD",
                anchor="first activation", period_s=PERIOD, horizon_after_entry_s=HORIZON,
                grace_s=GRACE, max_quote_age_s=60, ask_bid_after_cutoff=True,
                maximum_entry_delay_s=45, fee_each_bps=RATE, minimum_fee_cents=5,
                slippage_each_bps=5, stake_cents=STAKE_CENTS, long_strictly_above=.5,
                controls=["cash", "always_long", "persistence", "empirical"],
                challengers=["online", "regime", "ensemble"], optional_models=MODELS,
                missing_price="unscored", authorization=False)
DDL = """
CREATE TABLE IF NOT EXISTS protocol(
 id INTEGER PRIMARY KEY CHECK(id=1),anchor INTEGER NOT NULL,registered REAL NOT NULL,
 config TEXT NOT NULL,code_hash TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS samples(
 slot INTEGER PRIMARY KEY, started REAL NOT NULL, state TEXT NOT NULL,
 packet TEXT, predictions TEXT, model_state TEXT, sealed REAL, fingerprint TEXT,
 entry TEXT, due REAL, exit TEXT, observed REAL, outcome_hash TEXT,
 net_cents INTEGER, detail TEXT, attempts INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS matured ON samples(observed) WHERE state='priced';
"""
TRAPPED = (KeyError, TypeError, ValueError, RuntimeError, ArithmeticError, OSError, IndexError)


def encode(x):
    return json.dumps(x, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(x):
    return sha256(encode(x).encode()).hexdigest()


def check(ok, reason):
    if not ok:
        raise ValueError(reason)


def connect(work, now):
    db = sqlite3.connect(work / FILE, timeout=1)
    try:
        db.row_factory = sqlite3.Row
        db.executescript(DDL)
        code = sha256(Path(__file__).read_bytes()).hexdigest()
        db.execute("INSERT OR IGNORE INTO protocol VALUES(1,?,?,?,?)",
                   (int(now), now, encode(PROTOCOL), code))
        db.commit()
        protocol = db.execute("SELECT * FROM protocol").fetchone()
        check(protocol["config"] == encode(PROTOCOL) and protocol["code_hash"] == code, "protocol_changed")
        return db
    except BaseException:
        db.close()
        raise


class Spot:
    def __init__(self):
        self.feed = PublicBooks()

    def book(self):
        raw = self.feed._read("Depth", PAIR, "count=1")
        bid, ask = raw["bids"][0], raw["asks"][0]
        return Book(D(bid[0]), D(ask[0]), D(bid[1]), D(ask[1]),
                    float(bid[2]), float(ask[2]), time.time())

    def packet(self):
        rules = self.feed._read("AssetPairs", PAIR, "info=info")
        check(rules.get("wsname") == "XBT/USD" and rules["status"] == "online"
              and 0 <= rules["lot_decimals"] <= 8 and D(rules["ordermin"]) > 0
              and D(rules["costmin"]) > 0, "market_rules")
        raw = self.feed._read("OHLC", PAIR, "interval=5")
        captured = time.time()
        bars = [[int(row[0]) + 300, *[str(row[i]) for i in (1, 2, 3, 4, 6)]]
                for row in raw[:-1][-25:]]
        check(len(bars) == 25 and 0 <= captured - bars[-1][0] <= 360
              and all(b[0] - a[0] == 300 for a, b in zip(bars, bars[1:])), "closed_bars")
        for row in bars:
            op, high, low, close, vol = map(D, row[1:])
            check(all(v.is_finite() for v in (op, high, low, close, vol)) and
                  0 < low <= min(op, close) <= max(op, close) <= high and vol >= 0, "bar_values")
        b = self.book()
        now = time.time()
        check(b.current(now) and max(b.ask_at, b.bid_at) <= b.received_at <= now, "stale_formation")
        recent = bars[-13:]
        returns = [round(float((D(r[4])/D(l[4])-1)*10000), 2) for l, r in zip(recent, recent[1:])]
        prev = sum(D(r[5]) for r in bars[-15:-3])/12
        compact = dict(horizon_seconds=HORIZON, stake_usd=STAKE_CENTS/100,
                       fee_bps_per_side=RATE, minimum_fee_usd=.05, slippage_bps_per_side=5,
                       returns_bps=returns, spread_bps=round(float((b.ask-b.bid)/b.mid*10000), 3),
                       range_bps=round(float((max(D(r[2]) for r in bars[-3:]) /
                                              min(D(r[3]) for r in bars[-3:])-1)*10000), 2),
                       volume_ratio=round(float(sum(D(r[5]) for r in bars[-3:])/3/prev), 3) if prev else None)
        return dict(bars=bars, captured=captured, received=now, market=PAIR, book=b.record(),
                    minimum_btc=rules["ordermin"], minimum_usd=rules["costmin"],
                    lot_decimals=rules["lot_decimals"], compact=compact)


def scores(x, past):
    """Calibrate on at most 256 earlier, verified and matured USD outcomes."""
    prices = [1.]
    for bps in x["returns_bps"]:
        prices.append(prices[-1]*(1+bps/10000))
    half = x["spread_bps"]/20000
    hurdle = (1+half)/(1-half)*1.0005/.9995*1.008/.992
    wins = [b/a > hurdle for a, b in zip(prices, prices[3:])]
    empirical = (sum(wins)+1)/(len(wins)+2)
    bucket = "high" if x["range_bps"] > 80 else "low"
    prior = [net > 0 for _, _, net in past]
    conditional = [net > 0 for _, regime, net in past if regime == bucket]
    online = (1+sum(prior))/(12+len(prior))
    regime = (12*online+sum(conditional))/(12+len(conditional))
    return dict(regime=bucket, mature_rows=len(past), history_sha256=digest(past),
                p=dict(empirical=empirical, persistence=float(wins[-1]), online=online,
                       regime=regime, ensemble=.25*empirical+.25*online+.5*regime))


def parse(raw):
    def unique(items):
        check(len(dict(items)) == len(items), "duplicate_field")
        return dict(items)
    check(isinstance(raw, str) and len(raw) <= 512, "invalid_length")
    data = json.loads(raw, object_pairs_hook=unique)
    check(isinstance(data, dict) and set(data) == {"probability"}, "schema")
    p = data["probability"]
    check(p is None or type(p) in (int, float) and math.isfinite(p) and 0 <= p <= 1, "invalid_probability")
    return p


def optional_llm(directory, compact, stop):
    """Use the bounded shared gate. No eviction of a resident unrelated model."""
    from agents.role_advisory import urgent
    from agents.role_inference import background_request
    from engines.inference.resource_manager import compute_slot, ComputeBusy
    from engines.inference.ollama_local import request
    deadline = time.monotonic()+20

    def preempt():
        return stop.is_set() or time.monotonic() >= deadline or urgent(directory, time.time())

    if preempt():
        return dict(state="priority")
    with compute_slot(timeout=1):
        resident = {m["name"] for m in request("/api/ps", timeout=2)["models"]}
        if resident - set(MODELS) or len(resident) > 1:
            return dict(state="other_resident")
        model = next(iter(resident), "qwen3.5:4b")
        installed = {m["name"]: m["digest"] for m in request("/api/tags", timeout=2)["models"]}
        if installed.get(model) != MODELS[model]:
            return dict(state="unregistered_digest")
        payload = dict(model=model, stream=False, keep_alive="30s" if resident else 0, think=False,
                       messages=[dict(role="system", content=(
                           "Forecast probability of strictly positive net USD after buying spot BTC/USD at the next "
                           "ask and selling at the bid 15 minutes later. Costs apply to both legs. Twelve closed "
                           "5-minute returns in basis points, oldest first. JSON probability or null. No orders.")),
                           dict(role="user", content=encode(compact))],
                       format=dict(type="object", required=["probability"], additionalProperties=False,
                                   properties=dict(probability={"anyOf":[{"type":"number","minimum":0,"maximum":1},
                                                                           {"type":"null"}]})),
                       options=dict(num_ctx=1024, num_predict=24, num_thread=1, seed=1501, temperature=0))
        if preempt():
            raise ComputeBusy("priority")
        result = background_request("/api/chat", payload, deadline-time.monotonic(), preempt)
        if preempt():
            return dict(state="late")
        check(result.get("model") == model and result.get("done") is True, "incomplete")
        raw = result["message"]["content"]
        p = parse(raw)
        return dict(state="valid" if p is not None else "abstained", model=model,
                    model_digest=MODELS[model], raw=raw, p=p, tokens=result.get("eval_count"),
                    duration_ns=result.get("total_duration"))


def scenario(q, book, units=None):
    """One executable size for every arm, in integer cents."""
    step = 10**(8-q["lot_decimals"])
    buying = units is None
    if buying:
        budget = STAKE_CENTS-reserved_fee_cents(STAKE_CENTS, [RATE])-1
        units = int(D(budget)*SCALE/(100*book.ask*D("1.0005")))//step*step
    _, gross, _ = amount(book, "buy" if buying else "sell", units)
    fee = reserved_fee_cents(gross, [RATE])
    check(units % step == 0 and D(units)/SCALE >= D(q["minimum_btc"])
          and gross >= 100*D(q["minimum_usd"]) and gross > fee
          and 0 < units <= int((book.ask_size if buying else book.bid_size)*SCALE)
          and (not buying or gross + fee <= STAKE_CENTS), "depth_or_minimum")
    return dict(book=book.record(), units=units, gross=gross, fee=fee)


def valid(book, after, now, limit):
    check(book.received_at is not None and after < min(book.bid_at, book.ask_at)
          <= max(book.bid_at, book.ask_at) <= book.received_at <= now <= limit and book.current(now),
          "stale_or_predecision")


def restore(data):
    return Book(*(D(data[k]) for k in ("bid", "ask", "bid_size", "ask_size")),
                *(data[k] for k in ("bid_at", "ask_at", "received_at")))


def sealed(r):
    packet, predictions = json.loads(r["packet"]), json.loads(r["predictions"])
    check(r["slot"] <= r["started"] <= packet["received"] <= r["sealed"] < r["slot"]+GRACE and
          r["fingerprint"] == digest([ROOT,r["slot"],r["sealed"],packet,predictions]), "seal_changed")
    return packet, predictions


def verify(r):
    q, predictions = sealed(r)
    entry, sale = json.loads(r["entry"]), json.loads(r["exit"])
    buy, sell = restore(entry["book"]), restore(sale["book"])
    valid(buy, r["sealed"], buy.received_at, r["sealed"]+45)
    check(r["due"] == buy.received_at+HORIZON, "wrong_horizon")
    valid(sell, r["due"], r["observed"], r["due"]+GRACE)
    check(entry == scenario(q, buy) and sale == scenario(q, sell, entry["units"]), "amount_changed")
    net = sale["gross"] - sale["fee"] - entry["gross"] - entry["fee"]
    check(net == r["net_cents"] and r["outcome_hash"] == digest(
        [r["fingerprint"], entry, sale, r["due"], r["observed"], net]), "changed_net")
    return predictions


def history(db, before):
    rows = db.execute("""SELECT * FROM samples WHERE state='priced' AND observed<?
        ORDER BY observed DESC LIMIT 256""", (before,))
    return [(r["outcome_hash"], verify(r)["regime"], r["net_cents"]) for r in rows]


def form(db, slot, source, llm, clock):
    q = source.packet()
    forecasts = scores(q["compact"], history(db, q["received"]))
    start = time.monotonic()
    try:
        opinion = llm(q["compact"])
    except TimeoutError:
        opinion = dict(state="busy_or_timeout")
    except Exception as exc:
        opinion = dict(state="unavailable", error=type(exc).__name__)
    opinion["duration_s"] = round(time.monotonic()-start, 3)
    if opinion["state"] == "valid":
        name, prob = opinion["model"], opinion["p"]
        forecasts["p"][name] = prob
        forecasts["p"]["blend_"+name] = .9*forecasts["p"]["ensemble"]+.1*prob
    forecasts["optional"] = opinion
    at = clock()
    check(q["received"] <= at < slot+GRACE, "late_formation")
    proof = digest([ROOT,slot,at,q,forecasts])
    with db:
        db.execute("""UPDATE samples SET state='sealed',sealed=?,packet=?,predictions=?,model_state=?,
                      fingerprint=?,attempts=0,detail=NULL WHERE slot=? AND state='reserved'""",
                   (at,encode(q),encode(forecasts),opinion["state"],proof,slot))


def advance(db, slot, source, llm, clock):
    r = db.execute("SELECT * FROM samples WHERE slot=?", (slot,)).fetchone()
    state, now = r["state"], clock()
    if state == "awaiting_exit" and now < r["due"]:
        return
    end = {"reserved": slot+GRACE, "sealed": (r["sealed"] or 0)+45,
           "awaiting_exit": (r["due"] or 0)+GRACE}[state]
    try:
        check(now < end, "window_missed")
        if state == "reserved":
            form(db, slot, source, llm, clock)
            return
        q, _ = sealed(r)
        buying = state == "sealed"
        book = source.book()
        marked = clock()
        valid(book, r["sealed"] if buying else r["due"], marked, end)
        if buying:
            entry = scenario(q, book)
            with db:
                db.execute("""UPDATE samples SET state='awaiting_exit',entry=?,due=?,attempts=0,
                              detail=NULL WHERE slot=? AND state='sealed'""",
                           (encode(entry),book.received_at+HORIZON,slot))
        else:
            entry = json.loads(r["entry"])
            sale = scenario(q, book, entry["units"])
            net = sale["gross"]-sale["fee"]-entry["gross"]-entry["fee"]
            proof = digest([r["fingerprint"],entry,sale,r["due"],marked,net])
            fields = dict(exit=encode(sale),observed=marked,net_cents=net,outcome_hash=proof)
            verify(dict(r, **fields))
            with db:
                db.execute("""UPDATE samples SET state='priced',exit=:exit,observed=:observed,
                              net_cents=:net_cents,outcome_hash=:outcome_hash,detail=NULL
                              WHERE slot=:slot AND state='awaiting_exit'""", dict(fields,slot=slot))
    except TRAPPED as exc:
        attempts = r["attempts"]+1
        final = clock() >= end or attempts >= {"reserved":3, "sealed":6, "awaiting_exit":10}[state]
        reason = str(exc) if isinstance(exc,ValueError) and str(exc).isidentifier() else type(exc).__name__
        with db:
            db.execute("UPDATE samples SET state=?,attempts=?,detail=? WHERE slot=?",
                       (state+"_unpriced" if final else state, attempts, reason[:48],slot))


def tick(directory, source, llm, clock=time.time):
    work = Path(directory)/ROOT
    if (work/"paused").exists():
        return "paused"
    with exclusive(work/"lifecycle"), closing(connect(work,clock())) as db:
        anchor, activated = db.execute("SELECT anchor,registered FROM protocol").fetchone()
        now = clock()
        slot = anchor + int((now-anchor)//PERIOD)*PERIOD
        if now >= activated and 0 <= now-slot < GRACE:
            with db:
                db.execute("INSERT OR IGNORE INTO samples(slot,started,state) VALUES(?,?,'reserved')", (slot,now))
        rows = db.execute("""SELECT slot FROM samples WHERE state IN ('reserved','sealed','awaiting_exit')
                            ORDER BY slot""").fetchall()
        for r in rows:
            advance(db, r["slot"], source, llm, clock)
        return "watching"


def worker(directory, stop):
    source = Spot()
    while not stop.is_set():
        try:
            tick(directory, source, lambda x: optional_llm(directory,x,stop))
        except Exception as exc:
            logging.getLogger(__name__).warning("BTC/USD shadow unavailable (%s)", type(exc).__name__)
            if stop.wait(30):
                break
        stop.wait(6)

def metrics(rows):
    pairs = [(r,verify(r)["p"]) for r in rows]
    board = {}
    for name in sorted({n for _, ps in pairs for n in ps} | {"cash", "always_long"}):
        if name in ("cash", "always_long"):
            subset = [(r,ps,None) for r,ps in pairs]
        else:
            subset = [(r,ps,ps[name]) for r,ps in pairs if name in ps]
        if not subset:
            continue
        y = [int(r["net_cents"]>0) for r,_,_ in subset]
        p = [prob for _,_,prob in subset if prob is not None]
        trades = [prob > .5 if prob is not None else name=="always_long" for _,_,prob in subset]
        pnl = [r["net_cents"]*long for (r,_,_),long in zip(subset,trades)]
        empirical = [r["net_cents"]*int(ps["empirical"]>.5) for r,ps,_ in subset]
        equity = peak = drawdown = 0
        for change in pnl:
            equity += change
            peak = max(peak,equity)
            drawdown = max(drawdown,peak-equity)
        gains = sum(v for v in pnl if v>0)
        losses = -sum(v for v in pnl if v<0)
        board[name] = dict(n=len(y), positive_labels=sum(y), n_long=sum(trades),
            brier=fmean((v-label)**2 for v,label in zip(p,y)) if p else None,
            calibration_bias=fmean(p)-fmean(y) if p else None,
            paired_empirical_brier=fmean((ps["empirical"]-label)**2 for (_,ps,_),label in zip(subset,y)),
            net_probes_usd=sum(pnl)/100, excess_vs_empirical_usd=(sum(pnl)-sum(empirical))/100,
            expectancy_per_trade_usd=sum(pnl)/(100*sum(trades)) if sum(trades) else None,
            max_probe_drawdown_usd=drawdown/100, profit_factor=gains/losses if losses else None,
            after_compute_usd=None)
    return board


def report(directory):
    work = Path(directory)/ROOT
    path = work/FILE
    base = dict(study=ROOT,mode="shadow",market=PROTOCOL["market"],activation_allowed=False,
                samples=0,priced=0,states={},model_states={},latest=None,metrics={},next_slot=None)
    if not path.exists():
        return dict(base,status="not_started")
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=.15)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            reg = db.execute("SELECT * FROM protocol").fetchone()
            check(reg["config"]==encode(PROTOCOL) and reg["code_hash"]==sha256(Path(__file__).read_bytes()).hexdigest(),
                  "protocol_changed")
            now = time.time()
            next_slot = reg["anchor"] + (1+int((now-reg["anchor"])//PERIOD))*PERIOD
            states = dict(db.execute("SELECT state,count(*) FROM samples GROUP BY 1"))
            models = dict(db.execute("SELECT model_state,count(*) FROM samples WHERE model_state IS NOT NULL GROUP BY 1"))
            latest = db.execute("""SELECT slot,started,state,due,sealed,model_state,observed,net_cents,detail
                                   FROM samples ORDER BY slot DESC LIMIT 1""").fetchone()
            rows = db.execute("""SELECT * FROM samples WHERE state='priced' AND observed<=?
                                 ORDER BY slot DESC LIMIT 512""",(now,)).fetchall()
        base.update(samples=sum(states.values()),priced=states.get("priced",0),states=states,model_states=models,
                    latest=dict(latest) if latest else None,metrics=metrics(reversed(rows)),next_slot=next_slot,
                    registration=reg["registered"],metric_window=len(rows),code_sha256=reg["code_hash"],
                    missed_slots=max(0,(next_slot-reg["anchor"])//PERIOD-sum(states.values())))
        return dict(base,status="paused" if (work/"paused").exists() else "watching")
    except (OSError,sqlite3.Error,ValueError,TypeError,KeyError,ArithmeticError) as exc:
        return dict(base,status="unverified",error=type(exc).__name__)

