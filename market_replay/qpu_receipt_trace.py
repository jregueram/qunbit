"""Reconcile intraday IBM receipts with the paper scanner, decisions and fill identities."""

import argparse
import gzip
import json
import time
from collections import Counter
from contextlib import ExitStack, closing
from datetime import datetime
from pathlib import Path

from backend.verdicts import epoch, readonly
from engines.quantum import strategic
from engines.quantum.physical import Physical, bar_hash, digest
from paper_trading.v2_market import PAIRS, stamp


COHORT_COUNTS = ("intraday_jobs", "excluded_strategic_jobs", "jobs_without_physical_evidence",
                 "intraday_circuits", "core_circuits", "extended_circuits", "quality_accepted",
                 "quality_rejected", "accepted_in_time", "scanner_record", "no_scanner_evidence",
                 "accepted_with_scanner_evidence", "accepted_without_scanner_evidence",
                 "decision_used", "zero_target_veto", "legacy_veto_reported", "order_attempt", "ledger_fill")


def event(stage, at=None, **facts):
    return {"stage": stage, "at_utc": stamp(at) if at is not None else None, **facts}


def identity_time(value):
    try:
        return epoch(value)
    except (TypeError, ValueError, OverflowError):
        return float("nan")


def same_header(proof, job, key, facts):
    return (facts.get("job_id") == job["job_id"] and facts.get("market_key") == key
            and facts.get("backend") == job["backend"] and facts.get("target_pct") == proof["target_pct"]
            and facts.get("accepted") is proof["accepted"]
            and abs(identity_time(facts.get("known_at")) - job["completed"]) < .00001
            and abs(identity_time(facts.get("expires_at")) - proof["expires"]) < .00001)


def extended_events(strategy, wallet, job, key, proof, cutoff):
    events = []
    job_id, known, deadline = job["job_id"], job["completed"], proof["expires"]
    for row in strategy.execute("""SELECT side,outcome,first_at,last_at,payload FROM physical_decisions
             WHERE job=? AND market=? AND first_at<? ORDER BY first_at,side,outcome""", (job_id,key,cutoff)):
        first, last = row["first_at"], row["last_at"]
        if not known <= first <= last:
            events.append(event("journal_inconsistent"))
            continue
        if first >= deadline:
            events.append(event("first_observation_of_outcome_after_expiry",first,side=row["side"],outcome=row["outcome"]))
            continue
        # The composite primary key keeps the first time, but the JSON is from the last observation.
        scan = event("scanner_record", first, side=row["side"], outcome=row["outcome"])
        if last >= cutoff:
            events.append(scan)
            continue
        p = json.loads(row["payload"])
        if (p.get("side") != row["side"] or p.get("outcome") != row["outcome"]
                or not same_header(proof,job,key,p)):
            events.append(event("journal_inconsistent", last))
            continue
        events.append(scan)
        if last >= deadline:
            events.append(event("latest_observation_after_expiry",last,side=row["side"],outcome=row["outcome"]))
            continue
        live_hash = p.get("input_hash")
        facts = {"side": row["side"], "cycle": p.get("signal_cycle"), "outcome": row["outcome"],
                 "observed_hash": live_hash}
        if p.get("same_input") is False:
            if live_hash == proof["hash"]:
                events.append(event("journal_inconsistent",last,**facts))
            else:
                reason = "changed_input" if live_hash else (
                    "input_unavailable" if "input_hash" in p else "legacy_input_difference_unspecified")
                events.append(event(reason,last,**facts))
            continue
        if p.get("same_input") is not True or (live_hash is not None and live_hash != proof["hash"]):
            events.append(event("journal_inconsistent",last,**facts))
            continue
        if not proof["accepted"]:
            events.append(event("quality_rejected_at_scanner",last,**facts))
            continue
        zero_veto = (row["outcome"] == "qpu_objetivo_cero" and row["side"] == "buy" and proof["target_pct"] == 0)
        if not live_hash:
            events.append(event("legacy_veto_reported" if zero_veto else "legacy_match_reported",last,**facts))
            continue
        events.append(event("matching_input",last,**facts))
        if zero_veto or row["outcome"] in ("objetivo_fisico_alcanzado","ejecutada"):
            events.append(event("decision_used",last,**facts))
            if zero_veto:
                events.append(event("zero_target_veto",last,**facts))

    def valid_order(p):
        return (proof["accepted"] and p.get("physical") is True and p.get("job_id") == job_id
                and p.get("backend") == job["backend"] and p.get("asset") == key
                and p.get("input_hash") == proof["hash"] and p.get("target_pct") == proof["target_pct"]
                and known <= identity_time(p.get("decision_at")) < min(identity_time(p.get("expires_at")), deadline, cutoff))

    for row in strategy.execute("""SELECT id,side,at,status,receipt FROM attempts
              WHERE job=? AND market=? AND at<? ORDER BY at,id""", (job_id,key,cutoff)):
        p = json.loads(row["receipt"])
        if valid_order(p) and epoch(p["decision_at"]) <= row["at"]:
            events.append(event("order_attempt",epoch(p["decision_at"]),order=row["id"],side=row["side"]))
        else:
            events.append(event("order_identity_unverified",row["at"],order=row["id"]))
    for row in wallet.execute("""SELECT request_id,side,at,json_extract(receipt,'$.quantum') AS evidence
            FROM market_fills WHERE market_key=? AND origin='automatic' AND at>=? AND at<?
            AND json_extract(receipt,'$.quantum.job_id')=? ORDER BY at,request_id""", (key,known,cutoff,job_id)):
        p = json.loads(row["evidence"])
        if valid_order(p) and epoch(p["decision_at"]) <= row["at"] < min(epoch(p["expires_at"]),deadline):
            events.append(event("ledger_fill",row["at"],order=row["request_id"],side=row["side"]))
        else:
            events.append(event("order_identity_unverified",row["at"],order=row["request_id"]))
    return events


