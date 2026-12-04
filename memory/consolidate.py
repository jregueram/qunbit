"""Consolida eventos confirmados en vistas con referencia estable a su fuente."""

from datetime import datetime, timezone
from memory.core import Memory


def consolidate(memory, ledger):
    count = 0
    for order in ledger.orders():
        ref = order["request_id"] + ":" + order["status"]
        source = "simulador local / " + order["strategy"]
        for kind, note in [
            ("episodic", order),
            ("operational", {"status": order["status"], "symbol": order["symbol"]}),
        ]:
            memory.remember(kind + ":" + ref, kind, order["at"], source, note)
        if order["reason"]:
            memory.remember(
                "error:" + ref,
                "error",
                order["at"],
                source,
                {"reason": order["reason"]},
            )
        count += 1
    return {"decisions_examined": count}


def latest(memory, kind):
    return memory.recall(kind, datetime.now(timezone.utc).isoformat())[-100:]
