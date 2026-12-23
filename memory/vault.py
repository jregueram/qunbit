"""Copia privada fuera de servicio. Restauración autenticada en destino nuevo."""
import argparse
from contextlib import closing, ExitStack
from datetime import datetime, timezone
from getpass import getpass
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
from zipfile import ZipFile, ZIP_DEFLATED

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from backend.authority import exclusive
from backend.ledger import Ledger

MAGIC = b"INVESTVAULT1"
CHUNK = 1024 * 1024
MANIFEST = "inventory.json"
LEGACY = (
    "ledger.sqlite3", "agents.sqlite3", "lab.sqlite3", "memory.sqlite3",
    "references.sqlite3", "research.sqlite3", "paper_v2.sqlite3", "identity.sqlite3",
    "agents-manifest.sqlite3", "community.sqlite3", "qpu-evidence.sqlite3",
    "universe-strategy.sqlite3",
)
REQUIRED = {"public-learning.sqlite3", "forward-model-comparison.sqlite3"}
NAMES = LEGACY + (
    "public-learning.sqlite3", "forward-model-comparison.sqlite3",
    "forward-model-native-v94.sqlite3", "qwen-final.sqlite3", "agent-advisory.sqlite3",
    "specialist-batches.sqlite3", "agents_v2.sqlite3", "native-shadow.sqlite3",
    "native-currency-shadow.sqlite3", "hybrid-learning-v93.sqlite3",
    "hybrid-learning-usdt-v94.sqlite3", "native-horizons-v95.sqlite3", "belenos-live.sqlite3",
    "buy-inputs.sqlite3", "discard-followup.sqlite3", "autonomous-optimizer.sqlite3",
    "physical-histogram-learning.sqlite3", "tape-evidence.sqlite3",
)
LEARNING = tuple(n for n in NAMES if n not in {"identity.sqlite3", "community.sqlite3"})


def key(password, salt):
    if len(password) < 12:
        raise ValueError("Usa una frase de al menos 12 caracteres")
    return Scrypt(salt=salt, length=32, n=2**16, r=8, p=1).derive(password.encode())


def _now():
    return datetime.now(timezone.utc).isoformat()


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _read(path):
    db = sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True, timeout=2)
    db.execute("PRAGMA query_only=ON")
    return db


def _tables(db):
    return {t for t, in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}


def check(db):
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("La base no supera la verificación SQLite")


def _inventory(path):
    with closing(_read(path)) as db:
        check(db)
        tables = {}
        for name in sorted(_tables(db)):
            identifier = '"' + name.replace('"', '""') + '"'
            tables[name] = db.execute(f"SELECT count(*) FROM {identifier}").fetchone()[0]
        versions = {}
        if "learning_migrations" in tables:
            versions = dict(db.execute("SELECT component,version FROM learning_migrations"))
        version = db.execute("PRAGMA user_version").fetchone()[0]
    return dict(sha256=_digest(path), bytes=path.stat().st_size, user_version=version,
                tables=tables, component_versions=versions)


def _sanitize(db, name):
    # Never VACUUM: decision_history.rowid is the permanent proposal identity.
    db.execute("PRAGMA secure_delete=ON")
    tables = _tables(db)
    if name in {"identity.sqlite3", "community.sqlite3"}:
        for table in {"sessions", "grants", "flow", "member_email_tokens"} & tables:
            db.execute(f"DELETE FROM {table}")
    if name == "qwen-final.sqlite3" and "peer_leases" in tables:
        db.execute("""UPDATE peer_leases SET lease_key=lower(hex(randomblob(32))),
                   expires=CASE WHEN opinion IS NULL THEN 0 ELSE expires END
                   WHERE lease_key IS NOT NULL""")
    if name == "specialist-batches.sqlite3" and "batches" in tables:
        db.execute("UPDATE batches SET token=NULL, fragments=NULL WHERE token IS NOT NULL OR fragments IS NOT NULL")


def _sources(directory, allowed):
    names = []
    for name in allowed:
        path = directory / name
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError("Origen SQLite no admisible")
        if path.is_file():
            names.append(name)
    if not names:
        raise ValueError("Falta una base reconocida")
    return names


