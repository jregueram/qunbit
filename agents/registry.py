"""Orquestador local de 40 analistas. Un informe transaccional por rol y ciclo."""

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import time
import threading
import uuid

from agents.analysts import FUNCTIONS
from agents.catalog import CATALOG
from agents.evidence import Evidence, financial_inputs, local_ops, model_evidence
from agents.quantum_allocation import allocation
from agents.explanations import explain
from engines.quantum.physical import Physical, REQUIRED, LAB, ASYNC_PAPER

KEEP_CYCLES = 256


def canonical(obj):
    return json.dumps(
        obj, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":")
    )


def analyze(role, evidence):
    keys, func = FUNCTIONS[role]
    if role == 7 and "quantum_bars" in evidence:
        keys, func = ("quantum_bars",), allocation
    start = time.perf_counter()
    missing = [k for k in keys if k not in evidence]
    selected = [evidence[k] for k in keys if k in evidence]
    source = " · ".join(dict.fromkeys(e.source for e in selected))
    kinds = set(e.kind for e in selected)
    status = "funcional"
    metrics = {}
    if missing:
        summary = "Esperando evidencia: " + ", ".join(missing)
        status = "sin datos"
    else:
        try:
            summary, metrics = func(*(e.data for e in selected))
            canonical(metrics)
        except (ValueError, KeyError, IndexError, ZeroDivisionError, TypeError) as exc:
            status = "sin datos"
            summary = "Entrada insuficiente o inválida: " + str(exc)[:96]
            metrics = {}
        except Exception as exc:
            status = "error"
            summary = "Fallo del analista: " + type(exc).__name__
            metrics = {}
    return {
        "summary": summary,
        "metrics": metrics,
        "kind": next(iter(kinds)) if len(kinds) == 1 else "mixto",
        "source": source or "Sin evidencia disponible",
        "status": status,
        "quality": " ".join(dict.fromkeys(e.quality or e.kind for e in selected)),
        "data_at": min((e.observed_at for e in selected if e.observed_at), default=None),
        "duration_ms": round((time.perf_counter() - start) * 1000, 3),
    }


def review(context, active):
    data = financial_inputs(context, datetime.now(timezone.utc).isoformat())
    return {i: analyze(i, data) for i in active}


