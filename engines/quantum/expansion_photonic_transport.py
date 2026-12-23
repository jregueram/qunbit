"""Authenticated Explorer transport, shared quota reservation, and device-bound receipts."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import time
from uuid import UUID

from . import belenos_budget, belenos_receipt
from .quandela_cloud import QuandelaCloud, HOST
from .setup_free import LocalAccount

LIMIT = 10
HOLD = LIMIT + 20
ROOT = Path(__file__).resolve().parents[2]


def account():
    return LocalAccount("quandela", QuandelaCloud).get()


def operational_priority(directory, now):
    path = Path(directory)/"belenos-live.sqlite3"
    if not path.exists():
        return False
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)) as db:
        active = db.execute("SELECT 1 FROM submissions WHERE state IN "
                            "('submitting','submitted','reserved','pending','running','unknown') LIMIT 1").fetchone()
        live = db.execute("SELECT 1 FROM opportunities o LEFT JOIN submissions s ON s.input_hash=o.input_hash "
                          "WHERE o.expires>? AND s.state IS NULL LIMIT 1",(now,)).fetchone()
    return bool(active or live)


def weekly_disclosure(directory, meta, prepared, now):
    """A verified source does not confer permission to disclose strategy coefficients."""
    from .free_pool import readonly, weekly_proposal
    key=prepared.get("checks",{}).get("source_hash")
    if not key:
        return False
    try:
        from security.ibm_local import transform
        proof_path = Path(os.environ["LOCALAPPDATA"])/"Qunbit"/"weekly-photonic-disclosure.dpapi"
        proof=json.loads(transform(proof_path.read_bytes(),decrypt=True))
        if (proof.get("purpose")!="weekly_single_photon_paths_v1" or proof.get("allow_coefficients") is not True
                or meta["machine"] not in proof["machines"] or key not in proof["proposal_hashes"]
                or not proof["valid_from"]<=now<proof["expires"]):
            return False
        with closing(readonly(Path(directory)/"qpu-evidence.sqlite3")) as db:
            db.row_factory=sqlite3.Row
            row=db.execute("SELECT * FROM strategic_proposals WHERE input_hash=?",(key,)).fetchone()
        if row is None or not row["known_at"]<=now<row["expires"]:
            return False
        old=weekly_proposal(row).spec
        new=prepared["payload"]["spec"]
        return (old["energies"]==new["energies"] and (old["gamma"],old["beta"])==(new["gamma"],new["beta"])
                and len(old["probabilities"])==len(new["probabilities"]) and all(
                math.isclose(a,b,rel_tol=0,abs_tol=1e-10) for a,b in zip(old["probabilities"],new["probabilities"])))
    except (OSError,KeyError,ValueError,TypeError,sqlite3.Error):
        return False


def explorer_admission(meta, directory, now):
    directory = Path(directory)
    blocked = {"authorized":False,"reason":"Saldo Explorer, capacidad física o acceso individual sin verificar."}
    try:
        live = account().readiness(platform=meta["machine"])
        if (live.get("state") != "read_only" or live.get("platform_status") != "available"
                or not live.get("queue_slots") or live["constraints"].get("max_mode_count",0) < 8
                or live["constraints"].get("min_photon_count",2) > 1):
            return blocked
        private = directory / "qpu-multiproveedor"
        proof = json.loads((private / "belenos-explorer.json").read_bytes())
        start = datetime.fromtimestamp(now, timezone.utc).replace(day=1,hour=0,minute=0,second=0,microsecond=0)
        expires = (start.replace(day=28)+timedelta(days=4)).replace(day=1).timestamp()
        token = os.environ["QUNBIT_QUANDELA_TOKEN"]
        if (proof["period"] != start.strftime("%Y-%m") or proof["plan"] != "Explorer"
                or proof["token_sha256"] != hashlib.sha256(token.encode()).hexdigest()
                or now+HOLD+60 >= expires or not belenos_budget.can_reserve(directory,LIMIT)):
            return blocked
        used = belenos_budget._account_seconds(token,start)
        path = private / "belenos-budget.sqlite3"
        held = 0
        if path.exists():
            with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)) as db:
                held, = db.execute("SELECT COALESCE(SUM(seconds),0) FROM reservations WHERE period=?",
                                   (proof["period"],)).fetchone()
        remaining = min(600,proof["free_seconds"]) - used - held - 30
        if remaining < HOLD + 55 or operational_priority(directory,now):
            return blocked
        return dict(authorized=True,zero_cost_ceiling=True,disclosure_permitted=True,rights_research=True,
                    expires=expires,allocation_id="explorer-" + proof["period"],pool=meta["pool"],
                    unit=meta["unit"],remaining=remaining,units=HOLD,physical_id=meta["machine"],
                    mode="physical", usage_seconds=used,shared_reservations=held)
    except (OSError,ValueError,KeyError,TypeError,sqlite3.Error):
        return blocked


def _sdk(data):
    # The published tree and the compute host may have separate SDK installations.
    candidates = [ROOT/".tools/qpu-quandela/Scripts/python.exe"]
    if os.name == "nt":
        candidates.append(Path.home()/"Documents/BOT TRADING/.tools/qpu-quandela/Scripts/python.exe")
    exe = next((p for p in candidates if p.is_file()),None)
    if not exe:
        raise OSError("Perceval dedicado no está instalado.")
    process = subprocess.run([str(exe),"-B","-m","engines.quantum.belenos_compiler"],cwd=ROOT,
                             input=json.dumps(data,allow_nan=False),capture_output=True,text=True,
                             encoding="utf-8",timeout=90,check=True)
    return json.loads(process.stdout)


def label(key):
    return "Qunbit-public-" + hashlib.sha256(key.encode()).hexdigest()[:28]


def _journal(directory):
    path = Path(directory)/"qpu-multiproveedor"/"expansion-explorer.sqlite3"
    db = sqlite3.connect(path,timeout=5)
    db.execute("CREATE TABLE IF NOT EXISTS exchange(key TEXT PRIMARY KEY,machine TEXT NOT NULL,tag TEXT NOT NULL,"
               "remote_id TEXT UNIQUE)")
    db.execute("CREATE TABLE IF NOT EXISTS prepared(key TEXT PRIMARY KEY, spec TEXT NOT NULL, modes INTEGER NOT NULL)")
    return db


def _get_metadata(remote_id):
    import requests
    with requests.Session() as session:
        session.trust_env = False
        response = session.get(HOST+"/api/jobs/"+str(UUID(remote_id))+"/data",
                       headers={"Authorization":"Bearer "+os.environ["QUNBIT_QUANDELA_TOKEN"]},
                       allow_redirects=False,timeout=(3,10))
        response.raise_for_status()
        return response.json()


def photonic_submit(route, meta, prepared, reservation):
    directory = Path(reservation["directory"])
    key = reservation["idempotency_key"]
    if (reservation["route"] != route or reservation["physical_id"] != meta["machine"]
            or reservation["pool"] != meta["pool"] or reservation["unit"] != meta["unit"]
            or reservation["units"] != HOLD or time.time() >= reservation["deadline"]):
        raise PermissionError("La concesión no cubre este envío.")
    public = prepared["payload"]
    account()
    tag = label(key)
    cloud = _sdk(dict(spec=public["spec"],tag=tag,shots=public["shots"],platform=meta["machine"]))
    if cloud.get("platform_name") != meta["machine"] or cloud.get("job_name") != tag:
        raise ValueError("El compilador no fijó la plataforma y etiqueta solicitadas.")
    if operational_priority(directory,time.time()):
        raise PermissionError("El observador de mercado tiene prioridad.")
    if time.time() >= reservation["deadline"]:
        raise TimeoutError("La ventana terminó durante la compilación.")
    with closing(_journal(directory)) as db, db:
        db.execute("INSERT INTO exchange VALUES(?,?,?,NULL)",(key,meta["machine"],tag))
        db.execute("INSERT INTO prepared VALUES(?,?,?)",(key,json.dumps(public["spec"]),public["modes"]))
    if not belenos_budget.reserve(directory,"expansion:"+key,LIMIT):
        raise PermissionError("La reserva compartida Explorer no se pudo adquirir.")
    from .belenos_worker import submit
    remote_id = str(UUID(submit(cloud, max_duration=LIMIT)))
    with closing(_journal(directory)) as db, db:
        db.execute("UPDATE exchange SET remote_id=? WHERE key=?",(remote_id,key))
    return remote_id


def photonic_reconcile(meta, key, reservation):
    # The official job-token API supports lookup by ID, not listing by name.
    # If the POST never acknowledged an ID the reservation stays uncertain, never replayed.
    path=Path(reservation["directory"])/"qpu-multiproveedor"/"expansion-explorer.sqlite3"
    if not path.exists():
        return None
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)) as db:
        row=db.execute("SELECT remote_id FROM exchange WHERE key=? AND machine=?",(key,meta["machine"])).fetchone()
    if not row or not row[0]:
        return None
    account()
    info=_get_metadata(row[0])
    return row[0] if (info.get("job_id")==row[0] and info.get("job_name")==label(key)
                       and info.get("platform_name")==meta["machine"]) else None


def photonic_retrieve(meta, remote_id, reservation):
    account()
    job = str(UUID(remote_id))
    info = _get_metadata(job)
    if (info.get("job_id") != job or info.get("platform_name") != meta["machine"]
            or info.get("job_name") != label(reservation["idempotency_key"])):
        raise ValueError("El proveedor devolvió un chip, una réplica o un trabajo distintos.")
    state = info.get("status")
    if state in ("waiting","running","suspended","pending"):
        return {"status":"pending"}
    if state != "completed":
        return {"status":"failed","reason":str(info.get("failure_code") or state)[:160],"mode":"physical",
                "physical_id":meta["machine"],"provider_id":job,"shots_requested":512,
                "shots_returned":info.get("shots"),"shots_accepted":0,"cost_chf":0,
                "result":{"provider_duration_seconds":info.get("duration"),"provider_start":info.get("start_time")}}
    raw = belenos_receipt.get_job("result",job)
    if not raw.get("results"):
        return {"status":"pending"}
    if raw.get("job_id")!=job or type(raw.get("shots")) is not int or not 0<raw["shots"]<=512:
        raise ValueError("Mediciones o identificador de resultado incoherentes.")
    from .expansion_photonic_problems import photonic
    saved = None
    path=Path(reservation["directory"])/"qpu-multiproveedor"/"expansion-explorer.sqlite3"
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='prepared'").fetchone():
            saved=db.execute("SELECT spec,modes FROM prepared WHERE key=?",(reservation["idempotency_key"],)).fetchone()
    # The only historical replica created before storing the prepared reference was the fixed public calibration.
    if saved:
        instructions,modes=json.loads(saved[0]),saved[1]
    elif reservation["experiment"] == "public-path8-20261206-v1":
        default=photonic(None,{"max_photons":6,"max_modes":12})["payload"]
        instructions,modes=default["spec"],default["modes"]
    else:
        raise ValueError("Falta el expediente ?ptico sellado.")
    result = _sdk({"result":raw["results"],"modes":modes})
    counts = result["counts"]
    detected = result["detected"]
    if type(detected) is not int or detected!=sum(counts.values()) or not 0<=detected<=raw["shots"]:
        raise ValueError("No concuerdan disparos y detecciones.")
    reference = instructions["probabilities"]
    errors = [abs(counts.get(format(i,"0"+str(modes.bit_length()-1)+"b"),0)/detected-ref) for i,ref in enumerate(reference)] if detected else []
    result.update(reference_probabilities=reference, total_variation=.5*sum(errors) if errors else None,
                  provider_duration_seconds=raw.get("duration"),provider_start=info.get("start_time"),
                  provider_status=state, source="authenticated_job_metadata_and_histogram",
                  missing_detections=raw["shots"]-detected)
    return dict(status="completed",mode="physical",physical_id=meta["machine"],provider_id=job,
                shots_requested=512,shots_returned=raw["shots"],shots_accepted=detected,cost_chf=0,result=result)
