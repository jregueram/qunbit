"""Verify the eight-target circuit on IBM Open once, independently of the paper ledger."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import time

from agents.quantum_allocation import allocation
from backend.markets import MarketUniverse
from engines.quantum.decision_quality import evaluate_readout
from engines.quantum.ibm_provider import IBMOpen, MAX_SECONDS, SHOTS
from engines.quantum.physical import digest, bar_hash
from paper_trading.universe_strategy import ENDPOINTS, candles
from paper_trading.v2_market import stamp


def frozen_inputs(directory):
    observed = time.time()
    universe = MarketUniverse(directory)
    sample = []
    venues = set()
    candidates = universe.shortlist(observed, limit=50)
    for r in candidates:
        if r["venue"] in ENDPOINTS and r["venue"] not in venues:
            sample.append(r)
            venues.add(r["venue"])
    # These are verification instruments even when the broad screen has no candidate.
    for venue, market, base, quote in (
        ("gate", "DOGE_USDT", "DOGE", "USDT"),
        ("mexc", "SOLUSDT", "SOL", "USDT"),
        ("kraken", "XDGUSD", "DOGE", "USD"),
    ):
        if venue not in venues:
            sample.append(
                dict(
                    venue=venue,
                    market_id=market,
                    market_key=venue + ":" + market,
                    base=base,
                    quote=quote,
                    status="muestra_de_validación",
                )
            )

    def observe(row):
        try:
            series = candles(row)[-32:]
            if len(series) != 32:
                return None
            return dict(
                market_key=row["market_key"],
                venue=row["venue"],
                market_id=row["market_id"],
                source=ENDPOINTS[row["venue"]],
                quote=row["quote"],
                selection=row.get("status"),
                screen_score_bps=row.get("score_bps"),
                screen_source_at=row.get("source_at"),
                bars=series,
            )
        except ValueError, OSError, KeyError, IndexError:
            return None

    with ThreadPoolExecutor(max_workers=3) as pool:
        rows = [r for r in pool.map(observe, sample) if r]
    asof = stamp(time.time())
    prices = {r["market_key"]: r["bars"] for r in rows}
    sources = {
        r["market_key"]: r["source"] + " · validación beta de circuito" for r in rows
    }
    _, metrics = allocation(
        dict(
            asof=asof,
            bars=prices,
            source="Validación beta independiente",
            sources=sources,
        )
    )
    op = metrics["allocation"]
    specs = {}
    for k, r in op["assets"].items():
        if not r.get("probabilities"):
            continue
        specs[k] = {
            f: r[f]
            for f in ("energies", "gamma", "beta", "probabilities", "last_close_utc")
        }
        specs[k].update(
            hash=bar_hash(k, sources[k], prices[k]),
            model_version=2,
            model_name=op["model_name"],
            targets_pct=op["targets_pct"],
        )
    if not specs:
        raise ValueError("Sin cierres vigentes y consecutivos para el ensayo.")
    return dict(
        captured_at=asof,
        markets=[r for r in rows if r["market_key"] in specs],
        specs=specs,
    )


def recorded_market_inputs(directory, specs, cutoff):
    """Reconstruct the exact venue, price and first-known time from the public candle log."""
    meta = MarketUniverse(directory)
    result = []
    store = directory / "universe-strategy.sqlite3"
    if not store.is_file():
        return result
    with closing(
        sqlite3.connect(store.resolve().as_uri() + "?mode=ro", uri=True)
    ) as db:
        for key, spec in specs.items():
            row = meta.lookup(key, cutoff)
            if not row or row["venue"] not in ENDPOINTS:
                continue
            last = datetime.fromisoformat(spec["last_close_utc"]).timestamp()
            bars = db.execute(
                "SELECT close_at,close_price,known FROM bars WHERE market=? AND close_at<=? AND known<=? ORDER BY close_at DESC LIMIT 32",
                (key, last, cutoff),
            ).fetchall()[::-1]
            source = (
                f"{row['venue']} · {row['market_id']} · cierres 5 min en {row['quote']}"
            )
            if bar_hash(key, source, bars) != spec["hash"]:
                raise ValueError(f"El archivo público no reproduce la huella de {key}")
            result.append(
                dict(
                    market_key=key,
                    venue=row["venue"],
                    market_id=row["market_id"],
                    quote=row["quote"],
                    source=ENDPOINTS[row["venue"]],
                    history_source=source,
                    bars=bars,
                    input_hash=spec["hash"],
                    exact_hash_verified=True,
                )
            )
    return result


def verify(directory, output):
    state_file = directory / "qpu-beta-verification-inputs.json"
    saved = json.loads(state_file.read_text()) if state_file.exists() else None
    db_path = directory / "qpu-evidence.sqlite3"
    if not db_path.is_file():
        raise RuntimeError("Hace falta un diario QPU inicializado por el servicio.")
    provider = IBMOpen()
    remaining = provider.remaining()
    with closing(sqlite3.connect(db_path, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        previous = (
            json.loads(output.read_text(encoding="utf-8")) if output.exists() else {}
        )
        v2 = db.execute(
            "SELECT * FROM jobs WHERE job_id=?", (previous.get("job_id"),)
        ).fetchone()
        v2 = v2 or next(
            (
                r
                for r in db.execute("SELECT * FROM jobs ORDER BY created DESC")
                if any(
                    spec.get("model_version") == 2
                    for spec in json.loads(r["specs"]).values()
                )
            ),
            None,
        )
        fresh = False
        if v2 is None:
            if remaining < MAX_SECONDS:
                raise RuntimeError(
                    "Saldo Open insuficiente para el límite temporal autorizado."
                )
            if not saved:
                saved = frozen_inputs(directory)
                state_file.write_text(json.dumps(saved), encoding="utf-8")
            specs = saved["specs"]
            key = digest(dict(purpose="beta_hardware_validation", specs=specs))
            created = time.time()
            expires = (
                min(
                    datetime.fromisoformat(r["last_close_utc"]).timestamp()
                    for r in specs.values()
                )
                + 330
            )
            if created >= expires:
                raise RuntimeError(
                    "Las entradas de verificación vencieron antes del envío."
                )
            # The normal scheduler sees the reservation and reconciles ambiguous responses via the same tag.
            with db:
                fresh = bool(
                    db.execute(
                        "INSERT OR IGNORE INTO jobs(input_hash,created,expires,status,specs) VALUES(?,?,?,'submitting',?)",
                        (key, created, expires, json.dumps(specs)),
                    ).rowcount
                )
        else:
            key = v2["input_hash"]
            specs = json.loads(v2["specs"])
        tag = "qunbit-" + key[:40]
        if fresh:
            job_id, backend = provider.submit(tag, [specs[k] for k in sorted(specs)])
            with db:
                db.execute(
                    "UPDATE jobs SET status='pending',job_id=?,backend=? WHERE input_hash=?",
                    (job_id, backend, key),
                )
        else:
            current = db.execute(
                "SELECT job_id,backend FROM jobs WHERE input_hash=?", (key,)
            ).fetchone()
            known = tuple(current) if current and current[0] else provider.find(tag)
            if not known:
                raise RuntimeError(
                    "Reserva existente sin identificador confirmado. Se conserva para reconciliación."
                )
            job_id, backend = known
        print("IBM Open", backend, job_id, "saldo anterior", remaining, flush=True)
        for _ in range(150):
            status, counts, *details = provider.poll(job_id, backend, tag)
            if status == "completed":
                break
            if status != "pending":
                raise RuntimeError("IBM terminó la validación con estado " + status)
            time.sleep(4)
        else:
            raise RuntimeError(
                "Trabajo todavía en cola; volver a consultar el mismo identificador."
            )
        if len(specs) != len(counts):
            raise ValueError("Número de circuitos inconsistente")
        known_at = time.time()
        by_key = dict(zip(sorted(specs), counts, strict=True))
        quality = {
            k: evaluate_readout(
                s["energies"],
                s["probabilities"],
                by_key[k],
                SHOTS,
                batch_assets=len(specs),
                targets=s["targets_pct"],
            )
            for k, s in specs.items()
        }
        if any(q["reason"] == "invalid_readout" for q in quality.values()):
            raise ValueError("IBM devolvió un histograma inválido.")
        job = db.execute(
            "SELECT created,expires,completed FROM jobs WHERE input_hash=?", (key,)
        ).fetchone()
        finished, used = details
        new = bool(
            saved
            and key
            == digest(dict(purpose="beta_hardware_validation", specs=saved["specs"]))
        )
        # A re-read must never alter a strategy job. Use its original first-known time.
        original_reception = job["completed"]
        if new and original_reception is None:
            with db:
                db.execute(
                    "UPDATE jobs SET status=?,completed=?,counts=?,provider_finished=?,used_seconds=? WHERE input_hash=? AND completed IS NULL",
                    (
                        "completed" if known_at < job["expires"] else "expired",
                        known_at,
                        json.dumps(by_key),
                        finished,
                        used,
                        key,
                    ),
                )
            original_reception = known_at
        ledger = (directory / "paper_v2.sqlite3").resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(ledger, uri=True)) as portfolio:
            orders = portfolio.execute(
                "SELECT count(*) FROM market_fills WHERE json_extract(receipt,'$.quantum.job_id')=?",
                (job_id,),
            ).fetchone()[0]
            core = portfolio.execute(
                """SELECT count(*) FROM fills f JOIN advice_used u ON u.cycle=f.cycle JOIN quantum_reports q
                ON q.signal_cycle=u.quantum_cycle WHERE json_extract(q.payload,'$.hardware.job_id')=?
                AND json_extract(q.payload,'$.assets.'||f.asset||'.exposure_source')='qpu'""",
                (job_id,),
            ).fetchone()[0]
        report = dict(
            provider="IBM Quantum",
            plan="Open",
            backend=backend,
            simulator=False,
            provider_status="DONE",
            purpose="validación independiente del circuito"
            if new
            else "procesamiento del motor",
            job_id=job_id,
            job_url="https://quantum.cloud.ibm.com/jobs/" + job_id,
            model_version=2,
            qubits=3,
            targets_pct=next(iter(specs.values()))["targets_pct"],
            shots_per_asset=SHOTS,
            created_utc=stamp(job["created"]),
            provider_finished_utc=finished,
            received_utc=stamp(original_reception) if original_reception else None,
            verification_utc=stamp(known_at),
            expires_utc=stamp(job["expires"]),
            charged_seconds=used,
            open_remaining_before_check_s=remaining,
            open_remaining_after_check_s=provider.remaining(),
            input_sha256=key,
            counts=by_key,
            quality=quality,
            inputs=specs,
            public_inputs=saved["markets"]
            if new
            else recorded_market_inputs(directory, specs, job["created"]),
            generated_order=bool(core + orders),
            confirmed_paper_fills=core + orders,
        )
        output.write_text(
            json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        print(
            "Resultado",
            [(k, q["reason"]) for k, q in quality.items()],
            "segundos",
            used,
            flush=True,
        )


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--directory", type=Path, required=True)
    cli.add_argument("--output", type=Path, required=True)
    args = cli.parse_args()
    verify(args.directory, args.output)
