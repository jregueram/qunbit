from contextlib import closing
import json

import pytest

from learning.hybrid_tournament_v93 import Tournament
from learning.timed_probes import observe
from scripts import paired_archive as arc
from tests.test_paired15 import snapshot,mark

DAY = "1970-01-01"
FINAL = arc.DAY+arc.FINALITY


def populate(source):
    with closing(Tournament(source).connect()) as db,db:
        observe(db,snapshot())
        observe(db,snapshot(12010,cycle="2"),readings=[
                dict(received=12005,expires=12300,limit=0,provider="fake_test_fixture",input_hash="0"*64)])
        observe(db,snapshot(12300))
        mark(db,12911)
        mark(db,13200,bid="10.7",ask="10.8")
        observe(db,snapshot(13500))
        mark(db,14400,bid="9.5",ask="9.6")


def test_immutable_export_replay_verifies_offline(tmp_path):
    source,backup=tmp_path/"source",tmp_path/"backup"
    populate(source)
    before=arc.file_hash(source/arc.p.FILE)
    result=arc.export_day(source,backup,DAY,FINAL)
    assert result["rows"]==4 and result["created"] and result["verified"]
    assert result["counts"]["USD"]==dict(extra_physical=1,tracked=3,priced=3)
    assert result["counts"]["USDT"]=={}
    assert "kraken" not in json.dumps(result)
    local=result["cohorts"]["USD"]["five_local"]
    assert local["eligible"]==3 and local["nonoverlap_selected"]==2
    assert local["models"]["classic"]["nonoverlap"]["max_drawdown_pct"]>0
    assert local["models"]["classic"]["nonoverlap"]["ending"]<100
    assert local["models"]["cash"]["mean_net"]==0
    assert local["models"]["cash"]["fees"]==0
    assert local["models"]["classic"]["fees"]==.30
    physical=result["cohorts"]["USD"]["six_physical"]
    assert physical["models"]["classic_qpu"]["mean_delta_classic"]<0
    again=arc.export_day(source,backup,DAY,FINAL)
    assert again==dict(result,created=False)
    assert arc.file_hash(source/arc.p.FILE)==before
    pin=result["manifest_sha256"]
    assert arc.verify(backup,DAY,pin)["manifest_sha256"]==pin
    with pytest.raises(ValueError,match="pinned_digest"):
        arc.verify(backup,DAY,"f"*64)
    with closing(Tournament(source).connect()) as db,db:
        observe(db,snapshot(17400))
    with pytest.raises(ValueError,match="source_changed"):
        arc.export_day(source,backup,DAY,FINAL)
    assert arc.verify(backup,DAY,pin)["rows"]==4


def test_partial_day_and_missing_quotes_are_not_backfilled(tmp_path):
    source,backup=tmp_path/"source",tmp_path/"backup"
    with closing(Tournament(source).connect()) as db,db:
        observe(db,snapshot())
        observe(db,snapshot(12300))
        mark(db,13200)
    assert arc.summarize(source,DAY,13049)["rows"]==0
    early=arc.summarize(source,DAY,13051)
    assert early["rows"]==1 and early["counts"]["USD"]["priced"]==0
    with pytest.raises(ValueError,match="utc_day_not_final"):
        arc.export_day(source,backup,DAY,FINAL-1)
    info=arc.export_day(source,backup,DAY,FINAL)
    cohort=info["cohorts"]["USD"]["five_local"]
    assert cohort["nonoverlap_missing"]==1 and cohort["priced"]==1
    assert cohort["models"]["classic"]["nonoverlap"]=={"status":"incomplete_quotes"}


def test_bad_evidence_aborts_without_publishing(tmp_path):
    source,backup=tmp_path/"source",tmp_path/"backup"
    populate(source)
    with closing(Tournament(source).connect()) as db,db:
        db.execute("update paired15 set pnl='[]'")
    with pytest.raises(ValueError,match="invalid_exit_cost"):
        arc.export_day(source,backup,DAY,FINAL)
    assert not arc.partition(backup,DAY).exists()


def test_corruption_is_detected_and_never_overwritten(tmp_path):
    source,backup=tmp_path/"source",tmp_path/"backup"
    populate(source)
    arc.export_day(source,backup,DAY,FINAL)
    file=arc.partition(backup,DAY)/arc.STREAM
    damaged=file.read_bytes()[:-10]
    file.write_bytes(damaged)
    with pytest.raises(ValueError,match="compressed_digest"):
        arc.export_day(source,backup,DAY,FINAL)
    assert file.read_bytes()==damaged


def test_risk_metrics_do_not_invent_missing_denominators():
    assert arc.risk([0,0])["sharpe_per_case"] is None
    assert arc.risk([0,0])["sortino_per_case"] is None
    assert arc.risk([1,2])["profit_factor"] is None
    assert arc.risk([1,-.5])["profit_factor"]==2
    assert arc.risk([1,-.5])["expectancy"]==.25
    assert arc.risk([-10]*12)["status"]=="insufficient_fixed_budget"
    with pytest.raises(ValueError):
        arc.period("../1970-01-01")
