"""Passive 15-minute native quote observations for first expanded-market paper buys."""

import argparse
from collections import Counter
from contextlib import closing
from decimal import Decimal as D
import hashlib
import json
import logging
from pathlib import Path
import sqlite3
import time

from market_replay.holding_episodes import seconds
from paper_trading.market_orders import IDENTIFIER, market_book, request_json
from paper_trading.v2_market import Book, SCALE
from scripts.morning_paper import ro
from scripts.performance_watchers import singleton
from scripts.portfolio_exit_depth import routes

START = seconds("2026-12-03T19:00:00+00:00")
END = seconds("2026-12-10T19:00:00+00:00")
DELAY = 15 * 60
WINDOW = 60
FINAL = END + DELAY + WINDOW
VENUES = ("kraken","gate","mexc")
PRIVATE = "marcas-primeras-compras"
FILE = "observacion.sqlite3"
RULES = Path(__file__).resolve().parents[1] / "docs/MARCAS_PROSPECTIVAS.md"
SCHEMA = """
CREATE TABLE IF NOT EXISTS anchor(id INTEGER PRIMARY KEY CHECK(id=1), protocol TEXT NOT NULL,
    wallet TEXT NOT NULL, activated REAL NOT NULL, final TEXT);
CREATE VIEW IF NOT EXISTS pending_anchor AS SELECT id FROM anchor WHERE final IS NULL;
CREATE TABLE IF NOT EXISTS episodes(seq INTEGER PRIMARY KEY, opened REAL NOT NULL, market TEXT NOT NULL,
    origin TEXT NOT NULL, closed REAL, initial TEXT, initial_state TEXT NOT NULL,
    seen REAL NOT NULL, active INTEGER NOT NULL, quota_blocked INTEGER NOT NULL DEFAULT 0,
    visited INTEGER NOT NULL DEFAULT 0, point TEXT);
CREATE TABLE IF NOT EXISTS attempts(id INTEGER PRIMARY KEY, seq INTEGER NOT NULL, venue TEXT NOT NULL,
    started REAL NOT NULL, ended REAL, outcome TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS limits_by_venue ON attempts(venue,started);
CREATE INDEX IF NOT EXISTS attempts_by_episode ON attempts(seq,started);
CREATE TABLE IF NOT EXISTS poll_clock(id INTEGER PRIMARY KEY CHECK(id=1), last REAL NOT NULL);
CREATE TABLE IF NOT EXISTS gaps(first REAL PRIMARY KEY, last REAL NOT NULL);
"""


def decode_book(record, lower, upper):
    """Require a complete native quote within a causal interval, inclusive at each end."""
    try:
        book = Book(*(D(str(record[k])) for k in ("bid","ask","bid_size","ask_size")),
                    *(float(record[k]) for k in ("bid_at","ask_at","received_at")))
        if lower <= min(book.bid_at,book.ask_at) and max(book.bid_at,book.ask_at) <= book.received_at <= upper:
            return book
    except (ValueError,TypeError,KeyError,ArithmeticError):
        pass
    return None


def original_book(entry):
    venue, sep, symbol = entry["market_key"].partition(":")
    if not sep or venue not in VENUES or not IDENTIFIER.fullmatch(symbol):
        return "sin_adaptador", None
    if venue=="mexc":
        return "sin_reloj_documentado", None
    try:
        receipt = json.loads(entry["receipt"])
        if (receipt["market_key"] != entry["market_key"] or receipt["side"] != "buy"
                or receipt["origin"] != entry["origin"] or receipt["id"] != "M-"+entry["request_id"]
                or abs(seconds(receipt["at"])-entry["at"]) > .000001
                or D(receipt["quantity"])*SCALE != entry["units"]):
            return "entrada_no_conciliada", None
        native, _ = routes("@"+entry["market_key"], receipt)
        if native != entry["market_key"]:
            return "entrada_no_conciliada", None
        book = decode_book(receipt["native_book"],entry["at"]-60,entry["at"])
    except (ValueError,KeyError,TypeError,ArithmeticError):
        book = None
    return ("admisible",json.dumps(book.record())) if book else ("libro_entrada_invalido",None)


