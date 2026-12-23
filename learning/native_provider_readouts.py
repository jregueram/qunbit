"""Link verified provider receipts to native observations, including rejected readouts."""
import json
from engines.quantum.physical import digest
from engines.quantum.provider_live import physical_backend, job_ok, quality


def collect(db, source):
    db.execute("""CREATE TABLE IF NOT EXISTS provider_readouts(
        hash TEXT, provider TEXT, job TEXT, backend TEXT, received REAL, expires REAL,
        accepted INTEGER, reason TEXT, target REAL, PRIMARY KEY(provider,job))""")
    exists=source.execute("SELECT 1 FROM sqlite_master WHERE name='provider_results'").fetchone()
    if not exists:return
    for key,provider,job,backend,market,side,received,expires,raw,spec in source.execute("""
        SELECT r.input_hash,r.provider,r.job_id,r.backend,r.instrument,r.side,r.received,
        r.expires,r.counts,o.spec FROM provider_results r
        JOIN provider_submissions s USING(provider,input_hash) JOIN opportunities o USING(input_hash)
        WHERE s.state='completed' AND s.job_id=r.job_id AND s.backend=r.backend
        AND o.instrument=r.instrument AND o.side=r.side AND o.expires=r.expires
        AND o.created<=s.started AND s.started<=r.received"""):
        if db.execute("SELECT 1 FROM provider_readouts WHERE provider=? AND job=?",(provider,job)).fetchone():continue
        if not db.execute("SELECT 1 FROM observations WHERE physical_hash=? AND market=? AND side=? AND expires=? LIMIT 1",
                          (key,market,side,expires)).fetchone():continue
        model=json.loads(spec)
        if not job_ok(provider,job) or not physical_backend(provider,backend) or digest([market,side,model])!=key:continue
        checked=quality(model,json.loads(raw),provider=provider)
        db.execute("INSERT OR IGNORE INTO provider_readouts VALUES(?,?,?,?,?,?,?,?,?)",
                   (key,provider,job,backend,received,expires,int(checked["accepted"]),checked.get("reason"),checked.get("target_pct")))
