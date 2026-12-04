"""Copia cifrada y restauración en un directorio nuevo. Perfil opcional backup."""

import argparse
from contextlib import ExitStack, closing
from getpass import getpass
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from zipfile import ZipFile, ZIP_DEFLATED

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
from backend.authority import exclusive
from backend.ledger import Ledger

MAGIC = b"INVESTVAULT1"
LEARNING_NAMES = (
    "forward-model-comparison.sqlite3",
    "public-learning.sqlite3",
)
NAMES = (
    "ledger.sqlite3",
    *LEARNING_NAMES,
    "agents.sqlite3",
    "lab.sqlite3",
    "memory.sqlite3",
    "references.sqlite3",
    "research.sqlite3",
    "paper_v2.sqlite3",
    "identity.sqlite3",
    "agents-manifest.sqlite3",
    "community.sqlite3",
    "qpu-evidence.sqlite3",
    "universe-strategy.sqlite3",
)


def key(password, salt):
    if len(password) < 12:
        raise ValueError("Usa una frase de al menos 12 caracteres")
    return Scrypt(salt=salt, length=32, n=2**16, r=8, p=1).derive(password.encode())


def check(db):
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("La base no supera la verificación SQLite")


def backup(directory, dest, password):
    if not any((directory / name).is_file() for name in NAMES):
        raise ValueError("Falta una base reconocida")
    # Una sola captura de las bases y sus transacciones confirmadas.
    archive = io.BytesIO()
    with exclusive(directory), ExitStack() as locks, ZipFile(archive, "w", ZIP_DEFLATED) as z:
        # Fence writers in both learning stores before the first SQLite snapshot.
        for name in LEARNING_NAMES:
            source = directory / name
            if source.is_file():
                guard = locks.enter_context(closing(sqlite3.connect(source, timeout=5)))
                guard.execute("BEGIN IMMEDIATE")
        if (directory / NAMES[0]).exists():
            Ledger(directory / NAMES[0], profile=None).state()
        for name in NAMES:
            source = directory / name
            if source.is_file():
                with (
                    closing(sqlite3.connect(source)) as db,
                    closing(sqlite3.connect(":memory:")) as mem,
                ):
                    db.backup(mem)
                    check(mem)
                    z.writestr(name, mem.serialize())
    salt, nonce = os.urandom(16), os.urandom(12)
    header = MAGIC + salt + nonce
    cipher = AESGCM(key(password, salt)).encrypt(nonce, archive.getvalue(), header)
    with dest.open("xb") as f:
        f.write(header + cipher)


def restore(source, dest, password):
    if dest.exists():
        raise FileExistsError("El destino debe ser nuevo")
    content = source.read_bytes()
    if not content.startswith(MAGIC):
        raise ValueError("Cabecera no válida")
    off = len(MAGIC)
    header = content[: off + 28]
    data = AESGCM(key(password, content[off : off + 16])).decrypt(
        header[-12:], content[len(header) :], header
    )
    with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
        staging = Path(temp) / "restored"
        staging.mkdir()
        with ZipFile(io.BytesIO(data)) as z:
            names = z.namelist()
            if (
                not names
                or not set(names) <= set(NAMES)
                or len(names) != len(set(names))
            ):
                raise ValueError("Contenido de copia no permitido")
            for name in names:
                target = staging / name
                target.write_bytes(z.read(name))
                with closing(sqlite3.connect(target)) as db:
                    check(db)
                    if name in LEARNING_NAMES and db.execute("PRAGMA foreign_key_check").fetchone():
                        raise ValueError("Invalid relational integrity in learning database")
        if (staging / NAMES[0]).exists():
            ledger = Ledger(staging / NAMES[0], profile=None)
            ledger.control("primary_down")
            ledger.control("halt")
        for name, statements in {
            "paper_v2.sqlite3": ("UPDATE portfolio SET halted=1 WHERE id=1",),
            "identity.sqlite3": (
                "DELETE FROM sessions",
                "DELETE FROM grants",
                "DELETE FROM flow",
            ),
            "community.sqlite3": ("DELETE FROM sessions",),
        }.items():
            path = staging / name
            if path.exists():
                with closing(sqlite3.connect(path)) as db, db:
                    for statement in statements:
                        db.execute(statement)
        staging.rename(dest)


def verify_learning(archive, restored, password):
    """Run a real restore into a new path and record exactly which stores survived."""
    restore(archive, restored, password)
    report = {}
    for name in LEARNING_NAMES:
        path = restored / name
        if not path.is_file():
            raise ValueError(f"Learning database missing from backup: {name}")
        uri = path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            check(db)
            tables = {}
            for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
                escaped = table.replace('"', '""')
                tables[table] = db.execute(f'SELECT COUNT(*) FROM "{escaped}"').fetchone()[0]
            report[name] = {"tables": tables, "component_versions": dict(db.execute("SELECT component,version FROM learning_migrations")) if "learning_migrations" in tables else {}}
        with path.open("rb") as stream:
            report[name]["restored_sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
    from datetime import datetime, timezone
    return {"verified_utc": datetime.now(timezone.utc).isoformat(), "databases": report}


def backup_verified(directory, archive, password):
    """Create an encrypted archive, restore it in isolation, record only a successful check."""
    for name in LEARNING_NAMES:
        if not (directory / name).is_file():
            raise ValueError(f"Learning database missing from source: {name}")
    backup(directory, archive, password)
    with tempfile.TemporaryDirectory(dir=archive.parent) as temp:
        report = verify_learning(archive, Path(temp) / "restored", password)
    with archive.open("rb") as stream:
        report["archive_sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
    marker = directory / "learning-recovery.json"
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as stream:
        staging = Path(stream.name)
        try:
            json.dump(report, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            staging.unlink(missing_ok=True)
            raise
    try:
        os.replace(staging, marker)
    finally:
        staging.unlink(missing_ok=True)
    return report


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("command", choices=["backup", "restore", "verify-learning", "backup-verified"])
    p.add_argument("source", type=Path)
    p.add_argument("destination", type=Path)
    args = p.parse_args()
    secret = getpass("Frase privada de la copia: ")
    if args.command == "backup-verified":
        print(json.dumps(backup_verified(args.source, args.destination, secret), indent=2))
    elif args.command == "verify-learning":
        print(json.dumps(verify_learning(args.source, args.destination, secret), indent=2))
    else:
        (backup if args.command == "backup" else restore)(
            args.source, args.destination, secret
        )
