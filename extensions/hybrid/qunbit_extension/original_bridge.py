"""Read and reuse an immutable copy of user-supplied Qunbit in a separate process.

The original archive is preserved in full. Only reviewed analytical operations
are exposed automatically. Preservation is distinct from full application testing.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile


OPERATIONS = ("momentum", "weekly_trend", "diversified_allocation", "qaoa_probabilities",
              "qaoa_tournament", "quantum_allocation", "risk_loss_limit", "risk_veto", "portfolio_session_gate", "strategy_features")


def original_manifest(full: bool = False) -> dict:
    path = Path(__file__).with_name("resources") / "original_manifest.json"
    if not path.exists():
        return {"source_available": False}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not full:
        value = {k: v for k, v in value.items() if k not in ("files", "definitions")}
    return {"source_available": True, **value}


def extract_original(destination: str | Path) -> Path:
    """Write a NEW snapshot, checking every byte against the preservation manifest."""
    target = Path(destination).resolve()
    if target.exists():
        raise ValueError("Destination must not exist; original installations are never overwritten")
    manifest = original_manifest(full=True)
    if not manifest.get("source_available"):
        raise RuntimeError("Original Qunbit archive not bundled")
    archive_path = Path(__file__).with_name("resources") / "original_qunbit.zip"
    if hashlib.sha256(archive_path.read_bytes()).hexdigest() != manifest["archive_sha256"]:
        raise ValueError("Bundled archive hash mismatch")
    expected = {manifest.get("archive_root_prefix", "Qunbit/") + entry["path"]: entry for entry in manifest["files"]}
    with zipfile.ZipFile(archive_path) as archive:
        entries = [info for info in archive.infolist() if not info.is_dir()]
        if len(entries) != len(expected) or {info.filename for info in entries} != set(expected):
            raise ValueError("Archive file set mismatch")
        for info in entries:
            relative = PurePosixPath(info.filename)
            if relative.is_absolute() or ".." in relative.parts or "\\" in info.filename or stat.S_ISLNK(info.external_attr >> 16):
                raise ValueError("Unsafe archived path")
        target.mkdir(parents=True)
        for info in entries:
            data = archive.read(info)
            if hashlib.sha256(data).hexdigest() != expected[info.filename]["sha256"]:
                raise ValueError("Original source file hash mismatch")
            path = (target / "Qunbit").joinpath(*PurePosixPath(expected[info.filename]["path"]).parts)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
    return target / "Qunbit"


class OriginalQunbitBridge:
    """Namespace/process separation; not a general sandbox for arbitrary Python."""
    def __init__(self, python_executable: str | None = None, timeout_seconds: float = 20):
        self.python = python_executable or sys.executable
        if not 0 < timeout_seconds <= 60:
            raise ValueError("Timeout must be in (0,60]")
        self.timeout = timeout_seconds

    def call(self, operation: str, payload: dict) -> dict:
        if operation not in OPERATIONS:
            raise ValueError("Unknown or non-reviewed original operation")
        body = json.dumps({"operation": operation, "payload": payload}, allow_nan=False)
        if len(body.encode()) > 1_000_000:
            raise ValueError("Original operation input too large")
        with tempfile.TemporaryDirectory(prefix="qunbit_compat_") as temporary:
            root = extract_original(Path(temporary) / "snapshot")
            worker = Path(__file__).with_name("_original_worker.py")
            # Do not inherit provider tokens, account credentials or PYTHONPATH.
            environment = {k: v for k, v in os.environ.items() if k in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "LANG", "LC_ALL")}
            result = subprocess.run([self.python, "-I", "-B", str(worker), str(root)], input=body,
                                    capture_output=True, text=True, timeout=self.timeout, env=environment,
                                    cwd=temporary, check=False)
            if result.returncode:
                # Worker emits only an error type/message for reviewed pure operations.
                raise RuntimeError(f"Original analytical operation failed: {result.stdout[:1000] or 'worker error'}")
            value = json.loads(result.stdout)
            return {"operation": operation, "result": value, "source_archive_sha256": original_manifest()["archive_sha256"],
                    "execution_mode": "isolated_original_analysis", "source_modified": False,
                    "network_disabled_in_worker": True, "live_trading": False,
                    "full_original_python_requirement": ">=3.14,<3.15", "worker_python": self.python}

