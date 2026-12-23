"""Quantum Inspire standalone synthetic research; no market/user payloads.

Run under the isolated supported Python environment. Login is interactive and
never attempted by a server worker. Submitting a job requires explicit command,
authenticated backend discovery, and the noncommercial benchmark policy.
No automatic retries after an ambiguous submit. No results imported into orders.
"""
import argparse,json,sys,time,sqlite3
from pathlib import Path
from contextlib import closing,redirect_stdout,redirect_stderr
from io import StringIO
from hashlib import sha256
ROOT=Path(__file__).resolve().parents[2]
NAMES={"Tuna-5","Tuna-9","Tuna-17"}
CIRCUIT="""version 3.0
qubit[2] q
bit[2] b
H q[0]
CNOT q[0], q[1]
b = measure q
"""
def encode(x):return json.dumps(x,sort_keys=True,allow_nan=False)
def directory(root=ROOT):
    p=root/"data/qunbit-v02/qi-independent-research"
    p.mkdir(parents=True,exist_ok=True)
    return p
def connect(p):
    db=sqlite3.connect(p/"tuna.sqlite3",timeout=3)
    db.execute("""CREATE TABLE IF NOT EXISTS jobs(key TEXT PRIMARY KEY,backend TEXT NOT NULL, backend_id INTEGER NOT NULL,
                job_id INTEGER, status TEXT NOT NULL,submitted REAL NOT NULL,updated REAL NOT NULL, result TEXT)""")
    return db
def authenticated(api):
    return not api._login_required(api.get_setting("default_host"))
def field(b,*names):
    for n in names:
        if n in b and b[n] is not None:return b[n]
    return None
def public_backends(api):
    result=[]
    for obj in api.get_backend_types():
        b=obj.model_dump(mode="json")
        name=field(b,"name","backend_name")
        if name not in NAMES:continue
        result.append(dict(name=name,id=field(b,"id","backend_type_id"),qubits=field(b,"nqubits","number_of_qubits","qubit_count"),
                           status=field(b,"status","backend_status"),physical=b.get("is_hardware") is True,
                           enabled=b.get("enabled") is True,max_shots=b.get("max_number_of_shots")))
    return result
def save(p,body):
    t=p/"status.tmp";t.write_text(encode(body),encoding="utf-8");t.replace(p/"status.json")
def receipt(p):
    """Only publish aggregate Bell diagnostics. Never export provider payloads."""
    with closing(connect(p)) as db:
        row=db.execute("""SELECT job_id,result FROM jobs WHERE backend='Tuna-9'
            AND backend_id=6 AND status='completed' AND key=? ORDER BY updated DESC LIMIT 1""",
            (sha256(("Tuna-9"+CIRCUIT+"128").encode()).hexdigest(),)).fetchone()
    if not row:
        return None
    j,raw=row
    return checked_receipt(j,json.loads(raw))


def checked_receipt(j,result):
    final=result["final_result"]
    counts=final["results"]
    if (type(j) is not int or j<=0 or type(result["job_id"]) is not int or result["job_id"]!=j
            or final["shots_requested"]!=128 or final["shots_done"]!=128
            or not isinstance(counts,dict) or not set(counts)<=set(("00","01","10","11"))
            or any(type(v) is not int or v<0 for v in counts.values()) or sum(counts.values())!=128):
        raise ValueError("invalid_receipt")
    return dict(job_id=j,shots=128,even=counts.get("00",0)+counts.get("11",0),
                sha256=sha256(encode(result).encode()).hexdigest(),scope="synthetic_only")


def status(root=ROOT,api=None):
    p=directory(root)
    out=dict(provider="Quantum Inspire",scope="standalone_noncommercial_synthetic",
             execution_authority=False,commercial_reuse=False,queue_verified=False)
    try:
        out["bell_receipt"]=receipt(p)
    except (ValueError,TypeError,KeyError,AttributeError):
        out["receipt_error"]="invalid_receipt"
    try:
        if api is None:
            from quantuminspire.api import Api
            api=Api()
        if not authenticated(api):
            out["status"]="login_required"
        else:
            out["backends"]=public_backends(api)
            tuna=next((b for b in out["backends"] if b["name"]=="Tuna-9"),None)
            if tuna is None:
                out["status"]="backend_not_found"
            elif not tuna["physical"] or not tuna["enabled"] or tuna["id"]!=6:
                out["status"]="backend_not_confirmed"
            else:
                api.get_queue(tuna["id"],user_only=True)
                out.update(status="authenticated",queue_verified=True)
    except Exception as e:
        out.update(status="login_required" if type(e).__name__=="AuthorisationError" else "unavailable",
                   error_type=type(e).__name__)
    with closing(connect(p)) as db:
        out["jobs"]=[dict(backend=b,job_id=j,status=s) for b,j,s in db.execute("SELECT backend,job_id,status FROM jobs")]
    out["checked_at"]=time.time()
    save(p,out)
    return out

