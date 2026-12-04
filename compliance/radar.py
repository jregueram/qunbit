"""Indicios descriptivos de la cuenta paper en CHF para revisión humana."""

from collections import defaultdict, deque
from datetime import date

REFERENCE = (
    "https://www.estv.admin.ch/dam/fr/sd-web/oOz28af293pZ/dbst-ks-2012-1-036-d-fr.pdf"
)


def radar(orders):
    lots = defaultdict(deque)
    years = {}
    for order in orders:
        if order["status"] not in ("filled", "partially_filled"):
            continue
        day = date.fromisoformat(order["at"][:10])
        row = years.setdefault(
            str(day.year),
            {
                "turnover_cents": 0,
                "commission_cents": 0,
                "min_holding_days": None,
                "fills": 0,
            },
        )
        fill = order["fill"]
        qty = fill["quantity"]
        row["fills"] += 1
        row["turnover_cents"] += qty * fill["price_cents"]
        row["commission_cents"] += fill["commission_cents"]
        inventory = lots[(order["symbol"], order["broker"])]
        if order["side"] == "buy":
            inventory.append([qty, day])
            continue
        while qty > 0:
            units, opened = inventory[0]
            days = (day - opened).days
            row["min_holding_days"] = (
                min(row["min_holding_days"], days)
                if row["min_holding_days"] is not None
                else days
            )
            used = min(qty, units)
            qty -= used
            inventory[0][0] -= used
            if not inventory[0][0]:
                inventory.popleft()
    return {
        "source": "simulated",
        "currency": "CHF",
        "inventory_method": "FIFO para duración",
        "years": years,
        "reference": REFERENCE,
        "classification": None,
        "review": [
            "Duración de tenencia",
            "Volumen anual frente al patrimonio inicial total",
            "Ingresos netos personales",
            "Financiación externa",
            "Finalidad de los derivados",
        ],
        "scope": "Solo movimientos virtuales de este libro. Los ingresos y el patrimonio externos son desconocidos.",
    }
