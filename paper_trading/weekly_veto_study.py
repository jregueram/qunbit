"""Dos desenlaces contrafactuales sobre el mismo libro fechado. No tiene una política de admisión."""

import json
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from statistics import fmean

from backend.identity import Denied
from backend.verdicts import readonly
from paper_trading.entry_calibration import HORIZON, PairedEntries
from paper_trading.qpu_forward import EXIT_GRACE, positive_size
from paper_trading.v2_market import SCALE, stamp


class WeeklyVetoStudy(PairedEntries):
    table = "weekly_veto_probes"
    index = "weekly_veto"

    def __init__(self, path, wallet):
        super().__init__(path, wallet)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS weekly_veto_screens(
                signal TEXT NOT NULL, market TEXT NOT NULL, observed REAL NOT NULL, reason TEXT NOT NULL,
                PRIMARY KEY(signal,reason)) WITHOUT ROWID""")
            db.execute("""CREATE TABLE IF NOT EXISTS weekly_veto_missing(
                block INTEGER NOT NULL,market TEXT NOT NULL, observed REAL NOT NULL,reason TEXT NOT NULL,
                PRIMARY KEY(block,market,reason)) WITHOUT ROWID""")

    def missing(self, markets, now):
        if not markets:
            return
        block = int(now // HORIZON) * HORIZON
        with closing(sqlite3.connect(self.path, timeout=0.25)) as db, db:
            db.executemany(
                "INSERT OR IGNORE INTO weekly_veto_missing VALUES(?,?,?,?)",
                [(block, k, now, reason) for k, reason in markets],
            )

    def assess(self, db, wallet, terms, key, signal, sample, review, admission, now):
        reason = review["status"]
        if reason == "preseleccion":
            if not admission.get("buys_allowed") or admission.get("unavailable"):
                reason = "admision_independiente_cerrada"
            elif now >= review["study_facts"]["expires_at"]:
                reason = "datos_caducados_antes_de_captura"
            elif not sample.get("audit_depth"):
                reason = "libro_de_entrada_ausente"
            else:
                try:
                    quantity = int(positive_size(review["quantity_before_qpu"]) * SCALE)
                    terms.study_buy(
                        wallet, sample["audit_depth"], sample["book"], quantity, now
                    )
                    self.record(db, wallet, key, signal, sample, review, admission, now)
                    reason = "preseleccion_valorada"
                except Denied as err:
                    reason = "control_independiente: " + err.reason
                except KeyError, ValueError, TypeError, ArithmeticError:
                    reason = "datos_o_profundidad_no_verificables"
        db.execute(
            "INSERT OR IGNORE INTO weekly_veto_screens VALUES(?,?,?,?)",
            (signal, key, now, reason),
        )


def report(path, now):
    out = {
        "corte_utc": stamp(now),
        "estado": "pendiente",
        "observador": "diario_aun_no_creado",
        "horizonte_s": HORIZON,
        "tolerancia_s": EXIT_GRACE,
        "alcance": "Compras de altcoins bloqueadas por el régimen semanal general, antes de QPU. Cada señal es hipotética e independiente del saldo y de la liquidez de otras señales del estudio.",
        "metodo": "Primera propuesta por instrumento y franja UTC de 15 minutos. Se omiten del promedio global las cohortes con ventanas solapadas o con menos de dos instrumentos valorados o menos de dos tercios de cobertura. El veto conserva CHF. La compra paga comisiones y deslizamiento por tramo en ambas direcciones; exige profundidad nativa y FX, mínimos de plaza y un libro nuevo de salida.",
        "candidatas_observadas": 0,
        "compras_comparables": 0,
        "parejas_maduras": 0,
        "descartes": {},
        "franjas_sin_datos_de_senal": [],
        "cohortes": [],
        "mercados": [],
        "ventaja_media_veto_pb": None,
    }
    if not path.is_file():
        return out
    with closing(readonly(path)) as db:
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='weekly_veto_screens'"
        ).fetchone():
            return out
        out["observador"] = "diario_disponible"
        screens = db.execute(
            "SELECT signal,market,reason,observed FROM weekly_veto_screens WHERE observed<=? ORDER BY observed,reason",
            (now,),
        ).fetchall()
        proposals = db.execute(
            "SELECT signal,market,instrument,block,proposed,due,representative,capital,reason,exit_at,pnl,units,facts,exit FROM weekly_veto_probes WHERE proposed<=? ORDER BY proposed,signal",
            (now,),
        ).fetchall()
        missing = db.execute(
            "SELECT block,market,reason FROM weekly_veto_missing WHERE observed<=? ORDER BY block,market,reason",
            (now,),
        ).fetchall()
        out["franjas_sin_datos_de_senal"] = [
            {"franja_utc": stamp(b), "mercado": m, "motivo": r} for b, m, r in missing
        ]
    out["candidatas_observadas"] = len({r["signal"] for r in screens})
    out["compras_comparables"] = sum(r["capital"] is not None for r in proposals)
    chosen = {r["signal"] for r in proposals}
    rejected = {r["signal"]: r for r in screens if r["signal"] not in chosen}
    drops = Counter(r["reason"] for r in rejected.values())
    items = defaultdict(list)
    for r in proposals:
        sold = r["exit_at"] is not None and r["exit_at"] <= now
        reason = r["reason"] if sold or r["capital"] is None else None
        if not reason and not sold:
            reason = (
                "pendiente" if now <= r["due"] + EXIT_GRACE else "libro_salida_ausente"
            )
        pnl = r["pnl"] if sold and not reason else None
        if reason and reason != "pendiente":
            drops[reason] += 1
        score = 10000 * pnl / r["capital"] if pnl is not None and r["capital"] else None
        entry = json.loads(r["facts"])
        item = {
            "mercado": r["market"],
            "instrumento": r["instrument"],
            "entrada_utc": stamp(r["proposed"]),
            "salida_objetivo_utc": stamp(r["due"]),
            "cantidad_unidades_1e8": r["units"],
            "representante": bool(r["representative"]),
            "estado": reason or "emparejada",
            "capital_centimos": r["capital"],
            "compra_menos_efectivo_centimos": pnl,
            "ventaja_veto_centimos": -pnl if pnl is not None else None,
            "ventaja_veto_pb": -score if score is not None else None,
            "tramos_por_lado": entry["legs"],
            "mercado_fuente": entry["source"],
            "regimen": entry.get("weekly"),
            "salida_utc": stamp(r["exit_at"]) if sold else None,
        }
        out["mercados"].append(item)
        if r["representative"]:
            items[r["block"]].append((r, item))
    out["descartes"] = dict(drops)
    out["mercados_descartados"] = [
        {
            "mercado": r["market"],
            "observada_utc": stamp(r["observed"]),
            "motivo": r["reason"],
        }
        for r in rejected.values()
    ]
    out["parejas_maduras"] = sum(r["estado"] == "emparejada" for r in out["mercados"])
    out["pendientes"] = sum(r["estado"] == "pendiente" for r in out["mercados"])
    last_end = 0
    scores = []
    for block, group in sorted(items.items()):
        ready = now >= block + 2 * HORIZON + EXIT_GRACE
        start = min(r["proposed"] for r, _ in group)
        end = max(
            r["exit_at"]
            if r["exit_at"] is not None and r["exit_at"] <= now
            else r["due"] + EXIT_GRACE
            for r, _ in group
        )
        values = [
            x["ventaja_veto_pb"] for _, x in group if x["ventaja_veto_pb"] is not None
        ]
        independent = ready and start >= last_end
        if independent:
            last_end = end
        qualifies = (
            independent and len(values) >= 2 and 3 * len(values) >= 2 * len(group)
        )
        mean = fmean(values) if values else None
        if qualifies:
            scores.append(mean)
        out["cohortes"].append(
            {
                "inicio_utc": stamp(block),
                "madura": ready,
                "sin_solapamiento": independent,
                "incluida": qualifies,
                "instrumentos": len(group),
                "valorados": len(values),
                "ventaja_veto_pb_observada": mean,
            }
        )
    out["ventaja_media_veto_pb"] = fmean(scores) if scores else None
    out["estado"] = "con_cohortes" if scores else "pendiente"
    return out
