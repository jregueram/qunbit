"""Tick externo de investigación. Se conserva fecha de mercado y de disponibilidad."""

from datetime import datetime, timezone
from decimal import Decimal


def tick(venue, instrument, at, bid, ask):
    timestamp = datetime.fromisoformat(at)
    if timestamp.utcoffset() is None:
        raise ValueError("Fecha sin huso horario")
    bid, ask = Decimal(str(bid)), Decimal(str(ask))
    if not bid.is_finite() or not ask.is_finite() or not 0 < bid <= ask:
        raise ValueError("Libro inválido")
    return {
        "venue": venue,
        "instrument": instrument,
        "event_utc": timestamp.astimezone(timezone.utc).isoformat(),
        "observed_utc": datetime.now(timezone.utc).isoformat(),
        "bid": str(bid),
        "ask": str(ask),
        "execution_enabled": False,
    }
