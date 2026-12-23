"""Independent work receipts for the authenticated owner's compute panel."""

from contextlib import closing
import json
import logging
import sqlite3

from backend import cooperative_compute as public


def empty():
    return {"window_count": 0, "last": None}


def hp_review_ms(db, tables, owner, cutoff, now):
    """Sum measured phases that can be linked to this account."""
    measured = 0
    for table in ("model_reviews", "peer_consensus"):
        if table not in tables:
            continue
        scopes, args = [], []
        if "decision_history" in tables:
            scopes.append("""EXISTS (SELECT 1 FROM decision_history h WHERE h.rowid=r.seq
                          AND json_extract(h.body,'$.pretrade_required.owner')=?)""")
            args.append(owner)
        if "peer_timings" in tables:
            scopes.append("""EXISTS (SELECT 1 FROM peer_timings t WHERE t.seq=r.seq
                          AND t.owner=? AND t.issued<=?)""")
            args.extend((owner, now))
        if scopes:
            rows = db.execute(f"""SELECT r.started,r.finished FROM {table} r
                WHERE r.state IN ('timely','late') AND r.finished>? AND r.finished<=?
                AND r.finished>=r.started AND ({' OR '.join(scopes)})""", [cutoff, now, *args])
            measured += sum(round((end - max(start, cutoff)) * 1000) for start, end in rows)
    return measured


def hp_controls(db, owner, cutoff, now):
    """Count a terminal receipt once, bound to its owner's signed proposal."""
    totals = empty()
    receipts = db.execute("""
        SELECT p.rowid, json_extract(h.body, '$.pretrade_consensus')
        FROM decision_history h JOIN decision_history p
          ON p.rowid = json_extract(h.body, '$.pretrade_consensus.seq')
        WHERE json_extract(p.body, '$.pretrade_required.owner') = ?
          AND json_extract(p.body, '$.pretrade_required.compute_policy') = 'hp-specialists-on-demand-v1'
          AND json_extract(h.body, '$.pretrade_consensus.policy') = 'hp-specialists-on-demand-v1'
          AND json_extract(p.body, '$.pretrade_required.request_id') = json_extract(h.body, '$.pretrade_consensus.request_id')
          AND json_extract(p.body, '$.pretrade_required.digest') = json_extract(h.body, '$.pretrade_consensus.proposal_hash')
          AND json_extract(h.body, '$.pretrade_consensus.status') = 'timely'
          AND json_extract(h.body, '$.pretrade_consensus.hp_opinion') IN ('PASS', 'WAIT')
        ORDER BY json_extract(h.body, '$.pretrade_consensus.finished'), h.rowid
        """, (owner,))
    seen = set()
    for seq, raw in receipts:
        result = json.loads(raw)
        started, finished, expires = (result.get(k) for k in ("started", "finished", "expires"))
        if (seq in seen or not all(type(t) in (float, int) for t in (started, finished, expires))
                or not (0 < started <= finished <= min(expires, now))):
            continue
        seen.add(seq)
        routing = result.get("routing_evidence") or {}
        observed = routing.get("observed")
        totals["last"] = dict(seq=seq, finished=finished, duration_ms=round((finished-started)*1000),
                              opinion=result["hp_opinion"], native_only=routing.get("native_only") is True,
                              observed=observed if type(observed) is int and observed >= 0 else None)
        if finished > cutoff:
            totals["window_count"] += 1
    return totals


