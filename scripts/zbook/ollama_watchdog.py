"""Qunbit owner HP: local Ollama availability, recovery and verified health probes.
No trading, model downloads, credentials, or remote endpoints. Run as the existing owner.
"""
import argparse, contextlib, json, os, re, socket, sqlite3, subprocess, sys, tempfile, time
from pathlib import Path
from urllib.request import build_opener, ProxyHandler, HTTPRedirectHandler
from datetime import datetime, timezone

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*a): return None
def fetch(path,timeout=4):
    with build_opener(ProxyHandler({}),NoRedirect()).open("http://127.0.0.1:11434"+path,timeout=timeout) as response:
        if response.status!=200:raise ValueError("Ollama HTTP status")
        raw=response.read(2*1024*1024+1)
        if len(raw)>2*1024*1024:raise ValueError("Ollama response too large")
        return json.loads(raw)
def load(path):
    try:return json.loads(path.read_bytes())
    except (OSError,ValueError):return {}
def save(path,value):
    path.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as out:
        out.write(json.dumps(value,ensure_ascii=True,indent=2,allow_nan=False).encode())
        out.flush();os.fsync(out.fileno());tmp=Path(out.name)
    try:os.replace(tmp,path)
    finally:tmp.unlink(missing_ok=True)
def listening():
    try:
        with socket.create_connection(("127.0.0.1",11434),timeout=1):return True
    except OSError:return False
def process_present():
    p=subprocess.run(["tasklist.exe","/FI","IMAGENAME eq ollama.exe","/FO","CSV","/NH"],capture_output=True,encoding="utf-8",errors="replace",timeout=8,check=True)
    return bool(re.search(r'^"ollama\.exe",',p.stdout,re.I|re.M))
def models():
    data=fetch("/api/tags")
    rows=data.get("models")
    if not isinstance(rows,list):raise ValueError("Invalid tags envelope")
    return {r.get("name") for r in rows if isinstance(r,dict) and isinstance(r.get("name"),str)}
def config_paper():
    try:
        with build_opener(ProxyHandler({}),NoRedirect()).open("http://127.0.0.1:8765/api/config",timeout=4) as f:
            d=json.load(f)
        return d.get("mode")=="paper",d.get("ai_engine_version")
    except (OSError,ValueError):return False,None
def ledger_receipts(directory,now):
    rows={}
    with contextlib.closing(sqlite3.connect((directory/"agent-advisory.sqlite3").resolve().as_uri()+"?mode=ro",uri=True,timeout=1)) as db:
        for model,last,n in db.execute("""SELECT actual_model,max(finished),count(distinct role)
           FROM role_receipts WHERE state='completed' AND grounding='supported'
           AND actual_model IS NOT NULL AND finished<=? GROUP BY actual_model""",(now,)):
            rows[model]={"at":last,"roles_with_receipts":n,"kind":"production_role_receipt"}
        for model,last,n in db.execute("SELECT model,max(finished),max(n) FROM vector_runs WHERE finished<=? GROUP BY model",(now,)):
            rows[model]={"at":last,"vectors":n,"kind":"production_embedding_receipt"}
    return rows
SKILL_RENEW_MARGIN = 3600
SKILL_RETRY_DELAY = 600

def skill_age(data, now):
    if not isinstance(data, dict):
        return None
    stamp = data.get('checked_at')
    if type(stamp) not in (int, float):
        return None
    age = now-stamp
    return age if 0 <= age < float('inf') else None

def skill_refresh_order(catalogues, attempts, now, max_age):
    renew_age = max(0, max_age-min(SKILL_RENEW_MARGIN,max_age/2))
    due=[]
    for name,data in catalogues.items():
        age=skill_age(data,now)
        if age is not None and age<renew_age:
            continue
        last=attempts.get(name,{})
        stamp=last.get('at') if isinstance(last,dict) else None
        if type(stamp) not in (int,float) or not 0<=stamp<=now:
            stamp=None
        if stamp is not None and now-stamp<SKILL_RETRY_DELAY:
            continue
        due.append((stamp if stamp is not None else -1,-(age if age is not None else float('inf')),name))
    return [name for _,_,name in sorted(due)]

