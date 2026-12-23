"""Read execution evidence for the exact paper proposals shown on one activity page."""

from collections import defaultdict
from contextlib import closing
from decimal import Decimal, InvalidOperation
import json
import math
from pathlib import Path
import re
import sqlite3


def _object(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _epoch(value):
    return type(value) in (int, float) and value >= 0 and math.isfinite(value)


def _grant(body):
    return _object(body.get("pretrade_consensus"))


def _same(request_id, source, recorded):
    left, right = _grant(source), _grant(recorded)
    if left.get("request_id") != request_id or right.get("request_id") != request_id:
        return False
    anchored = False
    for field in ("proposal_hash", "seq"):
        a, b = left.get(field), right.get(field)
        if a is not None and b is not None:
            if type(a) is not type(b) or a != b:
                return False
            if field == "proposal_hash" and isinstance(a, str) and re.fullmatch("[a-fA-F0-9]{64}", a):
                anchored = True
            if field == "seq" and type(a) is int and a > 0:
                anchored = True
    return anchored


def _decision_from_receipt(receipt):
    committee = _object(receipt.get("committee"))
    quantum_committee = _object(_object(receipt.get("quantum")).get("committee"))
    return _object(committee.get("qwen_final") or quantum_committee.get("qwen_final") or receipt.get("qwen_final"))


def _query(path, sql, args, optional_table=None):
    if not args:
        return [], True
    if not path.is_file():
        return [], False
    marks = ",".join("?" for _ in args)
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=.1)) as db:
            if optional_table and not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (optional_table,)).fetchone():
                return [], True
            return db.execute(sql.format(marks=marks), args).fetchall(), True
    except sqlite3.Error:
        # Old stores and transient locks must not turn a missing receipt into a confirmed outcome.
        return [], False


def _core_fill_matches(row, decision):
    _, _, _, side, units, gross, fee, at = row
    evidence = _object(decision.get("evidence"))
    if (decision.get("at") != at or decision.get("side") != side
            or decision.get("action") != "pass" or evidence.get("route") != "core"
            or evidence.get("gross_chf_cents") != gross or evidence.get("fee_chf_cents") != fee):
        return False
    try:
        return Decimal(str(decision["quantity"])) * 100_000_000 == units
    except (KeyError, InvalidOperation, TypeError, ValueError):
        return False


