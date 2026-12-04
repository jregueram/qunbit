"""Read-only prospective tape experiment. Anonymous venue prints are separate from personal disclosures."""
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from urllib.request import urlopen
from learning import external_challenger as model

SYMBOL="kraken:XBTUSD"

def fetch(endpoint):
    with urlopen("https://api.kraken.com/0/public/"+endpoint,timeout=10) as response:
        payload=json.load(response)
    if payload["error"]:
        raise ValueError("Kraken rechazó la consulta pública")
    return next(v for k,v in payload["result"].items() if k!="last")

def closes(boundary):
    while time.time()<boundary+2:
        time.sleep(1)
    for _ in range(5):
        completed=fetch("OHLC?pair=XBTUSD&interval=1")[:-1]
        prices={int(r[0])+60:float(r[4]) for r in completed}
        if boundary in prices and time.time()-boundary<25:
            return prices
        time.sleep(1)
    raise ValueError("Sin cierre confirmado en plazo")

def run(directory):
    directory.mkdir(parents=True,exist_ok=True)
    trade=fetch("Trades?pair=XBTUSD&count=5")[-1]
    seen=time.time()
    if not (0<=seen-float(trade[2])<=180 and trade[3] in ("s","b") and float(trade[0])>0 and float(trade[1])>0):
        raise ValueError("Sin operación pública reciente")
    start=(int(seen)//60+1)*60
    modelpath=directory/"forward-model-comparison.sqlite3"
    journal=directory/"tape-evidence.sqlite3"
    with closing(sqlite3.connect(journal)) as db,db:
        db.execute("""CREATE TABLE IF NOT EXISTS tape_windows(start INTEGER PRIMARY KEY,seen REAL,
                   public_trade TEXT, feature REAL,issued REAL,prediction REAL, version TEXT, actual REAL,received REAL)""")
        db.execute("INSERT INTO tape_windows(start,seen,public_trade) VALUES(?,?,?)",(start,seen,json.dumps(trade)))
    prices=closes(start)
    x=prices[start]/prices[start-60]-1
    with closing(model._open(modelpath)) as db:
        trained=model.snapshot(db,SYMBOL,60)["mixed"]
        estimate=model.predict(trained,x,x)[0]
    with closing(sqlite3.connect(journal)) as db,db:
        db.execute("UPDATE tape_windows SET feature=?,issued=?,prediction=?,version=? WHERE start=?",
                   (x,time.time(),estimate,json.dumps(trained),start))
    y=closes(start+60)[start+60]/prices[start]-1
    received=time.time()
    with closing(sqlite3.connect(journal)) as db,db:
        db.execute("UPDATE tape_windows SET actual=?,received=? WHERE start=?",(y,received,start))
    sample=dict(source="kraken_public_tape",sample_id=str(trade[-1]),symbol=SYMBOL,period_seconds=60,
                group_id=str(start),available_at=start,matured_at=start+60,features={"prior_return":x},label=y)
    result=model.ingest(modelpath,sample,now=received)
    with closing(model._open(modelpath)) as db:
        after=model.snapshot(db,SYMBOL,60)["mixed"]
    print(json.dumps(dict(start=start,first_capture=seen,trade_id=trade[-1],status=result,measured=y,
                          issued=estimate,after_on_same_feature=model.predict(after,x,x)[0],
                          source="https://api.kraken.com/0/public/Trades?pair=XBTUSD",units="simple_return",
                          purpose="prospective market observation, anonymous venue data",real_order=False)),flush=True)

if __name__=="__main__":
    import argparse
    parser=argparse.ArgumentParser()
    parser.add_argument("directory",type=Path)
    run(parser.parse_args().directory)

