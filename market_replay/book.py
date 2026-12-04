"""Replay bid/ask snapshots in receipt order; prevent implicit backfilling of missing books."""

from itertools import groupby


def books(observations):
    current = {}
    previous = None
    for at, group in groupby(observations, key=lambda offer: offer.at):
        if previous is not None and at <= previous:
            raise ValueError("observations must be chronological")
        keys = set()
        for offer in group:
            key = (offer.broker, offer.contract)
            if key in keys:
                raise ValueError("ambiguous simultaneous update of same venue contract")
            keys.add(key)
            current[key] = offer
        yield at, tuple(current.values())
        previous = at