def resolve_page(directory, proposals, now):
    """Return one outcome per (request ID, decoded original grant) pair in input order.

    Only the display page is passed. IDs may repeat for different proposals. Review
    records and extended execution receipts need a common sequence or proposal hash.
    Core fills carry no grant, so use the commit-time journal and underlying fill.
    """
    directory = Path(directory)
    ledger = directory / "paper_v2.sqlite3"
    journal = directory / "qwen-final.sqlite3"
    attempts = directory / "universe-strategy.sqlite3"
    proposals = list(proposals)
    market_ids, core_keys = set(), {}
    for request_id, source in proposals:
        if not isinstance(request_id, str) or not isinstance(source, dict):
            continue
        match = re.fullmatch(r"core/([^/]+)/([0-9]{1,18})/(buy|sell)(?:/proposal)?", request_id)
        if match:
            asset, cycle, side = match.groups()
            core_keys[request_id] = asset, int(cycle), side
        elif request_id and _object(source.get("evidence")).get("route") != "core":
            market_ids.add(request_id)
    committed, rejected, core_fills = defaultdict(list), defaultdict(list), defaultdict(list)
    market_ids = sorted(market_ids)
    market_rows, market_ok = _query(ledger, """SELECT request_id,rowid,at,receipt FROM market_fills
            WHERE origin='automatic' AND request_id IN ({marks})""", market_ids)
    for key, ident, timestamp, blob in market_rows:
        receipt = _object(blob)
        committed[key].append((_decision_from_receipt(receipt), "market-" + str(ident), timestamp))
    attempt_rows, attempts_ok = _query(attempts, """SELECT id,receipt FROM attempts
            WHERE status='rejected' AND id IN ({marks})""", market_ids)
    for key, blob in attempt_rows:
        receipt = _object(blob)
        failure = _object(receipt.get("execution_rejection"))
        reason = failure.get("reason")
        if isinstance(reason, str) and reason.strip():
            rejected[key].append((_decision_from_receipt(receipt), reason.strip()[:500], failure.get("at")))
    historic = {}
    history_rows, history_ok = _query(attempts, """SELECT request_id,seq,proposal_hash,at,state,reason FROM opportunity_outcomes
            WHERE request_id IN ({marks})""", market_ids, optional_table="opportunity_outcomes")
    for key, seq, digest, stamp, state, reason in history_rows:
        if state in ("rejected","requote","retryable","superseded","expired") and isinstance(reason,str):
            historic[key,seq,digest] = dict(state=state,reason=reason[:500],at=stamp if _epoch(stamp) else None)
    final_ids = sorted({f"core/{a}/{c}/{s}" for a, c, s in core_keys.values()})
    core_rows, core_ok = _query(ledger, """SELECT rowid,asset,cycle,side,units,gross,fee,at FROM fills
            WHERE cycle IN ({marks})""", sorted({c for _, c, _ in core_keys.values()}))
    for row in core_rows:
        ident, asset, cycle, side = row[:4]
        core_fills[f"core/{asset}/{cycle}/{side}"].append(row)
    journal_ok = True
    if core_fills:
        journal_rows, journal_ok = _query(journal, """SELECT id,body FROM decision_history
                WHERE id IN ({marks})""", final_ids)
        for final_id, blob in journal_rows:
            final = _object(blob)
            original_id = _grant(final).get("request_id")
            if not isinstance(original_id, str) or original_id not in core_keys:
                continue
            for row in core_fills[final_id]:
                if _core_fill_matches(row, final):
                    committed[original_id].append((final, "wallet-" + str(row[0]), row[-1]))
    results = []
    for key, raw in proposals:
        source = _object(raw)
        proof = _grant(source)
        key = key if isinstance(key, str) else ""
        fills = {(ident, at if _epoch(at) else None) for final, ident, at in committed[key]
                 if _same(key, source, final)}
        failures = [(reason, at) for final, reason, at in rejected[key] if _same(key, source, final)]
        identity = (key,proof.get("seq"),proof.get("proposal_hash"))
        historical = historic.get(identity) if type(identity[1]) is int and isinstance(identity[2],str) else None
        if len(fills) == 1:
            ident, at = fills.pop()
            result = dict(state="filled", receipt_id=ident, at=at)
        elif len(fills) > 1:
            result = dict(state="unknown")
        elif historical and market_ok and historical["state"]!="expired":
            result = historical
        elif failures and market_ok:
            reason, at = failures[0]
            result = dict(state="rejected", reason=reason, at=at if _epoch(at) else None)
        elif (historical and historical["state"]=="expired" and market_ok and attempts_ok
              and history_ok and _epoch(proof.get("expires")) and _epoch(now)
              and proof["expires"]<=now and _epoch(historical.get("at"))
              and proof["expires"]<=historical["at"]<=now):
            result = dict(historical,at=proof["expires"],observed_at=historical["at"])
        elif ((core_ok and journal_ok) if key in core_keys else (market_ok and attempts_ok and history_ok)) and (
                _epoch(proof.get("expires")) and _epoch(now) and proof["expires"] <= now):
            result = dict(state="expired", at=proof["expires"])
        else:
            result = dict(state="unknown")
        results.append(result)
    return results


def detail(outcome):
    state = outcome["state"]
    if state == "filled":
        return "La cartera paper registró la operación."
    if state == "rejected":
        return "El motor rechazó la ejecución. " + outcome["reason"]
    descriptions = {"requote":"El motor pidió una nueva cotización.", "retryable":"La revisión quedó disponible para reintento.",
                    "superseded":"Una revisión posterior sustituyó esta propuesta."}
    if state in descriptions:
        return (descriptions[state] + " " + outcome.get("reason","")).strip()
    if state == "expired":
        return "Venció la autorización. No consta una ejecución vinculada a esta propuesta."
    return "Sin desenlace confirmado en la consulta."



