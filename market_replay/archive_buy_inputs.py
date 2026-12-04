"""Freeze extended receipts or follow a canonical export while the older HP process stays active."""

import argparse
import hashlib
import json
import logging
import os
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path

from backend.authority import exclusive
from backend.verdicts import readonly
from paper_trading.buy_inputs import private_archive


def freeze(directory, through):
    with closing(readonly(directory / "paper_v2.sqlite3")) as wallet, private_archive(directory, wallet) as capture:
        rows = wallet.execute("""SELECT rowid,request_id,market_key,at,receipt FROM market_fills
            WHERE origin='automatic' AND side='buy' AND rowid<=? ORDER BY rowid""", (through,))
        verified, missing = [], []
        for sequence, request, key, at, raw in rows:
            receipt = json.loads(raw)
            if (receipt["id"], receipt["market_key"], receipt["side"], receipt["origin"]) != (
                    "M-"+request, key, "buy", "automatic"):
                raise ValueError("Identidad del recibo incompatible con el diario")
            ref = dict(sequence=sequence, order_id=receipt["id"], at=at, market=key)
            proof = capture(receipt)
            if proof:
                verified.append({**ref,"buy_rule_inputs":proof})
            else:
                missing.append(ref)
    return dict(through=through, purchases=len(verified)+len(missing), verified=verified, insufficient=missing)


def revision(stat):
    return stat.st_ino, stat.st_mtime_ns, stat.st_size


class Companion:
    def __init__(self, directory, source, output):
        self.directory = directory.resolve()
        self.source = source.resolve()
        self.output = output.resolve()
        if self.output.suffix.lower() != ".json" or self.source.suffix.lower() != ".json":
            raise ValueError("El origen y el destino deben ser archivos JSON")
        if self.source == self.output or (self.source.exists() and self.output.exists()
                                          and self.source.samefile(self.output)):
            raise ValueError("La copia debe ser distinta del archivo canónico")
        self.last = None
        self.native = False
        self.btc_native = False

    def update(self):
        current = revision(self.source.stat())
        if self.last == current and self.output.is_file():
            return self.native
        with self.source.open("rb") as source:
            current = revision(os.fstat(source.fileno()))
            raw = source.read()
        checksum = hashlib.sha256(raw).hexdigest()
        report = json.loads(raw)
        del raw
        if (report.get("mode") != "paper" or report.get("currency") != "CHF"
                or report.get("schema_version") != 1 or "companion_source_sha256" in report
                or not isinstance(report.get("operations"), list)
                or len(report["operations"]) != report.get("totals", {}).get("operations")):
            raise ValueError("El archivo canónico carece de un inventario paper íntegro")
        native = report.get("buy_rule_inputs_version") == 1
        self.btc_native = report.get("btc_reference_capture_version") == 1
        if self.output.is_file():
            with self.output.open("rb") as previous:
                if previous.read(105).startswith(self.prefix(checksum)):
                    previous.seek(0)
                    try:
                        published = json.load(previous)
                    except (ValueError, UnicodeError):
                        published = {}
                    if (published.get("totals") == report["totals"]
                            and len(published.get("operations", ())) == len(report["operations"])):
                        self.last, self.native = current, native
                        return native
        if not native:
            with (closing(readonly(self.directory / "paper_v2.sqlite3")) as wallet,
                  private_archive(self.directory, wallet) as capture):
                for operation in report["operations"]:
                    proof = capture(operation)
                    if proof is not None:
                        operation["buy_rule_inputs"] = proof
        self.publish(report, checksum)
        self.last, self.native = current, native
        return native

    @staticmethod
    def prefix(checksum):
        return ('{\n "companion_source_sha256": "' + checksum + '",\n').encode("ascii")

    def publish(self, report, checksum):
        self.output.parent.mkdir(parents=True, exist_ok=True)
        temp = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n",
                                             dir=self.output.parent, delete=False,
                                             prefix="."+self.output.name+".", suffix=".tmp") as file:
                temp = Path(file.name)
                json.dump({"companion_source_sha256":checksum, **report}, file, ensure_ascii=False,
                          allow_nan=False, indent=1)
                file.write("\n")
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp, self.output)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)

    def follow(self):
        from market_replay.episode_btc_capture import Follower

        previous_error = None
        btc_reference = Follower(self.directory)
        with exclusive(self.output.with_suffix(".seguimiento")):
            while True:
                try:
                    btc_reference.poll()
                    if self.update() and self.btc_native:
                        return
                    previous_error = None
                except (OSError, ValueError, sqlite3.Error, KeyError, TypeError) as error:
                    message = str(error)
                    if message != previous_error:
                        logging.warning("No se pudo actualizar la copia privada: %s", message)
                        previous_error = message
                time.sleep(2)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--through", type=int)
    modes.add_argument("--follow", type=Path, help="Seguir este archivo canónico hasta el relevo nativo")
    parser.add_argument("--private-output", type=Path, required=True)
    args = parser.parse_args()
    if args.follow:
        Companion(args.directory, args.follow, args.private_output).follow()
        raise SystemExit(0)
    report = freeze(args.directory, args.through)
    with args.private_output.open("x", encoding="utf-8", newline="\n") as out:
        json.dump(report, out, ensure_ascii=False, indent=2, allow_nan=False)
        out.write("\n")
    print(f"{len(report['verified'])} compras verificadas de {report['purchases']}")
