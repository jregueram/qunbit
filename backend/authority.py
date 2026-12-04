"""Exclusión local por directorio en Windows/Linux y detección de apagado brusco."""

from contextlib import contextmanager
import os


@contextmanager
def exclusive(directory):
    directory.mkdir(parents=True, exist_ok=True)
    file = (directory / "executor.lock").open("a+b")
    try:
        try:
            if os.name == "nt":
                import msvcrt

                file.seek(0)
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError(
                "Ya existe una autoridad de ejecución en este directorio"
            ) from exc
        yield
    finally:
        file.close()


@contextmanager
def authority(directory):
    with exclusive(directory):
        marker = directory / "session.open"
        interrupted = marker.exists()
        marker.touch()
        yield interrupted
        marker.unlink(missing_ok=True)
