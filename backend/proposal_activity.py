"""Public activity fields derived exclusively from a paper proposal's persisted receipt."""
import json
import re


def proposal_from(kind, row):
    if kind == "decisions":
        return json.loads(row["body"])
    if kind in ("wallet", "market") and "receipt" in row.keys() and row["receipt"]:
        return (json.loads(row["receipt"]).get("committee") or {}).get("qwen_final") or {}
    if kind in ("opinions","consensus") and "proposal_body" in row.keys() and row["proposal_body"]:
        return json.loads(row["proposal_body"])
    return {}


def routing_evidence(facts):
    review=facts.get("pretrade_consensus")
    if not isinstance(review,dict):return None
    proof=review.get("routing_evidence")
    if not isinstance(proof,dict) or proof.get("policy")!="hp-specialists-on-demand-v1":
        return None
    def valid_roles(values):
        return sorted({i for i in values if type(i) is int and 1<=i<=40}) if isinstance(values,list) else []
    parts=[]
    seen=set()
    for p in proof.get("participants") or []:
        if not isinstance(p,dict):continue
        model,kind=p.get("model"),p.get("kind")
        if not isinstance(model,str) or not model or kind not in ("reasoning","embedding"):continue
        observations=[{k:o.get(k) for k in ("role","cycle","data_at","finished","summary","effect","fingerprint")}
                      for o in p.get("observations") or [] if isinstance(o,dict)]
        parts.append(dict(model=model,kind=kind,roles=valid_roles(p.get("roles")),origin=p.get("origin"),
                          observations=observations))
        seen.add(model)
    receipt=proof.get("digest")
    if not isinstance(receipt,str) or not re.fullmatch(r"[a-fA-F0-9]{64}",receipt):
        return None
    from agents.opportunity_routing import hash_value
    if receipt!=hash_value({k:v for k,v in proof.items() if k!="digest"}) or proof.get("observed")!=len(seen):
        return None
    return dict(policy=proof["policy"],state=proof.get("state"),requested_roles=valid_roles(proof.get("requested_roles")),
                queued_roles=valid_roles(proof.get("queued_roles")),participants=parts,observed=len(seen),
                roles_verified=proof.get("roles_verified"),digest=receipt,request_id=proof.get("request_id"),
                proposal_hash=proof.get("proposal_hash"),queue_receipt=receipt if proof.get("queued_roles") else None,
                passed_controls=facts.get("action")=="pass")


def review_text(row):
    policy = row["policy"] if "policy" in row.keys() else None
    stage = "previa" if isinstance(policy,str) and policy.startswith("pretrade-") else (
        "de contraste" if isinstance(policy,str) and policy.startswith("shadow") else "registrada")
    seq = row["proposal_seq"] if "proposal_seq" in row.keys() else row["seq"] if "seq" in row.keys() else None
    title = f"Revisión {stage} del HP" + (f" · propuesta {seq}" if seq is not None else "")
    detail = {"running":"El servidor está revisando la propuesta.",
              "expired":"El precio ya había caducado al comenzar la revisión.",
              "interrupted":"La revisión se interrumpió.",
              "failed":"El HP no pudo completar la revisión.",
              "late":"La revisión terminó con el precio ya caducado.",
              "timely":"El precio todavía estaba vigente al terminar la revisión."}.get(row["state"],"Estado pendiente.")
    if row["opinion"] in ("PASS","WAIT"):
        detail += " El HP recomendó " + ("seguir adelante." if row["opinion"]=="PASS" else "esperar.")
    elif row["state"] != "running":
        detail += " No consta un dictamen."
    if stage=="de contraste":
        detail += " Este análisis se registró para comparar resultados."
    elif stage=="previa":
        detail += " Era una comprobación anterior a la posible orden paper."
    return title,detail


def scope_text(proof):
    if not proof["participants"]:
        return ("La operación pasó los controles del motor. En esta propuesta no consta una aportación de un modelo local."
                if proof["passed_controls"] else "En esta propuesta no consta una aportación de un modelo local.")
    models=list(dict.fromkeys(p["model"] for p in proof["participants"]))
    return "Modelos que aportaron evidencia a esta propuesta: "+", ".join(models)+"."