def skills(directory,refresh=False,all_groups=False,attempts=None,persist_attempt=None):
    from agents import role_skills as rs
    from agents.role_inference import assignment
    states={};now=time.time()
    attempts=attempts if isinstance(attempts,dict) else {}
    catalogues={agent:rs._read(directory,agent) for agent in sorted(rs.AGENTS)}
    due=skill_refresh_order(catalogues,attempts,now,rs.MAX_AGE)
    errors={}
    if refresh:
        for agent in due if all_groups else due[:1]:
            age=skill_age(rs._read(directory,agent),time.time())
            if age is not None and age<max(0,rs.MAX_AGE-min(SKILL_RENEW_MARGIN,rs.MAX_AGE/2)):
                continue
            attempts[agent]={'at':time.time(),'state':'attempting'}
            if persist_attempt is not None:
                persist_attempt()
            try:
                rs._collect(directory,agent)
                age=skill_age(rs._read(directory,agent),time.time())
                if age is None or age>=max(0,rs.MAX_AGE-min(SKILL_RENEW_MARGIN,rs.MAX_AGE/2)):
                    raise RuntimeError('Catalogue not refreshed')
                attempts[agent]['state']='completed'
            except Exception as exc:
                errors[agent]=type(exc).__name__
                attempts[agent].update(state='failed',error=errors[agent])
            if persist_attempt is not None:
                persist_attempt()
    for agent in sorted(rs.AGENTS):
        data=rs._read(directory,agent)
        age=skill_age(data,time.time())
        fresh=age is not None and age<=rs.MAX_AGE
        states[agent]={"fresh":fresh,"checked_at":data.get("checked_at") if data else None,
                       "catalog_size":len(data["skills"]) if data else 0,"error":errors.get(agent)}
    roles=[]
    for i in range(1,41):
        a=assignment(i);agent,_=rs._agent(i)
        data=rs._read(directory,agent); rows=[]
        if states[agent]["fresh"] and data:rows=[rs._row(item,i) for item in data["skills"]]
        roles.append({"role":i,"model":a["model"],"agent":agent,
                      "integrated":[x["name"] for x in rows if x["state"]=="integrated"],
                      "native_on_demand":[x["name"] for x in rows if x["state"]=="on_demand"],
                      "ineligible":sum(x["state"] in ("missing","blocked","disabled","unavailable") for x in rows)})
    return {"groups":states,"roles":roles,"roles_with_integrated_skills":sum(bool(x["integrated"]) for x in roles)}
def probe(model,directory):
    """Health check in the real Qunbit specialist connector. Not a trading receipt."""
    from engines.inference.ollama_local import MODELS,EMBEDDING_MODELS
    from agents import role_inference as ri,role_advisory as ra,role_skills as rs
    from engines.inference.resource_manager import ComputeBusy
    if ra.urgent(directory,time.time()):raise ComputeBusy("Pretrade priority")
    deadline=time.monotonic()+80
    def yield_to():
        try:return time.monotonic()>=deadline or ra.urgent(directory,time.time())
        except sqlite3.Error:return True
    begin=time.monotonic()
    if model in EMBEDDING_MODELS:
        vector=ri.embeddings(model,["Qunbit local connector health test; public synthetic fixture."],yield_to=yield_to)
        return {"ok":True,"kind":"synthetic_embedding","model":model,"dimensions":len(vector[0]),"elapsed_s":round(time.monotonic()-begin,3)}
    role=next(i for i in sorted(ri.BY_ROLE) if ri.assignment(i)["model"]==model and i!=37)
    a=ri.assignment(role); guide=rs.guidance(directory,role)
    packet={"id":role,"role":a["name"],"question":"Prueba sintética de conexión, no es una orden. ¿Cuánto es 2 + 3?",
            "evidence":{"dato":"2 + 3 = 5"},"choices":{"A":"5","B":"9"},"guidance":guide["instructions"]}
    result=ri.infer([{"role":role}],[packet],model,yield_to=yield_to)
    performance=result.performance or {}
    return {"ok":result[role]=="A" and type(performance.get("eval_count")) is int and performance["eval_count"]>0,
            "kind":"synthetic_role_probe","model":model,"role":role,"selected":result[role],
            "skills_supplied":guide["eligible"],"eval_count":performance.get("eval_count"),
            "elapsed_s":round(time.monotonic()-begin,3)}
