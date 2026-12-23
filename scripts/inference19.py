"""Offline only. One terminal review per predeclared interval, no activation API.

The statistical functions accept daily liquidating USD changes, not prices or
overlapping tickets. review_shadow is the only adapter to the private lab.
"""
from contextlib import closing
from collections import defaultdict
import json
import math
from pathlib import Path
import sqlite3
from statistics import fmean, stdev
import time

from learning.variants19 import NAMES

DAY = 86400
SCENARIOS = ("normal", "stress")
CONTROLS = ("cash", "engine", "passive")
ARMS = NAMES + CONTROLS
BOOTSTRAPS, BLOCK, SEED = 50_000, 3, 1901
ALPHA = .05 / (8 * 3 * 2 * 2)
RESERVATIONS = "inference19.sqlite3"


def _number(x):
    if isinstance(x, bool) or not math.isfinite(float(x)):
        raise ValueError("nonfinite")
    return float(x)


def schedule(activated_at):
    first = (int(_number(activated_at) // DAY) + 1) * DAY
    return {phase: (first + a * DAY, first + b * DAY)
            for phase, a, b in (("development", 0, 30), ("oos", 31, 121), ("replica", 122, 212))}


def purge(closed, start, end):
    """Exclude signals, positions and labels crossing a split. Never invent an exit."""
    keep = []
    for row in closed:
        opened, at = _number(row["opened"]), _number(row["at"])
        signal = _number(row.get("signal_at", opened))
        known = _number(row.get("known_at", at))
        if start <= signal <= opened < at <= known < end:
            keep.append(row)
    return keep


def metrics(data, start, end):
    """Daily risk uses liquidating NAV. Fees in closed are already in net."""
    rows, initial = data["daily"], _number(data["initial"])
    if not initial > 0 or not rows or len(rows) * DAY != end - start:
        raise ValueError("coverage")
    if data["flat"] is not True:
        raise ValueError("open_position")
    nav = peak = initial
    drawdown = underwater = duration = 0
    changes, returns, exposures = [], [], []
    for i, row in enumerate(rows):
        day = start + i * DAY
        if (row["day"] != day or row["complete"] is not True
                or not day <= _number(row["known_at"]) <= day + DAY):
            raise ValueError("missing_or_late_day")
        change, exposure = _number(row["net"]), _number(row["exposure"])
        if not 0 <= exposure <= 1:
            raise ValueError("exposure")
        changes.append(change)
        exposures.append(exposure)
        returns.append(change / nav)
        nav = initial + math.fsum(changes)
        if nav <= 0:
            raise ValueError("nonpositive_equity")
        peak = max(peak, nav)
        underwater = underwater + 1 if nav < peak - 1e-9 else 0
        duration = max(duration, underwater)
        drawdown = max(drawdown, 1 - nav / peak)
    closed = purge(data["closed"], start, end)
    if len(closed) != len(data["closed"]):
        raise ValueError("purged_boundary_trade")
    by_market = defaultdict(float)
    pnl = []
    previous = None
    for row in closed:
        if previous is not None and _number(row["opened"]) <= previous:
            raise ValueError("overlap")
        previous = _number(row["at"])
        pnl.append(_number(row["net"]))
        by_market[row["market"]] += pnl[-1]
    net = math.fsum(changes)
    if abs(net - math.fsum(pnl)) > .00001:
        raise ValueError("cash_mismatch")
    gains = math.fsum(max(x, 0.) for x in pnl)
    losses = math.fsum(max(-x, 0.) for x in pnl)
    sigma = stdev(returns) if len(returns) > 1 else 0
    downside = math.sqrt(fmean(min(r, 0.) ** 2 for r in returns))
    annual = fmean(returns) * math.sqrt(365)
    periods = [math.fsum(changes[i:i+30]) for i in range(0, len(rows), 30)]
    best = max(by_market, key=by_market.get, default=None)
    sizes = [abs(x) for x in by_market.values()]
    def total(field):
        if not all(field in r for r in closed):
            return None
        return math.fsum(_number(r[field]) for r in closed)
    return dict(initial_usd=initial, final_usd=nav, net_usd=net, net_pct=100 * net / initial,
                days=len(rows), active_days=sum(x > 0 for x in exposures),
                average_exposure=fmean(exposures), max_drawdown=drawdown, underwater_days=duration,
                sharpe_daily_365=annual / sigma if sigma > 1e-14 else None,
                sortino_daily_365=annual / downside if downside > 1e-14 else None,
                closures=len(pnl), wins=sum(x > 0 for x in pnl),
                expectancy_usd=fmean(pnl) if pnl else None, profit_factor=gains / losses if losses else None,
                fees_usd=total("fee"), turnover_usd=total("turnover"),
                net_by_market=dict(by_market), best_market=best,
                largest_absolute_market_share=max(sizes) / sum(sizes) if sum(sizes) else None,
                net_without_best_market=net - by_market.get(best, 0.),
                net_without_best_trade=net - max(pnl, default=0.),
                net_by_30d=periods, net_without_best_30d=net - max(periods),
                risk_ok=data.get("risk_ok") is True)


def _draws(days):
    import numpy as np
    if days != 90:
        raise ValueError("terminal_window")
    return np.random.default_rng(SEED).integers(days, size=(BOOTSTRAPS, days // BLOCK))


def paired_interval(active, control, *, draws=None):
    """Circular block percentile interval. Each draw samples the same dates on both arms."""
    import numpy as np
    if len(active) != 90 or len(control) != 90:
        raise ValueError("terminal_window")
    diff = np.asarray(active, dtype=float) - np.asarray(control, dtype=float)
    if diff.shape != (90,) or not np.isfinite(diff).all():
        raise ValueError("paired_values")
    if draws is None:
        draws = _draws(len(diff))
    blocks = sum(np.roll(diff, -i) for i in range(BLOCK)) / BLOCK
    sampled = blocks[draws].mean(axis=1)
    low = float(np.quantile(sampled, ALPHA, method="lower"))
    return dict(mean_usd_day=float(diff.mean()), lower_usd_day=low, alpha=ALPHA,
                replications=BOOTSTRAPS, seed=SEED, block_days=BLOCK, positive=low > 0)


def _assess(data, start, end, terminal):
    reports = {}
    draws = None
    for scenario in SCENARIOS:
        entries = data.get(scenario, {})
        report = reports[scenario] = {}
        for key in ARMS:
            if key not in entries:
                report[key] = dict(blockers=["missing_arm"])
                continue
            entry = entries[key]
            try:
                summary = metrics(entry, start, end)
                issues = []
                if not summary["risk_ok"]:
                    issues.append("risk_or_coverage")
                if key == "engine" and entry.get("comparable") is not True:
                    issues.append("unmatched_engine")
                if key != "engine" and summary["initial_usd"] != 100:
                    issues.append("initial_balance")
                if key == "cash" and any(_number(r["net"]) or _number(r["exposure"]) for r in entry["daily"]):
                    issues.append("noncash_control")
                if key in NAMES and terminal:
                    if min(summary["closures"], summary["active_days"]) < 30:
                        issues.append("insufficient_sample")
                    if min(summary["net_usd"], summary["net_without_best_market"],
                           summary["net_without_best_trade"]) <= 1e-9:
                        issues.append("profit_or_concentration")
                report[key] = dict(metrics=summary, blockers=issues)
            except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
                report[key] = dict(blockers=[str(exc)])
        if not terminal:
            continue
        for key in NAMES:
            arm = report[key]
            if "metrics" not in arm:
                continue
            arm["paired"] = {}
            for control in CONTROLS:
                if report[control]["blockers"]:
                    arm["blockers"].append("unavailable_" + control)
                    continue
                if control == "engine" and any(arm["metrics"][k] > report[control]["metrics"][k] + 1e-12
                                               for k in ("max_drawdown", "average_exposure")):
                    arm["blockers"].append("higher_risk")
                if "insufficient_sample" in arm["blockers"]:
                    continue
                if draws is None:
                    draws = _draws(90)
                interval = paired_interval([d["net"] for d in entries[key]["daily"]],
                                           [d["net"] for d in entries[control]["daily"]], draws=draws)
                arm["paired"][control] = interval
                if not interval["positive"]:
                    arm["blockers"].append("uncertain_vs_" + control)
    return reports


def review(activated_at, phase, as_of, load, *, seen=()):
    """Pure lazy gate. The persistent adapter below consumes a slot before reading."""
    start, end = schedule(activated_at)[phase]
    result = dict(start=start, end=end, activated_at=activated_at, phase=phase, eligible=[], authority=False)
    if phase in seen:
        return dict(result, status="already_reserved")
    if _number(as_of) < end:
        return dict(result, status="sealed")
    reports = _assess(load(start, end), start, end, phase != "development")
    passed = [k for k in NAMES if phase != "development" and
              all(not reports[s][k]["blockers"] for s in SCENARIOS)]
    return dict(result, status="reviewed", reports=reports, window_pass=passed)


def combine(oos, replica):
    """Return candidates for human examination, never an order or promotion."""
    activated = oos["activated_at"]
    for item, phase in ((oos, "oos"), (replica, "replica")):
        if (item["activated_at"] != activated or item.get("status") != "reviewed"
                or item["phase"] != phase or (item["start"], item["end"]) != schedule(activated)[phase]
                or item.get("rules") != oos.get("rules")):
            raise ValueError("window_mismatch")
    return [key for key in NAMES if key in oos["window_pass"] and key in replica["window_pass"]]


def _ro(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)


def _ledger_reference(root, start, end):
    """The actual engine uses other assets and stakes. Never forge a matched control."""
    out = dict(comparable=False, reason="different_capital_universe_and_execution")
    try:
        with closing(_ro(root / "paper_v2.sqlite3")) as db:
            marks = []
            epochs = set()
            # A single pass, even when the ledger has no index on finished.
            by_day = {}
            for at, value, epoch in db.execute("""SELECT finished,equity_usd,epoch_sha
                FROM native_runtime_cycles WHERE finished>=? AND finished<?
                AND CAST(finished AS INTEGER) % 86400 >= 86340 ORDER BY id""", (start - 60, end)):
                by_day[(int(at) // DAY + 1) * DAY] = (value, epoch)
            for boundary in range(start, end + DAY, DAY):
                row = by_day.get(boundary)
                if not row or row[0] is None:
                    return dict(out, missing_boundary=boundary)
                marks.append(_number(row[0]))
                epochs.add(row[1])
            if len(epochs) != 1:
                return dict(out, reason="engine_epoch_changed")
            return dict(out, initial_usd=marks[0], final_usd=marks[-1],
                        net_usd=marks[-1] - marks[0],
                        daily_usd=[b - a for a, b in zip(marks, marks[1:])])
    except (sqlite3.Error, TypeError, ArithmeticError, ValueError):
        return dict(out, reason="ledger_unavailable")


def _ticks(db, start, end):
    from learning import observer19
    prior = db.execute("SELECT digest FROM ticks WHERE bar<? ORDER BY bar DESC LIMIT 1", (start,)).fetchone()
    parent = prior[0] if prior else ""
    # Separate pages avoid holding a live SQLite snapshot through the entire study.
    for block in range(start, end, DAY):
        rows = db.execute("""SELECT bar,parent,digest,payload FROM ticks WHERE bar>=? AND bar<?
                           ORDER BY bar""", (block, min(block + DAY, end))).fetchall()
        for row in rows:
            if row[1] != parent:
                raise ValueError("chain_break")
            tick = observer19.unpack(row)
            parent = row[2]
            if tick["version"] != observer19.sim.VERSION:
                raise ValueError("cohort_change")
            yield tick


def _aggregate(ticks, start, end):
    """Join buy and sell in the same sleeve. Only mark cashflows recorded by the observer."""
    keys = [(s, arm, s + "/" + arm) for s in SCENARIOS for arm in NAMES + ("cash", "passive")]
    data = {s: {} for s in SCENARIOS}
    balance, positions = {}, {}
    for s, arm, key in keys:
        data[s][arm] = dict(initial=100., daily=[], closed=[], flat=True, risk_ok=True)
        balance[key] = 100.
    expected = start
    for tick in ticks:
        bar = tick["bar"]
        if bar != expected or not start <= bar <= tick["start"] <= tick["at"] < min(end, bar + 300):
            raise ValueError("missing_or_late_tick")
        if bar % DAY == 0:
            exposed = defaultdict(float)
            partial = set()
        expected += 300
        for scenario, arm, key in keys:
            path = data[scenario][arm]
            action = tick["events"][key]
            wallet = tick["wallets"][key]
            done = tick["observations"][scenario]["end"]
            if not tick["start"] <= done <= tick["at"]:
                raise ValueError("event_order")
            if action["action"] == "buy":
                if key in positions:
                    raise ValueError("overlap")
                positions[key] = dict(action, signal_at=tick["start"], opened=done)
                if _number(action["value"]) > min(15., balance[key] * .15) + 1e-9:
                    path["risk_ok"] = False
            elif action["action"] == "sell":
                entry = positions.pop(key)
                if (entry["market"] != action["market"] or action["parent"] != entry["signal_id"]
                        or action["opened"] != entry["opened"] or action["qty"] != entry["qty"]
                        or abs(_number(action["value"]) - _number(entry["value"])
                               - _number(action["net"])) > .00001):
                    raise ValueError("unpaired_sale")
                fee = _number(entry["fee"]) + _number(action["fee"])
                path["closed"].append(dict(opened=entry["opened"], signal_at=entry["signal_at"],
                                           at=done, known_at=tick["at"], market=entry["market"],
                                           fee=fee, net=action["net"],
                                           turnover=_number(entry["value"]) + _number(action["value"])
                                           - _number(entry["fee"]) + _number(action["fee"])))
            elif action["action"] != "wait":
                raise ValueError("unknown_action")
            path["flat"] = wallet["position"] is None
            if path["flat"] != (key not in positions) or wallet["closed"] != len(path["closed"]):
                raise ValueError("wallet_mismatch")
            if wallet["equity"] is None or action.get("reason") == "unpriced" or tick.get("errors"):
                partial.add(key)
            if wallet["equity"] is not None:
                equity = _number(wallet["equity"])
                if equity <= 0:
                    raise ValueError("invalid_equity")
                exposed[key] += (equity - _number(wallet["cash"])) / equity
                if equity < _number(wallet["peak"]) * .98 - 1e-9:
                    path["risk_ok"] = False
            if expected % DAY == 0:
                if key in partial:
                    # Never carry a stale mark into the next day's PnL.
                    path["daily"].append(dict(day=bar // DAY * DAY, complete=False))
                    continue
                path["daily"].append(dict(day=bar // DAY * DAY, net=equity - balance[key],
                                          exposure=exposed[key] / (DAY // 300),
                                          known_at=tick["at"], complete=True))
                balance[key] = equity
    if expected != end:
        raise ValueError("short_window")
    return data


def review_shadow(root, phase):
    """Offline explicit call. Atomic single consumption survives crashes and concurrent readers.

    Never modifies shadow19.sqlite3 or paper_v2.sqlite3. A failed terminal read
    is spent, including process death between reservation and finalization.
    """
    from learning import observer19
    root = Path(root)
    now = time.time()
    with closing(_ro(root / observer19.FILE)) as source:
        opened, first, rules = source.execute(
            "SELECT opened,first,rules FROM cohort WHERE version=?", (observer19.sim.VERSION,)).fetchone()
        windows = schedule(opened)
        start, end = windows[phase]
        if first != windows["development"][0] or rules != observer19.identity():
            return dict(status="cohort_mismatch", authority=False)
        if now < end:
            return dict(status="sealed", start=start, end=end, authority=False)
        # No payload read for a known incomplete collection or missing dependency.
        count = source.execute("SELECT count(*) FROM ticks WHERE bar>=? AND bar<?", (start, end)).fetchone()[0]
        required = (end - start) // 300
        if count != required:
            return dict(status="incomplete", available=count, required=required, authority=False)
        if phase != "development":
            import numpy  # noqa: F401
        with closing(sqlite3.connect(root / RESERVATIONS, timeout=5)) as journal:
            journal.execute("""CREATE TABLE IF NOT EXISTS reviews(
                rules TEXT, activated REAL, phase TEXT, reserved REAL, result TEXT,
                PRIMARY KEY(rules,activated,phase))""")
            with journal:
                won = journal.execute("INSERT OR IGNORE INTO reviews VALUES(?,?,?,?,NULL)",
                                      (rules, opened, phase, now)).rowcount
            if not won:
                return dict(status="already_reserved", authority=False)
            try:
                report = review(opened, phase, now, lambda a, b: _aggregate(_ticks(source, a, b), a, b))
                report.update(rules=rules, observed_engine=_ledger_reference(root, start, end))
                encoded = json.dumps(report, sort_keys=True, allow_nan=False)
            except Exception as exc:
                report = dict(status="invalid", reason=type(exc).__name__, authority=False)
                encoded = json.dumps(report)
            with journal:
                journal.execute("UPDATE reviews SET result=? WHERE rules=? AND activated=? AND phase=?",
                                (encoded, rules, opened, phase))
            return report
