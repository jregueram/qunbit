"""HP-only authorization across the whole five-minute input, including LYN."""
import json
import sqlite3
from contextlib import closing
from unittest.mock import patch

import pytest

from backend.qwen_peer import await_pretrade, request, schema
from backend.identity import Denied
from learning.qwen_rules import record_decision

BAR = 1797376200
NOW = BAR + 288


def proposal(root, now=NOW, side="buy"):
    (root/"qwen-pretrade.json").write_text(json.dumps({"owner":"o","devices":["tablet"]}))
    request(root,"o",dict(action="peer_task",device_id="tablet"),now)
    forecast = dict(model_input_digest="m",bar_sha256="b",
                    entry_reference=dict(closed_at=BAR, known_at=now-1))
    return dict(at=now,market="mexc:LYNUSDT",side=side,quantity="3474.33",action="pass",physical=[],
                native_authorization=dict(account_scope="owner",intent=dict(epoch_sha256="E")),
                evidence=dict(route="native_epoch_rehearsal",expires=now+30,
                              book=dict(ask_at=now-.2,bid_at=now-.2),native_forecast=forecast))


@pytest.mark.parametrize("age",[1,100,275,278,288,299])
@pytest.mark.parametrize("side",["buy","sell"])
def test_hp_does_not_consult_mobile_even_if_present(tmp_path,age,side):
    now=BAR+age
    decision=proposal(tmp_path,now,side)
    with patch("backend.peer_priority119.earlier",side_effect=AssertionError("mobile dependency")), \
         patch("backend.qwen_peer._optional_devices",side_effect=AssertionError("roster dependency")):
        result=await_pretrade(tmp_path,"native-window",decision,lambda:now)
    proof=result["pretrade_consensus"]
    assert proof["hp_opinion"]=="PASS" and proof["peer_review"]=="hp_only"
    assert result["action"]=="pass" and proof["votes"]==[]
    with closing(sqlite3.connect(tmp_path/"qwen-final.sqlite3")) as db:
        raw=db.execute("select body from decision_history where rowid=?", (proof["seq"],)).fetchone()[0]
        assert not json.loads(raw)["pretrade_required"]["devices"]
    assert request(tmp_path,"o",dict(action="peer_task",device_id="tablet"),now+1)=={"task":None}


@pytest.mark.parametrize("side",["buy","sell"])
def test_still_respects_expiry_and_hp_veto(tmp_path,side):
    d=proposal(tmp_path,side=side)
    assert await_pretrade(tmp_path,"late",d,lambda:NOW+31)["action"]=="wait"
    d.update(action="wait",reason="risk")
    assert await_pretrade(tmp_path,"risk",d,lambda:NOW)["action"]=="wait"
    assert request(tmp_path,"o",dict(action="peer_task",device_id="tablet"),NOW+1)=={"task":None}


@pytest.mark.parametrize("mobile,hp",[("WAIT","pass"),("PASS","wait")])
def test_pre_upgrade_vote_has_no_authority(tmp_path,mobile,hp):
    d=proposal(tmp_path)
    prior=dict(d,at=NOW-5,action="pending",pretrade_required=dict(owner="o",devices=["tablet","other"]))
    record_decision(tmp_path,"legacy",prior)
    with closing(sqlite3.connect(tmp_path/"qwen-final.sqlite3")) as db,db:
        schema(db)
        db.execute("insert into peer_leases values(1,'o','tablet','seed',?,?,?)",(NOW+10,mobile,NOW-.1))
    result=await_pretrade(tmp_path,"new",dict(d,action=hp),lambda:NOW)
    assert result["action"]==hp and result["pretrade_consensus"]["votes"]==[]
    assert request(tmp_path,"o",dict(action="peer_task",device_id="other"),NOW+1)=={"task":None}


def test_pool_only_transport_has_no_access_to_order_journal(tmp_path):
    record_decision(tmp_path,"private",dict(at=NOW,market="X",side="buy",evidence={"expires":NOW+40}))
    body=dict(action="peer_task",device_id="tablet")
    assert request(tmp_path,"o",body,NOW,public_only=True)=={"task":None}
    with pytest.raises(Denied):
        request(tmp_path,"o",dict(action="peer_vote",device_id="tablet",task_id="1",
                token="a"*64,opinion="PASS"),NOW,public_only=True)
    with closing(sqlite3.connect(tmp_path/"qwen-final.sqlite3")) as db:
        assert not db.execute("select 1 from sqlite_master where name='peer_leases'").fetchone()
