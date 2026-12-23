"""Isolated USD shadow. No broker order API. Cost stress: 10 bp per side."""
import sqlite3
import time
from contextlib import closing
from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR

SCHEMA = """
CREATE TABLE IF NOT EXISTS quotes(k TEXT PRIMARY KEY, ts REAL, bid TEXT, ask TEXT);
CREATE TABLE IF NOT EXISTS longs(k TEXT PRIMARY KEY, qty TEXT, cost INTEGER, ts REAL);
CREATE TABLE IF NOT EXISTS trades(k TEXT, ts REAL, side TEXT, qty TEXT,
 price TEXT, delta INTEGER, PRIMARY KEY(k,ts));
"""


def observe(directory, key, ts, bid, ask, bs, az, size, clock=time.time):
    b,a,bq,aq,q = map(lambda x:D(str(x)), (bid,ask,bs,az,size))
    if not all(x.is_finite() and x>0 for x in (b,a,bq,aq,q)) or b>a:
        return 'invalid'
    with closing(sqlite3.connect(directory/'global-shadow114.sqlite3',timeout=2)) as db, db:
        db.executescript(SCHEMA)
        db.execute('BEGIN IMMEDIATE')
        if not 0 <= clock()-ts <= 10:
            return 'stale'
        prior=db.execute('SELECT ts,bid FROM quotes WHERE k=?',(key,)).fetchone()
        if prior and prior[0]>=ts:
            return 'repeat'
        db.execute('INSERT OR REPLACE INTO quotes VALUES(?,?,?,?)',(key,ts,str(b),str(a)))
        held=db.execute('SELECT qty,cost,ts FROM longs WHERE k=?',(key,)).fetchone()
        if held:
            q=D(held[0])
        debit=int((q*a*D('100.1')).to_integral_value(rounding=ROUND_CEILING))
        credit=int((q*b*D('99.9')).to_integral_value(rounding=ROUND_FLOOR))
        if held:
            if bq<q or credit<=0:
                return 'exit_depth'
            if held[1]*99 < credit*100 < held[1]*101 and ts-held[2]<900:
                return 'hold'
            side,price,delta='sell',b,credit
            db.execute('DELETE FROM longs WHERE k=?',(key,))
        else:
            cash=200000+db.execute('SELECT coalesce(sum(delta),0) FROM trades').fetchone()[0]
            if debit>cash:
                return 'cash'
            if min(bq,aq)<q or credit<=0:
                return 'depth'
            if not prior or not 30<=ts-prior[0]<=360:
                return 'warmup'
            if a/b>D('1.002') or b/D(prior[1])<=D(debit)/credit:
                return 'abstain'
            side,price,delta='buy',a,-debit
            db.execute('INSERT INTO longs VALUES(?,?,?,?)',(key,str(q),debit,ts))
        db.execute('INSERT INTO trades VALUES(?,?,?,?,?,?)',(key,ts,side,str(q),str(price),delta))
        return side
