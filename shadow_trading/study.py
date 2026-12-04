"""Observe executability after a hypothetical order's arrival. No orders or balances are written."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json

from engines.execution.router import Contract, Offer, rank
from market_replay.book import books


@dataclass(frozen=True)
class Intent:
    key: str
    at: datetime
    contract: Contract
    side: str
    quantity: int


def observe(observations, intents, *, latency_ms=50, max_wait_ms=500):
    if any(type(x) is not int or x < 0 for x in (latency_ms, max_wait_ms)):
        raise ValueError("invalid timing model")
    pending = {}
    for intent in intents:
        if not intent.key or intent.key in pending or intent.at.utcoffset() is None:
            raise ValueError("invalid intent identity or time")
        if (
            intent.side not in ("buy", "sell")
            or type(intent.quantity) is not int
            or intent.quantity <= 0
        ):
            raise ValueError("invalid side or quantity")
        pending[intent.key] = intent
    results = {}
    for at, snapshot in books(observations):
        for key, intent in tuple(pending.items()):
            arrival = intent.at + timedelta(milliseconds=latency_ms)
            if at < arrival:
                continue
            if at - arrival > timedelta(milliseconds=max_wait_ms):
                results[key] = {"status": "no_observation_before_deadline"}
            else:
                matched = [o for o in snapshot if o.contract == intent.contract]
                if not any(o.at == at for o in matched):
                    continue
                route = rank(
                    intent.contract,
                    matched,
                    side=intent.side,
                    quantity=intent.quantity,
                    at=at,
                )
                results[key] = {
                    "status": "hypothetical_quote"
                    if route["chosen"]
                    else "no_eligible_venue",
                    "observed_at": at.isoformat(),
                    "route": route,
                }
            del pending[key]
    for key in pending:
        results[key] = {"status": "unobserved"}
    return results


def demo():
    at = datetime(2026, 1, 2, 9, 0, tzinfo=timezone.utc)
    contract = Contract("EXAMPLE", "X-DEMO")
    next_tick = at + timedelta(milliseconds=55)
    quotes = [
        Offer("Paper A", contract, at, 999, 1000, 10, available_chf_cents=50000),
        Offer(
            "Paper A",
            contract,
            next_tick,
            1000,
            1001,
            10,
            commission_chf_cents=10,
            available_chf_cents=50000,
        ),
        Offer(
            "Paper B",
            contract,
            next_tick,
            1000,
            1002,
            10,
            commission_chf_cents=1,
            available_chf_cents=50000,
        ),
    ]
    return {
        "data_kind": "synthetic",
        "clock": "UTC",
        "book": "top of book",
        "execution": "hypothetical",
        "observations": observe(quotes, [Intent("arrival", at, contract, "buy", 2)]),
    }


if __name__ == "__main__":
    print(json.dumps(demo(), indent=2))