def run(api,p,backend):
    if not authenticated(api):raise RuntimeError("login_required")
    rows=[b for b in public_backends(api) if b["name"]==backend and type(b["id"]) is int
          and b["physical"] and b["enabled"] and b["status"] in ("idle","executing")
          and type(b["max_shots"]) is int and b["max_shots"]>=128]
    if len(rows)!=1:raise RuntimeError("backend_not_confirmed")
    b=rows[0];key=sha256((backend+CIRCUIT+"128").encode()).hexdigest()
    with closing(connect(p)) as db:
        old=db.execute("SELECT job_id,status FROM jobs WHERE key=?",(key,)).fetchone()
        if old:return {"job_id":old[0],"status":old[1],"backend":backend}
    if api.get_queue(b["id"],user_only=True).number_of_jobs_in_queue!=0:
        raise RuntimeError("existing_personal_queue")
    limit=api.get_backend_type(b["id"]).batchjobs_per_queue_limit
    if limit is None or limit<1:raise RuntimeError("provider_queue_limit_unknown")
    f=p/"bell-synthetic.cq";f.write_text(CIRCUIT,encoding="utf-8")
    api.compile_file(file_path=f,backend_type_id=b["id"])
    with closing(connect(p)) as db,db:
        db.execute("BEGIN IMMEDIATE")
        old=db.execute("SELECT job_id,status FROM jobs WHERE key=?",(key,)).fetchone()
        if old:return {"job_id":old[0],"status":old[1],"backend":backend}
        now=time.time();db.execute("INSERT INTO jobs VALUES(?,?,?,NULL,'submission_reserved',?,?,NULL)",(key,backend,b["id"],now,now))
    # If the network fails after submission, reservation remains. Reconcile
    # provider job list manually; never submit a duplicate automatically.
    response=api.execute_algorithm(file_path=f,backend_type_id=b["id"],num_shots=128,store_raw_data=False,persist=False)
    ident=getattr(response,"job_id",None)
    if type(ident) is not int:raise RuntimeError("submission_unconfirmed")
    with closing(connect(p)) as db,db:
        db.execute("UPDATE jobs SET job_id=?,status='submitted',updated=? WHERE key=?",(ident,time.time(),key))
    return {"job_id":ident,"status":"submitted","backend":backend}
def collect(api,p):
    if not authenticated(api):raise RuntimeError("login_required")
    with closing(connect(p)) as db:
        rows=db.execute("SELECT key,backend,job_id FROM jobs WHERE job_id IS NOT NULL AND status NOT IN ('completed','failed','cancelled')").fetchall()
    for key,b,j in rows:
        state=api.get_job_status(job_id=j,wait=False);s=str(getattr(state,"value",state)).lower()
        body=None
        if s in ("completed","succeeded"):
            result=api.get_final_result(job_id=j)
            if result is None:continue
            payload=result.model_dump(mode="json")
            if payload.get("job_id")!=j:continue
            if b=="Tuna-9":
                try:
                    checked_receipt(j,payload)
                except (KeyError,ValueError,TypeError,AttributeError):
                    continue
            body=encode(payload);s="completed"
        with closing(connect(p)) as db,db:
            db.execute("UPDATE jobs SET status=?,updated=?,result=? WHERE key=? AND status NOT IN ('completed','failed','cancelled')",(s,time.time(),body,key))
    return status(p.parents[2],api)
def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("action",choices=("status","submit","collect"))
    parser.add_argument("--backend",choices=sorted(NAMES),default="Tuna-5")
    parser.add_argument("--standalone-noncommercial",action="store_true")
    args=parser.parse_args()
    if args.action=="status":print(encode(status()));return
    if not args.standalone_noncommercial:raise SystemExit("standalone non-commercial confirmation required")
    from quantuminspire.api import Api
    # Prevent any SDK diagnostics from exposing account credentials.
    api=Api();p=directory()
    try:
        with redirect_stdout(StringIO()),redirect_stderr(StringIO()):
            result=run(api,p,args.backend) if args.action=="submit" else collect(api,p)
        print(encode(result))
    except Exception as e:
        print(encode({"status":"unavailable","error_type":type(e).__name__}));raise SystemExit(1)
if __name__=="__main__":main()