def amend_page(directory, page, sources, now):
    """Bind the exact decoded source already read by the native page to the recorded outcome."""
    selected = []
    targets = [(item,*sources[item["id"]]) for item in page["items"] if item["id"] in sources]
    pending_keys = sorted({key for _,key,s,_ in targets if key and s.get("action")=="pending"})
    finals = defaultdict(list)
    for key,blob in _query(Path(directory)/"qwen-final.sqlite3",
                           "SELECT id,body FROM decision_history WHERE id IN ({marks})",pending_keys)[0]:
        final = _object(blob)
        if final.get("action") in ("pass","wait") and _grant(final).get("request_id") == key:
            finals[key].append(final)
    for item,key,source,seq in targets:
        if source.get("action")=="pending":
            item["headline"] = item["headline"].replace("El HP está revisando una posible ","Propuesta de ",1)
            digest = _object(source.get("pretrade_required")).get("digest")
            matches = [f for f in finals[key] if f.get("at")==source.get("at") and _grant(f).get("seq")==seq
                       and (not digest or _grant(f).get("proposal_hash")==digest)]
            if len(matches)!=1:
                item["execution_outcome"] = {"state":"unknown","request_id":key}
                item["summary"] = "Propuesta registrada. Sin resolución confirmada en la consulta."
                from backend.qwen_history import pretrade_detail
                prior=pretrade_detail(source) if source.get("pretrade_required") else ""
                item["detail"] = (prior+" "+item["summary"]).strip()
                continue
            source = matches[0]
            from backend.proposal_activity import routing_evidence
            routed = routing_evidence(source)
            if routed:
                item["routing_evidence"] = routed
        if source.get("action")=="wait":
            reason = str(source.get("reason") or "La revisión quedó en espera.")
            item["execution_outcome"] = {"state":"review_wait","request_id":key,"reason":reason}
            if item["kind"]=="decisions":
                item["summary"] = "La revisión quedó en espera. " + reason if reason != "La revisión quedó en espera." else reason
            elif reason not in item["summary"]:
                item["summary"] += " " + reason
            continue
        selected.append((item,key,source))
    outcomes = resolve_page(directory, [(key, source) for _, key, source in selected], now)
    for (item, key, source), outcome in zip(selected, outcomes):
        message = detail(outcome)
        item["execution_outcome"] = dict(outcome, request_id=key)
        if item["kind"] == "decisions":
            item["summary"] = message
            side = {"buy":"compra", "sell":"venta"}.get(source.get("side"),"operación")
            market = source.get("market")
            if isinstance(market,str) and market:
                from backend.qwen_activity import display_market
                place = display_market(market)
                endings = {"filled":"se ejecutó en la cartera simulada",
                           "rejected":"quedó sin ejecutar", "expired":"caducó",
                           "requote":"necesita una nueva cotización",
                           "retryable":"queda disponible para reintento",
                           "superseded":"fue sustituida por otra propuesta"}
                ending = endings.get(outcome["state"])
                if ending:
                    item["headline"] = f"La propuesta de {side} de {place} {ending}"
            proof = _grant(source)
            routing = item.get("routing_evidence") or {}
            if proof.get("policy") == "hp-specialists-on-demand-v1" or routing.get("policy") == "hp-specialists-on-demand-v1":
                models = []
                for part in routing.get("participants") or []:
                    if (part.get("kind") == "reasoning" and part.get("observations")
                            and part.get("model") and part["model"] not in models):
                        models.append(part["model"])
                intro = "El HP autorizó la propuesta con los controles del motor."
                if len(models) == 1:
                    intro += " " + models[0] + " aportó evidencia."
                elif models:
                    intro += " " + ", ".join(models) + " aportaron evidencia."
                physical = [p.get("provider") for p in source.get("physical") or [] if isinstance(p,dict) and isinstance(p.get("provider"),str)]
                if physical:
                    intro += " Aportaron datos físicos " + ", ".join(dict.fromkeys(physical)) + "."
                item["detail"] = intro + " " + message
            else:
                votes = proof.get("votes") or []
                if not any(isinstance(v,dict) and v.get("opinion") in ("PASS","WAIT") for v in votes):
                    item["detail"] = item["detail"].replace(
                        "Tras revisar los votos, el HP autorizó la propuesta.",
                        "El HP registró la autorización de la propuesta.")
                item["detail"] += " " + message
        else:
            # A retrospective model opinion remains a review, even if the proposal was filled.
            item["summary"] += " " + message
            item["detail"] += " " + message
    return page
