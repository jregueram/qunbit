"""Deadline estimates for live paper proposals. All provider quota checks remain in their workers."""
from contextlib import closing
import math
import sqlite3

BASE = {"IBM Quantum": 90, "IQM Resonance": 90, "Open Quantum": 70, "Quandela Cloud": 75, "Quafu-SQC": 70}


def latency_budget(db, provider, now, baseline):
    """Use up to 24 actual request-to-receipt durations from the preceding week."""
    interval = (now-7*86400, now)
    if provider == "Quandela Cloud":
        sql = """SELECT r.received-s.started FROM results r JOIN submissions s ON
                 r.input_hash=s.input_hash AND r.job_id=s.job_id WHERE r.received BETWEEN ? AND ?
                 AND r.received>=s.started ORDER BY r.received DESC LIMIT 24"""
        args = interval
    else:
        sql = """SELECT r.received-s.started FROM provider_results r JOIN provider_submissions s ON
                 r.input_hash=s.input_hash AND r.job_id=s.job_id AND r.provider=s.provider
                 WHERE r.provider=? AND r.received BETWEEN ? AND ? AND r.received>=s.started
                 ORDER BY r.received DESC LIMIT 24"""
        args = (provider,*interval)
    try:
        samples = sorted(r[0] for r in db.execute(sql,args) if math.isfinite(r[0]))
    except sqlite3.OperationalError as exc:
        if not str(exc).startswith(("no such table:", "no such column:")):
            raise
        samples = []
    p80 = samples[math.ceil(.8*len(samples))-1] if samples else None
    # Sparse observations describe a single run, not the queue distribution.
    # Bound adaptation to one bar and expire old evidence so slow jobs do not disable a venue.
    needed = min(240,max(30,math.ceil(p80+15))) if len(samples)>=3 else baseline
    return dict(recent_latency_s=p80,latency_samples=len(samples),recommended_min_remaining_s=needed)


def health(directory, provider, now, *, strict=False):
    from engines.quantum.belenos_live import FILE
    from engines.quantum.belenos_worker import MIN_REMAINING
    base = MIN_REMAINING if provider=="Quandela Cloud" else BASE.get(provider)
    data = dict(status="not_scheduled",reason="Sin adaptador de envío para este circuito.",
                current_offers=None,eligible_offers=None,recent_latency_s=None,
                latency_samples=0,recommended_min_remaining_s=base)
    if base is None:
        return data
    path = directory/FILE
    if not path.is_file():
        return dict(data,status="missing_journal",reason="Aún no existe el diario de oportunidades.")
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=.2)) as db:
            if provider!="IBM Quantum":
                data.update(latency_budget(db,provider,now,base))
            lead=data["recommended_min_remaining_s"]
            if provider=="Quandela Cloud":
                lead=max(MIN_REMAINING,lead)
            elif provider=="IBM Quantum" and strict:
                lead=max(lead,90)
            data["recommended_min_remaining_s"]=lead
            total,eligible=db.execute("""SELECT count(*),coalesce(sum(expires>?),0) FROM opportunities
                                      WHERE created<=? AND expires>?""",(now+lead,now,now)).fetchone()
            data.update(current_offers=total,eligible_offers=eligible)
            if eligible:
                return dict(data,status="preflight",reason="Hay propuestas con plazo suficiente; faltan los controles de coste, circuito y cuota.")
            if total:
                return dict(data,status="deadline",reason="Las propuestas vigentes vencen antes del margen de entrega.")
            return dict(data,status="no_market_input",reason="El motor no ha publicado una oportunidad vigente.")
    except sqlite3.Error:
        return dict(data,status="unavailable",reason="El diario de oportunidades no está disponible.")
