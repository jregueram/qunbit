"""Adaptación de la entrega tickByTickBidAsk de TWS. La sesión debe ser paper."""

from datetime import datetime, timezone
from brokers.marketdata import tick


def from_tick_by_tick(contract_id, epoch, bid, ask, *, session):
    if session != "paper" or type(contract_id) is not int or contract_id <= 0:
        raise ValueError("Se requiere contrato identificado de sesión paper")
    return tick(
        "IBKR TWS callback paper",
        f"conId:{contract_id}",
        datetime.fromtimestamp(epoch, timezone.utc).isoformat(),
        bid,
        ask,
    )
