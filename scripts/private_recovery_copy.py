"""Private online recovery copy, separate from the distributable source archive."""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory
from zipfile import ZipFile, ZIP_DEFLATED


def digest(stream):
    return hashlib.file_digest(stream, "sha256").hexdigest()


def snapshot(root, destination):
    files = {}
    local = Path(os.environ["LOCALAPPDATA"]) / "Qunbit"
    paths = [(p, p.relative_to(root)) for p in (root / "data").rglob("*") if p.is_file()]
    paths.extend((p, Path("windows-credentials", p.name)) for p in local.glob("*.dpapi"))
    paths.extend((p, Path(p.name)) for p in [root / "operaciones_qunbit.json", root / ".env"] if p.is_file())
    destination.parent.mkdir(exist_ok=True, parents=True)
    if destination.exists():
        raise FileExistsError(destination)
    with TemporaryDirectory(dir=destination.parent) as tmp:
        stage = Path(tmp)
        output = stage / "snapshot.zip"
        with ZipFile(output, "x", ZIP_DEFLATED, compresslevel=1) as archive:
            for path, relative in sorted(paths):
                if path.name.endswith(("-wal", "-shm", "-journal", ".lock", ".tmp")) or path.name == "session.open":
                    continue
                with path.open("rb") as f:
                    sqlite = f.read(16) == b"SQLite format 3\0"
                entry = relative.as_posix()
                copy = stage / "item"
                if sqlite:
                    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)) as src, closing(sqlite3.connect(copy)) as dst:
                        # Pin a read snapshot while other writers append WAL frames.
                        src.execute("BEGIN")
                        src.execute("SELECT count(*) FROM sqlite_schema").fetchone()
                        src.backup(dst, pages=512)
                        if dst.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                            raise ValueError(f"Base inconsistente: {entry}")
                else:
                    shutil.copyfile(path, copy)
                with copy.open("rb") as contents:
                    files[entry] = digest(contents)
                archive.write(copy, entry)
                copy.unlink()
            archive.writestr("backup-manifest.json", json.dumps(files, ensure_ascii=False))
        with ZipFile(output) as archive:
            for name, expected in files.items():
                with archive.open(name) as contents:
                    if digest(contents) != expected:
                        raise ValueError(f"Error de verificación: {name}")
        output.rename(destination)
    return len(files)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("project", type=Path)
    cli.add_argument("destination", type=Path)
    args = cli.parse_args()
    print(f"{snapshot(args.project.resolve(), args.destination.resolve())} archivos verificados.")
