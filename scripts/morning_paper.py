"""Prospective private paper account monitor. Run as python -m scripts.morning_paper."""

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal as D
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import zlib

from paper_trading.v2_sizing import value
from paper_trading.fee_sensitivity import fee_scenario

ROOT = Path(__file__).resolve().parents[1]
NAME = "INFORME_PAPER_MANANA.md"
PERIOD = 60


def stamp(at):
    return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def ro(path):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    db.execute("PRAGMA query_only=ON")
    db.row_factory = sqlite3.Row
    return db


def provenance(book, at):
    if not book:
        return None
    try:
        bid, ask = (D(str(book[k])) for k in ("bid", "ask"))
        times = [float(book[k]) for k in ("bid_at", "ask_at")]
        if book.get("received_at") is not None:
            times.append(float(book["received_at"]))
        if (not bid.is_finite() or not ask.is_finite() or not 0 < bid <= ask
                or not all(0 <= at - t <= 60 for t in times)):
            return None
        return (bid + ask) / 2
    except (ValueError, KeyError, TypeError, ArithmeticError):
        return None


def fill_records(db, last):
    core = db.execute("""SELECT f.id seq,f.asset wallet_asset,f.at,f.units,f.gross,f.fee,f.side,
        json_extract(c.books,'$.'||f.asset) b,
        json_extract(s.report,'$.'||f.asset||'.quantum_status') AS qstatus
        FROM fills f LEFT JOIN cycles c ON c.id=f.cycle LEFT JOIN scans s ON s.cycle=f.cycle
        WHERE f.id>? ORDER BY f.id""", (last["core"],))
    for r in core:
        book = json.loads(r["b"] or "null")
        yield "núcleo", r, book, r["qstatus"] or "sin_evidencia"
    extended = db.execute("""SELECT rowid seq,wallet_asset,at,units,gross,fee,side,receipt,origin
        FROM market_fills WHERE rowid>? ORDER BY rowid""", (last["extended"],))
    for r in extended:
        receipt = json.loads(r["receipt"] or "{}")
        if r["origin"] != "automatic":
            branch = "manual"
        elif receipt.get("quantum_status") == "dictamen_fisico":
            branch = "dictamen_fisico" if (receipt.get("quantum") or {}).get("job_id") else "sin_evidencia"
        else:
            branch = receipt.get("quantum_status") or "sin_evidencia"
        yield "ampliados", r, receipt.get("book"), branch


def fill_events(db, last):
    for source, row, book, branch in fill_records(db, last):
        yield event(source, row, book, branch)


def event(source, row, book, branch):
    midpoint = provenance(book, row["at"])
    adverse = None
    if midpoint is not None:
        difference = row["gross"] - value(row["units"], midpoint)
        adverse = difference if row["side"] == "buy" else -difference
    return [source, row["seq"], row["at"], row["side"], row["fee"], adverse, branch]


def wallet_marks(db, books, now):
    extras = {r[0]: r for r in db.execute("SELECT wallet_asset,price,marked_at FROM market_instruments")}
    for key, units in db.execute("SELECT asset,units FROM wallet WHERE units<>0"):
        if key == "CHF":
            yield key, units, units, True
            continue
        if key.startswith("@") and key in extras:
            _, price, at = extras[key]
            price, fresh = D(price), 0 <= now - at <= 60
        elif key in books:
            book = books[key]
            price = (D(str(book["bid"])) + D(str(book["ask"]))) / 2
            fresh = provenance(book, now) is not None
        else:
            yield key, units, None, False
            continue
        yield key, units, value(units, price), fresh


def ledger_owner(db):
    genesis = db.execute("SELECT id,asset,units,value_cents,at FROM funding WHERE id='genesis'").fetchone()
    if not genesis:
        raise ValueError("La autoridad no tiene la aportación inicial registrada")
    return hashlib.sha256(json.dumps(list(genesis)).encode()).hexdigest()


