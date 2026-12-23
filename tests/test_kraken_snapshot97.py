from decimal import Decimal as D
from datetime import datetime,timezone
from copy import deepcopy
from dataclasses import replace
from contextlib import closing
import json,sqlite3
import pytest
from paper_trading.kraken_snapshot97 import from_message,checksum
from paper_trading.native_currency import NativeQuote,NativeInputError
from test_native_epoch_authorization88 import Producer
from test_native_epoch_rehearsal88 import NOW

ROW={"venue":"kraken","market_key":"kraken:XUSD","market_id":"XUSD","base":"X","quote":"USD","manual_available":True}

def message(at=NOW-1):
    a=[["5.0000","1.000"],["5.0050","10.000"]];b=[["4.9900","1.000"],["4.9800","10.000"]]
    return {"channel":"book","type":"snapshot","data":[{"symbol":"X/USD",
             "timestamp":datetime.fromtimestamp(at,timezone.utc).isoformat(),"checksum":checksum(a,b),
             "asks":[{"price":D(p),"qty":D(q)} for p,q in a],"bids":[{"price":D(p),"qty":D(q)} for p,q in b]}]}

def test_reject_stale_future_wrong_symbol_and_bad_crc():
    for value,reason in [(message(NOW-61),"native_stale"),(message(NOW+1),"future_timestamp")]:
        with pytest.raises(NativeInputError,match=reason):from_message(ROW,value,NOW)
    for field,value,reason in [("symbol","Y/USD","snapshot_identity"),("checksum",0,"snapshot_checksum")]:
        raw=message();raw["data"][0][field]=value
        with pytest.raises(NativeInputError,match=reason):from_message(ROW,raw,NOW)
    depth=from_message(ROW,message(),NOW)
    assert depth.top(NOW).bid_at==NOW-1
    with pytest.raises(NativeInputError,match="native_stale"):depth.top(NOW+61)
    corrupt=deepcopy(depth.proof);corrupt["asks"][0][1]="1000.000"
    with pytest.raises(NativeInputError,match="snapshot_checksum"):replace(depth,proof=corrupt).top(NOW)

class SnapshotExecution(Producer):
    def test_roundtrip_and_persistent_checksum(self):
        depth=from_message(ROW,message(self.now-1),self.now)
        q=NativeQuote(depth.venue,depth.market,depth.base,depth.currency,depth.top(self.now))
        t=self.e.quote(q,"buy","2",self.p,depth=depth,**self.rules)
        self.a.authorize("snapshot-buy-01",t["ticket_id"],self.signal(t))
        r=self.e.execute("snapshot-buy-01",t["ticket_id"],q,self.p,depth=depth,**self.rules)
        assert r["depth_snapshot"]==depth.proof
        assert t["intent"]["depth_snapshot"]==depth.proof
        s=self.e.quote(q,"sell","2",self.p,depth=depth,**self.rules)
        self.a.authorize("snapshot-sell-01",s["ticket_id"],self.signal(s))
        sold=self.e.execute("snapshot-sell-01",s["ticket_id"],q,self.p,depth=depth,**self.rules)
        assert sold["fill"]["side"]=="sell" and self.e.verify()["fills"]==2
        assert self.e.verify()["positions"]==0
        # A new receipt with a corrupted level cannot pass replay even if its
        # generic digest is recomputed.
        from paper_trading.native_cutover_preflight import fingerprint
        with closing(sqlite3.connect(self.path)) as db,db:
            key,raw=db.execute("SELECT request_id,receipt FROM native_order_fills ORDER BY rowid DESC LIMIT 1").fetchone()
            body=json.loads(raw);body["depth_snapshot"]["checksum"]^=1
            db.execute("UPDATE native_order_fills SET receipt=?,digest=? WHERE request_id=?",(json.dumps(body),fingerprint(body),key))
        with pytest.raises(NativeInputError,match="snapshot_checksum"):self.e.verify()
