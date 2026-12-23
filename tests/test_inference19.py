"""Synthetic evidence only. Never open a live cohort or a live ledger."""
from contextlib import closing
from copy import deepcopy
import json
import sqlite3
from unittest.mock import Mock

import pytest

from learning import observer19
from scripts import inference19 as i

DAY = i.DAY
ACTIVATED = 100.


def sample(start, changes, exposure=.12):
    out = dict(initial=100, flat=True, risk_ok=True, closed=[], daily=[], comparable=True)
    for index, net in enumerate(changes):
        day = start + index * DAY
        out["daily"].append(dict(day=day, net=net, exposure=exposure,
                                 known_at=day + DAY - 1, complete=True))
        if exposure:
            out["closed"].append(dict(market="A" if index % 2 else "B", opened=day + 1,
                                      at=day + 500, net=net, fee=.10, turnover=24.))
    return out


def evidence(start, end):
    n = (end - start) // DAY
    normal = dict(trend=sample(start, [.10] * n), engine=sample(start, [.01] * n),
                  passive=sample(start, [.02] * n), cash=sample(start, [0.] * n, 0))
    return dict(normal=normal, stress=deepcopy(normal))


def test_schedule_embargo_and_gate_never_invoke_reader_early():
    periods = i.schedule(ACTIVATED)
    assert periods == dict(development=(DAY, 31 * DAY), oos=(32 * DAY, 122 * DAY),
                           replica=(123 * DAY, 213 * DAY))
    load = Mock(side_effect=AssertionError)
    for phase, (_, end) in periods.items():
        assert i.review(ACTIVATED, phase, end - .001, load)["status"] == "sealed"
        assert i.review(ACTIVATED, phase, end, load, seen=[phase])["status"] == "already_reserved"
    load.assert_not_called()


def test_daily_metrics_actual_pnl_and_concentration_do_not_recharge_fees():
    data = sample(DAY, [1., -2., 1., 1.])
    m = i.metrics(data, DAY, 5 * DAY)
    assert m["final_usd"] == 101 and m["net_pct"] == 1 and m["fees_usd"] == .4
    assert m["profit_factor"] == 1.5 and m["expectancy_usd"] == .25 and m["wins"] == 3
    assert m["net_without_best_market"] == -1 and m["net_without_best_trade"] == 0
    assert m["max_drawdown"] == pytest.approx(2/101) and m["underwater_days"] == 2
    assert m["sharpe_daily_365"] > 0 and m["sortino_daily_365"] > 0
    flat = i.metrics(sample(DAY, [0.] * 4, 0), DAY, 5 * DAY)
    assert flat["sharpe_daily_365"] is flat["sortino_daily_365"] is flat["profit_factor"] is None


@pytest.mark.parametrize("failure", ["future", "missing", "nonfinite", "mismatch", "overlap", "open", "gap"])
def test_invalid_evidence(failure):
    data = sample(DAY, [.2] * 90)
    if failure == "future":
        data["daily"][0]["known_at"] = 2 * DAY + .01
    elif failure == "missing":
        data["daily"][4]["complete"] = False
    elif failure == "nonfinite":
        data["daily"][12]["net"] = float("nan")
    elif failure == "mismatch":
        data["closed"][8]["net"] = 99
    elif failure == "overlap":
        data["closed"][0]["at"] = 2 * DAY + 10
    elif failure == "open":
        data["flat"] = False
    else:
        data["daily"][10]["day"] += DAY
    with pytest.raises(ValueError):
        i.metrics(data, DAY, 91 * DAY)


def test_purge_boundary_labels_signals_and_positions():
    row = dict(opened=15, at=19)
    events = [row, dict(row, signal_at=9), dict(row, opened=9),
              dict(row, at=20), dict(row, known_at=21)]
    assert i.purge(events, 10, 20) == [row]


def test_bootstrap_reproducible_paired_and_circular():
    pytest.importorskip("numpy")
    x = [n / 100 for n in range(90)]
    base = i.paired_interval(x, x)
    assert base["lower_usd_day"] == 0 and not base["positive"]
    assert base["alpha"] == .05 / 96 and base["replications"] == 50_000
    assert i.paired_interval(x, x[::-1]) == i.paired_interval(x, x[::-1])
    # The final block starts with observation 89 and wraps around to 0 and 1.
    circular = i.paired_interval(x, [0] * 90, draws=[[89] * 30])
    assert circular["lower_usd_day"] == pytest.approx(.3)


