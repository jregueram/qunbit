import json
import sqlite3
from collections import deque
from unittest.mock import patch

from backend import history_pool132 as pool
from engines.quantum import market_pool as market


def test_pending_identical_history_is_coalesced(tmp_path):
    with patch.object(pool, "_pending", deque(maxlen=32)):
        row = dict(market_key="gate:X", venue="gate")
        bars = [(i*300, 10, i*300) for i in range(1,34)]
        for at in (9901,9902,9901):
            pool.offer(tmp_path,row,bars,at)
        assert len(pool._pending)==1 and pool._pending[0][-1]==9902
        pool.offer(tmp_path,row,bars+[(10200,11,10200)],10201)
        assert len(pool._pending)==2


def test_only_fresh_unique_public_markets(tmp_path):
    assert market.recent_public_markets(tmp_path,1250)==[]
    with sqlite3.connect(tmp_path/"compute-queue.sqlite3") as db:
        db.execute("CREATE TABLE jobs(kind,created,payload)")
        for key,end,at in [("gate:A",1200,1201),("gate:A",1200,1202),
                           ("gate:B",1500,1201),("gate:C",1200,1300),
                           ("gate:D",900,1201),("private:E",1200,1201)]:
            db.execute("INSERT INTO jobs VALUES(?,?,?)",(pool.KIND,at,json.dumps(dict(instrument=key,end=end))))
        db.execute("INSERT INTO jobs VALUES(?,1201,'bad')",(pool.KIND,))
    assert market.recent_public_markets(tmp_path,1250)==["gate:A"]
