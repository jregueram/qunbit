"""Compact private publication from a fixed morning-monitor sample; HTTP never replays the ledger."""

import json
import os
import sqlite3
import tempfile
import threading
from contextlib import closing
from pathlib import Path

from backend.verdicts import readonly
from paper_trading.fee_sensitivity import fee_scenario
from paper_trading.v2_market import stamp

FILE = "rendimiento-titular.json"
MAX_BYTES = 16384
MAX_AGE = 135
PAIR_AGE = 360


def fee_evidence(db, a, b, net):
    total = sum(b[k] - a[k] for k in ("core_n", "extended_n"))
    charged = sum(b[k] - a[k] for k in ("core_fees", "extended_fees"))
    covered = inferred = observed = scenario = 0
    core = db.execute(
        """SELECT f.asset,c.source,f.gross,f.fee FROM fills f JOIN cycles c ON c.id=f.cycle WHERE f.id>? AND f.id<=?""",
        (a["core"], b["core"]),
    )
    external = db.execute(
        "SELECT receipt,gross,fee FROM market_fills WHERE rowid>? AND rowid<=?",
        (a["extended"], b["extended"]),
    )

    def receipts():
        for asset, source, gross, fee in core:
            yield {"asset": asset, "source": source}, gross, fee
        for raw, gross, fee in external:
            try:
                item = json.loads(raw)
            except TypeError, ValueError:
                item = {}
            yield item, gross, fee

    for r, gross, fee in receipts():
        try:
            result = fee_scenario(r, gross) if isinstance(r, dict) else None
        except ValueError, TypeError, KeyError, ArithmeticError:
            result = None
        if result is not None:
            covered += 1
            inferred += int(result["origin"] == "reconstructed_scenario")
            observed += fee
            scenario += result["fee_cents"]
    matched = total > 0 and covered == total and observed == charged
    return {
        "total": total,
        "covered": covered,
        "reconstructed": inferred,
        "booked_cents": charged,
        "scenario_fee_cents": scenario if matched else None,
        "scenario_pnl_cents": net + charged - scenario
        if matched and net is not None
        else None,
    }


def aggregate_liquidity(data, at):
    if not isinstance(data, dict):
        return None
    result = {"at": stamp(at), "asof_epoch": at}
    for role, name in (("operada", "owner"), ("conservada", "frozen")):
        details = data.get(role)
        if not isinstance(details, dict):
            return None
        short = details.get("patas_insuficientes")
        gross = details.get("cobertura_conjunta_en_punta")
        net = details.get("neto_paper_chf_centimos")
        # Older owner snapshots measured public size without accounting for prior paper fills.
        unserved = details.get("patas_no_cubiertas_tras_diario")
        depth_verified = name == "frozen" or (type(unserved) is int and unserved == 0)
        if type(short) is not int or short < 0 or type(gross) is not bool:
            return None
        result[name] = {
            "volume": "insufficient"
            if short
            else "sufficient"
            if gross
            else "unverified",
            "short_legs": short,
            "net_cash_cents": net
            if depth_verified and details.get("completa_con_costes_y_lotes") is True and type(net) is int
            else None,
        }
    return result


def paired(directory, versions, end):
    from scripts.frozen_portfolio import NAME

    ref = next((json.loads(body) for name, body in versions if name == NAME), None)
    if not ref or ref["at"] > end:
        return None
    summary = {"start": stamp(ref["at"]), "latest": None, "complete": None}
    path = directory / "comparacion-inventario" / "observacion.sqlite3"
    if not path.is_file():
        return summary
    with closing(readonly(path)) as db:
        baseline = db.execute("SELECT body FROM baseline WHERE id=1").fetchone()
        stored = json.loads(baseline[0])["revision"] if baseline else {}
        if any(
            stored.get(k) != ref[k]
            for k in ("owner", "at", "core", "extended", "equity", "capital")
        ):
            return summary
        union = """SELECT at,complete,body FROM (SELECT at,complete,body FROM samples WHERE at BETWEEN ? AND ?
                         UNION ALL SELECT at,complete,body FROM archive WHERE at BETWEEN ? AND ?)"""
        bounds = (ref["at"], end) * 2
        for tag, extra in (("latest", ""), ("complete", "WHERE complete=1")):
            row = db.execute(
                union + extra + " ORDER BY at DESC LIMIT 1", bounds
            ).fetchone()
            if not row:
                continue
            at, flag, raw = row
            data = json.loads(raw)
            priced, needed = (
                data.get("activos_valorados"),
                data.get("activos_necesarios"),
            )
            measured = (
                type(priced) is int and type(needed) is int and 0 <= priced <= needed
            )
            observation = {
                "at": stamp(at),
                "asof_epoch": at,
                "covered": priced if measured else None,
                "total": needed if measured else None,
                "full": bool(flag and measured and priced == needed),
            }
            if tag == "complete":
                if not observation["full"]:
                    continue
                result = data["resultado"]
                numbers = {
                    k: result[src]
                    for k, src in (
                        ("owner_cents", "pl_real_paper_centimos"),
                        ("frozen_cents", "pl_inventario_fijo_centimos"),
                        ("cash_cents", "pl_efectivo_centimos"),
                        ("excess_cents", "diferencia_real_menos_conservar_centimos"),
                    )
                }
                if (
                    not all(type(v) is int for v in numbers.values())
                    or numbers["excess_cents"]
                    != numbers["owner_cents"] - numbers["frozen_cents"]
                ):
                    continue
                observation.update(numbers)
            summary[tag] = observation
        observed = db.execute(
            "SELECT at, body FROM samples WHERE at BETWEEN ? AND ? ORDER BY at DESC LIMIT 1",
            bounds[:2],
        ).fetchone()
        if observed:
            summary["liquidity"] = aggregate_liquidity(
                json.loads(observed[1]).get("liquidacion_en_punta"), observed[0]
            )
    return summary