def opening_events(wallet, through):
    events = []
    for r in wallet.execute("SELECT id,asset,units,at FROM funding WHERE asset<>'CHF'"):
        at = seconds(r["at"])
        if at <= through:
            events.append((at,"funding",r["id"],r["asset"],"buy",r["units"]))
    for src, table, key in (("core","fills","asset"),("extended","market_fills","wallet_asset")):
        for r in wallet.execute(f"SELECT at,rowid,{key},side,units FROM {table} WHERE at<=?",(through,)):
            events.append((r[0],src,r[1],r[2],r[3],r[4]))
    held, previous, current, openings = Counter(), {}, {}, []
    for at, src, seq, asset, side, qty in sorted(events):
        if asset in previous and previous[asset][0] == at and previous[asset][1] != src:
            raise ValueError("Eventos simultáneos de diarios distintos sobre un saldo")
        previous[asset] = at, src
        if qty <= 0 or side not in ("buy","sell"):
            raise ValueError("Unidades o lado inválidos")
        if not held[asset] and side=="buy" and src=="extended" and START <= at < END:
            op = dict(seq=seq, opened=at, closed=None)
            current[asset] = op
            openings.append(op)
        held[asset] += qty if side=="buy" else -qty
        if held[asset]<0:
            raise ValueError("Saldo negativo al reconstruir desde el origen")
        if not held[asset] and asset in current:
            current.pop(asset)["closed"] = at
    return openings


def sync(wallet, db, now):
    """Rebuild from the append-only journals, including disposals after the last admissible buy."""
    with db:
        db.execute("UPDATE episodes SET active=0")
        for op in opening_events(wallet, min(now,FINAL)):
            row = wallet.execute("SELECT * FROM market_fills WHERE rowid=?",(op["seq"],)).fetchone()
            state, initial = original_book(row)
            prior = db.execute("SELECT opened,market,origin,initial_state,initial FROM episodes WHERE seq=?",
                               (op["seq"],)).fetchone()
            identity = (op["opened"], row["market_key"], row["origin"], state, initial)
            if prior and tuple(prior) != identity:
                raise ValueError("La apertura archivada cambió de identidad o evidencia")
            db.execute("""INSERT INTO episodes(seq,opened,market,origin,closed,initial,initial_state,seen,active)
                VALUES(?,?,?,?,?,?,?,?,1) ON CONFLICT(seq) DO UPDATE SET active=1,closed=excluded.closed""",
                       (op["seq"],op["opened"],row["market_key"],row["origin"],op["closed"],initial,state,now))


def reserve(db, episode, venue, now):
    """Charge the attempt before I/O, including provider errors and interrupted requests."""
    if not episode["opened"]+DELAY <= now < episode["opened"]+DELAY+WINDOW:
        return None
    with db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT point FROM episodes WHERE seq=?",(episode["seq"],)).fetchone()[0]:
            return None
        db.execute("UPDATE episodes SET visited=1 WHERE seq=?",(episode["seq"],))
        used = db.execute("SELECT count(*) FROM attempts WHERE seq=?", (episode["seq"],)).fetchone()[0]
        if used >= 2:
            return None
        count, last = db.execute("SELECT count(*),max(started) FROM attempts WHERE venue=? AND started>?",
                                 (venue, now-3600)).fetchone()
        if count>=6 or (last is not None and now-last<5):
            db.execute("UPDATE episodes SET quota_blocked=1 WHERE seq=?",(episode["seq"],))
            return None
        return db.execute("INSERT INTO attempts(seq,venue,started,outcome) VALUES(?,?,?,'interrumpida')",
                          (episode["seq"],venue,now)).lastrowid


def take_due(db, clock, fetch):
    now = clock()
    waiting = db.execute("""SELECT * FROM episodes WHERE active=1 AND initial_state='admisible'
           AND point IS NULL AND opened<=? AND opened>? ORDER BY opened,seq""",
                         (now-DELAY,now-DELAY-WINDOW)).fetchall()
    for e in waiting:
        venue, symbol = e["market"].split(":",1)
        start = clock()
        request = reserve(db,e,venue,start)
        if request is None:
            continue
        try:
            book = fetch(venue,symbol)
            end = clock()
            target = e["opened"]+DELAY
            verified = decode_book(book.record(),target,min(end,target+WINDOW))
            if end > target+WINDOW:
                result = "tardia"
            elif (not verified or end<start or not start<=book.received_at<=end):
                result = "fecha_o_libro_invalido"
            else:
                result = "puntual"
        except Exception as exc:
            result, end = "error_fuente", clock()
            logging.warning("Sin libro público del observador (%s)",type(exc).__name__)
        with db:
            db.execute("UPDATE attempts SET ended=?,outcome=? WHERE id=?",(end,result,request))
            if result=="puntual":
                db.execute("UPDATE episodes SET point=? WHERE seq=? AND point IS NULL",
                           (json.dumps(book.record()),e["seq"]))


