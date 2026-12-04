"""Read-only coverage of the original automatic spot receipts over a bounded interval."""

import argparse
import json
from collections import Counter
from contextlib import ExitStack, closing
from datetime import datetime
from pathlib import Path

from market_replay.episode_entry_rules import identify, purchase_proof
from scripts.morning_paper import ro


def coverage(wallet, journal, archive, after, through):
    if not after < through:
        raise ValueError("El corte final debe ser posterior al inicial")
    counts = Counter()
    written = Counter()
    buys = Counter()
    last = wallet.execute(
        "SELECT count(*) FROM fills WHERE at>? AND at<=?", (after, through)
    ).fetchone()[0]
    for fill in wallet.execute(
        "SELECT * FROM market_fills WHERE origin='automatic' AND at>? AND at<=? ORDER BY at,rowid",
        (after, through),
    ):
        side = fill["side"]
        counts[side] += 1
        try:
            receipt = json.loads(fill["receipt"])
            vote = receipt.get("committee") or {}
            signal = vote.get("signal_evidence") or {}
            if signal.get("rule") and signal.get("window"):
                written[side] += 1
            if side == "buy":
                attempt = journal.execute(
                    "SELECT * FROM attempts WHERE id=?", (fill["request_id"],)
                ).fetchone()
                proof = purchase_proof(receipt, journal, archive)
                status, _ = identify(fill, receipt, attempt, proof)
                buys[status] += 1
        except (
            ArithmeticError,
            AttributeError,
            IndexError,
            KeyError,
            TypeError,
            ValueError,
        ):
            if side == "buy":
                buys["evidencia_malformada"] += 1
    return {
        "fills_nucleo": last,
        "ampliados_automaticos": dict(counts),
        "regla_y_ventana_escritas": dict(written),
        "verificacion_compras": dict(buys),
    }


def report(directory, after, through):
    with ExitStack() as stack:

        def db(name):
            conn = stack.enter_context(closing(ro(directory / name)))
            conn.execute("BEGIN")
            return conn

        archive_name = "buy-inputs.sqlite3"
        archive = db(archive_name) if (directory / archive_name).is_file() else None
        return coverage(
            db("paper_v2.sqlite3"),
            db("universe-strategy.sqlite3"),
            archive,
            after,
            through,
        )


def epoch(value):
    moment = datetime.fromisoformat(value)
    if moment.utcoffset() is None:
        raise ValueError("La fecha requiere zona horaria")
    return moment.timestamp()


if __name__ == "__main__":
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--directory", type=Path, required=True)
    args.add_argument("--after", type=epoch, required=True)
    args.add_argument("--through", type=epoch, required=True)
    opt = args.parse_args()
    print(json.dumps(report(opt.directory, opt.after, opt.through), indent=2))