def build(directory, samples, versions, incident):
    _, a = samples[0]
    slot, b = samples[-1]
    flows = b["capital"] - a["capital"]
    net = (
        b["equity"] - a["equity"] - flows
        if not (a["missing"] or b["missing"])
        else None
    )
    fresh = lambda s: (
        not s["missing"] and not s["stale"] and 0 <= s["at"] - s["cycle_at"] <= 120
    )
    evidence = {
        "start": stamp(a["at"]),
        "end": stamp(b["at"]),
        "owner_pnl_cents": net,
        "cash_pnl_cents": 0,
        "inherited_pnl_cents": a["equity"] - a["capital"] if not a["missing"] else None,
        "contributions_cents": flows,
        "samples": len(samples),
        "expected_samples": slot + 1,
        "fresh_samples": sum(fresh(s) for _, s in samples),
        "duration_seconds": int(b["at"] - a["at"]),
        "old_marks": b["stale"],
        "missing_marks": b["missing"],
        "start_old_marks": a["stale"],
        "start_missing_marks": a["missing"],
        "source_state": "complete"
        if fresh(a) and fresh(b)
        else "missing"
        if net is None
        else "stale",
    }
    fees = comparison = None
    try:
        with closing(readonly(directory / "paper_v2.sqlite3")) as db:
            fees = fee_evidence(db, a, b, net)
    except sqlite3.Error, OSError, TypeError, ValueError, KeyError:
        pass
    try:
        comparison = paired(directory, versions, b["at"])
    except sqlite3.Error, OSError, TypeError, ValueError, KeyError, IndexError:
        pass
    return {
        "version": 1,
        "asof_epoch": b["at"],
        "incident": bool(incident),
        "interval": evidence,
        "fees": fees,
        "pair": comparison,
    }


def publish(directory, samples, versions, incident, *, folder=None):
    base = directory / "morning-monitor"
    folder = base if folder is None else folder
    if folder != base and (folder.parent != base / "cohorts" or folder.name != samples[0][1]["owner"][:16]):
        raise ValueError("La publicacion corresponde a otra cohorte")
    value = build(directory, samples, versions, incident)
    with tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        dir=folder,
        prefix=".rendimiento-",
        suffix=".tmp",
        delete=False,
    ) as handle:
        temp = Path(handle.name)
        try:
            json.dump(
                value, handle, ensure_ascii=True, allow_nan=False, separators=(",", ":")
            )
        except Exception:
            handle.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp, folder / FILE)
        if (base / "cohorts").is_dir():
            pointer = base / "active-cohort.txt"
            name = "legacy" if folder == base else folder.name
            if not pointer.exists() or pointer.read_text(encoding="ascii").strip() != name:
                with tempfile.NamedTemporaryFile("w", encoding="ascii", dir=base, delete=False) as handle:
                    handle.write(name)
                    marker = Path(handle.name)
                try:
                    os.replace(marker, pointer)
                finally:
                    marker.unlink(missing_ok=True)
    finally:
        temp.unlink(missing_ok=True)


class PrivatePerformance:
    def __init__(self, directory, clock):
        self.path = Path(directory) / "morning-monitor" / FILE
        self.clock = clock
        self.lock = threading.Lock()
        self.key = self.value = None

    def get(self):
        try:
            with self.lock:
                path = self.path
                if (path.parent / "cohorts").is_dir():
                    name = (path.parent / "active-cohort.txt").read_text(encoding="ascii").strip()
                    if name != "legacy":
                        if len(name) != 16 or any(c not in "0123456789abcdef" for c in name):
                            return {"status": "unavailable"}
                        path = path.parent / "cohorts" / name / FILE
                st = path.stat()
                key = path, st.st_ino, st.st_mtime_ns, st.st_size
                if not 0 < st.st_size <= MAX_BYTES:
                    return {"status": "unavailable"}
                if self.key != key:
                    with path.open("rb") as file:
                        raw = file.read(MAX_BYTES + 1)
                    if len(raw) > MAX_BYTES:
                        return {"status": "unavailable"}
                    data = json.loads(raw)
                    if data.get("version") != 1 or not isinstance(
                        data.get("interval"), dict
                    ):
                        return {"status": "unavailable"}
                    self.value = data
                    self.key = key
                data = self.value
            now = self.clock()
            age = now - data["asof_epoch"]
            if not age >= 0:
                return {"status": "unavailable"}
            pair = data.get("pair") or {}
            recent = pair.get("latest")
            return {
                **data,
                "status": "stale" if age > MAX_AGE or data["incident"] else "available",
                "pair_stale": bool(recent and now - recent["asof_epoch"] > PAIR_AGE),
            }
        except FileNotFoundError:
            return {"status": "missing"}
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            ArithmeticError,
        ):
            return {"status": "unavailable"}
