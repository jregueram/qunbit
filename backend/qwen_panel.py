"""Private owner chat and audit telemetry for the on-device Qwen model."""
from uuid import uuid4
from backend import qwen_conversation
from contextlib import closing
from threading import Lock, Thread
import json
import sqlite3
import subprocess

from learning.qwen_rules import location

_lock = Lock()
_busy = False



def decision_revision(directory):
    """Observe committed decisions using SQLite's indexed rowid without loading audit history."""
    path = directory / "qwen-final.sqlite3"
    if not path.is_file():
        return 0
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=.05)) as db:
            return db.execute("SELECT coalesce(max(rowid),0) FROM decisions").fetchone()[0]
    except sqlite3.Error:
        return None


def explain(rule, proposals):
    choice = rule["choice"]
    scope = rule["scope"]
    if scope == "paper":
        action = f"Mi propuesta es esperar antes de volver a comprar en {choice.capitalize()}."
        basis = "Miré cuántas compras se estudiaron en cada mercado y cuánto habrían ganado o perdido después de pagar los costes."
    else:
        route,provider = scope.split("/",1)
        action = f"Propongo pedir ayuda a {provider} solo si quedan al menos {choice} segundos para decidir."
        row = next((p for p in proposals if p["route"]==route and p["provider"]==provider and p["choice"]==choice and p["created"]==rule["start"]),None)
        incidents=json.loads(row["context"]).get("incidents",[]) if row else []
        late=sum(e["outcome"]=="late" for e in incidents)
        failed=sum(e["outcome"]=="failed" for e in incidents)
        basis=(f"Al revisarlo, encontré {late} respuestas que llegaron tarde y {failed} trabajos que fallaron. "
               "Estoy comprobando si así evitamos esperas sin perder respuestas útiles.")
    impact={"testing":"En prueba. Esta propuesta todavía no cambia operaciones ni envíos.",
            "active":"La regla está aprobada para el motor paper.",
            "retired":"La regla dejó de aplicarse.",
            "rejected":"La comparación descartó esta propuesta."}[rule["status"]]
    return dict(action=action,basis=basis,impact=impact,status=rule["status"],at=rule["start"])


def request_release():
    from backend.identity import Denied
    result=subprocess.run(["schtasks.exe","/Run","/TN","Qunbit - Actualizar tablet USB"],
                          capture_output=True,timeout=10)
    message=("El HP recibió la petición de publicar una versión validada." if not result.returncode else
             "El HP no pudo iniciar el publicador.")
    with closing(sqlite3.connect(location()/"audit.sqlite3",timeout=3)) as db,db:
        db.execute("CREATE TABLE IF NOT EXISTS publication_log(at REAL,message TEXT)")
        db.execute("INSERT INTO publication_log VALUES(unixepoch(),?)",(message,))
    if result.returncode:
        raise Denied(503,"El HP no pudo iniciar el publicador.")
    return {"message":"El HP comprobará la versión validada y su descarga en el canal estable."}


def telemetry():
    path = location() / "audit.sqlite3"
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=1)) as db:
        db.row_factory = sqlite3.Row
        run = db.execute("SELECT at,report FROM runs ORDER BY at DESC LIMIT 1").fetchone()
        rules = [dict(r) for r in db.execute("SELECT * FROM rules ORDER BY id DESC")]
        jobs = [dict(r) for r in db.execute("SELECT route,provider,outcome,count(*) AS total FROM events GROUP BY 1,2,3")]
        proposals = [dict(r) for r in db.execute("SELECT route,provider,created,choice,context FROM proposals ORDER BY created DESC LIMIT 50")]
    from learning.qwen_dispatch_audit import DATA
    recent=[]
    path=DATA/"qwen-final.sqlite3"
    if path.exists():
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='model_reviews'").fetchone():
                rows=db.execute("""SELECT d.body,r.state,r.opinion,r.finished FROM
                    (SELECT * FROM decisions ORDER BY at DESC LIMIT 10) d LEFT JOIN decision_history h
                    ON (h.id,h.at,h.body)=(d.id,d.at,d.body) LEFT JOIN model_reviews r ON r.seq=h.rowid ORDER BY d.at DESC""")
                recent=[dict(json.loads(body),model_review={"state":status,"opinion":opinion,"finished":finished})
                        for body,status,opinion,finished in rows]
            else:
                recent=[json.loads(body) for body, in db.execute("SELECT body FROM decisions ORDER BY at DESC LIMIT 10")]
    return dict(last=run["at"] if run else None, audit=json.loads(run["report"]) if run else {},
                recent=recent,rules=rules,jobs=jobs,decisions=[explain(r,proposals) for r in rules],
                proposals=[{k:v for k,v in p.items() if k!="context"} for p in proposals])


