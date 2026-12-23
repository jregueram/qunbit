"""Rebuild only the event index in memory, for the sealed copy and complete cycles."""
import argparse
import json
import sqlite3
from contextlib import ExitStack
from pathlib import Path

from learning import discard_followup as obs
from scripts.paper_cut import read_cut


def check(root,cut):
    with ExitStack() as stack:
        p=read_cut(root,stack,"paper_v2",cut)
        d=read_cut(root,stack,"discard-followup",cut)
        epoch=p.execute("select plan_sha from native_epoch where id=1").fetchone()[0]
        c=sqlite3.connect(":memory:")
        stack.callback(c.close)
        c.executescript(obs.SCHEMA)
        c.execute("create table native_runtime_cycles(id integer primary key,epoch_sha text,finished real,body text)")
        c.executemany("insert into native_runtime_cycles values (?,?,?,?)",p.execute(
            "select id,epoch_sha,finished,body from native_runtime_cycles where epoch_sha=? and finished<=?",
            (epoch,cut)))
        c.commit()
        ids={v[0] for v in c.execute("select id from native_runtime_cycles")}
        for _ in range(len(ids)//200+2):
            obs.ingest(c,c,epoch)
        trials=dict(cycles=c.execute("select count(*) from decision_cycles").fetchone()[0],
            events=c.execute("select count(*) from decision_events").fetchone()[0],
            status=dict(c.execute("select status,count(*) from decision_events group by 1")),
            probes=dict(c.execute("select probe,count(*) from decision_events group by 1")))
        observed={(cy,m):obs._digest(json.loads(r)) for cy,m,r in c.execute("select cycle,market,entry from probes")}
        historical={(cy,m):obs._digest(json.loads(r)) for cy,m,r in d.execute(
            "select cycle,market,entry from probes where epoch=?",(epoch,)) if cy in ids}
        trials.update(matches=sum(observed.get(k)==v for k,v in historical.items()),
            different=sum(observed.get(k)!=v for k,v in historical.items()),
            actual=len(historical),absent_in_followup=len(set(observed)-set(historical)))
        return trials


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("root",type=Path)
    parser.add_argument("cut",type=int)
    args=parser.parse_args()
    print(json.dumps(check(args.root,args.cut),indent=2))