class Registry:
    def __init__(self, path, *, quantum_profile=None):
        from agents.news_spanish import SpanishEdition
        self.spanish = SpanishEdition(Path(path).with_name("news-es.json"))
        self.source_cache = None
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.explicit_profile=quantum_profile
        self._committee_lock = threading.Lock()
        self._committee_inputs = None
        self.physical=Physical(self.path.parent,default=quantum_profile or LAB)
        self.replica = self.path.with_name(self.path.stem + "-manifest.sqlite3")
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.executescript("""CREATE TABLE IF NOT EXISTS roles(id INTEGER PRIMARY KEY,suspended INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS reviews(id INTEGER PRIMARY KEY,role INTEGER NOT NULL,at TEXT NOT NULL,output TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS cycles(seq INTEGER PRIMARY KEY,cycle TEXT UNIQUE NOT NULL,at TEXT NOT NULL,digest TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS online_model(id INTEGER PRIMARY KEY,payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS totals(role INTEGER PRIMARY KEY,n INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS committee_reports(cycle TEXT PRIMARY KEY,cutoff REAL NOT NULL,payload TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS reviews_role_id ON reviews(role,id);""")
            columns = {r[1] for r in db.execute("PRAGMA table_info(reviews)")}
            if "cycle" not in columns:
                db.execute("ALTER TABLE reviews ADD COLUMN cycle TEXT")
            db.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS reviews_cycle ON reviews(cycle,role)"
            )
            db.executemany(
                "INSERT OR IGNORE INTO roles(id) VALUES (?)", [(i,) for i in FUNCTIONS]
            )
            db.execute(
                "INSERT OR IGNORE INTO totals SELECT role,COUNT(*) FROM reviews GROUP BY role"
            )
            # A manifest for the empty starting state makes the first restore drill meaningful.
            db.execute(
                "INSERT OR IGNORE INTO cycles(seq,cycle,at,digest) VALUES(0,'genesis',?,?)",
                (
                    datetime.now(timezone.utc).isoformat(),
                    hashlib.sha256(b"Qunbit registry v2").hexdigest(),
                ),
            )
        with closing(sqlite3.connect(self.replica)) as replica, replica:
            replica.execute(
                "CREATE TABLE IF NOT EXISTS manifest(seq INTEGER PRIMARY KEY,cycle TEXT UNIQUE NOT NULL,digest TEXT NOT NULL)"
            )

    def enable_public_sources(self):
        from agents.sources import SourceCache

        self.enable_public_quantum()
        if self.source_cache is None:
            self.source_cache = SourceCache(
                self.path.with_name("agent-public-sources.json")
            )
        self.source_cache.schedule()

    def enable_public_quantum(self):
        if self.explicit_profile is None and self.physical.profile not in (REQUIRED,ASYNC_PAPER):
            self.physical=Physical(self.path.parent,default=REQUIRED,force_required=True)
        self.physical.start()

    @property
    def quantum_profile(self):
        return self.physical.profile

    def news(self, now=None):
        from agents.sources import news_view

        record = None
        if self.source_cache is not None:
            self.source_cache.schedule()
            record = self.source_cache.records.get("news")
        return news_view(record, now)

    def close(self):
        self.physical.close()
        if self.source_cache is not None:
            self.source_cache.close()

    def news_panel(self):
        from agents.economic_news import economic_panel
        records = self.source_cache.records if self.source_cache else {}
        from agents.issuer34 import merge
        now=time.time()
        panel=merge(economic_panel(records,now),records,now)
        snapshot=getattr(self,"issuer34",None)
        if snapshot and 0<=now-snapshot["checked"]<150:
            panel["opportunities34"]=snapshot
        return self.spanish.display(panel)

    def news_photo(self,identifier):
        from agents import editorial
        if len(identifier)!=64 or self.source_cache is None:return None
        for article in (a for key in ("editorial","mundo") for a in self.source_cache.records.get(key,{}).get("data",[])):
            url=article.get("thumbnail")
            if editorial.allowed_photo(url) and editorial.photo_id(url)==identifier:
                return editorial.read_photo(url)
        return None

    def list(self):
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("""SELECT r.id,r.suspended,COALESCE(t.n,0),v.at,v.output,v.cycle FROM roles r
            LEFT JOIN totals t ON r.id=t.role LEFT JOIN reviews v ON v.id=(
                SELECT id FROM reviews WHERE role=r.id AND cycle IS NOT NULL ORDER BY id DESC LIMIT 1) ORDER BY r.id""").fetchall()
        from agents.role_advisory import status as advisory_status
        ai_roles = advisory_status(self.path.parent)["roles"]
        from agents import review_bus
        batch=review_bus.latest(self.path.parent)
        output = []
        for i, suspended, n, at, raw, cycle in rows:
            name, inputs, desc = CATALOG[i - 1]
            last = json.loads(raw) if raw else None
            remote=None
            if (batch and not suspended and str(i) in batch["reports"] and cycle and cycle.isdecimal()
                    and int(cycle)>=int(batch["cycle"])):
                last=batch["reports"][str(i)]
                at,cycle=batch["at"],batch["cycle"]
                remote=dict(executor=batch["executor"],verified=batch["verified"],cycle=cycle,
                            proof=batch["proof"],advisory_only=True)
            status = "suspendido" if suspended else (last["status"] if last else "pendiente")
            output.append(
                dict(
                    id=i,
                    ai_advisory={**ai_roles[i], "state": "suspended" if suspended else ai_roles[i]["state"]},
                    name=name,
                    role=name,
                    inputs=[inputs],
                    outputs=[desc],
                    status=status,
                    explanation=explain(i, last, status, at),
                    permissions=["analizar datos asignados"],
                    budget="un cálculo por ciclo",
                    runs=n,
                    last_at=at,
                    last_result=last,
                    specialist=remote,
                    duration_ms=last.get("duration_ms") if last else None,
                    provenance=last["source"] if last else None,
                    last_cycle=cycle,
                )
            )
        if any(v["specialist"] for v in output):review_bus.used(self.path.parent,batch,"registry")
        return output

    def suspend(self, role, suspended):
        if (
            type(role) is not int
            or role not in FUNCTIONS
            or type(suspended) is not bool
        ):
            raise ValueError("Rol o estado inválido")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE roles SET suspended=? WHERE id=?", (suspended, role))
        return {"id": role, "suspended": suspended}

    def _replicate(self, db, active):
        # The previous cycle was committed before this invocation. Mirror its digest in a
        # separate DB. Failure before commit is safe, since replication is idempotent.
        rows = db.execute(
            "SELECT seq,cycle,digest FROM cycles ORDER BY seq DESC LIMIT ?",
            (KEEP_CYCLES,),
        ).fetchall()[::-1]
        tail = rows[-1]
        data = {}
        with closing(sqlite3.connect(self.replica, timeout=5)) as replica:
            if 39 in active:
                with replica:
                    replica.executemany(
                        "INSERT OR IGNORE INTO manifest VALUES(?,?,?)", rows
                    )
                    replica.execute("DELETE FROM manifest WHERE seq<?", (rows[0][0],))
                copied = replica.execute(
                    "SELECT digest FROM manifest WHERE seq=?", (tail[0],)
                ).fetchone()
                data["replica"] = Evidence(
                    dict(
                        cycle=tail[1],
                        source_hash=tail[2],
                        replica_hash=copied[0] if copied else None,
                        entries=len(rows),
                    ),
                    "diagnóstico",
                    "Manifiestos de ciclos copiados a un segundo SQLite local",
                )
            if 40 in active:
                with closing(sqlite3.connect(":memory:")) as restored:
                    replica.backup(restored)
                    mirror = restored.execute(
                        "SELECT seq,cycle,digest FROM manifest ORDER BY seq"
                    ).fetchall()
                    ok = restored.execute("PRAGMA integrity_check").fetchone()[0]
                    data["recovery"] = Evidence(
                        {
                            "quick_check": ok,
                            "rows": len(mirror),
                            "last": mirror[-1][1] if mirror else None,
                            "verified": ok == "ok" and mirror == rows,
                        },
                        "diagnóstico",
                        "Copia del manifiesto SQLite y comparación tras restauración temporal en RAM; alcance local",
                    )
        return data

    def evaluate_cycle(self, state):
        return self.cycle(state, cycle_id=state["cycle_id"])

    def cycle(self, state, cycle_id):
        if (
            not isinstance(cycle_id, str)
            or not cycle_id
            or len(cycle_id) > 180
            or cycle_id == "genesis"
        ):
            raise ValueError("Identificador de ciclo inválido")
        at = datetime.now(timezone.utc).isoformat()
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT at FROM cycles WHERE cycle=?", (cycle_id,)
            ).fetchone()
            if existing:
                opinions = {
                    i: json.loads(o)
                    for i, o in db.execute(
                        "SELECT role,output FROM reviews WHERE cycle=?", (cycle_id,)
                    )
                }
                return dict(
                    cycle_id=cycle_id,
                    at=existing[0],
                    opinions=opinions,
                    conclusion="abstain",
                    source=state.get("source", "paper"),
                )
            active = {
                row[0] for row in db.execute("SELECT id FROM roles WHERE suspended=0")
            }
            if self.source_cache is not None:
                self.source_cache.schedule()
            data = financial_inputs(
                state,
                at,
                self.source_cache.records if self.source_cache is not None else None,
            )
            data.update(local_ops(db, self.path, state))
            if 39 in active or 40 in active:
                data.update(self._replicate(db, active))
            if active & {6, 30, 32}:
                model = model_evidence(db, state, 32 in active)
                if model:
                    data["model"] = Evidence(
                        model,
                        "mixto",
                        "SGD del registro sobre observaciones EUR/CHF fechadas del motor "
                        + str(state.get("source", "paper"))
                        + "; puntuación previa al ajuste",
                    )
            from agents.evidence import annotate
            data = annotate(data, state, at, getattr(self.source_cache, "failures", {}))
            opinions = {i: analyze(i, data) for i in sorted(active)}
            q=opinions.get(7,{}).get("metrics",{})
            if "allocation" in q:
                q["allocation"]=self.physical.prepare(q["allocation"],state["closed_bars"])
                if self.quantum_profile==REQUIRED:
                    opinions[7]["summary"]=("Dictamen físico aplicable a la cartera." if q["allocation"]["hardware"]["applicable"]
                                             else "Esperando dictamen físico vigente para las órdenes paper.")
                elif self.quantum_profile==ASYNC_PAPER:
                    opinions[7]["summary"]=("El comité aplica los objetivos físicos vigentes por instrumento." if q["allocation"]["hardware"]["applicable"]
                                             else "El comité puede evaluar órdenes paper sin dictamen físico vigente.")
            digest = hashlib.sha256(canonical(opinions).encode()).hexdigest()
            seq = db.execute(
                "INSERT INTO cycles(cycle,at,digest) VALUES(?,?,?)",
                (cycle_id, at, digest),
            ).lastrowid
            db.executemany(
                "INSERT INTO reviews(role,at,output,cycle) VALUES(?,?,?,?)",
                [(i, at, canonical(o), cycle_id) for i, o in opinions.items()],
            )
            db.executemany(
                "INSERT INTO totals VALUES(?,1) ON CONFLICT(role) DO UPDATE SET n=n+1",
                [(i,) for i in opinions],
            )
            if cycle_id.isdecimal() and state.get("asof"):
                from agents.committee import assess
                cutoff = datetime.fromisoformat(state["asof"]).timestamp()
                reviews = [dict(id=i, at=state["asof"], evaluated_at=at, **op) for i,op in opinions.items()]
                verdicts = {asset:{side:assess(reviews,asset,side,now=cutoff) for side in ("buy","sell")}
                            for asset in ("BTC","ETH","EUR","USD")}
                db.execute("INSERT INTO committee_reports VALUES(?,?,?)",(cycle_id,cutoff,canonical(verdicts)))
                db.execute("DELETE FROM committee_reports WHERE cycle=(SELECT cycle FROM cycles WHERE seq=?)",
                           (seq - KEEP_CYCLES,))
            # Bound expensive evidence rows. Keep identifiers to prevent delayed duplicate cycles.
            db.execute(
                "DELETE FROM reviews WHERE cycle=(SELECT cycle FROM cycles WHERE seq=?)",
                (seq - KEEP_CYCLES,),
            )
        # This independent research channel cannot replace committee evidence.
        if state.get("native_portfolio") and state.get("reference")=="USD":
            try:
                from agents.review_bus import stage
                stage(self.path.parent,cycle_id,active,state,data,at)
            except (OSError,ValueError,TypeError,RuntimeError):
                import logging
                logging.getLogger(__name__).warning("Specialist packet not scheduled")
        return dict(
            cycle_id=cycle_id,
            at=at,
            opinions=opinions,
            conclusion="abstain",
            source=state.get("source", "paper"),
        )

    def signals(self, cycle_id):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute(
                """SELECT v.output FROM reviews v JOIN roles r ON r.id=v.role
                             WHERE v.role=1 AND v.cycle=? AND r.suspended=0""",
                (cycle_id,),
            ).fetchone()
        return json.loads(row[0]).get("metrics", {}).get("signals", {}) if row else {}

    def committees(self, cycle_id):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT payload FROM committee_reports WHERE cycle=?",(cycle_id,)).fetchone()
        return json.loads(row[0]) if row else {}

    def committee_for_external(self, cycle_id, market_key, side, *, now, base, venue):
        """One immutable snapshot of the exact cycle for all shortlisted instruments."""
        from agents.committee import assess
        with self._committee_lock:
            cached = self._committee_inputs
            if not cached or cached[0] != cycle_id:
                with closing(sqlite3.connect(self.path)) as db:
                    row = db.execute("SELECT cutoff FROM committee_reports WHERE cycle=?",(cycle_id,)).fetchone()
                    if not row:
                        return None
                    cutoff = row[0]
                    reviewed = datetime.fromtimestamp(cutoff,timezone.utc).isoformat()
                    reviews = [dict(id=i,at=reviewed,evaluated_at=captured,**json.loads(raw)) for i,captured,raw in
                               db.execute("SELECT role,at,output FROM reviews WHERE cycle=? ORDER BY role",(cycle_id,))]
                cached = self._committee_inputs = (cycle_id,cutoff,reviews)
        if not cached[2] or not 0 <= now-cached[1] <= 120:
            return None
        return assess(cached[2], market_key, side, now=now, base=base,venue=venue)

    def quantum(self, cycle_id):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute(
                """SELECT v.output FROM reviews v JOIN roles r ON r.id=v.role
                WHERE v.role=7 AND v.cycle=? AND r.suspended=0""", (cycle_id,)
            ).fetchone()
        return json.loads(row[0]).get("metrics", {}).get("allocation", {}) if row else {}

    def debate(self, state):
        # Legacy programmatic diagnostic; the Qunbit UI does not need a manual evaluation.
        return self.cycle(state, "review-" + uuid.uuid4().hex)

    def history(self):
        with closing(sqlite3.connect(self.path)) as db:
            return [
                dict(id=i, role=r, at=t, output=json.loads(o), cycle_id=c)
                for i, r, t, o, c in db.execute(
                    "SELECT id,role,at,output,cycle FROM reviews ORDER BY id DESC LIMIT 100"
                )
            ]
