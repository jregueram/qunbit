"""Importa una copia cifrada de Qunbit en un directorio de cartera nuevo."""

import argparse
from contextlib import closing
from getpass import getpass
from pathlib import Path
import sqlite3
import tempfile

from agents.registry import Registry
from backend.authority import exclusive
from memory.vault import restore
from paper_trading.v2_engine import Engine


def import_portfolio(archive, destination, passphrase):
    """Publica la carpeta completa sólo después de verificar la cartera restaurada."""
    with exclusive(destination.parent):
        if destination.exists() or destination.is_symlink():
            raise FileExistsError("El destino ya está ocupado")
        with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
            staging = Path(temp) / "portfolio"
            restore(archive, staging, passphrase)
            for name in (
                "paper_v2.sqlite3",
                "identity.sqlite3",
                "agents.sqlite3",
                "agents-manifest.sqlite3",
            ):
                if not (staging / name).is_file():
                    raise ValueError(f"Falta {name} en la copia de Qunbit 0.2")
            with closing(sqlite3.connect(staging / "paper_v2.sqlite3")) as db:
                if db.execute("SELECT halted FROM portfolio WHERE id=1").fetchone() != (
                    1,
                ):
                    raise ValueError("La cartera restaurada debe estar pausada")
                if not db.execute(
                    "SELECT 1 FROM funding WHERE id='genesis'"
                ).fetchone():
                    raise ValueError("No se encontró el capital de apertura")
            with closing(sqlite3.connect(staging / "identity.sqlite3")) as db:
                has_owner = bool(
                    db.execute("SELECT 1 FROM owner WHERE singleton=1").fetchone()
                )
            registry = Registry(staging / "agents.sqlite3")
            # La misma reconciliación de fondos + ejecuciones que aplica Engine.start.
            Engine(staging, registry)._verify()
            staging.chmod(0o700)
            staging.rename(destination)
            return has_owner


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    has_owner = import_portfolio(
        args.archive, args.destination, getpass("Frase privada de la copia: ")
    )
    print("Cartera importada y pausada.")
    print(
        "Cuenta existente conservada."
        if has_owner
        else "Falta crear la cuenta del propietario."
    )
