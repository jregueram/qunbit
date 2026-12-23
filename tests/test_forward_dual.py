from scripts import strategy_forward as fw
import sqlite3, json
from contextlib import closing

def test_prospective_gap(tmp_path,monkeypatch):
    monkeypatch.setattr(fw,'ROOT',tmp_path)
    day=86400
    initial=1800*day
    def process(i):
        ended=initial+i*day
        monkeypatch.setattr(fw.time,'time',lambda:ended+120)
        for symbol in ('XBT','ETH'):
            rows=[[ended-(700-k)*day,0,0,0,100+k+i] for k in range(700)]
            (tmp_path/(symbol+'-1440.json')).write_text(json.dumps(dict(rows=rows,sha256='x',observed=ended+10)))
        fw.observe_dual(1440)
        with closing(sqlite3.connect(tmp_path/'forward.sqlite3')) as db:
            return [json.loads(v[0]) for v in db.execute("SELECT body FROM dual ORDER BY ended")]
    first=process(0)[0]
    assert first['state']['base']['Mantener']['entries']==0
    assert len(process(0))==1
    second=process(1)[-1]
    assert second['state']['base']['Mantener']['entries']==2
    assert second['state']['base']['Mantener']['liquidation']<100
    gap=process(3)[-1]
    assert gap['gap'] and gap['state']['base']['Mantener']['entries']==2
