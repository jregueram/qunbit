"""Compare recorded committee decisions with current sizing on the same captured reports."""
import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from agents.committee import assess


def replay(path, limit):
    report=[]
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)) as db:
        db.execute("BEGIN")
        for cycle,cutoff,payload in db.execute(
            "SELECT cycle,cutoff,payload FROM committee_reports ORDER BY cutoff DESC LIMIT ?",(limit,)
        ):
            reviews={}
            for role,at,output in db.execute("SELECT role,at,output FROM reviews WHERE cycle=? ORDER BY id",(cycle,)):
                reviews[role]=dict(json.loads(output),at=cutoff,evaluated_at=at)  # Match the timestamp passed by Registry.evaluate.
            if len(reviews)!=40:
                continue
            for symbol,sides in json.loads(payload).items():
                for side,old in sides.items():
                    new=assess(reviews,symbol,side,now=cutoff)
                    rows=new["contributors"]
                    report.append(dict(cycle=cycle,cutoff=cutoff,asset=symbol,side=side,
                        old_factor=old["factor"],new_factor=new["factor"],
                        old_veto=old["veto"],new_veto=new["veto"],
                        weighted=sum(r["weight"]>0 for r in rows),
                        weighted_effect=sum(r["weight"]*r["effect"]>0 for r in rows),
                        total_bps=new["weight_total_bps"]))
    return report


if __name__=="__main__":
    cli=argparse.ArgumentParser()
    cli.add_argument("database",type=Path)
    cli.add_argument("--limit",type=int,default=5)
    args=cli.parse_args()
    print(json.dumps(replay(args.database,args.limit),indent=2))


