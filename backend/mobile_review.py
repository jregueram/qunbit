"""Bound the economic evidence sent to the 2,048-token mobile review model."""
import json
import math
from hashlib import sha256

# Byte-level BPE can emit one token per byte. The Java chat wrapper, BOS and
# eight verdict tokens still fit in context even at this conservative bound.
MAX_PROMPT_BYTES = 1450
INTRO = "Propuesta paper. PASS, WAIT o ABSTAIN si falta evidencia. "


def compact(obj):
    return json.dumps(obj,ensure_ascii=True,sort_keys=True,separators=(",",":"),allow_nan=False)


def role_summary(rows):
    if not isinstance(rows,list):
        return None
    applied = [r for r in rows if isinstance(r,dict) and r.get("applied") is True]
    effects = [(r.get("effect"),r.get("weight_bps")) for r in applied]
    measured = [(e,w) for e,w in effects if type(e) in (float,int) and type(w) in (float,int)
                and math.isfinite(e) and math.isfinite(w)]
    return {"applied":len(applied),"measured":len(measured),
            "weighted_effect_bps":round(sum(e*w for e,w in measured),3),
            "veto_ids":[r.get("id") for r in applied if r.get("veto") is True],
            "veto_unspecified":sum(r.get("veto") not in (True,False) for r in applied)}


def mobile_prompt(facts, raw, valid_until=None, *, max_bytes=MAX_PROMPT_BYTES):
    evidence=facts.get("evidence") or {}
    if not isinstance(evidence,dict):
        return None
    # Keep original decimals for money, quantities, prices and thresholds.
    data={k:facts[k] for k in ("at","market","side","action","quantity","rule","authority","reason")
          if k in facts and facts[k] is not None}
    for k in ("route","base","book","expires","edge_pct","roundtrip_cost_pct","target_pct",
              "target_fraction","equity_chf","cash_chf","gross_chf","fee_chf","gross_chf_cents",
              "fee_chf_cents","price","campaign_limits"):
        if k in evidence:
            data[k]=evidence[k]
    forecast=evidence.get("native_forecast") or {}
    if isinstance(forecast,dict) and forecast.get("market_feedback"):
        memory=forecast["market_feedback"]
        data["losses_local_other"]=[memory["local_losses"],memory["other_losses"]]
        data["size_factor"]=memory["size_factor"]
        data["cost_fraction"]=forecast.get("roundtrip_cost_fraction")
        data["remaining_return"]=(forecast.get("entry_reference") or {}).get("remaining_return")
    if "source_roles" in evidence:
        data["roles_summary"]=role_summary(evidence["source_roles"])
    # Physical constraints can change a decision. Keep them intact or decline
    # optional review if the record cannot safely fit. A lease is never issued
    # in that case. The authoritative paper decision proceeds independently.
    if facts.get("physical"):
        data["physical"]=facts["physical"]
    if valid_until is not None:
        data["review_expires"]=valid_until
    data["record_sha256"]=sha256(raw.encode("utf-8")).hexdigest()
    prompt=INTRO+compact(data)
    return prompt if len(prompt.encode("utf-8"))<=max_bytes else None
