"""Private owner dashboard and first-purchase observer. Never issues quotes or orders."""
from collections import Counter
from contextlib import closing
import json
import logging
from pathlib import Path
import sqlite3
import threading
import time

from backend import news_vectors, quantum_audit
from engines.inference.host_capacity import THREADS, FORECAST_WORKERS, INFERENCE_THREADS
from engines.quantum.observer_health import atomic_json
from paper_trading.native_epoch_execution import NativeEpochExecutor, replay_integrity, fingerprint

REVISION = "zbook-20261219.1"
STATUS = "station-status.json"
LOG = logging.getLogger(__name__)


def read(root, name):
    db=sqlite3.connect((Path(root)/name).resolve().as_uri()+"?mode=ro",uri=True,timeout=1)
    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN")
    return db


def decision(root, seq, sha, receipt):
    with closing(read(root,"qwen-final.sqlite3")) as db:
        # source_seq points to the pending proposal. The immutable final decision
        # must follow it, reference it, and match the digest bound to this fill.
        row=db.execute("""SELECT d.body FROM decisions d JOIN decision_history p ON p.id=d.id
            WHERE p.rowid=? AND d.id=? AND json_extract(p.body,'$.action')='pending'
            AND EXISTS(SELECT 1 FROM decision_history f WHERE f.id=d.id AND f.rowid>p.rowid AND f.body=d.body)""",
            (seq,receipt["request_id"])).fetchone()
    if not row:
        return dict(verified=False)
    data=json.loads(row[0])
    consensus=data.get("pretrade_consensus") or {}
    if (consensus.get("seq")!=seq or consensus.get("status")!="timely"
            or consensus.get("request_id")!=receipt["request_id"] or consensus.get("hp_opinion")!="PASS"
            or not consensus["started"]<=consensus["finished"]<=receipt["at"]<consensus["expires"]
            or data.get("native_authorization",{}).get("intent_sha256")!=receipt["intent_sha256"]
            or fingerprint(data)!=sha or data.get("action")!="pass" or data.get("side")!="buy"
            or data.get("market")!=receipt["fill"]["market"] or data.get("at",float("inf"))>receipt["at"]):
        return dict(verified=False)
    forecast=data.get("evidence",{}).get("native_forecast") or {}
    # Keep a reference distinct from positive causal attribution.
    return dict(verified=True,rule=data.get("rule"),model=forecast.get("model_method"),
                signal_cycle=forecast.get("signal_cycle"),physical_references=len(data.get("physical") or []))


def first_buy(root, db, ep, since, now):
    # An expired quote, manual order, old campaign or bare "pass" never qualifies.
    row=db.execute("""SELECT f.digest,f.receipt,l.source_seq,l.decision_sha FROM native_order_fills f
         JOIN native_order_lifecycle l ON l.ticket_id=f.ticket_id AND l.request_id=f.request_id
         JOIN native_order_terminal t ON t.ticket_id=l.ticket_id AND t.request_id=f.request_id
         WHERE l.account_scope='owner' AND l.authorization_status='verified_grant'
         AND t.status='filled' AND t.receipt_sha=f.digest AND t.observed_at BETWEEN ? AND ?
         AND l.grant_sha=json_extract(f.receipt,'$.grant_sha256')
         AND l.authorization_observed_at<=t.observed_at AND t.observed_at<l.grant_expires
         AND coalesce(json_extract(f.receipt,'$.origin'),'automatic')='automatic'
         AND json_extract(f.receipt,'$.epoch_sha256')=? AND json_extract(f.receipt,'$.fill.side')='buy'
         ORDER BY t.observed_at,f.rowid LIMIT 1""",(since,now,ep)).fetchone()
    if row is None:
        return None
    sha,raw,seq,decision_hash=row
    receipt=json.loads(raw)
    if fingerprint(receipt)!=sha:
        raise ValueError("purchase_receipt_changed")
    f=receipt["fill"]
    return dict(at=receipt["at"],market=f["market"],quantity=f["quantity"],fee=f["fee"],currency=f["currency"],
                cost_usd=receipt["cost_usd"],receipt_sha256=sha,execution="paper",
                decision=decision(root,seq,decision_hash,receipt))


def paper(root, deployed, now):
    with closing(read(root,"paper_v2.sqlite3")) as db:
        ep,plan=NativeEpochExecutor.epoch(db)
        state=db.execute("SELECT state FROM native_epoch WHERE id=1").fetchone()[0]
        if state!="operational_paper":
            raise ValueError("owner_paper_required")
        paused=NativeEpochExecutor.control(db,ep)
        replay=replay_integrity(db,ep,plan)
        start=plan["at"]
        first=first_buy(root,db,ep,start,now)
        after=first if first and first["at"]>=deployed else first_buy(root,db,ep,max(start,deployed),now)
        cycles=db.execute("""SELECT id,finished,equity_usd,status,body FROM native_runtime_cycles
            WHERE epoch_sha=? AND finished BETWEEN ? AND ? ORDER BY id DESC LIMIT 30""",
            (ep,start,now)).fetchall()
    reasons=Counter()
    for _,_,_,_,raw in cycles:
        for item in json.loads(raw).get("results",[]):
            reasons[item.get("reason") or item.get("status","unknown")]+=1
    return dict(epoch_sha256=ep,epoch_start=start,halted=paused,mode=state,ledger=replay,
                first_buy=first,first_after_update=after,cycles_sampled=len(cycles),
                last_cycle=cycles[0][0] if cycles else None,finished=cycles[0][1] if cycles else None,
                equity_usd=cycles[0][2] if cycles else None,observations=dict(reasons.most_common(12)))


