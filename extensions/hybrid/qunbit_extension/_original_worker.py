"""Internal worker for a finite set of inspected original analytical functions."""
import importlib
import json
import math
from pathlib import Path
import sys

sys.dont_write_bytecode = True


def deny_network(event, args):
    if event.startswith(("socket.connect", "socket.bind", "socket.getaddrinfo", "subprocess.Popen", "os.system", "os.exec", "os.spawn")):
        raise PermissionError("Network/process calls are disabled in original analytical worker")


def finite_array(values, max_length=10000):
    if not isinstance(values, list) or not 1 <= len(values) <= max_length or not all(type(v) in (float, int) and math.isfinite(v) for v in values):
        raise ValueError("Bounded finite numeric list required")
    return values


def run(root, request):
    sys.path.insert(0, str(root))
    sys.addaudithook(deny_network)
    operation, payload = request["operation"], request["payload"]
    if operation == "strategy_features":
        from strategies.momentum import signal
        from strategies.weekly_trend import target
        series = payload["prices"]
        if not isinstance(series, dict) or not 1 <= len(series) <= 12:
            raise ValueError("1..12 price series required")
        features = {}
        for symbol, raw in series.items():
            prices = finite_array(raw, 2000)
            if any(value <= 0 for value in prices):
                raise ValueError("Positive prices required")
            direction, trend, known = [], [], []
            for i in range(len(prices)):
                direction.append({"buy": 1, "sell": -1, "hold": 0}[signal(prices[i-2:i+1])] if i >= 2 else 0)
                value = target(prices[max(0, i-180):i+1]) if payload.get("daily_closes") is True else None
                # Target is treated as a learned feature, never as a hard exposure cap.
                trend.append(value if value is not None else 0.0)
                known.append(value is not None)
            features[symbol] = {"momentum": direction, "weekly_trend": trend, "weekly_known": known}
        return {"features": features, "source_functions": ["strategies.momentum.signal", "strategies.weekly_trend.target"], "weekly_feature_uses_declared_daily_closes": payload.get("daily_closes") is True, "exposure_caps_applied": False}
    if operation == "momentum":
        from strategies.momentum import signal
        return {"signal": signal(finite_array(payload["prices"], 3))}
    if operation == "weekly_trend":
        from strategies.weekly_trend import target, rebalance
        value = target(finite_array(payload["closes"]))
        current = float(payload.get("current_fraction", 0))
        if not math.isfinite(current) or not 0 <= current <= 1:
            raise ValueError("Invalid current fraction")
        return {"target": value, "rebalance": rebalance(current, value)}
    if operation == "diversified_allocation":
        from strategies.diversified import allocation_problem
        if set(payload["history"]) != {"BTC", "ETH", "PAXG"}:
            raise ValueError("Original diversified strategy requires BTC, ETH, PAXG")
        history = {key: finite_array(series) for key, series in payload["history"].items()}
        return allocation_problem(history, finite_array(payload["current_weights"], 3))
    if operation == "qaoa_probabilities":
        from engines.quantum.tournament import probabilities
        energies = finite_array(payload["energies"], 256)
        n = payload["n"]
        if type(n) is not int or not 1 <= n <= 8:
            raise ValueError("1..8 qubits required")
        gamma, beta = float(payload["gamma"]), float(payload["beta"])
        if not math.isfinite(gamma + beta):
            raise ValueError("Finite angles required")
        return {"probabilities": probabilities(energies, n, gamma, beta)}
    if operation == "qaoa_tournament":
        from engines.quantum.tournament import tournament
        return tournament()
    if operation == "quantum_allocation":
        from agents.quantum_allocation import allocation
        if not isinstance(payload.get("bars"), dict) or not 1 <= len(payload["bars"]) <= 12:
            raise ValueError("1..12 assets required")
        if any(len(series) > 10000 for series in payload["bars"].values()):
            raise ValueError("Too many input bars")
        description, result = allocation(payload)
        return {"description": description, **result}
    if operation == "risk_loss_limit":
        from paper_trading.v2_risk import loss_limit
        values = [payload[key] for key in ("equity", "peak", "day_open")]
        if any(type(value) is not int or value <= 0 for value in values):
            raise ValueError("Positive integer CHF cents required")
        return {"veto": loss_limit(*values), "monetary_unit": "CHF_cent"}
    if operation == "risk_veto":
        from decimal import Decimal
        from paper_trading.v2_market import Book
        from paper_trading.v2_risk import veto
        row = dict(payload["book"])
        for key in ("bid", "ask", "bid_size", "ask_size"):
            row[key] = Decimal(str(row[key]))
        inputs = {key: value for key, value in payload.items() if key != "book"}
        monetary = ("gross", "fee", "cash", "equity", "projected", "peak", "day_open", "exposure")
        for key in monetary:
            if type(inputs[key]) is not int or inputs[key] < 0:
                raise ValueError("Monetary inputs must be nonnegative integer CHF cents")
        for key in ("now", "quantity", "held"):
            if not isinstance(inputs[key], (int, float)) or not math.isfinite(inputs[key]):
                raise ValueError("Finite quantity/times required")
        if any(type(inputs[key]) is not int or inputs[key] < 0 for key in ("quantity", "held")):
            raise ValueError("Original quantities are nonnegative integer atomic units")
        return {"veto": veto(book=Book(**row), **inputs), "monetary_unit": "CHF_cent"}
    if operation == "portfolio_session_gate":
        from dataclasses import asdict
        from paper_trading.portfolio_risk import Session, spendable_cash
        session_values = payload["session"]
        for key in ("opening_equity", "opening_capital", "high", "capital"):
            if type(session_values[key]) is not int or session_values[key] < 0:
                raise ValueError("Session monetary values must be integer CHF cents")
        session = Session(**session_values)
        for key in ("equity", "projected", "cash_after"):
            if type(payload[key]) is not int or payload[key] < 0:
                raise ValueError("Monetary inputs must be integer CHF cents")
        session = session.observe(payload["equity"], payload["at"])
        current_cash = payload.get("current_cash", payload["cash_after"])
        if type(current_cash) is not int or current_cash < 0:
            raise ValueError("Current cash must be integer CHF cents")
        return {"veto": session.gate(payload["side"], payload["projected"], payload["cash_after"]),
                "session": asdict(session), "spendable_cash": spendable_cash(payload["equity"], payload["cash_after"]),
                "spendable_cash_before": spendable_cash(payload["equity"], current_cash),
                "monetary_unit": "CHF_cent", "state_persisted": False}
    raise ValueError("Operation is not in the analytical allowlist")


if __name__ == "__main__":
    try:
        output = run(Path(sys.argv[1]).resolve(), json.loads(sys.stdin.read(1_000_001)))
        print(json.dumps(output, ensure_ascii=False, allow_nan=False))
    except Exception as exc:
        print(json.dumps({"error_type": type(exc).__name__, "message": str(exc)[:500]}))
        sys.exit(1)

