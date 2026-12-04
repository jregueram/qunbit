"""Restricted Spanish strategy editor and daily walk-forward replay on ECB EUR/CHF references."""

import json
import math
import re
import sys
import unicodedata
from statistics import mean

from learning.lab import snapshot


_DEFAULTS = {"stop_pct": 0, "trailing_pct": 0, "target_pct": 0, "partial_pct": 50}
_OPTIONS = {
    "stop": "stop_pct",
    "trailing": "trailing_pct",
    "objetivo": "target_pct",
    "parcial": "partial_pct",
}
_STRATEGIES = {"ema", "momentum", "reversion", "dca"}


def _from_text(text):
    if not 0 < len(text) <= 180:
        raise ValueError("La regla debe tener entre 1 y 180 caracteres")
    text = "".join(
        c
        for c in unicodedata.normalize("NFD", text.lower())
        if not unicodedata.combining(c)
    )
    main, *clauses = [phrase.strip() for phrase in text.split(";")]
    match = re.fullmatch(r"(ema|momentum|reversion|dca)\s+([0-9]{1,2})", main)
    if not match:
        raise ValueError(
            "Ejemplo: momentum 5; stop 5; trailing 3; objetivo 8; parcial 50"
        )
    rule = {"strategy": match[1], "window": int(match[2])}
    for clause in clauses:
        option = re.fullmatch(
            r"(stop|trailing|objetivo|parcial)\s+([0-9]{1,3})", clause
        )
        if not option or _OPTIONS[option[1]] in rule:
            raise ValueError("Opción desconocida o duplicada")
        rule[_OPTIONS[option[1]]] = int(option[2])
    return rule


def compile_rule(text_or_dict):
    spec = _from_text(text_or_dict) if isinstance(text_or_dict, str) else text_or_dict
    fields = {"strategy", "window", *_DEFAULTS}
    if (
        type(spec) is not dict
        or set(spec) - fields
        or not {"strategy", "window"} <= spec.keys()
    ):
        raise ValueError("Campos de regla inválidos")
    spec = {**_DEFAULTS, **spec}
    if type(spec["strategy"]) is not str or spec["strategy"] not in _STRATEGIES:
        raise ValueError("Estrategia desconocida")
    for key, low, high in (
        ("window", 2, 60),
        ("partial_pct", 1, 100),
        ("stop_pct", 0, 99),
        ("trailing_pct", 0, 99),
        ("target_pct", 0, 99),
    ):
        if type(spec[key]) is not int or not low <= spec[key] <= high:
            raise ValueError(f"{key} debe ser un entero de {low} a {high}")
    return spec


def _entry(prices, index, lookback, method, step):
    history = prices[index - lookback : index]
    latest = history[-1]
    if method == "dca":
        return "buy" if step % lookback == 0 else "hold"
    if method == "momentum":
        indicator = prices[index - lookback - 1]
    elif method == "reversion":
        indicator = mean(history)
        return "buy" if latest < indicator else "sell"
    else:
        indicator = history[0]
        alpha = 2 / (lookback + 1)
        for price in history[1:]:
            indicator += alpha * (price - indicator)
    return "buy" if latest > indicator else "sell"


def _exit(rule, units, cost_basis, high, mark, took_profit):
    pct = lambda key: rule[key] / 100
    if rule["stop_pct"] and mark <= (cost_basis / units) * (1 - pct("stop_pct")):
        return 1, "stop"
    if rule["trailing_pct"] and mark <= high * (1 - pct("trailing_pct")):
        return 1, "trailing"
    if (
        not took_profit
        and rule["target_pct"]
        and mark >= (cost_basis / units) * (1 + pct("target_pct"))
    ):
        return pct("partial_pct"), "objetivo"
    return 0, ""


def study(rule, *, rows=None):
    spec = compile_rule(rule)
    official = rows is None
    rows = snapshot() if rows is None else list(rows)
    if len(rows) < 70 or len(rows) > 20000:
        raise ValueError("Se requieren entre 70 y 20.000 referencias")
    dates, prices = zip(*rows)
    if any(a >= b for a, b in zip(dates, dates[1:])) or any(
        not math.isfinite(p) or p <= 0 for p in prices
    ):
        raise ValueError("Serie diaria inválida")
    capital, fee, friction, start = 1000.0, 0.25, 0.0004, 61
    cash, units, basis, high, peak, drawdown = capital, 0.0, 0.0, 0.0, capital, 0.0
    fees_paid = 0.0
    trades, folds = [], []
    took_profit = False
    nav = capital
    for i in range(start, len(rows)):
        if (i - start) % 63 == 0:
            folds.append(
                {
                    "known_through": dates[i - 1],
                    "from": dates[i],
                    "to": dates[min(len(rows) - 1, i + 62)],
                    "start_chf": nav,
                    "end_chf": nav,
                }
            )
        mark, mid = prices[i - 1], prices[i]
        side = _entry(prices, i, spec["window"], spec["strategy"], i - start)
        fraction, reason = 0, ""
        if units:
            high = max(high, mark)
            fraction, reason = _exit(spec, units, basis, high, mark, took_profit)
        if i == len(rows) - 1:
            side, fraction, reason = "sell", 1.0, "cierre_programado"
        elif not fraction and side == "sell":
            fraction, reason = 1.0, "señal"
        if units and fraction:
            qty = units * fraction
            price = mid * (1 - friction)
            cash += qty * price - fee
            fees_paid += fee + qty * (mid - price)
            basis *= 1 - fraction
            units -= qty
            took_profit = True
            trades.append(
                {
                    "side": "sell",
                    "signal_date": dates[i - 1],
                    "day": dates[i],
                    "quantity": qty,
                    "price": price,
                    "reason": reason,
                }
            )
        elif side == "buy" and (not units or spec["strategy"] == "dca"):
            budget = min(cash, capital * 0.1) if spec["strategy"] == "dca" else cash
            if budget > fee:
                price = mid * (1 + friction)
                qty = (budget - fee) / price
                if not units:
                    high, took_profit = mid, False
                cash -= budget
                basis += budget
                units += qty
                fees_paid += fee + qty * (price - mid)
                trades.append(
                    {
                        "side": "buy",
                        "signal_date": dates[i - 1],
                        "day": dates[i],
                        "quantity": qty,
                        "price": price,
                        "reason": spec["strategy"],
                    }
                )
        nav = cash + units * mid
        peak = max(peak, nav)
        drawdown = max(drawdown, 1 - nav / peak)
        folds[-1]["end_chf"] = nav
    return {
        "data_kind": ("histórico BCE" if official else "serie de investigación")
        + " con ejecuciones hipotéticas",
        "rule": spec,
        "start_chf": capital,
        "end_chf": nav,
        "net_return": nav / capital - 1,
        "max_drawdown": drawdown,
        "cost_chf": fees_paid,
        "fills": len(trades),
        "trades": trades[-20:],
        "folds": folds,
        "commission_chf": fee,
        "one_way_friction_bps": 4,
        "evaluation": "regla prefijada, bloques de 63 referencias, señal en t-1 y ejecución en t",
    }


if __name__ == "__main__":
    print(
        json.dumps(
            study(" ".join(sys.argv[1:]) or "momentum 5"), ensure_ascii=False, indent=2
        )
    )
