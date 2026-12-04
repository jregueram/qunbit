"""Read-only reconciliation of a restored paper wallet, in native integer units."""
import argparse
from collections import Counter
from contextlib import closing
from pathlib import Path
import sqlite3


def reconcile(database):
    calculated = Counter()
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("SQLite no supera el control de integridad.")
        for asset, units in db.execute("SELECT asset,units FROM funding"):
            calculated[asset] += units
        counts = {}
        for table, field in (("fills", "asset"), ("market_fills", "wallet_asset")):
            counts[table] = 0
            for asset, side, units, gross, fee in db.execute(f"SELECT {field},side,units,gross,fee FROM {table}"):
                if side not in ("buy", "sell") or units <= 0 or gross < 0 or fee < 0:
                    raise ValueError(f"Asiento inválido en {table}")
                sign = 1 if side == "buy" else -1
                calculated["CHF"] -= sign * gross + fee
                calculated[asset] += sign * units
                counts[table] += 1
        actual = dict(db.execute("SELECT asset,units FROM wallet"))
        if any(actual.get(asset, 0) != calculated[asset] for asset in set(actual) | set(calculated)):
            raise ValueError("Diferencia entre los asientos y la cartera restaurada.")
    return counts, len(actual)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("database", type=Path)
    result, assets = reconcile(cli.parse_args().database)
    print(f"{sum(result.values())} ejecuciones y {assets} saldos conciliados.")