def paper(db, tables, owner, cutoff, now, hp, peers):
    """Count completed paper reviews and retain each device's own last result."""
    if "decision_history" in tables:
        hp["controls"] = hp_controls(db, owner, cutoff, now)
    if hp.get("last_at") is not None:
        hp["paper"]["last"] = dict(seq=hp["last_seq"], finished=hp["last_at"],
                                   duration_ms=hp["last_ms"], opinion=hp["last_opinion"])
    sources, args = [], []
    if {"peer_consensus", "peer_timings"}.issubset(tables):
        sources.append("""SELECT c.seq FROM peer_consensus c WHERE c.state IN ('timely','late')
            AND c.finished> ? AND c.finished<=? AND c.finished>=c.started
            AND EXISTS(SELECT 1 FROM peer_timings t WHERE t.seq=c.seq AND t.owner=?
                       AND t.inference_ms IS NOT NULL AND t.completed<=?)""")
        args.extend((cutoff, now, owner, now))
    if {"model_reviews", "decision_history"}.issubset(tables):
        sources.append("""SELECT m.seq FROM model_reviews m JOIN decision_history h ON h.rowid=m.seq
            WHERE m.policy='pretrade-independent-v1' AND m.state IN ('timely','late')
            AND m.opinion IN ('PASS','WAIT') AND m.finished>? AND m.finished<=? AND m.finished>=m.started
            AND json_extract(h.body,'$.pretrade_required.compute_policy')='hp-autonomous-v2'
            AND (json_extract(h.body,'$.pretrade_required.owner') IS NULL
                 OR json_extract(h.body,'$.pretrade_required.owner')=?)""")
        args.extend((cutoff, now, owner))
    if sources:
        hp["paper"]["window_count"] = db.execute(
            "SELECT count(*) FROM (" + " UNION ".join(sources) + ")", args).fetchone()[0]
    if "peer_leases" not in tables:
        return
    measured = "t.inference_ms" if "peer_timings" in tables else "NULL"
    join = "LEFT JOIN peer_timings t USING(seq,owner,device)" if "peer_timings" in tables else ""
    for device, row in peers.items():
        sample = row["paper"]
        if "peer_timings" in tables:
            offer = db.execute("""SELECT t.seq,t.issued,l.expires,l.opinion,l.received
                FROM peer_timings t JOIN peer_leases l USING(seq,owner,device)
                WHERE t.owner=? AND t.device=? AND t.issued<=?
                ORDER BY t.issued DESC,t.seq DESC LIMIT 1""", (owner,device,now)).fetchone()
            if offer:
                seq, issued, expiry, opinion, received = offer
                state = ("completed" if opinion is not None and received is not None and received<=now
                         else "open" if now<expiry else "expired_without_result")
                sample["last_offer"] = dict(seq=seq, issued=issued, expires=expiry, state=state)
                if "peer_observations" in tables and state!="completed":
                    observed = db.execute("""SELECT status,received,inference_ms FROM peer_observations
                        WHERE seq=? AND owner=? AND device=? AND received<=?""",
                        (seq,owner,device,now)).fetchone()
                    if observed:
                        tag, received_at, ms = observed
                        sample["last_offer"].update(state=tag, observation=dict(
                            status=tag, received=received_at, duration_ms=ms))
                        if tag == "error" and "peer_error_codes" in tables:
                            code = db.execute("""SELECT code FROM peer_error_codes
                                WHERE seq=? AND owner=? AND device=?""", (seq,owner,device)).fetchone()
                            if code:
                                sample["last_offer"]["observation"]["error_code"] = code[0]
        # A completed lease still proves an opinion on older clients that omitted time measurements.
        sample["window_count"] = db.execute("""SELECT count(*) FROM peer_leases
            WHERE owner=? AND device=? AND received>? AND received<=? AND opinion IN ('PASS','WAIT')""",
            (owner,device,cutoff,now)).fetchone()[0]
        last = db.execute(f"""SELECT l.seq,l.received,l.opinion,{measured}
            FROM peer_leases l {join} WHERE l.owner=? AND l.device=? AND l.received<=?
            AND l.opinion IN ('PASS','WAIT') ORDER BY l.received DESC,l.seq DESC LIMIT 1""",
            (owner,device,now)).fetchone()
        if last:
            seq, end, opinion, duration = last
            sample["last"] = dict(seq=seq, finished=end, duration_ms=duration, opinion=opinion)


def general(directory, owner, cutoff, now, hp, peers):
    """The public task is shared; an Android receipt belongs only to its authenticated installation."""
    path = directory / public.queue.FILE
    if not path.is_file():
        return
    workers = {"hp": hp, **{public.android_id(owner, dev): row for dev, row in peers.items()}}
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=.2)) as db:
            for worker, row in workers.items():
                sample = row["general"]
                rows = db.execute("""SELECT id,finished,payload,result FROM jobs
                    WHERE owner=? AND kind=? AND worker=? AND state='completed' AND finished<=?
                    ORDER BY finished DESC,id DESC""", (public.POOL, public.KIND, worker, now))
                for key, end, raw, encoded in rows:
                    if end <= cutoff and sample["last"] is not None:
                        break
                    try:
                        payload, result = json.loads(raw), json.loads(encoded)
                        if (not public.valid_result(public.KIND, payload, result) or
                                type(payload.get("end")) not in (int,float) or
                                not payload.get("source") or not payload.get("instrument")):
                            continue
                    except (TypeError, ValueError, AttributeError):
                        continue
                    if sample["last"] is None:
                        sample["last"] = dict(id=key, finished=end, end=payload["end"],
                                              source=payload["source"], instrument=payload["instrument"])
                    if end > cutoff:
                        sample["window_count"] += 1
    except (OSError, sqlite3.Error):
        logging.getLogger(__name__).warning("No se pudo leer la muestra por dispositivo del cálculo general.")
