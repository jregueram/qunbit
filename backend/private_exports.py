"""Private resumable exports. Archive only allowlisted financial/research records."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import tempfile
import time
from contextlib import ExitStack, closing
from urllib.parse import urlsplit, urlunsplit

from backend.identity import Denied

CHUNK=240*1024
LIFETIME=24*3600
IDENTIFIER=re.compile("[a-f0-9]{48}")
NAMES={"operations":"operaciones_qunbit.json","learning":"aprendizaje_qunbit.json"}
TABLES={
    "agents.sqlite3":{"online_model":"id payload"},
    "forward-model-comparison.sqlite3":{
        "learning_migrations":"component version","trials":"id symbol payload","predictions":"trial slot frozen payload",
        "outcomes":"trial slot received payload","model_routes":"seq symbol revision effective trial action route payload",
        "forecast_learning":"symbol revision period method samples residual_mean last_label",
        "route_monitor":"route_version trial slot measured active_net alternative_net",
        "external_learning_samples":"seq source sample symbol period group_id available mature trained feature label digest",
        "external_learning_stats":"symbol period source n sx sxx sy sxy sup sxup last_seq",
        "external_learning_quarantine":"source at reason","external_learning_rejects":"source sample digest reason at",
        "external_learning_comparisons":"trial symbol evaluated expires payload"},
    "public-learning.sqlite3":{
        "learning_migrations":"component version","discovery_state":"id attempted next_attempt last_success",
        "public_journal_status":"source fetched status","public_signal_revisions":"source id digest observed",
        "external_disclosures":"source_id revision first_seen published modified url attribution license side classification",
        "public_signals":"source id digest original_url publication captured market side start period stage entry feature received outcome reason"},
    "physical-histogram-learning.sqlite3":{
        "features":"id provider backend job symbol available input_hash counts ideal residual shots source",
        "labels":"id entry_at exit_at known entry_price exit_price source",
        "experiments":"version at payload","live_predictions":"id forecast_at version classical hybrid train_n",
        "live_outcomes":"id known actual classical_error hybrid_error",
        "protected_predictions":"id policy at selected forecast evidence_days","protected_gate":"policy decided selected details"}
}
SECRET=re.compile(r"password|passwd|secret|credential|cookie|authorization|access.?token|refresh.?token|api.?key|private.?key|^token$|^headers$",re.I)


def public_value(value):
    if isinstance(value,dict):
        return {key:public_value(v) for key,v in value.items() if not SECRET.search(key)}
    if isinstance(value,list):
        return [public_value(v) for v in value]
    if isinstance(value,str) and value.startswith(("https://","http://")):
        parsed=urlsplit(value)
        return urlunsplit((parsed.scheme,parsed.hostname or "",parsed.path,"",""))
    return value


def learning_snapshot(directory, output):
    with ExitStack() as stack:
        connections={}
        for name in TABLES:
            path=directory/name
            if path.is_file():
                db=stack.enter_context(closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=1)))
                db.row_factory=sqlite3.Row
                db.execute("BEGIN")
                tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                connections[name]=(db,tables)
        def encode(value):
            return json.dumps(value,ensure_ascii=False,allow_nan=False,separators=(",",":"))
        with output.open("x",encoding="utf-8") as file:
            file.write('{"schema_version":1,"mode":"paper","created_at":'+str(time.time())+',"databases":{')
            for n,(name,allowed) in enumerate(TABLES.items()):
                if n: file.write(",")
                file.write(encode(name)+":")
                if name not in connections:
                    file.write('{"status":"missing","tables":{}}')
                    continue
                db,tables=connections[name]
                file.write('{"status":"captured","tables":{')
                for table_index,table in enumerate(t for t in allowed if t in tables):
                    if table_index: file.write(",")
                    file.write(encode(table)+":[")
                    present={r[1] for r in db.execute(f'PRAGMA table_info("{table}")')}
                    cols=[c for c in allowed[table].split() if c in present]
                    for i,row in enumerate(db.execute(f'SELECT {",".join(cols)} FROM "{table}"')):
                        if i: file.write(",")
                        record=dict(row)
                        for col in ("payload","counts","details"):
                            if col in record and isinstance(record[col],str):
                                record[col]=json.loads(record[col])
                        file.write(encode(public_value(record)))
                    file.write("]")
                file.write("}}")
            file.write("}}")


def request(engine,account,body,project):
    directory=Path(engine.directory)
    root=directory/"private-exports"
    namespace=hashlib.sha256(json.dumps([account["username"],account["email"]]).encode()).hexdigest()
    folder=root/namespace
    if set(body)=={"kind"} and isinstance(body["kind"],str) and body["kind"] in NAMES:
        kind=body["kind"]
        folder.mkdir(parents=True,exist_ok=True)
        for old in folder.iterdir():
            try:
                if IDENTIFIER.fullmatch(old.name) and old.is_dir() and time.time()-old.stat().st_mtime>LIFETIME:
                    (old/"data.json").unlink(missing_ok=True)
                    (old/"meta.json").unlink(missing_ok=True)
                    old.rmdir()
            except OSError:
                # A concurrent reader on Windows or another cleanup may own it.
                continue
        ident=secrets.token_hex(24)
        with tempfile.TemporaryDirectory(dir=folder,ignore_cleanup_errors=True) as stage:
            # Stage a nested directory so TemporaryDirectory never removes the published snapshot.
            snapshot=Path(stage)/ident
            snapshot.mkdir()
            data=snapshot/"data.json"
            if kind=="operations":
                authority=project/"data"/"qunbit-v02"
                parent=project if directory.resolve()==authority.resolve() else directory
                source=parent/NAMES[kind]
                if source.is_file():
                    try:
                        os.link(source,data)
                    except OSError:
                        shutil.copyfile(source,data)
                else:
                    from paper_trading.export_orders import write_export
                    write_export(engine,data)
            else:
                learning_snapshot(directory,data)
            meta=dict(id=ident,size=data.stat().st_size,filename=NAMES[kind])
            (snapshot/"meta.json").write_text(json.dumps(meta),encoding="utf8")
            os.replace(snapshot,folder/ident)
            return meta
    if set(body)!={"id","offset"} or not isinstance(body.get("id"),str) or not IDENTIFIER.fullmatch(body["id"]) or type(body.get("offset")) is not int:
        raise Denied(400,"Solicitud de exportación inválida")
    snapshot=folder/body["id"]
    try:
        if time.time()-snapshot.stat().st_mtime>LIFETIME:
            raise Denied(410,"La descarga ha caducado")
        with (snapshot/"data.json").open("rb") as file:
            size=os.fstat(file.fileno()).st_size
            offset=body["offset"]
            if not 0<=offset<=size:
                raise Denied(400,"Desplazamiento fuera del archivo")
            file.seek(offset)
            data=file.read(CHUNK)
            return dict(data=base64.b64encode(data).decode("ascii"),next=offset+len(data))
    except FileNotFoundError as ex:
        raise Denied(404,"Descarga desconocida") from ex