def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root",required=True,type=Path)
    parser.add_argument("--probe",action="store_true",help="Request one eligible connectivity probe now")
    parser.add_argument("--refresh-skills",action="store_true",help="Refresh all expired local skill catalogues")
    args=parser.parse_args()
    root=args.root.resolve(strict=True);directory=root/"data/qunbit-v02"
    if not (root/"engines/inference/ollama_local.py").is_file() or not (directory/"paper_v2.sqlite3").is_file():
        raise ValueError("Expected installed Qunbit owner root")
    sys.path.insert(0,str(root))
    from backend.authority import exclusive
    from engines.inference.ollama_local import MODELS
    from engines.inference.resource_manager import ComputeBusy
    folder=root/".tools/qunbit-ollama-supervisor"
    folder.mkdir(exist_ok=True,parents=True)
    latest=folder/"latest.json"
    try:
        with exclusive(folder/"singleton"):
            old=load(latest);now=time.time()
            result={"at":now,"utc":datetime.now(timezone.utc).isoformat(),"status":"checking",
                    "expected_models":list(MODELS.values()),"probes":old.get("probes",{}),
                    "last_probe_attempt":old.get("last_probe_attempt",0),"last_start_attempt":old.get("last_start_attempt",0)}
            try:
                import performance39
                if Path(performance39.__file__).resolve()!=folder/'performance39.py':
                    raise ValueError("Unexpected performance module")
                result['windows_performance']=performance39.run('apply')
            except Exception as error:
                result['windows_performance']={'error':type(error).__name__}
            previous_attempts=old.get('skill_refresh_attempts',{})
            result['skill_refresh_attempts']=previous_attempts if isinstance(previous_attempts,dict) else {}
            try:
                present=models()
            except (OSError,ValueError) as exc:
                result["initial_error"]=type(exc).__name__;present=None
            if present is None:
                # Never replace/kill a running listener, or start a competing Ollama.
                if listening() or process_present():result["status"]="listener_or_startup_unresponsive"
                elif now-result["last_start_attempt"]<120:result["status"]="restart_backoff"
                else:
                    exe=Path(os.environ["LOCALAPPDATA"])/"Programs/Ollama/ollama.exe"
                    if not exe.is_file():result["status"]="ollama_not_installed"
                    else:
                        result["last_start_attempt"]=now;save(latest,result)
                        env=dict(os.environ,OLLAMA_HOST="127.0.0.1:11434",OLLAMA_NUM_PARALLEL="1",
                                 OLLAMA_MAX_LOADED_MODELS="1",OLLAMA_KEEP_ALIVE="60s")
                        # Ordinary local executable, same Windows owner and existing model storage.
                        with (folder/"ollama-service.log").open("ab") as out:
                            proc=subprocess.Popen([str(exe),"serve"],cwd=root,env=env,stdin=subprocess.DEVNULL,
                               stdout=out,stderr=subprocess.STDOUT,creationflags=getattr(subprocess,"DETACHED_PROCESS",0)|getattr(subprocess,"CREATE_NEW_PROCESS_GROUP",0))
                        result["started_pid"]=proc.pid
                        until=time.monotonic()+25
                        while time.monotonic()<until:
                            try:present=models();break
                            except (OSError,ValueError):
                                if proc.poll() is not None:break
                                time.sleep(1)
                        if present is None:result["status"]="startup_unconfirmed"
            if present is not None:
                result["installed_models"]=sorted(present)
                result["missing_models"]=sorted(set(MODELS.values())-present)
                result["status"]="api_ready" if not result["missing_models"] else "models_missing"
                try:result["loaded_models"]=[x["name"] for x in fetch("/api/ps")["models"]]
                except (OSError,ValueError,TypeError,KeyError):result["loaded_models"]=None
            paper,engine=config_paper();result["qunbit_paper_api"]=paper;result["engine"]=engine
            try:result["production_receipts"]=ledger_receipts(directory,time.time())
            except (OSError,sqlite3.Error):result["production_receipts"]={};result["receipt_read_error"]=True
            # On every pass observe all roles, but refresh at most one expired group (initial explicit refresh may do all).
            previous_attempts=old.get('skill_refresh_attempts',{})
            result['skill_refresh_attempts']=previous_attempts if isinstance(previous_attempts,dict) else {}
            result['skills']=skills(directory,refresh=True,all_groups=args.refresh_skills,
                                    attempts=result['skill_refresh_attempts'],persist_attempt=lambda:save(latest,result))
            save(latest,result)
            # One model at a time, low priority, at most every 15 minutes. A busy slot is not a failure.
            if present is not None and paper and (args.probe or time.time()-result["last_probe_attempt"]>=900):
                names=[m for m in MODELS.values() if m in present]
                def stamp(m):return max(result["probes"].get(m,{}).get("at",0) if result["probes"].get(m,{}).get("ok") else 0,
                                         result["production_receipts"].get(m,{}).get("at",0) or 0)
                # First health check uses the small assistant; subsequent passes rotate stale models.
                first=MODELS["assistant"]
                pick=first if args.probe and first in names else min(names,key=lambda m:(stamp(m),m),default=None)
                if pick and (args.probe or time.time()-stamp(pick)>3600):
                    result["last_probe_attempt"]=time.time();save(latest,result)
                    try:
                        detail=probe(pick,directory)
                        result["probes"][pick]={**detail,"at":time.time()}
                    except ComputeBusy:result["probe_deferred"]={"model":pick,"reason":"compute_busy_or_deadline"}
                    except Exception as exc:result["probes"][pick]={"ok":False,"kind":"synthetic_health_probe","model":pick,"error":type(exc).__name__,"at":time.time()}
            result["finished_at"]=time.time()
            save(latest,result)
            with (folder/(time.strftime("%Y-%m",time.gmtime())+".jsonl")).open("a",encoding="utf-8") as f:
                # Bounded audit log: no prompt, credentials, personal data or generated opinions.
                f.write(json.dumps({k:v for k,v in result.items() if k!="skills"},ensure_ascii=True)+"\n")
            print(json.dumps({"status":result["status"],"models":len(result.get("installed_models",[])),
                  "missing_models":result.get("missing_models"),"engine":engine,
                  "groups_fresh":sum(x["fresh"] for x in result["skills"]["groups"].values()),
                  "roles_with_integrated_skills":result["skills"]["roles_with_integrated_skills"],
                  "probes":result["probes"],"probe_deferred":result.get("probe_deferred")},ensure_ascii=True))
    except RuntimeError as exc:
        # A concurrent watchdog can own this exact singleton; never steal it.
        print("Watchdog busy or unavailable:",type(exc).__name__)
        return 75
    return 0
if __name__=="__main__":raise SystemExit(main())