def public_book(venue, symbol):
    if venue not in ("kraken","gate") or not IDENTIFIER.fullmatch(symbol):
        raise ValueError("Mercado sin adaptador")
    if venue != "kraken":
        return market_book(venue,symbol)
    # The market_key in a receipt uses the canonical AssetPairs member, not the
    # displayed ticker. Reject alias-only or multiple replies rather than guessing.
    data = request_json("https://api.kraken.com/0/public/Depth",{"pair":symbol,"count":1})
    if data.get("error") or set(data["result"])!={symbol}:
        raise ValueError("Respuesta de Kraken para otro par")
    row = data["result"][symbol]
    b, a = row["bids"][0], row["asks"][0]
    return Book(D(b[0]),D(a[0]),D(b[1]),D(a[1]),float(b[2]),float(a[2]),time.time())


def report(db, now, *, economic=False):
    if economic and now < FINAL:
        raise ValueError("La lectura económica se abre el 10 de diciembre a las 20:16 CET")
    counts, closed, opened, pending = Counter(), Counter(), Counter(), Counter()
    by_venue, by_origin = {}, {}
    for row in db.execute("""SELECT opened,closed,initial_state,point IS NOT NULL AS captured,
                seen,quota_blocked,origin,substr(market,1,instr(market,':')-1) venue,
                (SELECT outcome FROM attempts WHERE seq=e.seq ORDER BY id DESC LIMIT 1) last_outcome
                FROM episodes e WHERE active=1"""):
        due = row["opened"]+DELAY
        if row["initial_state"] != "admisible":
            state = row["initial_state"]
        elif row["captured"]:
            state = "puntual"
        elif now < due+WINDOW:
            state = "pendiente"
        elif row["last_outcome"]:
            state = row["last_outcome"]
        elif row["quota_blocked"]:
            state = "sin_cuota"
        elif row["seen"] >= due+WINDOW:
            state = "apertura_recuperada_fuera_de_plazo"
        else:
            state = "sin_visita_en_ventana"
        counts[state] += 1
        by_venue.setdefault(row["venue"],Counter())[state] += 1
        by_origin.setdefault(row["origin"],Counter())[state] += 1
        if now < due:
            target_group = pending
        else:
            target_group = closed if row["closed"] is not None and row["closed"]<=due else opened
        target_group[state] += 1
    result = {"total_aperturas":sum(counts.values()),"por_estado":dict(counts),
              "cobertura_por_plaza":by_venue,"cobertura_por_origen":by_origin,
              "cerradas_al_horizonte":dict(closed),"abiertas_al_horizonte":dict(opened),
              "horizonte_pendiente":dict(pending),
              "peticiones_por_resultado":dict(db.execute("SELECT outcome,count(*) FROM attempts GROUP BY outcome")),
              "aperturas_con_espera_por_cuota":db.execute(
                  "SELECT count(*) FROM episodes WHERE active=1 AND quota_blocked=1").fetchone()[0],
              "intervalos_sin_lectura_de_30_s":db.execute("SELECT count(*) FROM gaps").fetchone()[0],
              "aperturas_con_ventana_solapada_por_hueco":db.execute(
                  """SELECT count(*) FROM episodes e WHERE active=1 AND EXISTS
                     (SELECT 1 FROM gaps g WHERE g.first<e.opened+? AND g.last>e.opened+?)""",
                  (DELAY+WINDOW,DELAY)).fetchone()[0]}
    if economic:
        # Raw observations are read for the first time by the reporting path
        # here. Coverage uses only the presence of a point and contextual metadata.
        changes = []
        cursor = db.execute("""SELECT e.opened,e.initial,e.point,a.started,a.ended FROM episodes e
                 LEFT JOIN attempts a ON a.seq=e.seq AND a.outcome='puntual'
                 WHERE e.active=1 AND e.point IS NOT NULL""")
        for r in cursor:
            target = r["opened"]+DELAY
            start,end = r["started"],r["ended"]
            if start is None or end is None or not target<=start<=end<=target+WINDOW:
                raise ValueError("Captura sin recibo temporal válido")
            a = decode_book(json.loads(r["initial"]),r["opened"]-60,r["opened"])
            b = decode_book(json.loads(r["point"]),target,end)
            if a is None or b is None or b.received_at<start:
                raise ValueError("El libro de la captura difiere del protocolo")
            changes.append(100*(b.mid/a.mid-1))
        if len(changes)!=counts["puntual"]:
            raise ValueError("El número de capturas únicas no concilia")
        result.update(corte_utc="2026-12-10T19:16:00+00:00", cubiertas=len(changes),
                      cambio_medio_nativo_pct=str(sum(changes)/len(changes)) if changes else None)
    return result


