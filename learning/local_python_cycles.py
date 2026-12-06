"""Offline compilation, prospective scoring and expiry of one paper-only entry hypothesis."""
import hashlib
import json
import re
import sqlite3
import subprocess
import sys
import time
from collections import defaultdict
from contextlib import closing
from decimal import Decimal
from pathlib import Path

from backend.authority import exclusive
from learning.optimizer_finance import closed_episodes

ROOT = Path(__file__).resolve().parents[1]
DAY = 86400
PERIOD = 10800
SCHEMA = "skip-instrument-v1"
MARKET = re.compile(r"(kraken|gate|mexc):[a-zA-Z0-9._-]{1,60}")
RISK_TESTS = ("tests.test_portfolio_risk", "tests.test_campaign_limits")


def atomic(path, content):
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_bytes(content)
    temp.replace(path)


def source(market):
    if not MARKET.fullmatch(market):
        raise ValueError("Invalid candidate instrument")
    return ("# Qunbit local paper candidate\n"
            "def allow_entry(instrument, side):\n"
            f"    return side != 'buy' or instrument != {market!r}\n").encode()


def compile_candidate(folder, market):
    # Generate only the bounded local template. Never execute arbitrary on-disk input.
    expected = source(market)
    digest = hashlib.sha256(expected).hexdigest()
    path = folder / (digest + ".py")
    prior = path.read_bytes() if path.exists() else None
    if prior != expected:
        atomic(path, expected)
    namespace = {"__builtins__": {}}
    exec(compile(expected, str(path), "exec"), namespace)
    allow = namespace["allow_entry"]
    for instrument, side, accepted in [(market, "buy", False), (market, "sell", True),
                                        ("other", "buy", True), ("other", "sell", True)]:
        if allow(instrument, side) != accepted:
            raise RuntimeError("Generated rule failed the independent decision table")
    return digest, allow, prior is not None and prior != expected


def ledger(directory):
    def ro(name):
        return closing(sqlite3.connect((directory / name).resolve().as_uri() + "?mode=ro", uri=True, timeout=2))
    with ro("paper_v2.sqlite3") as db:
        db.execute("BEGIN")
        genesis = db.execute("SELECT at,value_cents FROM funding WHERE asset='CHF' AND id='genesis'").fetchone()
        if not genesis or genesis[1] != 10000:
            raise ValueError("This trial requires the 100 CHF paper campaign")
        eligible = {"M-" + r[0] for r in db.execute("""SELECT request_id FROM market_fills WHERE side='buy'
            AND origin='automatic' AND json_extract(receipt,'$.campaign_limits.order_cost_cents')=gross+fee
            AND json_extract(receipt,'$.campaign_limits.permitted_cents')>=gross+fee""")}
    with ro("autonomous-optimizer.sqlite3") as db:
        rows = [e for e in closed_episodes(db) if e["episode_id"] in eligible and MARKET.fullmatch(e["instrument"])]
    return genesis[0], rows


def cents(episode):
    return int((Decimal(str(episode["net_pnl_chf"])) * 100).to_integral_exact())


def discover(rows, now):
    gains = defaultdict(int)
    for row in rows:
        if row["closed_at"] <= now:
            gains[row["instrument"]] += cents(row)
    return min((m for m in gains if gains[m] < 0), key=lambda m: (gains[m], m), default=None)


