import json,sqlite3
from contextlib import closing
from uuid import uuid4
import pytest
from paper_trading import market_feedback119 as m
from paper_trading.native_epoch_execution import NativeEpochExecutor as NE
from scripts.rotate_owner_paper import genesis
from test_owner_rollover109 import campaign


def test_pending_tickets_block(campaign,tmp_path):
    path,epoch=campaign
    with closing(sqlite3.connect(path)) as db,db:
        db.execute("INSERT INTO native_order_tickets VALUES('hold','test','{}',100,0)")
    with pytest.raises(ValueError,match="not_flat"):
        genesis(path,tmp_path/"archive",epoch,str(uuid4()))


@pytest.mark.parametrize("delta,expect",[(2,.9),(86401,1)])
def test_verified_haircut_has_original_expiry(tmp_path,monkeypatch,delta,expect):
    prior=dict(epoch="past",at=100,market="gate:ABC_USDT",base="ABC",currency="USD",fraction=-.03)
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE native_order_fills(receipt TEXT)")
        data=dict(at=101,recent_closed32=[prior,dict(prior,base="Q")])
        monkeypatch.setattr(NE,"epoch",staticmethod(lambda db:("now",data)))
        assert m.read(db,tmp_path,"now",prior["market"],"ABC",100+delta)["size_factor"]==expect
        with pytest.raises(ValueError,match="epoch_mismatch"):
            m.read(db,tmp_path,"past",prior["market"],"ABC",100+delta)