def central_events(wallet, job, asset, key, proof, cutoff):
    events = []
    known, until = job["completed"], min(cutoff,proof["expires"])
    job_id = job["job_id"]
    for row in wallet.execute("""SELECT s.cycle,s.at,json_extract(s.report,?) AS scan,
            json_extract(c.decisions,?) AS outcome,json_extract(q.payload,?) AS asset_data,
            json_extract(q.payload,'$.hardware.job_id') AS batch_job,
            json_extract(q.payload,'$.hardware.backend') AS batch_backend,
            f.id AS fill_id,f.side AS fill_side,f.at AS fill_at
            FROM scans s JOIN cycles c ON c.id=s.cycle JOIN advice_used u ON u.cycle=c.id
            JOIN quantum_reports q ON q.signal_cycle=u.quantum_cycle
            LEFT JOIN fills f ON f.cycle=s.cycle AND f.asset=?
            WHERE s.at>=? AND s.at<? ORDER BY s.at,s.cycle""",
            ("$."+asset,"$."+asset,"$.assets."+asset,asset,known,until)):
        proposal = json.loads(row["asset_data"] or "{}")
        if (proposal.get("physical_job_id") or row["batch_job"]) != job_id or not row["scan"]:
            continue
        scan = json.loads(row["scan"])
        events.append(event("scanner_record",row["at"],cycle=row["cycle"],outcome=row["outcome"]))
        if (not proof["accepted"] or proposal.get("input_hash") != proof["hash"]
                or (proposal.get("physical_backend") or row["batch_backend"]) != job["backend"]
                or proposal.get("exposure_source") != "qpu" or proposal.get("physical_target_pct") != proof["target_pct"]
                or scan.get("quantum_status") != "dictamen_fisico"):
            continue
        facts = {"cycle":row["cycle"],"outcome":row["outcome"]}
        events.append(event("decision_used",row["at"],**facts))
        if row["outcome"] == "qpu_objetivo_cero" and proof["target_pct"] == 0:
            events.append(event("zero_target_veto",row["at"],**facts))
        if row["outcome"] == "filled" and row["fill_id"] is not None and known <= row["fill_at"] < until:
            events.append(event("ledger_fill",row["fill_at"],order=str(row["fill_id"]),side=row["fill_side"]))
    for row in wallet.execute("SELECT side,cycle,facts FROM core_qpu_decisions WHERE job=? AND asset=?",
                              (job_id,asset)):
        p = json.loads(row["facts"])
        at = identity_time(p.get("decision_at"))
        if not known <= at < until:
            continue
        if (not proof["accepted"] or p.get("input_hash") != proof["hash"] or p.get("same_input") is not True
                or p.get("side") != row["side"] or not same_header(proof,job,key,p)):
            events.append(event("journal_inconsistent",at))
            continue
        facts = {"side":row["side"],"cycle":row["cycle"],"outcome":p.get("engine_reason")}
        events.append(event("decision_used",at,**facts))
        if row["side"] == "buy" and proof["target_pct"] == 0 and p.get("engine_reason") == "qpu_objetivo_cero":
            events.append(event("zero_target_veto",at,**facts))
        if p.get("engine_reason") == "filled" and p.get("factual_fill_cycle") == row["cycle"]:
            fill = wallet.execute("SELECT id,at FROM fills WHERE cycle=? AND asset=? AND side=?",
                                  (row["cycle"],asset,row["side"])).fetchone()
            if fill and known <= fill["at"] < until:
                events.append(event("ledger_fill",fill["at"],order=str(fill["id"]),side=row["side"]))
    return events