def snapshot(directory):
    try:
        report=json.loads((Path(directory)/STATUS).read_bytes())
        if report.get("revision")==REVISION:
            return report
    except (OSError,ValueError,AttributeError):
        pass
    return {}


def first_effect(root,since):
    from backend.physical_guard import contrast
    from agents.opportunity_routing import matches,hash_value
    with closing(read(root,"qwen-final.sqlite3")) as q, closing(read(root,"paper_v2.sqlite3")) as p:
        for request,body in q.execute("""SELECT id,body FROM decisions WHERE at>=?
            AND instr(body,'physical_comparison')>0 ORDER BY at""",(since,)):
            d=json.loads(body)
            proof=d.get("pretrade_consensus") or {}
            pair=proof.get("physical_comparison")
            base=proof.get("without_physical") or {}
            if not pair or d.get("action")!="wait" or proof.get("status")!="timely":
                continue
            if not matches(root,request,proof) or base.get("opinion")!="PASS" or base.get("request_id")!=request:
                continue
            if base.get("digest")!=hash_value({k:v for k,v in base.items() if k!="digest"}):
                continue
            if contrast(dict(d,action="pass"),pair["at"])!=pair:
                continue
            row=p.execute("""SELECT l.ticket_id FROM native_order_lifecycle l
                JOIN native_order_terminal t USING(ticket_id)
                WHERE l.request_id=? AND l.decision_sha=? AND l.authorization_status='no_verified_grant_observed'
                AND l.authorization_observed_at<min(l.signal_expires,l.quote_expires)
                AND t.status='expired_unfilled_observed'
                AND NOT EXISTS(SELECT 1 FROM native_order_fills f WHERE f.ticket_id=l.ticket_id)""",
                (request,fingerprint(d))).fetchone()
            if row:
                return dict(comparison=pair,request=request,decision_sha256=fingerprint(d),
                            physical=d["physical"],control_sha256=base["digest"],filled=False)


class Worker(threading.Thread):
    def __init__(self,directory):
        super().__init__(name="qunbit-station-observer",daemon=True)
        self.root=Path(directory)
        self.stopping=threading.Event()

    def close(self):
        self.stopping.set()
        self.join(timeout=2)

    def run(self):
        previous=snapshot(self.root)
        now=time.time()
        deployed=previous.get("deployed",now)
        if not isinstance(deployed,(int,float)) or not 0<deployed<=now:
            deployed=now
        status=dict(revision=REVISION,deployed=deployed,started=now,logical_threads=THREADS,
                    forecast_workers=FORECAST_WORKERS,inference_threads=INFERENCE_THREADS)
        next_qpu=next_news=0
        while not self.stopping.is_set():
            now=time.time()
            try:
                portfolio=paper(self.root,deployed,now)
                status.update(at=now,paper=portfolio)
                for key in ("first_buy","first_after_update"):
                    if portfolio[key]:
                        name=key+"-"+portfolio["epoch_sha256"][:16]
                        if key=="first_after_update":
                            name+="-"+REVISION
                        path=self.root/(name+".json")
                        if not path.exists():
                            atomic_json(path,dict(epoch=portfolio["epoch_sha256"],checked_at=now,**portfolio[key]))
                if now>=next_qpu:
                    status["qpu"]=quantum_audit.audit(self.root,portfolio["epoch_start"],now)
                    next_qpu=now+300
                status.pop("error",None)
            except Exception as exc:
                LOG.warning("Station audit unavailable (%s)",type(exc).__name__)
                status.update(error=type(exc).__name__,at=now)
                status.pop("paper",None)
            try:
                atomic_json(self.root/STATUS,status)
            except OSError:
                LOG.warning("Station snapshot unavailable")
            if status.get("paper"):
                try:
                    from learning.native_combinations import refresh
                    status["entry_study"]=refresh(self.root,portfolio["epoch_sha256"],now)
                except Exception as exc:
                    status["entry_study"]=dict(state="unavailable",reason=type(exc).__name__)
            if "first_physical_effect" not in status and status.get("paper"):
                try:
                    from backend.causal_receipt import certificate
                    found=certificate(self.root,status["paper"]["epoch_start"])
                    if found:
                        atomic_json(self.root/"first-physical-effect.json",found)
                        status["first_physical_effect"]=found["comparison"]
                except Exception as exc:
                    LOG.warning("Physical comparison pending (%s)",type(exc).__name__)
            if now>=next_news and not self.stopping.is_set():
                try:
                    status["vectors"]=news_vectors.refresh(self.root,now)
                    next_news=now+300
                except (TimeoutError, OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError) as exc:
                    LOG.info("Local news vectors deferred (%s)",type(exc).__name__)
                    next_news=now+60
            self.stopping.wait(20)