def status(directory, owner):
    with _lock:
        chat=qwen_conversation.recent(directory,owner)
        busy=_busy
    return dict(**telemetry(),chat=chat,busy=busy)


def answer(directory,owner,key,question, context, previous):
    global _busy
    message='El auditor local interrumpió esta respuesta.'
    try:
        # Keep the local model's context within its configured window.
        facts = dict(last=context["last"], audit=context["audit"], rules=context["rules"][:8],
                     recent=context["recent"][:3], jobs=context["jobs"][:20], proposals=context["proposals"][:5])
        prompt = ("<|im_start|>system\nEres Qwen, auditor de Qunbit. Responde en español, brevemente. "
                  "En Qunbit, paper trading significa comprar y vender con dinero simulado y precios observados. "
                  "Una posición abierta aún puede ganar o perder valor. Solo una posición cerrada permite conocer el resultado final. "
                  "Si faltan datos para explicar algo, dilo. Un precio previsto es incierto. "
                  "Habla como con un amigo: usa palabras cotidianas. Di primero qué pasó y por qué. Usa los registros facilitados. Explica las hipótesis y la incertidumbre. Solo puedes consultar. "
                  "No afirmes haber cambiado reglas, operado o enviado trabajos.\n"+json.dumps(facts,ensure_ascii=False)
                  +"<|im_end|>\n")
        for turn in previous[-2:]:
            prompt += "<|im_start|>"+turn["role"]+"\n"+turn["text"][:450].replace("<|","")+"<|im_end|>\n"
        prompt += "<|im_start|>user\n"+question.replace("<|","")+"<|im_end|>\n<|im_start|>assistant\n"
        home=location()
        reply=subprocess.run([str(home/"runtime/llama-cli.exe"),"-m",str(home/"model.gguf"),"-p",prompt,
                              "-no-cnv","--no-display-prompt","--no-warmup","--temp","0.2","-t","2","-c","4096","-n","180",
                              "-r","<|im_end|>"],capture_output=True,encoding="utf-8",errors="replace",timeout=180,check=True)
        message=reply.stdout.split("[end of text]")[0].strip() or "Qwen no produjo una respuesta."
    except (OSError,subprocess.SubprocessError):
        message="El modelo local no pudo completar la consulta. Puedes volver a intentarlo."
    finally:
        with _lock:
            try:
                qwen_conversation.finish(directory,owner,key,message)
            finally:
                _busy=False


def ask(directory,owner,question,key=None):
    global _busy
    from backend.identity import Denied
    if not isinstance(question,str) or not 1<=len(question.strip())<=600:
        raise Denied(400,"Escribe una pregunta de hasta 600 caracteres.")
    context=telemetry()
    with _lock:
        key=uuid4().hex if key is None else key
        if _busy:
            raise Denied(409,"Qwen está respondiendo.")
        prev=qwen_conversation.recent(directory,owner)
        if not qwen_conversation.ingest(directory,owner,question,key):
            return {'accepted':True,'id':key}
        _busy=True
    Thread(target=answer,args=(directory,owner,key,question,context,prev),daemon=True).start()
    return {"accepted":True}