def archived_batch_screen(archive, job, asset, cutoff):
    if not archive or archive.get("job_id") != job["job_id"] or epoch(archive["expires_utc"]) >= cutoff:
        return None
    if (archive["backend"] != job["backend"] or archive["input_sha256"] != job["input_hash"]
            or archive["specifications"] != json.loads(job["specs"]) or archive["counts"] != json.loads(job["counts"])
            or abs(epoch(archive["received_utc"]) - job["completed"]) >= .00001):
        raise ValueError("El archivo histórico no coincide con el trabajo IBM")
    screens = archive["archive_observed"]["by_asset"].get(asset,{}).get("screens",0)
    if screens:
        return event("archived_batch_screen",screens=screens)
    return None


def reconstruct_change(db, trace, changed, source, archived_rows=None):
    """Rebuild the two signed inputs and check which was already available at receipt."""
    key = trace["market"]
    def frame(at):
        if archived_rows is None:
            data = [tuple(r) for r in db.execute("""SELECT close_at,close_price,known FROM bars
                WHERE market=? AND close_at<=? AND known<=? ORDER BY close_at DESC LIMIT 32""",
                (key,at,at))][::-1]
        else:
            data = sorted(r for r in archived_rows if max(r[0],r[2]) <= at)[-32:]
        contiguous = []
        for r in data:
            if contiguous and r[0] - contiguous[-1][0] != 300:
                contiguous.clear()
            contiguous.append(r)
        if len(contiguous) < 3 or at - contiguous[-1][0] >= 330:
            return None
        last, price, known = contiguous[-1]
        return dict(hash=bar_hash(key,source,contiguous,autonomous=trace.get('model_version') == 3),bars=len(contiguous),last_close_utc=stamp(last),
                    last_price=price,close_known_utc=stamp(known))
    before = frame(epoch(trace["submitted_utc"]))
    received = frame(epoch(trace["received_utc"]))
    seen = frame(epoch(changed["at_utc"]))
    if not (before and seen and before["hash"] == trace["input_hash"] and seen["hash"] == changed["observed_hash"]):
        return None
    return dict(source=source,at_submission=before,at_receipt=received,at_scanner=seen,
                scanner_input_already_known_at_receipt=received["hash"] == seen["hash"] if received else None)


def verify_changes(directory, strategy, traces, bars_path):
    changed = [(t,e) for t in traces for e in t["events"] if e["stage"]=="changed_input"]
    if not changed:
        return
    catalog = Path(directory)/"market-universe.json.gz"
    venues = {}
    if catalog.is_file():
        with gzip.open(catalog,"rt",encoding="utf-8") as file:
            venues = json.load(file)["venues"]
    frozen = {}
    if bars_path and Path(bars_path).is_file():
        frozen = json.loads(Path(bars_path).read_text(encoding="utf-8"))
    for t,e in changed:
        key = t["market"]
        row = venues.get(key.partition(":")[0],{}).get(key,{})
        verified = None
        if row.get("market_key") == key:
            source = f"{row['venue']} · {row['market_id']} · cierres 5 min en {row['quote']}"
            verified = reconstruct_change(strategy,t,e,source)
        if not verified and (t["job"],key) == (frozen.get("job"),frozen.get("market")):
            verified = reconstruct_change(strategy,t,e,frozen["source"],frozen["bars"])
        if verified:
            e["reconstructed_bars"] = verified


