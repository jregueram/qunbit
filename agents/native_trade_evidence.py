"""Owner-only paper diagnostics. Only the dated aggregates leave the ledger host."""

from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
import json
import math
from pathlib import Path
import sqlite3


ROLES = (14, 15, 38)
LIMIT = 100  # Same observed window as NativeOwnerRuntime.orders.
SOURCE = "Libro paper nativo · ejecuciones USD/USDT de la campaña activa"
ERRORS = {
    "state": "Falta una cartera paper nativa en USD con fecha válida.",
    "campaign": "No se pudo acreditar la campaña activa del propietario.",
    "receipt": "No se pudo verificar la integridad de los recibos o sus importes.",
    "empty": "No hay ejecuciones USD/USDT en la ventana de recibos.",
    "ledger": "El libro nativo no está disponible para lectura.",
    "packet": "El agregado de recibos no es válido.",
}


def _require(ok):
    if not ok:
        raise ValueError("invalid evidence")


def _date(t):
    _require(type(t) in (int, float) and math.isfinite(t) and t > 0)
    return datetime.fromtimestamp(t, timezone.utc)


def _amount(raw):
    _require(isinstance(raw, str) and 0 < len(raw) <= 48)
    value = Decimal(raw)
    _require(value.is_finite() and 0 <= value <= Decimal("1e17") and value.as_tuple().exponent >= -12)
    return value


def _conversion_fee(receipt, currency, side, gross, fee):
    if currency == "USD":
        _require("usd_conversion" not in receipt)
        return Decimal(0)
    # USD on-demand wallets settle each USDT fill with a distinct recorded conversion.
    fx = receipt["usd_conversion"]
    _require(fx["mode"] == "paper_usd_on_demand_139" and fx["currency"] == currency and fx["side"] == side)
    _require(_amount(fx["quantity"]) == (gross + fee if side == "buy" else gross - fee))
    converted, cost = _amount(fx["gross_usd"]), _amount(fx["fee_usd"])
    _require(converted > cost and Decimal(fx["delta_usd"]) == (-converted if side == "buy" else converted) - cost)
    return cost


def extract(root, state, now):
    """Validate a consistent read-only snapshot locally. No raw receipts, IDs or paths in the packet."""
    from paper_trading.native_cutover_preflight import fingerprint

    error = "state"
    try:
        _date(now)
        portfolio = state["native_portfolio"]
        epoch = portfolio["epoch_sha256"]
        _require(portfolio["reference"] == "USD" and state.get("reference", "USD") == "USD"
                 and portfolio.get("mode", state.get("mode")) == "paper"
                 and state.get("mode", "paper") == "paper" and not state.get("live_execution_enabled"))
        for record in (state, portfolio):
            if "asof" in record:
                value = record["asof"]
                at = datetime.fromisoformat(value) if isinstance(value, str) else _date(value)
                _require(at.utcoffset() is not None)
                now = min(now, at.timestamp())
        error = "campaign"
        uri = (Path(root) / "paper_v2.sqlite3").resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=.03)) as db:
            db.execute("BEGIN")
            row = db.execute("""SELECT e.source_sha,e.plan_json FROM native_epoch e
                JOIN native_authority_scope s ON s.id=1 AND s.scope='owner' AND s.epoch_sha=e.plan_sha
                WHERE e.id=1 AND e.plan_sha=? AND e.state='operational_paper'""", (epoch,)).fetchone()
            _require(row is not None)
            plan = json.loads(row[1])
            _require(plan.pop("plan_sha256") == epoch == fingerprint(plan) and plan["source_sha256"] == row[0]
                     and plan["kind"] == "native_owner_fresh_paper_v1" and plan["reference"] == "USD"
                     and plan["crypto_reference"] == "USDT" and plan["cash_mode"] == "paper_usd_on_demand_139"
                     and _date(plan["at"]) <= _date(now))
            error = "receipt"
            # A concurrent execution after the cutoff must not displace an older in-window receipt.
            rows = db.execute("""SELECT request_id,ticket_id,digest,receipt FROM native_order_fills
                                WHERE CASE WHEN json_type(receipt,'$.at') IN ('integer','real')
                                         THEN json_extract(receipt,'$.at')<=? ELSE 1 END
                                ORDER BY rowid DESC LIMIT ?""", (now, LIMIT)).fetchall()
        if "fill_count" in state:
            _require(len(rows) == min(state["fill_count"], LIMIT))
        totals = {}
        latest = 0
        for request, ticket, digest, raw in rows:
            receipt = json.loads(raw)
            _require(fingerprint(receipt) == digest and receipt["epoch_sha256"] == epoch
                     and receipt["request_id"] == request and receipt["ticket_id"] == ticket
                     and receipt["kind"] == "native_rehearsal_fill")
            stamp = receipt["at"]
            year = _date(stamp).year
            _require(plan["at"] <= stamp <= now)
            fill = receipt["fill"]
            currency = fill["currency"]
            if currency not in ("USD", "USDT"):
                continue
            side = fill["side"]
            gross, fee = _amount(fill["gross"]), _amount(fill["fee"])
            _require(side in ("buy", "sell") and gross > fee and _amount(fill["quantity"]) > 0)
            conversion_fee = _conversion_fee(receipt, currency, side, gross, fee)
            bucket = totals.setdefault((year, currency), [0, 0, Decimal(0), Decimal(0), Decimal(0)])
            bucket[0 if side == "buy" else 1] += 1
            bucket[2] += gross
            bucket[3] += fee
            bucket[4] += conversion_fee
            latest = max(latest, stamp)
        if not totals:
            return {"version": 1, "error": "empty"}
        return {"version": 1, "at": latest, "buckets": [
            [year, currency, buys, sells, str(gross), str(fee), str(fx)]
            for (year, currency), (buys, sells, gross, fee, fx) in sorted(totals.items())
        ]}
    except (sqlite3.Error, OSError):
        return {"version": 1, "error": "ledger"}
    except (ValueError, TypeError, ArithmeticError, AttributeError, KeyError, RecursionError):
        return {"version": 1, "error": error}


