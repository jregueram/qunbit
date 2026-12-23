"""Reconcile existing market and executed-decision receipts. No submissions."""
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import argparse
import hashlib
import io
import json
import time
from pathlib import Path

from backend import station, quantum_audit
from engines.quantum.ibm_provider import IBMOpen


def expected(directory, records):
    linked=records.get("historical",{}).get("linked_orders",[])
    if linked:
        with closing(station.read(directory,"qpu-evidence.sqlite3")) as db:
            for item in linked:
                key=item["job"]
                row=db.execute("""SELECT input_hash,specs,counts,backend FROM jobs
                    WHERE job_id=? AND status='completed'""",(key,)).fetchone()
                if not row or row[3]!=item["backend"]:
                    raise ValueError("missing_intraday_receipt")
                order=sorted(json.loads(row[1]))
                counts=json.loads(row[2])
                if order!=sorted(counts):
                    raise ValueError("mismatched_circuits")
                yield item["market"],key,row[3],"qunbit-"+row[0][:40],[counts[x] for x in order]
    latest=records.get("ibm_market",{}).get("latest")
    if latest:
        with closing(station.read(directory,"qpu-market-pool/market.sqlite3")) as db:
            key=latest["job"]
            row=db.execute("""SELECT tag,result,backend FROM jobs
                WHERE job_id=? AND state='completed'""",(key,)).fetchone()
            if not row or row[2]!=latest["backend"] or row[0]!="qunbit-market-"+latest["sha256"][:36]:
                raise ValueError("missing_market_receipt")
            yield "latest_market_batch",key,row[2],row[0],[r["counts"] for r in json.loads(row[1])]


def retired_evidence(provider, key, machine, tag, histograms):
    """A historical readout cannot establish current instance membership."""
    job=provider.service.job(key)
    backend=job.backend()
    if (type(backend).__name__!="IBMRetiredBackend" or job.job_id()!=key
            or backend.name!=machine or backend.configuration().simulator or backend.is_mock
            or tag not in (job.tags or []) or job.status()!="DONE"):
        return {}
    raw=json.dumps([pub.data.meas.get_counts() for pub in job.result()],
                   sort_keys=True,separators=(",",":"))
    return dict(retired=True,instance_confirmed=bool(job.instance and job.instance==provider.instance),
                instance_reported=bool(job.instance),
                readout_matches=raw==json.dumps(histograms,sort_keys=True,separators=(",",":")),
                readout_sha256=hashlib.sha256(raw.encode()).hexdigest(),
                provider_finished=job.metrics().get("timestamps",{}).get("finished"))


def reconcile(provider, items):
    proof=[]
    for label,key,machine,tag,histograms in items:
        receipt=dict(label=label,backend=machine,job_sha256=hashlib.sha256(key.encode()).hexdigest(),
                     verified=False,circuits=len(histograms),shots=sum(sum(x.values()) for x in histograms))
        try:
            # IBMOpen.poll verifies the Open instance, device type and name, and original tag.
            result=provider.poll(key,machine,tag)
            if result[0]=="completed":
                raw=json.dumps(result[1],sort_keys=True,separators=(",",":"))
                matches=raw==json.dumps(histograms,sort_keys=True,separators=(",",":"))
                receipt.update(verified=matches,instance_confirmed=True,readout_matches=matches,
                               readout_sha256=hashlib.sha256(raw.encode()).hexdigest(),
                               provider_finished=result[2],charged_seconds=result[3])
            else:
                receipt["status"]=result[0]
        except Exception as error:
            receipt["unavailable"]=type(error).__name__
            if isinstance(error,ValueError):
                try:
                    receipt.update(retired_evidence(provider,key,machine,tag,histograms))
                except Exception as archive_error:
                    receipt["archive_unavailable"]=type(archive_error).__name__
        proof.append(receipt)
    return proof


def check(directory):
    current=station.snapshot(directory)
    account=station.paper(directory,current["deployed"],time.time())
    audit=quantum_audit.audit(directory,account["epoch_start"],time.time())
    items=list(expected(directory,audit))
    provider=IBMOpen()
    available=provider.connection_probe()
    result=reconcile(provider,items)
    return dict(checked_utc=datetime.now(timezone.utc).isoformat(),scope="IBM Open, existing receipts only",
                submission=False,operational_device=provider.backend.name,available_seconds=available,
                matched=sum(row["verified"] for row in result),
                matching_histograms=sum(bool(row.get("readout_matches")) for row in result),receipts=result)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data",type=Path,default=Path("data/qunbit-v02"))
    args=parser.parse_args()
    try:
        with redirect_stdout(io.StringIO()),redirect_stderr(io.StringIO()):
            result=check(args.data)
    except Exception as exc:
        print(json.dumps(dict(unavailable=type(exc).__name__,submission=False)))
        return 2
    print(json.dumps(result,indent=2))
    return 0 if result["receipts"] and result["matched"]==len(result["receipts"]) else 1


if __name__=="__main__":
    raise SystemExit(main())