def report(directory, start, cutoff, archive_path=None, bars_path=None):
    if not start < cutoff:
        raise ValueError("El intervalo del informe debe tener duración positiva")
    counts = Counter(dict.fromkeys(COHORT_COUNTS,0))
    traces = []
    archive = None
    if archive_path and Path(archive_path).is_file():
        published = json.loads(Path(archive_path).read_text(encoding="utf-8-sig"))
        archive = published["inputs"]
        if digest(archive) != published["inputs_sha256"]:
            raise ValueError("La huella del archivo histórico no coincide")
    with ExitStack() as stack:
        def db(name):
            return stack.enter_context(closing(readonly(Path(directory) / name)))
        qpu, wallet, strategy = db("qpu-evidence.sqlite3"), db("paper_v2.sqlite3"), db("universe-strategy.sqlite3")
        for r in qpu.execute("""SELECT * FROM jobs WHERE completed>=? AND completed<? AND job_id IS NOT NULL
                       AND status IN ('completed','expired') ORDER BY completed,job_id""", (start,cutoff)):
            job = dict(r)
            if strategic.SYMBOL in json.loads(job["specs"]):
                counts["excluded_strategic_jobs"] += 1
                continue
            counts["intraday_jobs"] += 1
            counts["intraday_circuits"] += len(json.loads(job["specs"]))
            if not job["backend"] or not job["counts"]:
                counts["jobs_without_physical_evidence"] += 1
                continue
            view = Physical._view(dict(job,status="completed",provider_finished=job.get("provider_finished"),
                                       used_seconds=job.get("used_seconds")))
            if not view["physical"]:
                counts["jobs_without_physical_evidence"] += 1
                continue
            for asset, proof in view["market_outcomes"].items():
                core = asset in PAIRS
                key = "kraken:"+PAIRS[asset] if core else asset
                if core:
                    events = central_events(wallet,job,asset,key,proof,cutoff)
                    frozen = archived_batch_screen(archive,job,asset,cutoff)
                    if frozen:
                        events.append(frozen)
                else:
                    events = extended_events(strategy,wallet,job,key,proof,cutoff)
                stages = {e["stage"] for e in events}
                if "ledger_fill" in stages or "order_attempt" in stages:
                    stages.add("decision_used")
                if "decision_used" in stages or "archived_batch_screen" in stages:
                    stages.add("scanner_record")
                counts.update(stages)
                if "scanner_record" not in stages:
                    counts["no_scanner_evidence"] += 1
                counts["core_circuits" if core else "extended_circuits"] += 1
                counts["quality_accepted" if proof["accepted"] else "quality_rejected"] += 1
                if proof["accepted"] and job["completed"] < proof["expires"]:
                    counts["accepted_in_time"] += 1
                if proof["accepted"]:
                    counts["accepted_with_scanner_evidence" if "scanner_record" in stages
                           else "accepted_without_scanner_evidence"] += 1
                traces.append(dict(job=job["job_id"],model_version=json.loads(job["specs"])[asset].get("model_version",1), market=key,scope="core" if core else "extended",
                    backend=job["backend"],submitted_utc=stamp(job["created"]),provider_finished_utc=job.get("provider_finished"),
                    received_utc=stamp(job["completed"]),expires_utc=stamp(proof["expires"]),input_hash=proof["hash"],
                    quality=proof["reason"],accepted=proof["accepted"],target_pct=proof["target_pct"],
                    remaining_on_receipt_s=round(proof["expires"]-job["completed"],6),
                    stages=sorted(stages),events=sorted(events,key=lambda e:e["at_utc"] or "")))
        verify_changes(directory,strategy,traces,bars_path)
    return dict(from_utc=stamp(start),until_utc_exclusive=stamp(cutoff),counts=dict(counts),traces=traces)


def instant(text):
    value = datetime.fromisoformat(text)
    if value.tzinfo is None:
        raise argparse.ArgumentTypeError("Incluye el huso horario")
    return value.timestamp()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data",type=Path,default=Path("data/qunbit-v02"))
    parser.add_argument("--from",type=instant,required=True,dest="start")
    parser.add_argument("--until",type=instant,default=None)
    parser.add_argument("--job",help="Filtra el detalle y conserva los denominadores de la cohorte completa")
    args = parser.parse_args()
    docs = Path(__file__).resolve().parents[1]/"docs"
    result = report(args.data,args.start,min(args.until if args.until is not None else time.time(),time.time()),
                    docs/"QPU_DECISION_AUDIT.json", docs/"QPU_TRAZA_ACN1_20261203.json")
    if args.job:
        result["traces"] = [t for t in result["traces"] if t["job"] == args.job]
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__ == "__main__":
    main()