def account(db, clock):
    db.execute("BEGIN")
    owner = ledger_owner(db)
    now = clock()
    cycle = db.execute("SELECT id,at,books FROM cycles ORDER BY id DESC LIMIT 1").fetchone()
    if not cycle:
        raise ValueError("La autoridad aún no tiene una valoración observada")
    if cycle["at"] > now:
        raise ValueError("El ciclo más reciente tiene fecha futura")
    equity = stale_value = held = stale = missing = 0
    for key, _, amount, fresh in wallet_marks(db, json.loads(cycle["books"]), now):
        held += key != "CHF"
        if amount is None:
            missing += 1
            continue
        equity += amount
        if not fresh:
            stale += 1
            stale_value += amount
    result = dict(at=now, cycle=cycle["id"], cycle_at=cycle["at"], equity=equity,
                  held=held, stale=stale, stale_value=stale_value, missing=missing,
                  capital=db.execute("SELECT SUM(value_cents) FROM funding").fetchone()[0],
                  owner=owner)
    for table, ident, alias in (("fills", "id", "core"), ("market_fills", "rowid", "extended")):
        seq, n, fees = db.execute(f"SELECT coalesce(max({ident}),0),count(*),coalesce(sum(fee),0) FROM {table}").fetchone()
        result[alias], result[alias + "_n"], result[alias + "_fees"] = seq, n, fees
    return result


def observation_directory(directory):
    """Resolve an immutable account anchor, preserving reports from earlier ledgers."""
    directory = Path(directory).resolve()
    legacy = directory / "morning-monitor"
    old = legacy / "observation.sqlite3"
    cohorts = legacy / "cohorts"
    if not old.exists() and not cohorts.is_dir():
        return legacy
    ledger = directory / "paper_v2.sqlite3"
    with closing(ro(ledger)) as account_db:
        owner = ledger_owner(account_db)

    def matches(path):
        with closing(ro(path)) as db:
            row = db.execute("SELECT ledger,payload FROM anchor WHERE id=1").fetchone()
        return row and Path(row["ledger"]).resolve() == ledger and json.loads(row["payload"])["owner"] == owner

    if old.is_file() and matches(old):
        return legacy
    selected = cohorts / owner[:16]
    journal = selected / "observation.sqlite3"
    if journal.exists() and not matches(journal):
        raise ValueError("El diario de esta cohorte pertenece a otra cuenta o libro")
    return selected