def prospective(rows, start, end, allow):
    # Seven preregistered, nonoverlapping 24h folds; only episodes wholly inside a fold.
    days = [[0, 0] for _ in range(7)]
    blocked = kept = excluded = 0
    curves = defaultdict(lambda: [0, 0])
    for e in rows:
        if not start <= e["opened_at"] < e["closed_at"] <= end:
            continue
        day = int((e["opened_at"] - start) // DAY)
        if day >= 7 or e["closed_at"] >= start + (day + 1) * DAY:
            excluded += 1
            continue
        net = cents(e)
        chosen = allow(e["instrument"], "buy")
        alternative = net if chosen else 0
        kept += int(chosen)
        blocked += int(not chosen)
        days[day][0] += net
        days[day][1] += alternative
        curves[e["closed_at"]][0] += net
        curves[e["closed_at"]][1] += alternative
    def drawdown(col):
        balance = high = worst = 0
        for at in sorted(curves):
            balance += curves[at][col]
            high = max(high, balance)
            worst = max(worst, high - balance)
        return worst
    edges = [candidate - reference for reference, candidate in days]
    qualified = (end >= start + 7 * DAY and sum(x > 0 for x in edges) >= 5 and min(edges) >= 0
                 and kept >= 5 and blocked >= 5 and drawdown(1) <= drawdown(0))
    return dict(days_cents=days, blocked=blocked, kept=kept, excluded_cross_fold=excluded,
                baseline_drawdown_cents=drawdown(0), candidate_drawdown_cents=drawdown(1), qualified=qualified)


def independent_tests():
    result = subprocess.run([sys.executable, "-m", "unittest", *RISK_TESTS], cwd=ROOT, timeout=180,
                            capture_output=True, text=True, errors="replace")
    return {"ok": result.returncode == 0, "tests": RISK_TESTS, "detail": result.stderr[-900:]}


def cycle(directory, now=None):
    now = time.time() if now is None else now
    folder = directory / "local-python-cycles"
    folder.mkdir(exist_ok=True)
    with exclusive(folder), closing(sqlite3.connect(folder / "history.sqlite3")) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS cycles(slot INTEGER PRIMARY KEY, at REAL, report TEXT)")
        db.execute("""CREATE TABLE IF NOT EXISTS trials(id INTEGER PRIMARY KEY,campaign TEXT,market TEXT,
                    start REAL,completed REAL,status TEXT,digest TEXT)""")
        slot = int(now // PERIOD)
        if db.execute("SELECT 1 FROM cycles WHERE slot=?", (slot,)).fetchone():
            return {"status": "already_checked"}
        campaign, episodes = ledger(directory)
        candidate = db.execute("""SELECT id,market,start,digest FROM trials WHERE campaign=?
            AND status='testing' ORDER BY id DESC LIMIT 1""", (campaign,)).fetchone()
        tests = independent_tests()
        report = dict(at=now, campaign=campaign, eligible_closed=len(episodes), independent=tests,
                      study_days=7, status="waiting_for_evidence")
        policy = {}
        # A previously validated rule has a single 24h lease. Never renew a stale validation.
        recent = db.execute("""SELECT market,start,completed,digest FROM trials WHERE campaign=?
            AND status='validated' AND completed>? ORDER BY completed DESC LIMIT 1""", (campaign, now-DAY)).fetchone()
        if recent and tests["ok"]:
            m, created, approved, checksum = recent
            policy = dict(version=SCHEMA, market=m, since=approved, until=approved+DAY, digest=checksum, campaign=campaign)
        if candidate is None and not recent:
            market = discover(episodes, now)
            if market:
                checksum = hashlib.sha256(source(market)).hexdigest()
                trial = db.execute("""INSERT INTO trials(campaign,market,start,status,digest)
                    VALUES(?,?,?,'testing',?)""", (campaign,market,now,checksum)).lastrowid
                candidate = (trial, market, now, checksum)
        if candidate:
            trial, market, start, original = candidate
            digest, allow, repaired = compile_candidate(folder, market)
            if digest != original:
                raise RuntimeError("Candidate revision changed during its prospective trial")
            evidence = prospective(episodes,start,min(now,start+7*DAY),allow)
            status = "testing"
            if now >= start+7*DAY:
                status = "validated" if evidence["qualified"] and tests["ok"] else "not_validated"
                db.execute("UPDATE trials SET completed=?,status=? WHERE id=?", (now,status,trial))
                if status == "validated":
                    policy = dict(version=SCHEMA, market=market,since=now,until=now+DAY,digest=digest,campaign=campaign)
            report.update(status=status, market=market, trial_start=start, digest=digest,
                          repaired_code=repaired, evidence=evidence)
        elif recent:
            report.update(status="active" if policy else "suspended_tests", market=recent[0])
        if not tests["ok"]:
            policy = {}
        db.execute("INSERT INTO cycles VALUES(?,?,?)",(slot,now,json.dumps(report)))
        db.commit()
        atomic(folder/"active.json",json.dumps(policy).encode())
        atomic(folder/"latest.json",json.dumps(report,indent=2).encode())
        return report


def veto(directory, market, side, now):
    if side != "buy":
        return False
    try:
        rule = json.loads((directory / "local-python-cycles/active.json").read_bytes())
        if not (rule.get("version") == SCHEMA and rule.get("market") == market
                and rule["since"] <= now < rule["until"] <= rule["since"] + DAY
                and rule["digest"] == hashlib.sha256(source(market)).hexdigest()):
            return False
        with closing(sqlite3.connect((directory/"paper_v2.sqlite3").resolve().as_uri()+"?mode=ro",uri=True,timeout=.25)) as db:
            return db.execute("SELECT 1 FROM funding WHERE id='genesis' AND value_cents=10000 AND asset='CHF' AND at=?",
                              (rule["campaign"],)).fetchone() is not None
    except (OSError,ValueError,TypeError,KeyError,sqlite3.Error):
        return False


if __name__ == "__main__":
    print(json.dumps(cycle(ROOT / "data/qunbit-v02"), ensure_ascii=True))
