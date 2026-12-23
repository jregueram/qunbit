"""Local, atomic research export of both committed paper-order journals."""

from datetime import datetime, timezone
from decimal import Decimal
import json
import logging
import os
from pathlib import Path
import tempfile
import threading

from paper_trading.v2_market import PAIRS, SCALE
from paper_trading.v2_history import PUBLIC_SOURCES
from paper_trading.fee_sensitivity import fee_scenario
from paper_trading.buy_inputs import private_archive

LOG = logging.getLogger(__name__)


def study_record(receipt):
    row = dict(receipt)
    currency_amount = Decimal(str(row["gross_chf"]))
    commission = Decimal(str(row["fee_chf"]))
    cashflow = -currency_amount if row["side"] == "buy" else currency_amount
    row["cash_flow_chf"] = float(cashflow - commission)
    if row.get("bid") is not None and row.get("ask") is not None:
        midpoint = (Decimal(str(row["bid"])) + Decimal(str(row["ask"]))) / 2
        rounding_and_execution = currency_amount - midpoint * Decimal(str(row["quantity"]))
        row["execution_vs_mid_chf"] = float(
            rounding_and_execution if row["side"] == "buy" else -rounding_and_execution
        )
    row["execution"] = "paper"
    if (
        not row.get("market_key")
        and row["source"] in PUBLIC_SOURCES
        and row["asset"] in PAIRS
    ):
        row["market_key"] = "kraken:" + PAIRS[row["asset"]]
    if row.get("market_key"):
        row["venue"] = row["market_key"].split(":", 1)[0]
    row["fee_sensitivity"] = fee_scenario(row, int(currency_amount * 100))
    return row


def write_export(engine, path, *, btc_capture_active=False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        # Keep a single WAL read transaction for header, receipts and both totals.
        with (
            engine._conn() as db,
            private_archive(engine.directory, db) as capture_inputs,
            tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                newline="\n",
                dir=path.parent,
                delete=False,
                prefix="." + path.name + ".",
                suffix=".tmp",
            ) as output,
        ):
            temp = Path(output.name)
            movements = [
                dict(
                    asset=r["asset"],
                    quantity=str(
                        Decimal(r["units"]) / (100 if r["asset"] == "CHF" else SCALE)
                    ),
                    value_chf=r["value_cents"] / 100,
                    at=r["at"],
                )
                for r in db.execute(
                    "SELECT asset,units,value_cents,at FROM funding ORDER BY at,id"
                )
            ]
            header = dict(
                schema_version=1,
                buy_rule_inputs_version=1,
                mode="paper",
                currency="CHF",
                generated_at=datetime.now(timezone.utc).isoformat(),
                capital_movements=movements,
            )
            if btc_capture_active:
                header["btc_reference_capture_version"] = 1
            raw = json.dumps(header, ensure_ascii=False, indent=2, allow_nan=False)
            output.write(raw[:-1].rstrip() + ',\n  "operations": [')
            buys = sells = 0
            fees = Decimal(0)
            execution_cost = Decimal(0)
            priced = 0
            for record in engine._iter_orders(db, oldest_first=True):
                if buys + sells:
                    output.write(",")
                row = study_record(record)
                proof = capture_inputs(record)
                if proof is not None:
                    row["buy_rule_inputs"] = proof
                output.write(
                    "\n    " + json.dumps(row, ensure_ascii=False, allow_nan=False)
                )
                buys += row["side"] == "buy"
                sells += row["side"] == "sell"
                fees += Decimal(str(row["fee_chf"]))
                if "execution_vs_mid_chf" in row:
                    priced += 1
                    execution_cost += Decimal(str(row["execution_vs_mid_chf"]))
            count = buys + sells
            expected = db.execute(
                "SELECT (SELECT count(*) FROM fills)+(SELECT count(*) FROM market_fills)"
            ).fetchone()[0]
            if count != expected:
                raise ValueError("El número de recibos exportados difiere del diario")
            output.write(
                '\n  ],\n  "totals": '
                + json.dumps(
                    dict(operations=count, buys=buys, sells=sells, fees_chf=float(fees),
                         execution_vs_mid_chf=round(float(execution_cost), 8),
                         operations_with_execution_mid=priced)
                )
                + "\n}\n"
            )
            output.flush()
            os.fsync(output.fileno())
        os.replace(temp, path)
        temp = None
        return count
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


class TradeExporter:
    def __init__(self, engine, path, interval=2.0):
        from market_replay.episode_btc_capture import Follower

        self.engine, self.path = engine, Path(path)
        self.btc_reference = Follower(engine.directory)
        self.interval = max(0.05, float(interval))
        self.stop = threading.Event()
        self.thread = None
        self.last = None
        self.fault = None

    def sync(self):
        native=getattr(self.engine,"native_runtime",None)
        if native is not None:
            from scripts.release_host import put
            with native.authority.executor.transaction(write=False) as db:
                epoch,plan=native.authority.executor.epoch(db)
                records=[json.loads(r[0]) for r in db.execute("SELECT receipt FROM native_order_fills ORDER BY rowid")]
                rev=("native",epoch,len(records))
            target=self.path.with_name("operaciones_qunbit_usd_usdt.json")
            if rev!=self.last or not target.is_file():
                put(target,json.dumps({"schema_version":2,"mode":"paper","reference":"USD",
                    "crypto_reference":"USDT","epoch_sha256":epoch,
                    "opening_equity_usd":plan["equity_usd_bid_mark"],
                    "operations":records},ensure_ascii=False,allow_nan=False).encode("utf-8"))
                self.last=rev
            return
        with self.engine._conn() as db:
            rev = tuple(
                db.execute("""SELECT (SELECT max(id) FROM fills),
                       (SELECT max(rowid) FROM market_fills), (SELECT max(rowid) FROM funding)""").fetchone()
            )
        self.btc_reference.poll(rev[1] or 0)
        capture_active = self.btc_reference.error is None and self.btc_reference.last >= (rev[1] or 0)
        rev += (capture_active,)
        if rev != self.last or not self.path.is_file():
            write_export(self.engine, self.path, btc_capture_active=capture_active)
            self.last = rev

    def _sync_or_retry(self):
        try:
            self.sync()
            self.fault = None
        except Exception as exc:
            if self.fault != type(exc):
                LOG.warning(
                    "No se pudo actualizar el archivo de operaciones (%s). Se reintentará.",
                    type(exc).__name__,
                )
            self.fault = type(exc)

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.stop.clear()

        def run():
            while not self.stop.is_set():
                self._sync_or_retry()
                self.stop.wait(self.interval)

        self.thread = threading.Thread(
            target=run, name="qunbit-exportar-operaciones", daemon=True
        )
        self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join()
            self._sync_or_retry()
