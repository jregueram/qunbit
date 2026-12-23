from contextlib import closing
from pathlib import Path
import sqlite3
from uuid import uuid4

import pytest

from paper_trading import native_owner_activation
from paper_trading.native_owner_runtime import SCHEMA
from scripts import native_owner_cutover as cutover
from scripts.rotate_owner_paper import genesis
from test_native_epoch_rehearsal88 import fixture


@pytest.fixture
def campaign(tmp_path, monkeypatch):
    path = tmp_path / "data/qunbit-v02/paper_v2.sqlite3"
    fixture(path)
    monkeypatch.setattr(cutover, "ROOT", tmp_path)
    monkeypatch.setattr(native_owner_activation, "ROOT", tmp_path)
    cutover.migrate(path, fresh_start=True)
    with closing(sqlite3.connect(path)) as db, db:
        epoch = db.execute("SELECT plan_sha FROM native_epoch").fetchone()[0]
        db.execute(SCHEMA)
        db.execute("INSERT INTO native_runtime_cycles VALUES(123,?,1,2,'100','observed','{}')",(epoch,))
        db.execute("CREATE TABLE native_exit_study(memory TEXT)")
        db.execute("INSERT INTO native_exit_study VALUES('prior paper observation')")
    with closing(sqlite3.connect(path.parent/"agents.sqlite3")) as registry,registry:
        registry.executescript("CREATE TABLE cycles(cycle TEXT); CREATE TABLE committee_reports(cycle TEXT);"
                               "INSERT INTO cycles VALUES('study'),('125'); INSERT INTO committee_reports VALUES('176')")
    return path, epoch


@pytest.mark.parametrize("capital",["100.00","2000.00"])
def test_rotate_replay_and_history(campaign,tmp_path,capital):
    path, epoch = campaign
    request = str(uuid4())
    result=genesis(path,tmp_path/"archives",epoch,request,capital=capital)
    assert result["epoch"] != epoch and result["cash"] == [("kraken","USD",capital)]
    assert not any(result["counts"].values())
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT memory FROM native_exit_study").fetchone()==("prior paper observation",)
        assert db.execute("SELECT json_extract(plan_json,'$.previous_cycle_high_water') FROM native_epoch").fetchone()==(176,)
    with closing(sqlite3.connect(Path(result["archive"]).as_uri()+"?mode=ro",uri=True)) as db:
        assert db.execute("SELECT plan_sha FROM native_epoch").fetchone()==(epoch,)
    assert genesis(path,tmp_path/"archives",epoch,request)["status"]=="already_committed"
    with pytest.raises(ValueError,match="epoch_changed"):
        genesis(path,tmp_path/"archives",epoch,str(uuid4()))


def test_interrupted_genesis_rolls_back_old_epoch(campaign,tmp_path):
    path, epoch = campaign
    with closing(sqlite3.connect(path)) as db,db:
        db.execute("CREATE TRIGGER inject_failure BEFORE INSERT ON native_epoch BEGIN SELECT RAISE(ABORT,'injected failure'); END")
    with pytest.raises(sqlite3.IntegrityError,match="injected failure"):
        genesis(path,tmp_path/"archives",epoch,str(uuid4()))
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT plan_sha FROM native_epoch").fetchone()==(epoch,)
        assert db.execute("SELECT COUNT(*) FROM native_runtime_cycles").fetchone()==(1,)
        assert db.execute("SELECT scope FROM native_authority_scope").fetchone()==("owner",)
        assert db.execute("SELECT amount FROM native_cash").fetchone()==("100.00",)
