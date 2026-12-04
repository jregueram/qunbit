"""Single scheduled intervention. All durable records are local to the HP."""
import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

from backend.authority import exclusive
from learning.autonomous_optimizer import status

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / ".qunbit/automation"
DATA = ROOT / "data/qunbit-v02"
DEFAULTS = dict(enabled=True, weekly_calls=100, daily_calls=48, minutes=30, timeout=270)


def next_slot(now, cfg):
    interval = 60 * cfg["minutes"]
    anchor = cfg.get("schedule_anchor", 0)
    return anchor + ((int(now) - anchor) // interval + 1) * interval


def read(name, default):
    path = BASE/name
    return json.loads(path.read_bytes()) if path.exists() else default


def save(name, value):
    path=BASE/name
    path.parent.mkdir(parents=True,exist_ok=True)
    tmp=path.with_suffix(".pending")
    tmp.write_text(json.dumps(value,ensure_ascii=False,indent=2),encoding="utf-8")
    tmp.replace(path)


def equity_change(db, financial, seconds):
    as_of = financial.get("as_of")
    equity = financial.get("equity_chf")
    if as_of is None or equity is None:
        return None
    target = as_of - seconds
    start = financial.get("campaign_started")
    if start is not None and target < start:
        return None
    earliest = max(target - 120, start) if start is not None else target - 120
    prior = db.execute("""
        WITH valuations AS (
            SELECT id, json_extract(report, '$.financial.as_of') AS as_of,
                   json_extract(report, '$.financial.equity_chf') AS equity
            FROM cycles WHERE report IS NOT NULL
        )
        SELECT equity FROM valuations
        WHERE as_of BETWEEN ? AND ? AND equity IS NOT NULL
        ORDER BY abs(as_of - ?), id DESC LIMIT 1
        """, (earliest, target + 120, target)).fetchone()
    return round(equity - prior[0], 2) if prior else None


def local_summary(report):
    """Report a skipped or failed intervention without invoking an AI model."""
    f = report.get("financial", {})
    def amount(value):
        return "sin lectura" if value is None else f"{value:.2f} CHF"
    return "\n".join([
        f"Qunbit · Ciclo {report['cycle']} · {report['state']}",
        report.get("error") or report.get("reason") or "Revisión local",
        f"Patrimonio {amount(f.get('equity_chf'))} · Efectivo {amount(f.get('cash_chf'))}",
        f"Resultado acumulado {amount(f.get('net_pnl_chf'))} · Comisiones {amount(f.get('fees_chf'))}",
        f"Variación 30 min {amount(report.get('change_30m_chf'))} · 24 h {amount(report.get('change_24h_chf'))}",
        "Trabajos cuánticos pendientes: " + json.dumps(report.get("pending"),ensure_ascii=False),
        "Próxima intervención: " + datetime.fromtimestamp(report["next"]).isoformat(timespec="minutes"),
    ])


def failure_reason(messages):
    diagnostic = " ".join(messages).lower()
    categories = (
        ("QUOTA_LIMITED", "Se ha alcanzado un límite del proveedor.", ("usage limit", "rate limit", "insufficient_quota", "quota exceeded", "429 too many requests")),
        ("ERROR_RECOVERABLE", "Codex no pudo autenticar la sesión.", ("unauthorized", "authentication failed", "invalid_api_key", "please log in", "refresh token expired", "401 unauthorized")),
        ("ERROR_RECOVERABLE", "La conexión se interrumpió durante la revisión.", ("connection reset", "connection refused", "stream disconnected", "network is unreachable", "dns error")),
    )
    for state, reason, markers in categories:
        if any(marker in diagnostic for marker in markers):
            return state, reason
    return "ERROR_RECOVERABLE", "Codex no completó la sesión. El HP conserva el registro privado."


def evidence_parts(cursor, current, optimizer_error, pending_tasks):
    quantum = current["quantum"]
    physical = quantum.get("physical_learning") or {}
    experiments = current.get("experiments") or {}
    return {
        "operations": cursor,
        "queue": quantum.get("pending_jobs"),
        "jobs": [(row.get("job_id"), row.get("state"))
                 for row in (quantum.get("observer") or {}).get("providers", [])],
        "mature_labels": (physical.get("prospective") or {}).get("mature"),
        "protected_days": (physical.get("protected_gate") or {}).get("days"),
        "economic_outcomes": experiments.get("outcomes"),
        "routes": experiments.get("routes"),
        "optimizer_error": optimizer_error,
        "pending_tasks": pending_tasks,
    }


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def evidence_digest(cursor, current, optimizer_error, pending_tasks):
    # Preserve the digest already saved by installations preceding per-field tracking.
    return fingerprint(list(evidence_parts(cursor, current, optimizer_error, pending_tasks).values()))


def review_trigger(parts, previous):
    signatures = {field: fingerprint(value) for field, value in parts.items()}
    prior = previous.get("evidence_signatures")
    changes = [field for field, value in signatures.items() if prior.get(field) != value] if prior else None
    return signatures, changes


PHASES = ("ANALYZING", "DEVELOPING", "TESTING", "DEPLOYING", "REPORTING")


def record_phase(cycle, phase):
    """Only the currently open intervention may announce its work."""
    if phase not in PHASES:
        raise ValueError("Fase desconocida")
    with closing(sqlite3.connect((BASE/"history.sqlite3").resolve().as_uri()+"?mode=rw", uri=True)) as db, db:
        changed = db.execute("UPDATE cycles SET state=? WHERE id=? AND finished IS NULL AND called=1",
                             (phase, cycle)).rowcount
        if changed != 1:
            raise ValueError("El ciclo ya no está en ejecución")
        db.execute("CREATE TABLE IF NOT EXISTS phase_events(cycle INTEGER, at REAL, phase TEXT)")
        db.execute("INSERT INTO phase_events VALUES(?,?,?)",(cycle,time.time(),phase))


def run(probe=False):
    BASE.mkdir(parents=True,exist_ok=True)
    with exclusive(BASE/"cycle.lock"), closing(sqlite3.connect(BASE/"history.sqlite3")) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS cycles(id INTEGER PRIMARY KEY,started REAL,finished REAL,state TEXT,
                   called INTEGER,tokens INTEGER,session TEXT,report TEXT)""")
        db.execute("UPDATE cycles SET state='ERROR_RECOVERABLE',finished=? WHERE finished IS NULL",(time.time(),))
        cfg=DEFAULTS|read("budget.json",{})
        now=time.time()
        previous=read("state.json",{})
        cycle=db.execute("INSERT INTO cycles(started,state,called) VALUES(?,'COLLECTING',0)",(now,)).lastrowid
        db.commit()
        state="IDLE_SCHEDULED"
        report=dict(cycle=cycle,started=now,next=next_slot(now,cfg),probe=probe)
        tokens=session=None
        try:
            local=status(DATA)
            current=local["report"] or {}
            financial=current["financial"]
            if financial.get("status") not in ("measured","partial"):
                raise RuntimeError("Exportación financiera no disponible o incompleta")
            export=DATA/"operaciones_qunbit.json"
            if not export.is_file():
                export=ROOT/"operaciones_qunbit.json"
            if not export.is_file():
                raise RuntimeError("Falta el JSON de operaciones")
            report["export_size"]=export.stat().st_size
            report["source_revision"]=subprocess.check_output(["git","rev-parse","HEAD"],cwd=ROOT,text=True).strip()
            report["next"]=next_slot(now,cfg)
            with closing(sqlite3.connect((DATA/"autonomous-optimizer.sqlite3").resolve().as_uri()+"?mode=ro",uri=True)) as src:
                cursor=src.execute("SELECT coalesce(max(seq),0) FROM finance_changes").fetchone()[0]
                delta=src.execute("SELECT change,count(*) FROM finance_changes WHERE seq>? GROUP BY change",(previous.get("cursor",0),)).fetchall()
            for seconds, name in ((1800, "change_30m_chf"), (86400, "change_24h_chf")):
                report[name] = equity_change(db, financial, seconds)
            report["previous_cycle"]=previous.get("cycle")
            report["missed_slot"]=bool(previous and now-previous["started"]>60*cfg["minutes"]+180)
            report["memory_exists"]=(BASE/"memory.md").is_file()
            q=current["quantum"]
            report.update(financial={k:v for k,v in financial.items() if not isinstance(v,(dict,list))},
                          changes=delta,optimizer_at=local["last_cycle"],pending=q.get("pending_jobs"),cursor=cursor)
            parts = evidence_parts(cursor, current, local.get("error"), read("pending_tasks.json", []))
            digest = fingerprint(list(parts.values()))
            signatures, changes = review_trigger(parts, previous)
            report["evidence_signatures"] = signatures
            report["changed_evidence"] = changes
            called_day,called_week=[db.execute("SELECT count(*) FROM cycles WHERE called=1 AND started>?",(now-window,)).fetchone()[0] for window in (86400,604800)]
            if not cfg["enabled"]:
                state="USER_PAUSED"
            elif called_day>=min(48,cfg["daily_calls"]) or called_week>=min(336,cfg["weekly_calls"]):
                state="QUOTA_LIMITED"
            elif probe or previous.get("digest")!=digest:
                db.execute("UPDATE cycles SET called=1,state='ANALYZING' WHERE id=?",(cycle,));db.commit()
                logfile=BASE/f"logs/{cycle}.jsonl";logfile.parent.mkdir(exist_ok=True)
                memory=BASE/"memory.md"
                prompt=("Intervención independiente Qunbit en paper. Lee .qunbit/automation/memory.md si existe. "
                        "Lee PROJECT_STATE.md y TEST_REPORT.md antes de modificar. Respeta AGENTS.md. "
                        "No uses subagentes ni esperes. Conserva histórico y controles. No expongas credenciales. "
                        "Guarda memoria técnica breve en .qunbit/automation/memory.md y responde en español. ")
                if probe:
                    prompt+="Prueba de instalación: verifica que el JSON de operaciones existe; ejecuta .venv/Scripts/python.exe -B -m unittest tests.test_qwen_prospective (tres pruebas independientes de riesgos) y registra el número de ciclo en la memoria. No cambies el producto."
                else:
                    prompt+="Audita los cambios económicos, aprendizaje y QPU. Implementa y prueba mejoras justificadas en desarrollo paper; respeta validación temporal y distribución estable. Deja trabajos parciales en pending_tasks.json. "
                instructions = ROOT / "scripts/codex_cycle_prompt.md"
                if not probe:
                    template = instructions.read_text(encoding="utf-8-sig")
                    (BASE/"cycle_prompt.md").write_text(template,encoding="utf-8")
                    prompt += template
                prompt+=json.dumps(report,ensure_ascii=False)
                from scripts.intervention_candidate import capture, snapshot
                before = None
                if not probe:
                    try:
                        before = snapshot(ROOT)
                    except (OSError, subprocess.SubprocessError) as exc:
                        report["candidate"] = {"status": "source_unavailable", "reason": type(exc).__name__}
                binary=shutil.which("codex") or read("cli.json",{})["path"]
                with logfile.open("wb") as stream, logfile.with_suffix(".stderr").open("wb") as err:
                    proc=subprocess.Popen([binary,"exec","--ephemeral","--sandbox","workspace-write","-C",str(ROOT),
                        "-m","gpt-6.2-sol","-c",'model_reasoning_effort="low"',"--json","-o",str(BASE/f"reports/{cycle}.md"),"-"],
                        stdin=subprocess.PIPE,stdout=stream,stderr=err,cwd=ROOT)
                    try:
                        proc.communicate(prompt.encode("utf-8"),timeout=min(275,cfg["timeout"]))
                    except subprocess.TimeoutExpired:
                        subprocess.run(["taskkill","/PID",str(proc.pid),"/T","/F"],capture_output=True);proc.wait(timeout=8)
                        raise RuntimeError("Tiempo de ejecución agotado")
                messages=[]
                for line in logfile.read_bytes().splitlines():
                    try:
                        obj=json.loads(line)
                    except (ValueError, UnicodeDecodeError):
                        continue
                    if not isinstance(obj,dict):
                        continue
                    if obj.get("type") in ("error","turn.failed"):
                        messages.append(str(obj.get("error") or obj.get("message") or "")[:2000])
                    if obj.get("type")=="thread.started": session=obj.get("thread_id")
                    if obj.get("type")=="turn.completed":
                        usage=obj.get("usage",{});tokens=usage.get("input_tokens",0)+usage.get("output_tokens",0);report["usage"]=usage
                if proc.returncode or not session or tokens is None:
                    with logfile.with_suffix(".stderr").open("rb") as stream:
                        stream.seek(max(0,stream.seek(0,2)-4096))
                        messages.append(stream.read().decode("utf-8",errors="replace"))
                    state,reason=failure_reason(messages)
                    raise RuntimeError(reason)
                if before is not None:
                    try:
                        report["candidate"] = capture(ROOT, BASE/f"checkpoints/{cycle}", before, cycle=cycle)
                    except (OSError, subprocess.SubprocessError) as exc:
                        report["candidate"] = {"status": "capture_failed", "reason": type(exc).__name__}
                report.update(digest=digest)
            else:
                report.update(digest=digest,reason="Sin cambios relevantes")
            save("quantum_jobs.json",q.get("pending_jobs"))
        except Exception as exc:
            if state!="QUOTA_LIMITED": state="ERROR_RECOVERABLE"
            report["error"]=str(exc)[:240]
        report.update(state=state,finished=time.time(),tokens=tokens,session=session)
        if state!="IDLE_SCHEDULED" or probe:
            report["digest"]=previous.get("digest")
            report["cursor"]=previous.get("cursor",0)
            report["evidence_signatures"]=previous.get("evidence_signatures")
        summary = BASE/f"reports/{cycle}.md"
        if not summary.exists() or not summary.stat().st_size:
            summary.write_text(local_summary(report), encoding="utf-8")
        save(f"reports/{cycle}.json",report)
        save("state.json",report)
        db.execute("UPDATE cycles SET finished=?,state=?,tokens=?,session=?,report=? WHERE id=?",
                   (report["finished"],state,tokens,session,json.dumps(report),cycle));db.commit()
        return int(state=="ERROR_RECOVERABLE")


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--probe",action="store_true")
    parser.add_argument("--phase", choices=PHASES)
    parser.add_argument("--cycle", type=int)
    args=parser.parse_args()
    if args.phase:
        if not args.cycle:
            parser.error("--phase requiere --cycle")
        record_phase(args.cycle,args.phase)
        raise SystemExit(0)
    (BASE/"reports").mkdir(parents=True,exist_ok=True)
    raise SystemExit(run(args.probe))
