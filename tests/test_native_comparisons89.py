import json,time
from backend import native_comparisons as n,pool_resources as p
from backend.cooperative_compute import _public_payload,_enqueue_payloads,POOL,KIND
from engines.inference import compute_queue as queue
from contextlib import closing

def test_currency_identity_and_fresh_returns(tmp_path):
    now=time.time(); end=int(now//300)*300
    (tmp_path/"native-comparison-policy.json").write_text(json.dumps({"reference":"USD","crypto_reference":"USDT"}))
    assert n.enabled(tmp_path)
    def fetch(row,count):
        return [(end-300*(32-i),100+i,now,True) for i in range(33)]
    payloads=n.collect(now,fetch)
    assert len(payloads)==6
    for instrument,value in payloads.items():
        assert n.is_native(value) and value["instrument"]==instrument and len(value["returns_bp"])==32
        assert instrument in p.forecast_prompt(value)
        assert not n.is_native(dict(value,source="Kraken OHLC, BTC/CHF, 5 min"))
    _enqueue_payloads(tmp_path,now,payloads)
    with closing(queue.connect(tmp_path)) as db:
        rows=db.execute("SELECT payload FROM jobs WHERE owner=? AND kind=?",(POOL,KIND)).fetchall()
        assert len(rows)==6 and all(n.is_native(json.loads(row[0])) for row in rows)