def test_combined_windows_require_every_control_and_stress():
    pytest.importorskip("numpy")
    development = i.review(ACTIVATED, "development", 31 * DAY, evidence)
    assert not development["window_pass"]
    oos = i.review(ACTIVATED, "oos", 122 * DAY, evidence)
    replica = i.review(ACTIVATED, "replica", 213 * DAY, evidence)
    assert i.combine(oos, replica) == ["trend"] and not oos["authority"]
    assert json.loads(json.dumps(oos, allow_nan=False))["window_pass"] == ["trend"]
    with pytest.raises(ValueError):
        i.combine(oos, oos)
    def broken(start, end):
        data = evidence(start, end)
        data["stress"]["engine"]["comparable"] = False
        data["normal"]["trend"]["daily"][0]["exposure"] = .14
        return data
    bad = i.review(ACTIVATED, "replica", 213 * DAY, broken)
    assert "higher_risk" in bad["reports"]["normal"]["trend"]["blockers"]
    assert "unavailable_engine" in bad["reports"]["stress"]["trend"]["blockers"]
    assert i.combine(oos, bad) == []


def test_observer_day_matches_actual_sleeve_fields():
    def ticks():
        for n in range(288):
            bar = n * 300
            events, wallets = {}, {}
            for s in i.SCENARIOS:
                for name in i.NAMES + ("passive", "cash"):
                    key = s + "/" + name
                    wallet = wallets[key] = observer19.sim.new()
                    events[key] = dict(action="wait")
                    if name != "trend":
                        continue
                    if n == 0:
                        wallet.update(position={"at": 10}, cash="86", equity="99.90")
                        events[key] = dict(action="buy", market="A", signal_id="x",
                                           qty="1", fee=".1", value="14")
                    else:
                        wallet.update(cash="100.20", equity="100.20", closed=1)
                        if n == 1:
                            events[key] = dict(action="sell", market="A", parent="x", opened=10,
                                               qty="1", fee=".1", net=".20", value="14.20")
            yield dict(bar=bar, at=bar + 15, start=bar + 2, wallets=wallets, events=events,
                       observations={s: dict(end=bar + 10) for s in i.SCENARIOS})
    arm = i._aggregate(ticks(), 0, DAY)["normal"]["trend"]
    m = i.metrics(arm, 0, DAY)
    assert m["closures"] == 1 and m["turnover_usd"] == pytest.approx(28.2)
    assert m["fees_usd"] == .20 and m["net_usd"] == pytest.approx(.20)
    with pytest.raises(ValueError):
        i._aggregate(ticks(), 0, 2 * DAY)


def test_private_adapter_single_terminal_reservation_without_touching_source(tmp_path, monkeypatch):
    source = tmp_path / observer19.FILE
    with closing(sqlite3.connect(source)) as db, db:
        db.executescript(observer19.SCHEMA)
        db.execute("INSERT INTO cohort VALUES(?,?,?,?)",
                   (observer19.sim.VERSION, ACTIVATED, DAY, observer19.identity()))
    monkeypatch.setattr(i.time, "time", lambda: 31 * DAY - 1)
    assert i.review_shadow(tmp_path, "development")["status"] == "sealed"
    assert not (tmp_path / i.RESERVATIONS).exists()
    monkeypatch.setattr(i.time, "time", lambda: 31 * DAY)
    assert i.review_shadow(tmp_path, "development")["status"] == "incomplete"
    # Invalid bytes simulate corrupted evidence after the reservation is durable.
    with closing(sqlite3.connect(source)) as db, db:
        db.executemany("INSERT INTO ticks VALUES(?,?,?,?,?)",
                       ((bar, bar + 15, "", str(bar), b"bad") for bar in range(DAY, 31 * DAY, 300)))
    original = source.read_bytes()
    assert i.review_shadow(tmp_path, "development")["status"] == "invalid"
    assert i.review_shadow(tmp_path, "development")["status"] == "already_reserved"
    assert source.read_bytes() == original