def _capture(directory, temp, allowed):
    names = _sources(directory, allowed)
    if allowed == LEARNING and not REQUIRED.issubset(names):
        raise ValueError("Faltan diarios de aprendizaje")
    with ExitStack() as stack:
        # Pin every read view before copying any pages, including committed WAL frames.
        # If a non-cooperating writer commits across the cut, discard the entire set.
        views = {}
        for name in names:
            db = stack.enter_context(closing(_read(directory / name)))
            version = db.execute("PRAGMA data_version").fetchone()
            db.execute("BEGIN")
            db.execute("SELECT count(*) FROM sqlite_schema").fetchone()
            views[name] = db, version
        stamp = _now()
        for name, (db, _) in views.items():
            with closing(sqlite3.connect(temp / name)) as target, target:
                db.backup(target, pages=1024)
                target.execute("PRAGMA journal_mode=DELETE")
                _sanitize(target, name)
        for db, version in views.values():
            db.rollback()
            if db.execute("PRAGMA data_version").fetchone() != version:
                raise RuntimeError("Escritura concurrente durante el corte")
        if names != _sources(directory, allowed):
            raise RuntimeError("El inventario cambió durante el corte")
    if NAMES[0] in names:
        # Retain the original event-chain check without opening the source ledger for writing.
        Ledger(temp / NAMES[0], profile=None).state()
    return dict(version=2, captured_utc=stamp, scope="learning" if allowed == LEARNING else "full",
                databases={n: _inventory(temp / n) for n in names})


def _seal(archive, dest, password):
    # The original AES-256-GCM/Scrypt envelope, streamed to bound memory on large WAL stores.
    salt, nonce = os.urandom(16), os.urandom(12)
    header = MAGIC + salt + nonce
    ctx = Cipher(algorithms.AES(key(password, salt)), modes.GCM(nonce)).encryptor()
    ctx.authenticate_additional_data(header)
    archive.seek(0)
    with dest.open("xb") as out:
        try:
            out.write(header)
            while block := archive.read(CHUNK):
                out.write(ctx.update(block))
            out.write(ctx.finalize())
            out.write(ctx.tag)
            out.flush()
            os.fsync(out.fileno())
        except BaseException:
            out.close()
            dest.unlink(missing_ok=True)
            raise


def _open(source, archive, password):
    digest = hashlib.sha256()
    with source.open("rb") as stream:
        header = stream.read(len(MAGIC) + 28)
        size = os.fstat(stream.fileno()).st_size - len(header) - 16
        if not header.startswith(MAGIC) or size <= 0:
            raise ValueError("Cabecera no válida")
        ctx = Cipher(algorithms.AES(key(password, header[-28:-12])), modes.GCM(header[-12:])).decryptor()
        ctx.authenticate_additional_data(header)
        digest.update(header)
        while size:
            chunk = stream.read(min(CHUNK, size))
            if not chunk:
                raise ValueError("Copia truncada")
            size -= len(chunk)
            digest.update(chunk)
            archive.write(ctx.update(chunk))
        tag = stream.read(17)
        digest.update(tag)
        archive.write(ctx.finalize_with_tag(tag))
    # Never open a ZIP or SQLite handle before the authentication tag verifies.
    archive.seek(0)
    return digest.hexdigest()


def _backup(directory, dest, password, allowed):
    if os.path.lexists(dest):
        raise FileExistsError("La copia debe ser nueva")
    if (directory.resolve() == dest.parent.resolve()
            and dest.name.casefold() in {*NAMES, "learning-recovery.json", "session.open"}):
        raise ValueError("La ruta de copia está reservada")
    with tempfile.TemporaryFile(dir=dest.parent) as archive:
        with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
            temp = Path(tmp)
            inventory = _capture(directory, temp, allowed)
            with ZipFile(archive, "w", ZIP_DEFLATED) as z:
                for name in inventory["databases"]:
                    z.write(temp / name, name)
                z.writestr(MANIFEST, json.dumps(inventory, sort_keys=True))
        _seal(archive, dest, password)


def backup(directory, dest, password):
    with exclusive(directory):
        _backup(directory, dest, password, NAMES)


def _extract(archive, staging):
    with ZipFile(archive) as z:
        names = set(z.namelist())
        if len(names) != len(z.namelist()):
            raise ValueError("Entrada de copia duplicada")
        if MANIFEST in names:
            names.remove(MANIFEST)
            manifest = json.loads(z.read(MANIFEST))
            if (not isinstance(manifest, dict) or manifest.get("version") != 2
                    or manifest.get("scope") not in ("learning", "full")):
                raise ValueError("Versión de inventario no admitida")
            allowed = LEARNING if manifest["scope"] == "learning" else NAMES
            if allowed == LEARNING and not REQUIRED.issubset(names):
                raise ValueError("Faltan diarios de aprendizaje")
        else:
            manifest, allowed = {"version": 1, "scope": "legacy"}, LEGACY
        if not names or not names.issubset(allowed):
            raise ValueError("Contenido de copia no permitido")
        actual = {}
        for name in sorted(names):
            path = staging / name
            with z.open(name) as data, path.open("xb") as out:
                shutil.copyfileobj(data, out, CHUNK)
            actual[name] = _inventory(path)
        if manifest["version"] == 2 and manifest.get("databases") != actual:
            raise ValueError("El inventario no coincide con la restauración")
        manifest["databases"] = actual
    return manifest