def _missing(code):
    reason = ERRORS.get(code, ERRORS["packet"])
    return {role: dict(status="sin datos", summary=reason, source=SOURCE, quality=reason,
                       metrics={}, kind="diagnóstico", data_at=None, duration_ms=None) for role in ROLES}


def calculate(packet):
    """Deterministic, standard-library only. No clock, storage, market or order access."""
    try:
        _require(packet["version"] == 1)
        if "error" in packet:
            return _missing(packet["error"])
        latest = _date(packet["at"])
        buckets = packet["buckets"]
        _require(isinstance(buckets, list) and 0 < len(buckets) <= LIMIT)
        buys = sells = 0
        turnover, fees = {}, {}
        conversions = Decimal(0)
        for year, currency, b, s, gross, fee, fx in buckets:
            _require(type(year) is int and 1970 <= year <= latest.year and currency in ("USD", "USDT"))
            _require(type(b) is type(s) is int and min(b, s) >= 0 and 0 < b + s <= LIMIT)
            volume, cost, converted = _amount(gross), _amount(fee), _amount(fx)
            _require(volume > cost and (currency == "USDT" or not converted))
            amounts = turnover.setdefault(str(year), {})
            _require(currency not in amounts)
            amounts[currency] = float(volume)
            fees[currency] = fees.get(currency, Decimal(0)) + cost
            buys += b
            sells += s
            conversions += converted
        _require(buys + sells <= LIMIT and str(latest.year) in turnover)
    except (ValueError, TypeError, KeyError, ArithmeticError, OSError):
        return _missing("packet")

    total = dict(fees)
    total["USD"] = total.get("USD", Decimal(0)) + conversions
    amounts = {ccy: float(amount) for ccy, amount in total.items()}
    count = buys + sells
    yearly = " · ".join(f"{year} ({', '.join(sorted(currencies))})" for year, currencies in sorted(turnover.items()))
    charged = ", ".join(k for k in sorted(total) if total[k] > 0)
    fee_note = f"Comisiones paper registradas en {charged}." if charged else "Sin comisiones en estos recibos."

    def report(summary, **metrics):
        return dict(status="funcional", summary=summary, kind="simulación", source=SOURCE,
                    data_at=latest.isoformat(), duration_ms=None,
                    quality=f"{count} recibos con huella y campaña verificadas entre los últimos {LIMIT}.",
                    metrics=dict(reference="USD", diagnostic_only=True, receipt_count=count, **metrics))

    return {
        14: report(f"Ejecuciones paper verificadas · compras {buys} · ventas {sells}.",
                   buys=buys, sells=sells, verified_fills=count, fees_by_currency=amounts.copy()),
        15: report(f"Volumen bruto observado por año UTC y divisa · {yearly}. Sin cálculo ni clasificación fiscal.",
                   turnover_by_year=turnover, classification=None),
        38: report(f"{fee_note} El libro no mide costes de cómputo.",
                   paper_fees_by_currency=amounts, trade_fees_by_currency={k: float(v) for k, v in fees.items()},
                   conversion_fees_usd=float(conversions)),
    }


def opinions(root, state, now):
    return calculate(extract(root, state, now))
