"""Bounded diagnostic fields. Never write request paths, arguments, messages or locals."""
from pathlib import Path
import traceback

ROOT = Path(__file__).resolve().parent.parent


def location(error):
    lines = []
    for entry in traceback.extract_tb(error.__traceback__):
        path = Path(entry.filename)
        if path.is_relative_to(ROOT) and not path.is_relative_to(ROOT/".venv"):
            lines.append(f"{path.name}@{entry.lineno}")
    codes = []
    for key in ("errno","winerror","sqlite_errorcode"):
        code = getattr(error,key,None)
        if type(code) is int:
            codes.append(f"{key}={code}")
    return " ".join([type(error).__name__,*codes,*lines[-5:]])
