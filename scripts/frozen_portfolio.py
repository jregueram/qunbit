"""Compara el inventario de una revisión con la cartera paper y CHF. El motor sólo se abre para lectura."""

import argparse
import hashlib
import json
import os
import sqlite3
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from decimal import Decimal as D
from pathlib import Path

from backend.verdicts import readonly
from paper_trading.market_orders import FX, converted, market_book
from paper_trading.qpu_forward import depth
from paper_trading.v2_market import PAIRS, stamp
from paper_trading.v2_sizing import value
from scripts.kraken_snapshot import KrakenSnapshots
from scripts.performance_watchers import singleton
from scripts import portfolio_exit_depth

ROOT = Path(__file__).resolve().parents[1]
NAME = "Actualización del motor de exposición semanal y control de coste"
PERIOD = 300
TTL = 60


def compact(x):
    return json.dumps(
        x, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def revision(path):
    with closing(readonly(path)) as db:
        row = db.execute("SELECT id,name,payload FROM revisions WHERE id=1").fetchone()
        if not row or row["name"] != NAME:
            raise ValueError("No concuerda la revisión semanal")
        return {**json.loads(row["payload"]), "id": row["id"], "name": row["name"]}


def nonzero(holdings):
    return {k: v for k, v in sorted(holdings.items()) if v}


def ledger(db, ref, now):
    genesis = db.execute(
        "SELECT id,asset,units,value_cents,at FROM funding WHERE id='genesis'"
    ).fetchone()
    if (
        not genesis
        or hashlib.sha256(json.dumps(list(genesis)).encode()).hexdigest()
        != ref["owner"]
    ):
        raise ValueError("La autoridad de cartera no coincide con la revisión")
    old, live = Counter(), Counter()
    old_cap = cap = noncash = 0
    for row in db.execute(
        "SELECT asset,units,value_cents,at FROM funding ORDER BY rowid"
    ):
        at = datetime.fromisoformat(row["at"]).timestamp()
        if at > now or row["value_cents"] <= 0 or row["units"] <= 0:
            raise ValueError("Fecha o cantidad de aportación sin reconciliar")
        live[row["asset"]] += row["units"]
        cap += row["value_cents"]
        # A positive credit committed after the snapshot may share the same timestamp.
        if old_cap < ref["capital"]:
            if at > ref["at"]:
                raise ValueError("La revisión requeriría una aportación posterior")
            old[row["asset"]] += row["units"]
            old_cap += row["value_cents"]
        elif row["asset"] != "CHF":
            noncash += row["value_cents"]
    if old_cap != ref["capital"]:
        raise ValueError("No cuadra el capital del corte")
    for name, table, pk, asset in (
        ("core", "fills", "id", "asset"),
        ("extended", "market_fills", "rowid", "wallet_asset"),
    ):
        rows = db.execute(
            f"SELECT {pk} seq,{asset} asset,side,units,gross,fee,at FROM {table} ORDER BY {pk}"
        )
        count = fees = maxseq = 0
        for r in rows:
            if r["side"] not in ("buy", "sell") or r["at"] > now:
                raise ValueError("Recibo incompleto o posterior a la instantánea")
            sign = 1 if r["side"] == "buy" else -1
            live[r["asset"]] += sign * r["units"]
            live["CHF"] -= sign * r["gross"] + r["fee"]
            # Sequence is the authoritative commit boundary, even for equal timestamps.
            if r["seq"] <= ref[name]:
                if r["at"] > ref["at"]:
                    raise ValueError("Recibo futuro en la revisión")
                old[r["asset"]] += sign * r["units"]
                old["CHF"] -= sign * r["gross"] + r["fee"]
                fees += r["fee"]
                count += 1
                maxseq = r["seq"]
        if (count, fees, maxseq) != (ref[name + "_n"], ref[name + "_fees"], ref[name]):
            raise ValueError("Secuencias/comisiones de la revisión sin reconciliar")
    actual = nonzero(dict(db.execute("SELECT asset,units FROM wallet")))
    if nonzero(live) != actual or any(n < 0 for n in (*live.values(), *old.values())):
        raise ValueError(
            "Inventario o efectivo reconstruidos no coinciden con el libro"
        )
    if len(nonzero({k: n for k, n in old.items() if k != "CHF"})) != ref["held"]:
        raise ValueError("Número de posiciones del corte distinto")
    return nonzero(old), actual, cap - old_cap, noncash


def observed(book, source, origin, at):
    if not book.current(at) or book.received_at is None:
        return None
    return {
        "bid": str(book.bid),
        "ask": str(book.ask),
        "mid": str(book.mid),
        "bid_at": book.bid_at,
        "ask_at": book.ask_at,
        "received_at": book.received_at,
        "source": source,
        "origin": origin,
    }


def parts(source):
    _label, *cross = source.rsplit(" × Kraken ", 1)
    if cross and cross[0] not in FX.values():
        raise ValueError("Cruce FX sin verificar")
    return cross[0] if cross else None


def market_data(db, asset, cycle, now):
    """Return exact CHF BBOs known by the cutoff; sparse valuation rows may be absent."""
    if asset in PAIRS:
        raw = cycle["books"].get(asset)
        mark = (
            observed(depth(raw), "Kraken · " + PAIRS[asset], "ciclo", now)
            if raw
            else None
        )
        if mark:
            mark["native_book"] = depth(raw).record()
            mark["fx_book"] = None
        return mark, ("kraken", PAIRS[asset], None)
    if not asset.startswith("@") or ":" not in asset:
        return None, None
    venue, market = asset[1:].split(":", 1)
    records = []
    row = db.execute(
        """SELECT source,native_book,fx_book,recorded_at FROM market_mark_history
                      WHERE wallet_asset=? AND recorded_at<=? ORDER BY first_cycle DESC LIMIT 1""",
        (asset, now),
    ).fetchone()
    if row:
        records.append(
            (
                row["recorded_at"],
                row["source"],
                json.loads(row["native_book"]),
                json.loads(row["fx_book"]) if row["fx_book"] else None,
                "marca del motor",
            )
        )
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_valuation_receipts'").fetchone():
        extra=db.execute("""SELECT recorded_at,source,native_book,fx_book FROM market_valuation_receipts
                   WHERE wallet_asset=? AND recorded_at<=? ORDER BY recorded_at DESC LIMIT 1""",(asset,now)).fetchone()
        if extra:
            records.append((extra["recorded_at"],extra["source"],json.loads(extra["native_book"]),json.loads(extra["fx_book"]) if extra["fx_book"] else None,
                            "marca de cartera del motor · instantánea Kraken WebSocket L2"))
    fill = db.execute(
        """SELECT receipt,at FROM market_fills WHERE market_key=? AND at<=? ORDER BY at DESC LIMIT 1""",
        (asset[1:], now),
    ).fetchone()
    if fill:
        d = json.loads(fill["receipt"])
        if d.get("source") and d.get("native_book"):
            records.append(
                (
                    fill["at"],
                    d["source"],
                    d["native_book"],
                    d.get("fx_book"),
                    "recibo del motor",
                )
            )
    route = None
    for _, source, native, forex, origin in sorted(
        records, key=lambda x: x[0], reverse=True
    ):
        cross = parts(source)
        if bool(cross) != bool(forex):
            continue
        route = (venue, market, cross)
        n = depth(native)
        fx = depth(forex) if forex else None
        if n.current(now) and (not fx or fx.current(now)):
            mark = observed(converted(n, fx), source, origin, now)
            if mark:
                mark["native_book"] = n.record()
                mark["fx_book"] = fx.record() if fx else None
                return mark, route
    return None, route


def cycle_at(db, t, cycle=None):
    r = (
        db.execute("SELECT at,books FROM cycles WHERE id=? AND at<=?", (cycle, t))
        if cycle is not None
        else db.execute(
            "SELECT at,books FROM cycles WHERE at<=? ORDER BY id DESC LIMIT 1", (t,)
        )
    ).fetchone()
    if not r:
        raise ValueError("Falta ciclo para la valoración")
    return {"at": r["at"], "books": json.loads(r["books"])}


def equity(port, marks):
    return port.get("CHF", 0) + sum(
        value(q, D(marks[k]["mid"])) for k, q in port.items() if k != "CHF" and q
    )


def compared(live, frozen, prices, added, principal):
    actual = equity(live, prices)
    fixed = equity(frozen, prices) + added
    return {
        "real_paper_centimos": actual,
        "inventario_fijo_centimos": fixed,
        "efectivo_centimos": principal + added,
        "pl_real_paper_centimos": actual - principal - added,
        "pl_inventario_fijo_centimos": fixed - principal - added,
        "pl_efectivo_centimos": 0,
        "diferencia_real_menos_conservar_centimos": actual - fixed,
    }


def vintage(book, now):
    if book is None:
        return {"estado": "sin libro público recibido"}
    return {
        "estado": "vigente"
        if book.current(now) and book.received_at is not None
        else "fuera de vigencia",
        "bid_at": book.bid_at,
        "ask_at": book.ask_at,
        "received_at": book.received_at,
        "edad_bid_s": round(now - book.bid_at, 2),
        "edad_ask_s": round(now - book.ask_at, 2),
    }


def archive_anchor(db, ref, original):
    if ref["stale"] or ref["missing"]:
        raise ValueError("La revisión de partida incluye precios antiguos o faltantes")
    cycle = cycle_at(db, ref["at"], ref["cycle"])
    marks = {k: market_data(db, k, cycle, ref["at"])[0] for k in original if k != "CHF"}
    if not all(marks.values()) or equity(original, marks) != ref["equity"]:
        raise ValueError(
            "No se pudo reproducir al céntimo la valoración original con libros vigentes"
        )
    return {"revision": ref, "holdings": original, "marks": marks}


class Compare:
    def __init__(
        self, directory, *, clock=time.time, fetch=market_book, snapshot_fetch=None
    ):
        self.dir = Path(directory)
        self.clock = clock
        self.fetch = fetch
        self.snapshot_fetch = snapshot_fetch
        self.private = self.dir / "comparacion-inventario"
        self.private.mkdir(exist_ok=True)
        self.path = self.private / "observacion.sqlite3"
        self.ref = revision(self.dir / "morning-monitor" / "observation.sqlite3")
        self.cache = {}
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript("""CREATE TABLE IF NOT EXISTS baseline(id INTEGER PRIMARY KEY,body TEXT NOT NULL,digest TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS samples(id INTEGER PRIMARY KEY,at REAL NOT NULL,complete INTEGER NOT NULL,body TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS archive(slot INTEGER PRIMARY KEY,at REAL NOT NULL,complete INTEGER NOT NULL,body TEXT NOT NULL);
                CREATE TRIGGER IF NOT EXISTS fixed_reference BEFORE UPDATE ON baseline BEGIN SELECT RAISE(ABORT,'Ancla inmutable');END;
                CREATE TRIGGER IF NOT EXISTS kept_reference BEFORE DELETE ON baseline BEGIN SELECT RAISE(ABORT,'Ancla inmutable');END;""")
            saved = db.execute(
                "SELECT body,digest FROM baseline WHERE id=?", (self.ref["id"],)
            ).fetchone()
            if saved:
                if hashlib.sha256(saved[0].encode()).hexdigest() != saved[1]:
                    raise ValueError("Integridad de ancla")
                self.anchor = json.loads(saved[0])
                if self.anchor["revision"] != self.ref:
                    raise ValueError("La revisión ya no coincide")
            else:
                with closing(readonly(self.dir / "paper_v2.sqlite3")) as owner:
                    old, *_ = ledger(owner, self.ref, clock())
                    self.anchor = archive_anchor(owner, self.ref, old)
                raw = compact(self.anchor)
                db.execute(
                    "INSERT INTO baseline VALUES(?,?,?)",
                    (self.ref["id"], raw, hashlib.sha256(raw.encode()).hexdigest()),
                )

    def snapshot(self, db=None):
        if db is None:
            with closing(readonly(self.dir / "paper_v2.sqlite3")) as wallet:
                return self.snapshot(wallet)
        db.execute(
            "SELECT id FROM portfolio LIMIT 1"
        ).fetchone()  # pin WAL snapshot before reading the clock
        now = self.clock()
        frozen, live, added, noncash = ledger(db, self.ref, now)
        if frozen != self.anchor["holdings"]:
            raise ValueError("Cambió el inventario del corte")
        cycle = cycle_at(db, now)
        markets = (set(frozen) | set(live)) - {"CHF"}
        prices, routes = {}, {}
        for key in sorted(markets):
            mark, route = market_data(db, key, cycle, now)
            if mark:
                prices[key] = mark
            if route:
                routes[key] = route
        return now, live, added, noncash, markets, prices, routes, cycle["at"]

    def backfill(self):
        """Recover from the primary monitor's committed sequence boundaries without network."""
        with closing(sqlite3.connect(self.path)) as output, output:
            last_slot = output.execute(
                "SELECT coalesce(max(slot),-1) FROM archive"
            ).fetchone()[0]
            with closing(
                readonly(self.dir / "morning-monitor" / "observation.sqlite3")
            ) as primary:
                snapshots = primary.execute(
                    "SELECT slot,payload FROM snapshots WHERE slot>? AND json_extract(payload,'$.at')>? ORDER BY slot LIMIT 60",
                    (last_slot, self.ref["at"]),
                ).fetchall()
            if not snapshots:
                return
            with closing(readonly(self.dir / "paper_v2.sqlite3")) as db:
                db.execute("SELECT id FROM portfolio LIMIT 1").fetchone()
                now = self.clock()
                for slot, raw in snapshots:
                    snap = json.loads(raw)
                    if snap["at"] > now:
                        raise ValueError("El archivo contiene un corte futuro")
                    report = {
                        "revision_id": self.ref["id"],
                        "observado_utc": stamp(snap["at"]),
                        "origen": "instantánea archivada",
                        "resultado": None,
                    }
                    try:
                        held = ledger(db, snap, now)[0]
                        cycle = cycle_at(db, snap["at"], snap["cycle"])
                        keys = (set(held) | set(self.anchor["holdings"])) - {"CHF"}
                        marks = {
                            key: market_data(db, key, cycle, snap["at"])[0]
                            for key in sorted(keys)
                        }
                        valid = {key: mark for key, mark in marks.items() if mark}
                        report.update(
                            activos_valorados=len(valid),
                            activos_necesarios=len(keys),
                            faltan=sorted(keys - valid.keys()),
                        )
                        if len(valid) == len(keys):
                            if snap["equity"] != equity(held, valid):
                                raise ValueError(
                                    "El valor común no reproduce el patrimonio publicado"
                                )
                            report.update(
                                libros=valid,
                                resultado=compared(
                                    held,
                                    self.anchor["holdings"],
                                    valid,
                                    snap["capital"] - self.ref["capital"],
                                    self.ref["equity"],
                                ),
                            )
                    except (ValueError, KeyError) as err:
                        report["incidencia"] = str(err)
                    output.execute(
                        "INSERT OR IGNORE INTO archive VALUES(?,?,?,?)",
                        (
                            slot,
                            snap["at"],
                            int(report["resultado"] is not None),
                            compact(report),
                        ),
                    )

    def collect(self):
        self.backfill()
        now, _live, _added, _noncash, keys, prices, routes, _cycle = self.snapshot()
        required = set()
        for key in keys - prices.keys():
            path = routes.get(key)
            if path and path[0] in ("gate", "mexc", "kraken"):
                required.add(path[:2])
                if path[2]:
                    required.add(("kraken", path[2]))

        def acquire(pair):
            cached = self.cache.get(pair)
            if (
                cached
                and cached.received_at is not None
                and cached.current(now)
                and now - cached.received_at < 20
            ):
                return pair, cached
            try:
                return pair, self.fetch(*pair)
            except (
                OSError,
                ValueError,
                TypeError,
                KeyError,
                IndexError,
                ArithmeticError,
            ):
                return pair, None

        with ThreadPoolExecutor(max_workers=3) as pool:
            newly = dict(pool.map(acquire, sorted(required)))
        self.cache.update({k: v for k, v in newly.items() if v})
        before_ws = self.clock()
        request_ws = {
            symbol
            for venue, symbol in required
            if venue == "kraken"
            and (
                not (rest := self.cache.get((venue, symbol)))
                or rest.received_at is None
                or not rest.current(before_ws)
            )
        }
        snapshot_books = (
            self.snapshot_fetch(request_ws)
            if self.snapshot_fetch and request_ws
            else {}
        )
        with closing(readonly(self.dir / "paper_v2.sqlite3")) as wallet:
            return self.finalize(wallet, request_ws, snapshot_books)

    def finalize(self, wallet, request_ws, snapshot_books):
        now, live, added, noncash, keys, prices, routes, cycle_at_time = self.snapshot(wallet)
        missing_detail = {}
        additional = []
        verified = {}

        def public_leg(pair):
            rest = self.cache.get(pair)
            if rest and rest.received_at is not None and rest.current(now):
                return rest, None
            ws = snapshot_books.get(pair[1]) if pair[0] == "kraken" else None
            if ws and ws[0].current(now) and ws[0].received_at is not None:
                return ws[0], ws[1]
            return rest, None

        for key in keys - prices.keys():
            route = routes.get(key)
            if not route:
                missing_detail[key] = {"estado": "sin ruta de procedencia verificable"}
                continue
            native, ws_native = public_leg(route[:2])
            fx, ws_fx = public_leg(("kraken", route[2])) if route[2] else (None, None)
            if (
                not native
                or native.received_at is None
                or not native.current(now)
                or (
                    route[2]
                    and (not fx or fx.received_at is None or not fx.current(now))
                )
            ):
                missing_detail[key] = {
                    "plaza": route[0],
                    "producto": route[1],
                    "nativo": vintage(native, now),
                }
                if route[2]:
                    missing_detail[key].update(par_fx=route[2], fx=vintage(fx, now))
                continue
            source = f"{route[0]} · {route[1]}" + (
                " × Kraken " + route[2] if route[2] else ""
            )
            mark = observed(
                converted(native, fx), source, "libro público consultado", now
            )
            if mark:
                prices[key] = {
                    **mark,
                    "native_book": native.record(),
                    "fx_book": fx.record() if fx else None,
                }
                if ws_native or ws_fx:
                    additional.append(key)
                    prices[key]["origin"] = (
                        "libro público con instantánea Kraken WebSocket v2"
                    )
                    legs = {}
                    for label, symbol, item in (
                        ("nativo", route[1], ws_native),
                        ("fx", route[2], ws_fx),
                    ):
                        if item:
                            verified[symbol] = {
                                "snapshot": item,
                                "rest_en_ese_corte": vintage(
                                    self.cache.get(("kraken", symbol)), now
                                ),
                            }
                            legs[label] = symbol
                    prices[key]["patas_websocket"] = legs
        complete = set(prices) == keys
        report = {
            "revision_id": self.ref["id"],
            "inicio_utc": stamp(self.ref["at"]),
            "observado_utc": stamp(now),
            "at": now,
            "ciclo_del_motor_utc": stamp(cycle_at_time),
            "edad_ciclo_s": round(now - cycle_at_time, 3),
            "estado": "completo" if complete else "cobertura_incompleta",
            "activos_necesarios": len(keys),
            "activos_valorados": len(prices),
            "faltan": sorted(keys - prices.keys()),
            "detalle_faltantes": missing_detail,
            "activos_valorados_sin_ws": len(prices) - len(additional),
            "activos_recuperados_ws": sorted(additional),
            "evidencia_kraken_ws": verified,
            "lote_kraken_ws": {
                "solicitados": sorted(request_ws) if self.snapshot_fetch else [],
                "recibos_verificados": sorted(snapshot_books),
                "incidencia": getattr(self.snapshot_fetch, "error", None)
                if request_ws
                else None,
            },
            "libros": prices,
            "aportaciones_centimos": added,
            "aportaciones_no_chf_centimos": noncash,
            "efectivo_activo_centimos": live.get("CHF", 0),
            "efectivo_inicial_centimos": self.anchor["holdings"].get("CHF", 0),
            "patrimonio_inicial_centimos": self.ref["equity"],
            "horizonte_max_libro_s": TTL,
            "edad_maxima_s": round(
                max(
                    (
                        now - min(x["bid_at"], x["ask_at"], x["received_at"])
                        for x in prices.values()
                    ),
                    default=0,
                ),
                3,
            ),
            "valoracion": "punto medio CHF común; redondeo por saldo al céntimo; sin venta teórica ni cargos de liquidación",
            "resultado": None,
        }
        report["liquidacion_en_punta"] = portfolio_exit_depth.comparison(
            live, self.anchor["holdings"], added, self.ref["equity"], prices, now, self.dir, wallet=wallet
        )
        if complete:
            report["resultado"] = compared(
                live, self.anchor["holdings"], prices, added, self.ref["equity"]
            )
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "INSERT INTO samples(at,complete,body) VALUES(?,?,?)",
                (now, int(complete), compact(report)),
            )
            prev = db.execute(
                "SELECT body FROM (SELECT at,body FROM samples WHERE complete=1 UNION ALL SELECT at,body FROM archive WHERE complete=1) ORDER BY at DESC LIMIT 1"
            ).fetchone()
        latest = json.loads(prev[0]) if prev else None
        if latest:
            report["ultima_completa"] = {
                "observado_utc": latest["observado_utc"],
                "origen": latest.get("origen", "observación directa"),
                "resultado": latest["resultado"],
            }
        self.write(
            "ULTIMA_COMPARACION.json",
            json.dumps(report, indent=2, ensure_ascii=False) + "\n",
        )
        result = report["resultado"]
        rows = [
            "# Comparación paper desde la revisión semanal",
            "",
            f"Corte inicial {report['inicio_utc']}. Lectura común {report['observado_utc']}.",
            f"Se valoraron {len(prices)} de {len(keys)} activos. Antigüedad máxima entre las puntas aceptadas: {report['edad_maxima_s']} s.",
            "",
        ]
        rows.extend(portfolio_exit_depth.markdown(report["liquidacion_en_punta"]))
        rows.extend(["", "## Valoración al precio medio", ""])
        if additional:
            rows.append(
                f"En este corte, los libros del motor y REST cubrieron {report['activos_valorados_sin_ws']}/{len(keys)} activos. Las instantáneas de la plaza verificadas por CRC32 completaron {', '.join(sorted(additional))}.\n"
            )
        if result:
            rows += [
                "| Escenario | Patrimonio CHF | P/L del tramo tras aportaciones CHF |",
                "|---|---:|---:|",
            ]
            for label, k in (
                ("Cartera paper observada", "real_paper"),
                ("Conservar inventario", "inventario_fijo"),
                ("Conservar CHF", "efectivo"),
            ):
                rows.append(
                    f"| {label} | {result[k + '_centimos'] / 100:.2f} | {result['pl_' + k + '_centimos'] / 100:+.2f} |"
                )
            rows += [
                "",
                f"Diferencia de la cartera operada frente a conservar el inventario: {result['diferencia_real_menos_conservar_centimos'] / 100:+.2f} CHF.",
            ]
        else:
            rows += [
                "Falta un libro vigente para "
                + ", ".join(report["faltan"])
                + ". El P/L del tramo queda sin calcular para esta lectura."
            ]
            if latest:
                previous = latest["resultado"]
                rows.append(
                    "La última comparación completa corresponde a "
                    + latest["observado_utc"]
                    + f". La cartera paper llevaba {previous['pl_real_paper_centimos'] / 100:+.2f} CHF, el inventario fijo {previous['pl_inventario_fijo_centimos'] / 100:+.2f} CHF y el efectivo +0.00 CHF desde el corte. Diferencia entre operar y conservar {previous['diferencia_real_menos_conservar_centimos'] / 100:+.2f} CHF."
                )
        rows += [
            "",
            f"Las aportaciones posteriores equivalen a {added / 100:.2f} CHF. Los dos referentes las conservan en CHF por el valor contabilizado al aportarlas.",
            "Las tres carteras se marcan al mismo punto medio de cada plaza y divisa. El referente de efectivo parte del patrimonio inicial en CHF sin modelizar costes de liquidación. El saldo paper incluye comisiones pagadas. La diferencia es descriptiva y depende del movimiento del mercado y del inventario heredado.",
        ]
        self.write("COMPARACION_INVENTARIO.md", "\n".join(rows) + "\n")
        return report

    def failed(self, err):
        now = self.clock()
        info = {
            "at": now,
            "revision_id": self.ref["id"],
            "inicio_utc": stamp(self.ref["at"]),
            "observado_utc": stamp(now),
            "estado": "lectura_no_reconciliada",
            "resultado": None,
            "incidencia": str(err),
            "tipo": type(err).__name__,
        }
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "INSERT INTO samples(at,complete,body) VALUES(?,0,?)",
                (now, compact(info)),
            )
        self.write(
            "ULTIMA_COMPARACION.json",
            json.dumps(info, ensure_ascii=False, indent=2) + "\n",
        )
        self.write(
            "COMPARACION_INVENTARIO.md",
            f"# Comparación paper desde la revisión semanal\n\nLa lectura de {stamp(now)} queda sin valoración. {type(err).__name__}: {err}.\n",
        )

    def write(self, name, data):
        temp = self.private / (name + f".{os.getpid()}.tmp")
        temp.write_text(data, encoding="utf-8")
        os.replace(temp, self.private / name)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--data", type=Path, default=ROOT / "data/qunbit-v02")
    cli.add_argument("--watch", action="store_true")
    args = cli.parse_args()
    tool = Compare(args.data, snapshot_fetch=KrakenSnapshots())
    with singleton(tool.private):
        while True:
            try:
                r = tool.collect()
                print(
                    r["observado_utc"],
                    r["estado"],
                    r["activos_valorados"],
                    "/",
                    r["activos_necesarios"],
                    flush=True,
                )
            except (
                sqlite3.Error,
                OSError,
                ArithmeticError,
                ValueError,
                KeyError,
                TypeError,
            ) as err:
                if not args.watch:
                    raise
                try:
                    tool.failed(err)
                except (sqlite3.Error, OSError) as output_error:
                    print(
                        stamp(time.time()),
                        "No se pudo guardar la incidencia",
                        type(output_error).__name__,
                        flush=True,
                    )
                print(
                    stamp(time.time()),
                    "Lectura no disponible",
                    type(err).__name__,
                    flush=True,
                )
            if not args.watch:
                break
            time.sleep(PERIOD)