def sync_current(data, db, revision, now):
    with closing(ro(data/"paper_v2.sqlite3")) as wallet:
        wallet.execute("BEGIN")
        # A transaction may append a fill between two wake-ups. Only rebuild
        # the episode chronology when one of the source journals has changed.
        cutoff = min(now,FINAL)
        heads = (tuple((r["id"],r["at"]) for r in wallet.execute("SELECT id,at FROM funding")
                       if seconds(r["at"])<=cutoff),
                 *(tuple(wallet.execute(f"SELECT count(*),max(rowid) FROM {t} WHERE at<=?",
                                         (cutoff,)).fetchone()) for t in ("fills","market_fills")))
        if heads != revision or now >= FINAL:
            sync(wallet,db,now)
        return heads


def heartbeat(db, now):
    observed = min(now,FINAL)
    if observed<START:
        return
    with db:
        row = db.execute("SELECT last FROM poll_clock WHERE id=1").fetchone()
        last = row[0] if row else START
        if observed<last:
            raise ValueError("El reloj del HP retrocedió durante el estudio")
        if observed-last>30:
            db.execute("INSERT OR IGNORE INTO gaps VALUES(?,?)",(last,observed))
        # A resumed observer must compare with the last successful poll, including
        # short intervals. A rounded checkpoint can invent a gap longer than 30 s.
        if row is None or observed>last:
            db.execute("INSERT OR REPLACE INTO poll_clock VALUES(1,?)",(observed,))


def init(data, db, now):
    with closing(ro(data/"paper_v2.sqlite3")) as wallet:
        genesis = wallet.execute("SELECT id,asset,units,value_cents,at FROM funding ORDER BY rowid LIMIT 1").fetchone()
    if not genesis:
        raise ValueError("Falta la identificación de la cartera")
    owner = hashlib.sha256(json.dumps(list(genesis)).encode()).hexdigest()
    protocol = hashlib.sha256(RULES.read_text(encoding="utf-8").encode()).hexdigest()
    db.executescript(SCHEMA)
    with db:
        db.execute("INSERT OR IGNORE INTO anchor(id,protocol,wallet,activated) VALUES(1,?,?,?)",
                   (protocol,owner,now))
    if tuple(db.execute("SELECT protocol,wallet FROM anchor").fetchone()) != (protocol,owner):
        raise ValueError("El protocolo o la cartera cambiaron desde la activación")


def finish(db, folder, now):
    summary = report(db,now,economic=True)
    saved = json.dumps(summary,ensure_ascii=False,indent=2,allow_nan=False)
    tmp = folder/"informe_final.tmp"
    tmp.write_text(saved+"\n",encoding="utf-8")
    tmp.replace(folder/"informe_final.json")
    with db:
        db.execute("UPDATE anchor SET final=? WHERE id=1 AND final IS NULL",(saved,))
    return summary


def watch(data, *, clock=time.time, sleep=time.sleep, fetch=public_book):
    folder = data/PRIVATE
    folder.mkdir(parents=True,exist_ok=True)
    with singleton(folder), closing(sqlite3.connect(folder/FILE, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        init(data,db,clock())
        if db.execute("SELECT final FROM anchor").fetchone()[0] is not None:
            return
        revision = None
        while True:
            now = clock()
            if now < START:
                sleep(min(30,START-now))
                continue
            try:
                revision = sync_current(data,db,revision,now)
                heartbeat(db,now)
                if now >= FINAL:
                    finish(db,folder,now)
                    return
                take_due(db,clock,fetch)
            except (OSError,sqlite3.OperationalError) as err:
                # Recovery on the next pass syncs all journals and preserves quota.
                logging.warning("No se pudo leer o escribir la observación (%s)",type(err).__name__)
                revision = None
            sleep(2)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--data",type=Path,default=Path("data/qunbit-v02"))
    modes = cli.add_mutually_exclusive_group(required=True)
    for k in ("watch","coverage","final"):
        modes.add_argument("--"+k,action="store_true")
    args = cli.parse_args()
    if args.watch:
        watch(args.data)
        return
    if args.final and time.time()<FINAL:
        cli.error("La lectura final se abre el 10 de diciembre a las 20:16 CET")
    with closing(ro(args.data/PRIVATE/FILE)) as db:
        if args.final:
            row = db.execute("SELECT final FROM anchor WHERE id=1").fetchone()
            if not row or not row["final"]:
                cli.error("El proceso --watch debe completar la conciliación final")
            print(row["final"])
        else:
            print(json.dumps(report(db,time.time()),ensure_ascii=False))


if __name__ == "__main__":
    main()
