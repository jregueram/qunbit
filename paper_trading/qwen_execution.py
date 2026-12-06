"""Bind both paper ledger paths to their exact native decision and optional specialist evidence."""
import json
import sqlite3
from contextlib import closing
from decimal import Decimal as D

from backend import qwen_peer


def grant_coverage(decision, market, side, quantity, gross, fee, now):
    """Explain the exact authorized terms at commit time, using CHF cents."""
    from agents.opportunity_routing import POLICY
    if not isinstance(decision, dict):
        return "invalid", "Falta la autorización del motor."
    proof = decision.get("pretrade_consensus")
    evidence = decision.get("evidence")
    if (not isinstance(proof, dict) or not isinstance(evidence, dict)
            or proof.get("policy") != POLICY or proof.get("status") != "timely"
            or proof.get("hp_opinion") != "PASS" or decision.get("action") != "pass"):
        return "invalid", "El motor necesita una autorización válida para ejecutar esta orden."
    if decision.get("market") != market or decision.get("side") != side or side not in ("buy", "sell"):
        return "invalid", "La autorización corresponde a otro mercado o a otro sentido de la operación."
    try:
        if not proof["finished"] <= now < proof["expires"]:
            if now >= proof["expires"]:
                return "expired", "La autorización del HP venció antes de registrar la operación."
            return "invalid", "La autorización todavía no era válida al comprobar la orden."
        requested, actual = (D(str(value)) for value in (decision["quantity"], quantity))
        if evidence.get("route") == "core":
            gross_limit, fee_limit = (D(str(evidence[key])) for key in ("gross_chf_cents", "fee_chf_cents"))
        elif evidence.get("route") == "extended":
            gross_limit, fee_limit = (D(str(evidence[key])) * 100 for key in ("gross_chf", "fee_chf"))
        else:
            return "invalid", "La ruta de la autorización no coincide con una ruta de cartera."
        gross, fee = D(str(gross)), D(str(fee))
        if (not all(n.is_finite() for n in (requested,actual,gross_limit,fee_limit,gross,fee))
                or min(requested,actual,gross_limit,gross) <= 0 or min(fee_limit,fee) < 0):
            return "invalid", "Faltan importes o unidades válidos para comparar la orden con su autorización."
        if requested != actual:
            return "invalid", "La cantidad de la orden ya no coincide con la cantidad autorizada."
        if fee > fee_limit:
            return "quote_changed", (f"La comisión pasó a {fee/100:.2f} CHF. "
                                     f"El máximo autorizado era {fee_limit/100:.2f} CHF.")
        if side == "buy" and gross+fee > gross_limit+fee_limit:
            return "quote_changed", (f"Comprar habría costado {(gross+fee)/100:.2f} CHF con comisión. "
                                     f"El máximo autorizado era {(gross_limit+fee_limit)/100:.2f} CHF.")
        if side == "sell" and gross-fee < gross_limit-fee_limit:
            return "quote_changed", (f"La venta habría dejado {(gross-fee)/100:.2f} CHF tras la comisión. "
                                     f"El mínimo autorizado era {(gross_limit-fee_limit)/100:.2f} CHF.")
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return "invalid", "La autorización no contiene fechas, unidades e importes válidos."
    return "valid", None


def current(decision, market, side, quantity, gross, fee, now):
    return grant_coverage(decision, market, side, quantity, gross, fee, now)[0] == "valid"


def journal_matches(directory, request_id, decision, *, report_read_errors=False):
    """Match the current grant, its immutable proposal and its specialist routing receipt."""
    from agents import opportunity_routing
    if not isinstance(decision, dict):
        return False
    proof = decision.get("pretrade_consensus") or {}
    if (not isinstance(proof,dict) or proof.get("policy")!=opportunity_routing.POLICY
            or proof.get("request_id")!=request_id or type(proof.get("seq")) is not int
            or decision.get("action")!="pass" or decision.get("authority")!="native_paper_routing"):
        return False
    path = (directory/"qwen-final.sqlite3").resolve().as_uri()+"?mode=ro"
    try:
        with closing(sqlite3.connect(path,uri=True,timeout=.5)) as db:
            db.execute("BEGIN")
            row = db.execute("SELECT body FROM decisions WHERE id=?", (request_id,)).fetchone()
            if not row or json.loads(row[0])!=decision:
                return False
            seed = db.execute("SELECT body FROM decision_history WHERE rowid=? AND id=?",(proof["seq"],request_id)).fetchone()
            if not seed:
                return False
            original=json.loads(seed[0])
            required=original.pop("pretrade_required",{})
            if (original.get("action")!="pending" or required.get("compute_policy")!=opportunity_routing.POLICY
                    or required.get("digest")!=proof.get("proposal_hash")):
                return False
            original["action"]="pass"
            if qwen_peer.proposal_hash(request_id,original)!=proof.get("proposal_hash"):
                return False
            fixed={k:v for k,v in original.items() if k not in ("authority","reason")}
            final={k:v for k,v in decision.items() if k not in ("authority","reason","pretrade_consensus")}
            if final!=fixed or qwen_peer.expiry(original)!=proof.get("expires"):
                return False
            return opportunity_routing.matches(directory,request_id,proof)
    except (sqlite3.Error, OSError):
        if report_read_errors:
            raise
        return False
    except (ValueError,TypeError,KeyError,AttributeError):
        return False
