"""Prospective counterfactuals for screened markets, in native quote currency."""
from decimal import Decimal as D, ROUND_DOWN
from learning.hybrid_tournament_v93 import fee, top_ok

SCHEMA = """CREATE TABLE IF NOT EXISTS timed_probes (
 market TEXT, bar INTEGER, horizon INTEGER, cycle TEXT, entered REAL, target REAL,
 currency TEXT, quantity TEXT, spent TEXT, status TEXT, reason TEXT,
 exited REAL, proceeds TEXT, PRIMARY KEY(market,bar,horizon))"""

def observe(db, s, *, readings=(), frozen_at=None):
    from learning import paired15
    db.execute(SCHEMA)
    db.execute("CREATE INDEX IF NOT EXISTS timed_probes_due ON timed_probes(market,target) WHERE exited IS NULL")
    if not paired15._installed(db):
        for statement in paired15.SCHEMA.split(";"):
            if statement.strip():
                db.execute(statement)
    if ("quote" not in s or "signal_cycle" not in s or s.get("currency") not in ("USD","USDT")
            or not top_ok(s["quote"], s["at"])):
        return
    q, now, market = s["quote"], s["at"], s["market"]
    rules = {k:s[k] for k in ("min_quantity","min_notional","step")}
    paired15.mark(db,market,s["currency"],s["base"],q,rules,now,"scanner_l2")
    minimum, rate, slip = (D(str(s[k])) for k in ("minimum_fee","fee_fraction","slippage"))
    bid = D(q["bid"]) * (1-slip)
    for rowid, qty, target in db.execute(
        """SELECT rowid, quantity, target FROM timed_probes t WHERE market=? AND exited IS NULL
           AND currency=? AND target BETWEEN ? AND ? AND (horizon<>15 OR NOT EXISTS
           (SELECT 1 FROM paired15 p WHERE p.market=t.market AND p.bar=t.bar AND p.reread=0))""",
        (market, s["currency"], now-120, now)).fetchall():
        qty = D(qty)
        if float(q["bid_at"]) < target or qty > D(q["bid_size"]):
            continue
        gross = qty*bid
        if gross < D(s["min_notional"]) or qty < D(s["min_quantity"]):
            continue
        db.execute("UPDATE timed_probes SET exited=?,proceeds=? WHERE rowid=?",
                   (now,str(gross-fee(gross,rate,minimum)),rowid))
    ask = D(q["ask"])*(1+slip)
    step = D(s["step"])
    budget = D("10")
    units = ((budget-minimum)/(1+rate)/ask/step).to_integral_value(rounding=ROUND_DOWN)*step
    gross = units*ask
    spent = gross + fee(gross,rate,minimum)
    if units<=0 or units>D(q["ask_size"]) or units<D(s["min_quantity"]) or gross<D(s["min_notional"]) or spent>budget:
        return
    for minutes in (15,30,60):
        insert = db.execute("INSERT OR IGNORE INTO timed_probes VALUES(?,?,?,?,?,?,?,?,?,NULL,NULL,NULL,NULL)",
                   (market,s["bar"],minutes,str(s["signal_cycle"]),now,now+minutes*60,
                    s["currency"],str(units),str(spent)))
        if minutes==15:
            paired15.seal(db,s,units,spent,bool(insert.rowcount),readings,frozen_at)


def filter_outcomes(directory):
    """Report only matched prospective probes, separated by quote currency."""
    from contextlib import closing
    from pathlib import Path
    import sqlite3
    path = Path(directory) / "hybrid-learning-v93.sqlite3"
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=1)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='timed_probes'").fetchone():
            return []
        rows = db.execute("""SELECT reason,currency,horizon,count(*),count(proceeds),
                          avg(CASE WHEN proceeds IS NOT NULL THEN
                              (CAST(proceeds AS REAL)/CAST(spent AS REAL)-1)*100 END)
                          FROM timed_probes WHERE reason IN ('wide_spread','entry_direction_not_confirmed')
                          GROUP BY reason,currency,horizon ORDER BY reason,currency,horizon""")
        return [dict(reason=r,currency=c,minutes=h,tracked=n,priced_exits=m,
                     mean_net_return_pct=avg) for r,c,h,n,m,avg in rows]
