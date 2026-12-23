from decimal import Decimal
from pathlib import Path
import json,sqlite3
from contextlib import closing
from paper_trading.native_cutover_preflight import read_snapshot
from paper_trading.native_owner_activation import admit
from paper_trading.native_epoch_authorization import NativeRehearsalAuthority
from paper_trading.native_currency import NativeInputError
from scripts import native_owner_cutover as cutover
from paper_trading import native_owner_activation as activation
from test_native_epoch_rehearsal88 import fixture
import pytest

def test_explicit_new_owner_campaign_preserves_previous_epoch(tmp_path,monkeypatch):
    folder=tmp_path/"data/qunbit-v02";path=folder/"paper_v2.sqlite3"
    fixture(path)
    monkeypatch.setattr(activation,"ROOT",tmp_path)
    monkeypatch.setattr(cutover,"ROOT",tmp_path)
    with closing(sqlite3.connect(path)) as db,db:
        db.execute("UPDATE wallet SET units=9000 WHERE asset='CHF'")
        db.execute("INSERT INTO wallet VALUES('@gate:X_USDT',100000000)")
        db.execute("INSERT INTO market_fills VALUES('old','@gate:X_USDT','buy',100000000,990,10)")
        db.execute("INSERT INTO market_instruments VALUES('@gate:X_USDT','gate:X_USDT','X')")
    old=read_snapshot(path)
    result=cutover.migrate(path,fresh_start=True)
    assert result["source_preserved"] and result["equity_usd"]=="100.00"
    assert result["positions"]==0 and result["archived_positions"]==1
    assert result["simulated_sales"]==0 and result["history_fills"]==1
    assert admit(path)
    assert read_snapshot(path)["source_sha256"]==old["source_sha256"]
    assert Path(result["backup"]).is_file()
    authority=NativeRehearsalAuthority(path,account_scope="owner",clock=cutover.time.time)
    state=authority.portfolio_view(account_scope="owner",marks={})
    assert state["mode"]=="paper" and state["reference"]=="USD"
    assert state["equity_usd"]=="100.00" and state["positions"]==[]
    with closing(sqlite3.connect(path)) as db:
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE wallet SET units=0")
    with pytest.raises(NativeInputError):cutover.migrate(path,fresh_start=True)

def test_funded_auto_buy_above_legacy_caps(tmp_path, monkeypatch):
    from paper_trading.native_campaign_risk import check_campaign
    from paper_trading.native_currency import Settlement
    from paper_trading.native_operational_risk import buy_veto
    folder = tmp_path / "data/qunbit-v02"
    path = folder / "paper_v2.sqlite3"
    fixture(path)
    monkeypatch.setattr(activation, "ROOT", tmp_path)
    monkeypatch.setattr(cutover, "ROOT", tmp_path)
    cutover.migrate(path, fresh_start=True)
    with closing(sqlite3.connect(path)) as db:
        plan = json.loads(db.execute("SELECT plan_json FROM native_epoch").fetchone()[0])
        fill = Settlement("kraken", "kraken:XUSD", "X", "USD", "buy",
                          Decimal(8), Decimal(5), Decimal(40), Decimal(".10"))
        check_campaign(db, plan, {}, None, fill, 10000, 10000)
        with pytest.raises(NativeInputError, match="campaign_asset_limit"):
            check_campaign(db, plan, {}, None, fill, 10000, 10000, manual=True)
        risk = dict(peak_usd_minor=12500, day_open_usd_minor=12000)
        assert buy_veto(db, plan, risk, 10000, 9990, 4010, 10000) is None
        assert buy_veto(db, plan, risk, 10000, 9990, 4010, 10000, manual=True)
