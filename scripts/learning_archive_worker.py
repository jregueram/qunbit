"""Daily closed UTC cohorts, on the owner host only. No deletion of journal records."""
from contextlib import closing
from datetime import datetime,timezone
import json
from pathlib import Path
import sqlite3
import time
from backend.authority import exclusive
from engines.quantum.observer_health import atomic_json
from scripts import paired_archive as archive


def pending(root,output,now):
    """Read only timestamps through the index; never infer missing days."""
    end=int((now-archive.FINALITY)//86400)*86400
    source=(root/archive.p.FILE).resolve()
    if not source.is_file():return []
    with closing(sqlite3.connect(source.as_uri()+"?mode=ro",uri=True,timeout=.5)) as db:
        if not archive.p._installed(db):return []
        ranges=db.execute("""SELECT DISTINCT CAST(entered/86400 AS INTEGER) FROM paired15
                          WHERE entered<? ORDER BY 1""",(end,)).fetchall()
    days=[datetime.fromtimestamp(n*86400,timezone.utc).date().isoformat() for n, in ranges]
    return [day for day in days if not (output/"pins"/(day+".json")).is_file()]


def once(root,output,now):
    if output.resolve().is_relative_to(root.resolve()):raise ValueError("separate archive required")
    (output/"pins").mkdir(exist_ok=True,parents=True)
    todo=pending(root,output,now)
    state=dict(at=now,pending=len(todo),execution_authority=False)
    for day in todo[:1]:
        result=archive.export_day(root,output,day,now)
        sha=result["manifest_sha256"]
        verified=archive.verify(output,day,sha)
        pin=output/"pins"/(day+".json")
        atomic_json(pin,dict(sha256=sha,rows=verified["rows"],verified_at=time.time()))
        state.update(day=day,verified=True,rows=verified["rows"],pending=len(todo)-1)
    # Bounded rolling integrity check; the original journals stay on the ZBook.
    pins=sorted((output/"pins").glob("????-??-??.json"))
    if pins and not todo:
        path=pins[int(now//3600)%len(pins)]
        archive.verify(output,path.stem,json.loads(path.read_bytes())["sha256"])
        state.update(verified=True,day=path.stem)
    atomic_json(output/"archive-state.json",state)
    return state


def main():
    import argparse
    parser=argparse.ArgumentParser()
    parser.add_argument("--root",type=Path,default=Path("data/qunbit-v02"))
    parser.add_argument("--output",type=Path,required=True)
    parser.add_argument("--once",action="store_true")
    a=parser.parse_args()
    with exclusive(a.output/"archive-worker"):
        while True:
            try:
                state=once(a.root,a.output,time.time())
                delay=120 if state["pending"] else 3600
            except (OSError,sqlite3.Error,ValueError,KeyError,ArithmeticError) as exc:
                if a.once:raise
                atomic_json(a.output/"archive-state.json",dict(at=time.time(),verified=False,error=type(exc).__name__))
                delay=900
            if a.once:return
            time.sleep(delay)


if __name__=="__main__":main()