class Monitor:
    def __init__(self, directory, root=ROOT, clock=time.time):
        self.directory, self.root, self.clock = Path(directory).resolve(), Path(root), clock
        self.ledger = self.directory / "paper_v2.sqlite3"
        self.default_root = self.root
        self.select_cohort()

    def select_cohort(self):
        self.private = observation_directory(self.directory)
        self.path = self.private / "observation.sqlite3"
        self.root = self.default_root if self.private == self.directory / "morning-monitor" else self.private

    def capture(self, *, start=False):
        if not start and not self.path.is_file():
            raise ValueError("Falta el corte prospectivo. Sólo --start puede fijarlo.")
        if not self.ledger.is_file():
            raise ValueError("No se encuentra el libro local de la cartera paper.")
        self.private.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=10)) as log:
            log.executescript("""
                CREATE TABLE IF NOT EXISTS anchor(id INTEGER PRIMARY KEY CHECK(id=1),ledger TEXT NOT NULL,payload TEXT NOT NULL);
                CREATE TRIGGER IF NOT EXISTS anchor_immutable BEFORE UPDATE ON anchor BEGIN SELECT RAISE(ABORT,'Corte inmutable'); END;
                CREATE TRIGGER IF NOT EXISTS anchor_permanent BEFORE DELETE ON anchor BEGIN SELECT RAISE(ABORT,'Corte inmutable'); END;
                CREATE TABLE IF NOT EXISTS snapshots(slot INTEGER PRIMARY KEY,payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS reports(slot INTEGER PRIMARY KEY,markdown_zlib BLOB NOT NULL);
                CREATE TABLE IF NOT EXISTS fills(source TEXT,seq INTEGER,at REAL,side TEXT,fee INTEGER,
                     adverse INTEGER,branch TEXT,PRIMARY KEY(source,seq)) WITHOUT ROWID;
            """)
            with log:
                log.execute("BEGIN IMMEDIATE")
                anchor = log.execute("SELECT ledger,payload FROM anchor WHERE id=1").fetchone()
                if anchor and anchor[0] != str(self.ledger):
                    raise ValueError("El corte corresponde a otro libro")
                if start and anchor:
                    with closing(ro(self.ledger)) as ledger:
                        if json.loads(anchor[1])["owner"] != ledger_owner(ledger):
                            raise ValueError("El corte corresponde a otra cuenta")
                    return json.loads(anchor[1])["at"]
                if not anchor and not start:
                    raise ValueError("Falta el corte prospectivo. Sólo --start puede fijarlo.")
                with closing(ro(self.ledger)) as db:
                    snap = account(db, self.clock)
                    if not anchor:
                        if snap["missing"] or snap["at"] - snap["cycle_at"] > 120:
                            raise ValueError("Se necesita un ciclo reciente y precio contable de cada posición para fijar el corte")
                        log.execute("INSERT INTO anchor VALUES(1,?,?)", (str(self.ledger), json.dumps(snap)))
                        baseline, slot = snap, 0
                    else:
                        baseline = json.loads(anchor[1])
                        slot = int((snap["at"] - baseline["at"]) // PERIOD)
                        prior_slot, payload = log.execute("SELECT slot,payload FROM snapshots ORDER BY slot DESC LIMIT 1").fetchone()
                        previous = json.loads(payload)
                        if (snap["owner"] != baseline["owner"] or snap["at"] < previous["at"]
                                or any(snap[k] < previous[k] for k in ("core", "extended", "core_n", "extended_n", "cycle"))):
                            raise ValueError("Retroceso del reloj, cambio de cartera o historial incompleto")
                        if slot == prior_slot:
                            return baseline["at"]
                        events = list(fill_events(db, previous))
                        expected = sum(snap[k] - previous[k] for k in ("core_n", "extended_n"))
                        if len(events) != expected:
                            raise ValueError("No concuerdan los recibos nuevos con el libro")
                        log.executemany("INSERT INTO fills VALUES(?,?,?,?,?,?,?)", events)
                    log.execute("INSERT INTO snapshots VALUES(?,?)", (slot, json.dumps(snap)))
                    return baseline["at"]

    def revision(self, name):
        if not name or len(name)>150 or any(c in name for c in "\n\r|"):
            raise ValueError("Nombre de versión no válido")
        with closing(ro(self.ledger)) as db:
            sample = account(db,self.clock)
        with closing(sqlite3.connect(self.path,timeout=10)) as db,db:
            anchor = db.execute("SELECT payload FROM anchor WHERE id=1").fetchone()
            if not anchor or json.loads(anchor[0])["owner"] != sample["owner"]:
                raise ValueError("La revision corresponde a otra cohorte")
            db.execute("CREATE TABLE IF NOT EXISTS revisions(id INTEGER PRIMARY KEY,name TEXT UNIQUE NOT NULL, payload TEXT NOT NULL)")
            db.execute("INSERT OR IGNORE INTO revisions(name,payload) VALUES(?,?)",(name,json.dumps(sample)))
            return json.loads(db.execute("SELECT payload FROM revisions WHERE name=?",(name,)).fetchone()[0])

    def render(self, incident=None):
        with closing(ro(self.path)) as db:
            db.execute("BEGIN")
            samples = [(i, json.loads(p)) for i, p in db.execute("SELECT slot,payload FROM snapshots ORDER BY slot")]
            if not samples:
                raise ValueError("Falta el corte inicial")
            events = list(db.execute("SELECT * FROM fills ORDER BY at,source,seq"))
            versions = (list(db.execute("SELECT name,payload FROM revisions ORDER BY id"))
                        if db.execute("SELECT 1 FROM sqlite_master WHERE name='revisions'").fetchone() else [])
        text = report(samples, events, incident)
        with closing(ro(self.ledger)) as ledger:
            ledger.execute("BEGIN")
            if ledger_owner(ledger) != samples[0][1]["owner"]:
                raise ValueError("El informe corresponde a otra cohorte")
            text += fee_comparison(ledger, samples[0][1], samples[-1][1])
        text += comparisons(self.directory, samples[0][1]["at"], samples[-1][1]["at"])
        if versions:
            cuts = [("Corte inicial",samples[0][1])]
            cuts.extend((name,json.loads(raw)) for name,raw in versions if json.loads(raw)["at"]<=samples[-1][1]["at"])
            ends = [s for _,s in cuts[1:]] + [samples[-1][1]]
            text += "\n## Versiones observadas en la cartera del titular\n\n"
            text += "| Desde UTC | Versión o cambio | Patrimonio al corte | P/L del tramo tras aportaciones |\n|---|---|---:|---:|\n"
            for (name,begin),finish in zip(cuts,ends,strict=True):
                text += f"| {stamp(begin['at'])} | {name} | {money(begin['equity'])} | {money(pnl(begin,finish))} |\n"
            text += "\nCada tramo conserva las posiciones heredadas. Las valoraciones pueden incluir precios antiguos.\n"
            text += frozen_comparison(self.directory, cuts, samples[-1][1]["at"])
        if not incident:
            with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
                db.execute("CREATE TABLE IF NOT EXISTS reports(slot INTEGER PRIMARY KEY,markdown_zlib BLOB NOT NULL)")
                db.execute("INSERT OR IGNORE INTO reports VALUES(?,?)",
                           (samples[-1][0], zlib.compress(text.encode("utf-8"))))
        for path in dict.fromkeys((self.private / NAME, self.root / NAME)):
            with tempfile.NamedTemporaryFile("w", dir=path.parent, prefix="." + NAME + ".", suffix=".tmp",
                                             encoding="utf-8", delete=False) as f:
                f.write(text)
            try:
                os.replace(f.name, path)
            finally:
                Path(f.name).unlink(missing_ok=True)
        from backend.owner_performance import publish
        try:
            publish(self.directory, samples, versions, incident, folder=self.private)
        except (OSError, sqlite3.Error, TypeError, ValueError, KeyError) as error:
            import logging
            logging.getLogger(__name__).warning("Publicación privada del intervalo pendiente: %s", type(error).__name__)
        return text


def money(cents):
    return f"{cents / 100:,.2f}".replace(",", " ").replace(".", ",") + " CHF"


def fee_comparison(db, start, end):
    """Revalue costs for precisely the fills bounded by the stored account cursors."""
    native = db.execute("""SELECT f.asset,c.source,f.gross,f.fee FROM fills f
        JOIN cycles c ON c.id=f.cycle WHERE f.id>? AND f.id<=?""", (start["core"], end["core"]))
    external = db.execute("""SELECT receipt,gross,fee FROM market_fills WHERE rowid>? AND rowid<=?""",
                          (start["extended"], end["extended"]))
    recorded_fees = scenario_fees = covered = inferred = 0
    expected = end["core_n"] + end["extended_n"] - start["core_n"] - start["extended_n"]
    if not expected:
        return ""
    def receipts():
        for asset, source, gross, fee in native:
            yield {"asset":asset, "source":source}, gross, fee
        for raw, gross, fee in external:
            yield json.loads(raw), gross, fee
    for receipt, gross, fee in receipts():
        estimate = fee_scenario(receipt, gross)
        if estimate is not None:
            covered += 1
            inferred += estimate["origin"] == "reconstructed_scenario"
            scenario_fees += estimate["fee_cents"]
            recorded_fees += fee
    section = "\n## Sensibilidad del resultado a las comisiones\n\n"
    section += (f"Se identificaron los tramos de {covered} de {expected} ejecuciones. "
                f"En ellas el diario descontó {money(recorded_fees)}. Con las tarifas públicas o reservas de estrés "
                f"por plaza y conversión, el coste estimado asciende a {money(scenario_fees)}. "
                f"En {inferred} ejecuciones se reconstruyó el escenario a partir de la procedencia del recibo.\n\n")
    if covered == expected:
        alternative = pnl(start,end) + recorded_fees - scenario_fees
        section += (f"Con las mismas cantidades, precios y posiciones, el resultado del tramo sería **{money(alternative)}**. "
                    "Esta sensibilidad mantiene las decisiones observadas y el historial de la cuenta.\n")
    else:
        section += "La cobertura parcial impide calcular un resultado alternativo para toda la cartera.\n"
    return section


def frozen_comparison(directory, cuts, end):
    from scripts.frozen_portfolio import NAME as revision_name

    reference = next((snap for name, snap in cuts if name == revision_name), None)
    if not reference:
        return ""
    section = "\n## Operar o conservar el inventario de la revisión semanal\n\n"
    section += f"El tramo empieza el {stamp(reference['at'])}.\n\n"
    path = directory / "comparacion-inventario" / "observacion.sqlite3"
    if not path.is_file():
        return section + "El observador emparejado aún no ha publicado una lectura.\n"
    try:
        with closing(ro(path)) as db:
            db.execute("BEGIN")
            anchor = db.execute("SELECT body FROM baseline WHERE id=1").fetchone()
            ref = json.loads(anchor[0])["revision"] if anchor else {}
            if not isinstance(ref, dict) or any(
                ref.get(k) != reference[k]
                for k in ("at", "owner", "core", "extended", "capital", "equity")
            ):
                raise ValueError("El corte emparejado pertenece a otra revisión")
            query = """SELECT at,complete,body FROM (
                SELECT at,complete,body FROM samples WHERE at BETWEEN ? AND ?
                UNION ALL SELECT at,complete,body FROM archive WHERE at BETWEEN ? AND ?
            )"""
            bounds = (reference["at"], end) * 2
            row = db.execute(query + " ORDER BY at DESC LIMIT 1", bounds).fetchone()
            if not row:
                return (
                    section
                    + "Todavía no hay comparaciones observadas a la hora de cierre de este informe.\n"
                )
            last = json.loads(row["body"])
            if not isinstance(last, dict):
                raise ValueError("Formato de la lectura emparejada")
            covered, needed = (
                last.get("activos_valorados"),
                last.get("activos_necesarios"),
            )
            coverage = (
                f"{covered}/{needed} activos valorados"
                if isinstance(covered, int) and isinstance(needed, int)
                else "cobertura sin verificar"
            )
            section += f"Última lectura de los tres escenarios, {stamp(row['at'])}, con {coverage}. "
            if not row["complete"]:
                section += "El P/L de esa lectura queda sin calcular.\n\n"
            else:
                section += "\n\n"
            valid = db.execute(
                query + " WHERE complete=1 ORDER BY at DESC LIMIT 1", bounds
            ).fetchone()
            if not valid:
                return section + "No hay una lectura completa para este tramo.\n"
            sample = json.loads(valid["body"])
            result = sample["resultado"]
            n = sample["activos_necesarios"]
            if (
                not isinstance(n, int)
                or sample["activos_valorados"] != n
                or not isinstance(result, dict)
            ):
                raise ValueError("Comparación sin cobertura")
            section += f"Última lectura completa, {stamp(valid['at'])}, con {n}/{n} activos valorados. "
            section += "P/L acumulado desde el inicio del tramo tras descontar aportaciones.\n\n"
            section += "| Escenario | P/L en la última lectura completa |\n|---|---:|\n"
            for label, key in (
                ("Cartera paper observada", "real_paper"),
                ("Conservar inventario de la revisión", "inventario_fijo"),
                ("Conservar CHF", "efectivo"),
            ):
                section += f"| {label} | {money(result['pl_' + key + '_centimos'])} |\n"
            section += f"\nEn ese corte, la diferencia entre operar y conservar fue {money(result['diferencia_real_menos_conservar_centimos'])}. "
            return (
                section
                + "Se usaron los mismos puntos medios en CHF, con libros nativos y de conversión vigentes.\n"
            )
    except (
        sqlite3.Error,
        OSError,
        TypeError,
        ValueError,
        KeyError,
        IndexError,
        ArithmeticError,
    ):
        return (
            f"\n## Operar o conservar el inventario de la revisión semanal\n\nDesde {stamp(reference['at'])}, "
            "el libro emparejado no pudo verificarse en esta lectura. Su comparación queda sin publicar.\n"
        )


def comparisons(directory, start, end):
    """Include separate paper observations only if their original evidence covers the interval."""
    lines = ["", "## Comparaciones prospectivas independientes", ""]
    weekly = directory / "weekly-forward.sqlite3"
    weekly_seen = False
    if weekly.is_file():
        try:
            with closing(ro(weekly)) as db:
                # The close and its actually observed inputs must both be within this run.
                weekly_rows = list(db.execute(
                    """SELECT e.end,e.balances,e.observed_pnl FROM daily_equity e JOIN observations o
                    ON o.end=e.end WHERE e.end>=? AND e.end<=? AND o.known<=? ORDER BY e.end""",
                    (start, end, end),
                ))
            for name, label in (("trend", "tendencia semanal"), ("passive", "compra inicial")):
                points = [(p[0], D(str(json.loads(p[1])[name]))) for p in weekly_rows
                          if json.loads(p[2]).get(name) is not None]
                if len(points) >= 2:
                    weekly_seen = True
                    lo, hi = points[0], points[-1]
                    lines.append(f"La cartera de seguimiento de {label} varió {money((hi[1]-lo[1])*100)} "
                                 f"entre {stamp(lo[0])} y {stamp(hi[0])}.")
        except (sqlite3.Error, ValueError, KeyError, TypeError):
            lines.append("El libro de comparación semanal no tenía evidencia legible en esta consulta.")
    if not weekly_seen:
        lines.append("El modelo semanal y la compra inicial necesitan dos valoraciones prospectivas con exposición dentro del periodo.")
    sidecar, hardware = directory / "universe-strategy.sqlite3", directory / "qpu-evidence.sqlite3"
    result = None
    if sidecar.is_file() and hardware.is_file():
        try:
            with closing(ro(sidecar)) as secondary:
                table = secondary.execute("SELECT 1 FROM sqlite_master WHERE name='physical_forward' AND type='table'").fetchone()
                if table and secondary.execute("SELECT 1 FROM physical_forward WHERE decision_at BETWEEN ? AND ? LIMIT 1", (start, end)).fetchone():
                    from market_replay.qpu_contribution import approvals, prospective

                    with closing(ro(hardware)) as physical, closing(ro(directory / "paper_v2.sqlite3")) as wallet:
                        _, known = approvals(physical, end)
                        result = prospective(secondary, wallet, known, end, since=start)
        except (sqlite3.Error, ValueError, KeyError, TypeError):
            lines.append("El diario de comparaciones físicas no tenía evidencia legible en esta consulta.")
    coverage = result["cobertura"] if result else {}
    reserved_venue = coverage.get("pares_por_plaza_reservados", 0)
    reserved_engine = coverage.get("pares_coste_motor_reservados", 0)
    if reserved_venue or reserved_engine:
        lines.append(f"Pares de la evaluación del 8 de marzo de 2027 con libros completos: "
                     f"{reserved_venue} con costes por plaza y {reserved_engine} con costes del motor. "
                     "El P/L de esos pares se reserva hasta el corte.")
    if result and result["por_lado"]:
        for side, r in result["por_lado"].items():
            lines.append(f"En {r['pares']} decisiones emparejadas de {'compra' if side == 'buy' else 'venta'} "
                         f"con libros de entrada y salida observados, el P/L medio por caso fue "
                         f"{money(100*D(str(r['comite_medio_chf'])))} con comité y "
                         f"{money(100*D(str(r['qpu_medio_chf'])))} con el dictamen físico. "
                         "La referencia en efectivo fue 0,00 CHF. Son operaciones contrafactuales sobre precios observados.")
    elif not (reserved_venue or reserved_engine):
        lines.append("La comparación comité/QPU carece de un par maduro verificable dentro del periodo.")
    return "\n\n".join(lines) + "\n"


def pnl(first, last):
    return (last["equity"] - first["equity"]) - (last["capital"] - first["capital"])


def good(s):
    return not s["missing"] and not s["stale"] and 0 <= s["at"] - s["cycle_at"] <= 120


def report(samples, events, incident):
    a, b = samples[0][1], samples[-1][1]
    elapsed = b["at"] - a["at"]
    slots = dict(samples)
    fees = sum(r["fee"] for r in events)
    charged = sum(b[k] - a[k] for k in ("core_fees", "extended_fees"))
    if fees != charged:
        raise ValueError("Los costes observados no concuerdan con el libro")
    sides = Counter(r["side"] for r in events)
    covered = [r for r in events if r["adverse"] is not None]
    peak, worst, max_gap = a["equity"], 0, 0
    peak_pct = 0.0
    for i, (_, s) in enumerate(samples):
        capital_adjusted = a["equity"] + pnl(a, s)
        peak = max(peak, capital_adjusted)
        worst = max(worst, peak - capital_adjusted)
        if peak > 0:
            peak_pct = max(peak_pct, 100 * (peak - capital_adjusted) / peak)
        if i:
            max_gap = max(max_gap, s["at"] - samples[i-1][1]["at"])
    lines = ["# Informe privado de la cartera paper del titular", "",
             f"Corte fijo {stamp(a['at'])}. Última muestra {stamp(b['at'])}.",
             f"Transcurrieron {elapsed / 3600:.2f} horas. El último ciclo de la autoridad es del {stamp(b['cycle_at'])}.", ""]
    if incident:
        lines += [f"**Incidencia del monitor.** {incident}. El informe conserva la última muestra disponible.", ""]
    lines += ["| Cuenta | En el corte | Última observación |", "|---|---:|---:|",
              f"| Capital aportado | {money(a['capital'])} | {money(b['capital'])} |",
              f"| Patrimonio valorado | {money(a['equity'])} | {money(b['equity'])} |",
              f"| P/L histórico desde el origen | {money(a['equity']-a['capital'])} | {money(b['equity']-b['capital'])} |", "",
              f"**El P/L incremental de la cartera después de comisiones y aportaciones fue {money(pnl(a,b))}.** "
              f"La variación de capital aportado fue {money(b['capital']-a['capital'])}. La referencia de efectivo en CHF sin interés ganó 0,00 CHF.", "",
              f"Se registraron {sides['buy']} compras y {sides['sell']} ventas. Las comisiones suman {money(fees)} y ya se descontaron del efectivo. "
              f"El coste firmado del precio ejecutado frente al punto medio contemporáneo fue {money(sum(r['adverse'] for r in covered))} "
              f"en {len(covered)} de {len(events)} transacciones. El signo positivo representa peor ejecución. "
              "Ambos costes están incluidos en el patrimonio.", "",
              f"La caída máxima observada entre muestras, descontando aportaciones, fue {money(worst)} ({peak_pct:.2f} %). "
              f"Hay {len(samples)} de {samples[-1][0] + 1} muestras de minuto previstas. Mayor intervalo observado {max_gap:.0f} segundos. "
              f"En {sum(good(s) for _,s in samples)} muestras todas las posiciones abiertas tenían precios recientes.", "",
              f"En el último corte había {b['held']} posiciones distintas del efectivo. {b['stale']} conservaban precios de más de 60 segundos "
              f"por {money(b['stale_value'])}, y {b['missing']} posiciones carecían de valoración. "
              "Las marcas antiguas y los intervalos sin observación limitan la precisión del P/L y de la caída máxima.", "",
              "## Rutas de ejecución observadas", ""]
    branches = defaultdict(list)
    for r in events:
        branches[(r["source"], r["branch"])].append(r)
    names = {"manual": "Manual", "sin_dictamen_qpu": "Sin dictamen QPU",
             "dictamen_fisico": "Con dictamen físico", "sin_evidencia": "Recibo sin procedencia suficiente"}
    if branches:
        lines += ["| Mercados | Ruta | Compras | Ventas | Comisión | Coste frente al punto medio (cobertura) |", "|---|---|---:|---:|---:|---:|"]
        for (source, branch), rows in sorted(branches.items()):
            mids = [r for r in rows if r["adverse"] is not None]
            lines.append(f"| {source} | {names.get(branch,'Origen indeterminado')} | {sum(r['side']=='buy' for r in rows)} | "
                         f"{sum(r['side']=='sell' for r in rows)} | {money(sum(r['fee'] for r in rows))} | "
                         f"{money(sum(r['adverse'] for r in mids))} ({len(mids)}/{len(rows)}) |")
        lines += ["", "Estas rutas comparten cartera. Para estimar el efecto incremental de una decisión física harían falta observaciones emparejadas.", ""]
    else:
        lines += ["Todavía no se ha observado ninguna ejecución después del corte.", ""]
    lines += ["## Ventanas prospectivas de 60 minutos", "",
              "| Inicio UTC | Estado | Muestras | P/L neto observado |", "|---|---|---:|---:|"]
    for h in range(samples[-1][0] // 60 + 1):
        start, end = 60 * h, 60 * (h + 1)
        present = [slots[i] for i in range(start, end+1) if i in slots]
        # Boundary tolerance addresses timer jitter. Missing minutes are never reconstructed.
        complete = (len(present) == 61 and good(present[0]) and good(present[-1])
                    and all(slots[i]["at"] - (a["at"] + i * PERIOD) <= 15 for i in (start, end)))
        net = money(pnl(present[0], present[-1])) if complete else "—"
        lines.append(f"| {stamp(a['at']+start*PERIOD)} | {'Completa' if complete else 'Insuficiente'} | {len(present)}/61 | {net} |")
    lines += ["", "Cada ventana se ancla al corte inicial. Se requieren las 61 muestras, marcas recientes en sus dos extremos "
              "y lecturas de límite tomadas en los primeros 15 segundos del minuto. Una ventana empezada o interrumpida queda insuficiente.", ""]
    return "\n".join(lines)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    mode = cli.add_mutually_exclusive_group(required=True)
    for command in ("start", "report", "watch"):
        mode.add_argument("--" + command, action="store_true")
    mode.add_argument("--revision",metavar="NOMBRE")
    cli.add_argument("--data", type=Path, default=ROOT / "data/qunbit-v02")
    args = cli.parse_args()
    monitor = Monitor(args.data)
    if args.start:
        initial = monitor.capture(start=True)
        monitor.render()
        print("Corte prospectivo", stamp(initial))
        return
    if not monitor.path.is_file():
        cli.error("El titular aún no tiene corte prospectivo; primero se requiere --start.")
    if args.revision:
        sample=monitor.revision(args.revision)
        monitor.render()
        print(stamp(sample["at"]),money(sample["equity"]),sample["cycle"])
        return
    if args.watch:
        from scripts.performance_watchers import singleton
        with singleton(monitor.directory / "morning-monitor"):
            collect(monitor, watch=True)
    else:
        collect(monitor, watch=False)


def collect(monitor, *, watch):
    while True:
        try:
            monitor.select_cohort()
            initial = monitor.capture()
            monitor.render()
        except (sqlite3.Error, ValueError, OSError) as exc:
            try:
                monitor.render(type(exc).__name__ + " al recoger la muestra")
            except (sqlite3.Error, ValueError, OSError):
                if not watch:
                    raise
            if not watch:
                raise
            time.sleep(15)
            continue
        if not watch:
            print(monitor.root / NAME)
            return
        delay = PERIOD - ((time.time() - initial) % PERIOD) + .05
        time.sleep(delay)


if __name__ == "__main__":
    main()