def _native_replay(directory, db):
    from paper_trading.native_epoch_execution import NativeEpochExecutor, replay_integrity, fingerprint
    epoch, plan = NativeEpochExecutor.epoch(db)
    NativeEpochExecutor.verify_source(db, plan)
    NativeEpochExecutor.control(db, epoch)
    counts = replay_integrity(db, epoch, plan)
    counts["linked_decisions"] = 0
    rows = db.execute("""SELECT f.request_id,f.receipt,l.source_seq,l.decision_sha
        FROM native_order_fills f JOIN native_order_lifecycle l
        ON l.request_id=f.request_id AND l.ticket_id=f.ticket_id
        WHERE l.authorization_status='verified_grant'""")
    with ExitStack() as stack:
        journal = None
        for request, raw, seq, sha in rows:
            receipt = json.loads(raw)
            if journal is None:
                journal = stack.enter_context(closing(_read(directory / "qwen-final.sqlite3")))
            row = journal.execute("""SELECT d.body FROM decisions d JOIN decision_history p ON p.id=d.id
                WHERE p.rowid=? AND d.id=? AND json_extract(p.body,'$.action')='pending'
                AND EXISTS(SELECT 1 FROM decision_history f WHERE f.id=d.id AND f.rowid>p.rowid
                           AND f.body=d.body)""", (seq, request)).fetchone()
            decision = json.loads(row[0]) if row else {}
            if (fingerprint(decision) != sha or decision.get("action") != "pass"
                    or decision["native_authorization"]["intent_sha256"] != receipt["intent_sha256"]
                    or decision["native_authorization"]["intent"]["epoch_sha256"] != epoch
                    or not plan["at"] <= decision["at"] <= receipt["at"]):
                raise ValueError("Decisión ausente o incompatible con recibo nativo")
            counts["linked_decisions"] += 1
    return counts


def _pause(staging, inventory):
    if (staging / NAMES[0]).exists():
        ledger = Ledger(staging / NAMES[0], profile=None)
        ledger.state()
        ledger.control("primary_down")
        ledger.control("halt")
    for name in ("paper_v2.sqlite3", "identity.sqlite3", "community.sqlite3"):
        path = staging / name
        if path.exists():
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                _sanitize(db, name)
                if name == "paper_v2.sqlite3":
                    if "native_epoch" in _tables(db) and db.execute("SELECT 1 FROM native_epoch").fetchone():
                        # Legacy portfolio is fenced. Do not mutate the sealed source snapshot.
                        inventory["native_replay"] = _native_replay(staging, db)
                        db.execute("UPDATE native_control SET halted=1 WHERE id=1")
                    else:
                        db.execute("UPDATE portfolio SET halted=1 WHERE id=1")
                check(db)


def verify_learning(source, dest, password):
    """Restore only into a new directory. Hashes refer to the authenticated pre-pause snapshot."""
    if os.path.lexists(dest):
        raise FileExistsError("El destino debe ser nuevo")
    with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
        staging = Path(temp) / "restored"
        staging.mkdir()
        with tempfile.TemporaryFile(dir=temp) as archive:
            digest = _open(source, archive, password)
            inventory = _extract(archive, staging)
        _pause(staging, inventory)
        if os.path.lexists(dest):
            raise FileExistsError("El destino debe ser nuevo")
        staging.rename(dest)
    return dict(inventory, archive_sha256=digest, verified_utc=_now())


def restore(source, dest, password):
    verify_learning(source, dest, password)


def backup_verified(directory, dest, password):
    """Publish the local receipt only after a complete independent restore and replay."""
    with exclusive(directory):
        _backup(directory, dest, password, LEARNING)
        with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
            receipt = verify_learning(dest, Path(temp) / "check", password)
        with tempfile.TemporaryDirectory(dir=directory) as temp:
            staged = Path(temp) / "learning-recovery.json"
            staged.write_text(json.dumps(receipt, sort_keys=True), encoding="utf-8")
            staged.replace(directory / staged.name)
    return receipt


if __name__ == "__main__":
    commands = {"backup": backup, "restore": restore, "backup-verified": backup_verified,
                "verify-learning": verify_learning}
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("command", choices=commands)
    p.add_argument("source", type=Path)
    p.add_argument("destination", type=Path)
    args = p.parse_args()
    result = commands[args.command](args.source, args.destination, getpass("Frase privada de la copia: "))
    if result:
        print(json.dumps(result, sort_keys=True))
