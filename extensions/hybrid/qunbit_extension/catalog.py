"""Machine-readable implementation and preservation catalogue."""
import json
from pathlib import Path


def capabilities() -> dict:
    path = Path(__file__).with_name("resources") / "capabilities.json"
    if not path.exists():
        raise RuntimeError("Capability manifest has not been generated; run scripts/build_catalog.py")
    return json.loads(path.read_text(encoding="utf-8"))


def all_functions() -> dict:
    path = Path(__file__).with_name("resources") / "all_functions.json"
    return json.loads(path.read_text(encoding="utf-8"))

