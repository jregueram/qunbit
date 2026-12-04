"""Restricted offline Q-learning, chronological challenger selection, and genealogy."""

import hashlib
import json
import math
import random


START_CHF = 100.0
FEE_CHF = 0.25
FRICTION = 0.0004


def _episode(prices, params, q, *, train=False, rng=None, fixed=None):
    """Choose after reference t, switch at t+1. Financing/shorts disabled."""
    holding, cash, units = 0, START_CHF, 0.0
    equity, peak, max_dd, costs, fills = START_CHF, START_CHF, 0.0, 0.0, 0
    total_reward = 0.0
    for t in range(1, len(prices) - 1):
        momentum = prices[t] / prices[t - 1] - 1
        threshold = params["threshold"]
        trend = 1 if momentum > threshold else -1 if momentum < -threshold else 0
        state = (trend, holding, int(equity / peak < 0.98))
        qs = q.get(state, (0.0, 0.0))
        terminal = t == len(prices) - 2
        if terminal:
            action = 0
        elif fixed is not None:
            action = fixed
        elif train and rng.random() < params["epsilon"]:
            action = rng.randrange(2)
        else:
            action = int(qs[1] > qs[0])

        future_price = prices[t + 1]
        if action != holding:
            if action:
                units = (cash - FEE_CHF) / (future_price * (1 + FRICTION))
                cash = 0.0
                notional = units * future_price
            else:
                notional = units * future_price
                cash = notional * (1 - FRICTION) - FEE_CHF
                units = 0.0
            costs += FEE_CHF + notional * FRICTION
            fills += 1
        next_equity = cash + units * future_price
        if next_equity <= 0:
            raise ValueError("Cuenta experimental agotada")
        previous_dd = 1 - equity / peak
        peak = max(peak, next_equity)
        dd = 1 - next_equity / peak
        max_dd = max(max_dd, dd)
        # Repeated high exposure, downside changes and growth of drawdown carry a penalty.
        growth = math.log(next_equity / equity)
        reward = (
            growth
            - params["risk"] * (max(0.0, dd - previous_dd) + max(0.0, -growth))
            - 0.00001 * action
        )
        total_reward += reward
        if train:
            next_move = future_price / prices[t] - 1
            next_trend = (
                1 if next_move > threshold else -1 if next_move < -threshold else 0
            )
            next_state = (next_trend, action, int(dd > 0.02))
            target = (
                reward
                if terminal
                else reward + params["discount"] * max(q.get(next_state, (0.0, 0.0)))
            )
            values = q.setdefault(state, [0.0, 0.0])
            values[action] += params["alpha"] * (target - values[action])
        equity, holding = next_equity, action
    return {
        "end_chf": equity,
        "net_return": equity / START_CHF - 1,
        "max_drawdown": max_dd,
        "fills": fills,
        "costs_chf": costs,
        "reward": total_reward,
    }


def _fit(prices, params, seed):
    table = {}
    rng = random.Random(seed)
    for _ in range(24):
        _episode(prices, params, table, train=True, rng=rng)
    return table


def league(rows):
    """Schedule fixed before evaluation. Final period never enters search or training."""
    dates, prices = zip(*rows)
    if len(prices) < 500 or not all(math.isfinite(p) and p > 0 for p in prices):
        raise ValueError("Serie insuficiente o inválida")
    training, validation, holdout = prices[:300], prices[300:400], prices[400:]
    founders = [
        {
            "alpha": 0.12,
            "discount": 0.85,
            "epsilon": 0.22,
            "threshold": 0.001,
            "risk": 0.50,
        },
        {
            "alpha": 0.20,
            "discount": 0.92,
            "epsilon": 0.35,
            "threshold": 0.002,
            "risk": 0.25,
        },
        {
            "alpha": 0.08,
            "discount": 0.97,
            "epsilon": 0.28,
            "threshold": 0.003,
            "risk": 0.75,
        },
    ]
    candidates, tables = [], {}

    def candidate(params, parent=None):
        ident = "q-" + str(len(candidates) + 1)
        table = _fit(training, params, 41)
        tables[ident] = table
        summary = _episode(validation, params, table)
        payload = json.dumps(
            sorted((k, v) for k, v in table.items()), separators=(",", ":")
        )
        row = {
            "id": ident,
            "parent": parent,
            "parameters": params,
            "validation": summary,
            "validation_score": summary["net_return"] - summary["max_drawdown"],
            "learned_state_count": len(table),
            "weights_sha256": hashlib.sha256(payload.encode()).hexdigest(),
        }
        candidates.append(row)
        return row

    for params in founders:
        candidate(params)
    best_parent = max(candidates, key=lambda row: row["validation_score"])
    for factor in (0.70, 1.30):
        params = dict(best_parent["parameters"])
        params["threshold"] *= factor
        candidate(params, best_parent["id"])
    selected = max(candidates, key=lambda row: row["validation_score"])
    params, table = selected["parameters"], tables[selected["id"]]
    score = _episode(holdout, params, table)
    baseline = _episode(holdout, params, {}, fixed=0)
    passive = _episode(holdout, params, {}, fixed=1)
    reasons = ["requiere muestra independiente adicional y revisión de riesgos"]
    if score["net_return"] <= max(baseline["net_return"], passive["net_return"]):
        reasons.append("no supera ambas referencias netas")
    if score["fills"] < 10:
        reasons.append("escasez de operaciones evaluables")
    return {
        "kind": "Q-learning tabular simulado",
        "starting_chf": START_CHF,
        "training": [dates[0], dates[299]],
        "selection": [dates[300], dates[399]],
        "holdout": [dates[400], dates[-1]],
        "candidates": candidates,
        "selected": selected["id"],
        "holdout_result": score,
        "holdout_cash": baseline,
        "holdout_hold_eur": passive,
        "champion": "efectivo CHF",
        "promotion": "bloqueada",
        "reasons": reasons,
        "weights": [{"state": list(k), "q": v} for k, v in sorted(table.items())],
    }
