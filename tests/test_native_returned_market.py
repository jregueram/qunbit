"""A result can request a fresh look, never an order or another submission."""
from contextlib import closing
import json
import sqlite3
import pytest
from backend import native_quantum as nq
from test_native_discovery import NOW, owner, row, Catalog, UniverseStrategy
from types import SimpleNamespace
from unittest.mock import patch

def populate(tmp_path,monkeypatch,*,provider="ibm",side="buy",epoch="epoch",wrong=False):
    bar=int(NOW//300)*300
    market="mexc:XUSDT"
    spec={"hash":"test","last":bar}
    op=(nq.digest([market,side,spec]),bar+330,spec)
    key=(tmp_path.resolve(),epoch,market,side,"series")
    monkeypatch.setattr(nq,"_ready",{key:op})
    # These minimal tables intentionally contain neither counts nor target.
    if provider=="ibm":
        with closing(sqlite3.connect(tmp_path/"qpu-evidence.sqlite3")) as db, db:
            db.execute("CREATE TABLE jobs(input_hash,created,completed,expires,status,job_id)")
            db.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?)",("foreign" if wrong else nq.digest({market:spec}),bar,bar+4,bar+330,"completed","id"))
    else:
        with closing(sqlite3.connect(tmp_path/"belenos-live.sqlite3")) as db, db:
            table="results" if provider=="belenos" else "provider_results"
            db.execute(f"CREATE TABLE {table}(input_hash,received,expires,job_id,backend)")
            db.execute(f"INSERT INTO {table} VALUES(?,?,?,?,?)",("foreign" if wrong else op[0],bar+4,bar+330,"id","qpu:belenos" if provider=="belenos" else "iqm"))
    return market,bar

@pytest.mark.parametrize("provider",["ibm","iqm","belenos"])
def test_one_current_bar_only(tmp_path,monkeypatch,provider):
    m,t=populate(tmp_path,monkeypatch,provider=provider)
    with owner(tmp_path) as a, a.executor.transaction() as db:
        db.execute("CREATE TABLE native_order_tickets(expires,payload)")
        assert nq.returned_market(a,t+3,{}) is None
        assert nq.returned_market(a,t+5,{m:t+1})==(m,t+4)
        assert nq.returned_market(a,t+6,{m:t+4}) is None
        assert nq.returned_market(a,t+300,{}) is None
        db.execute("INSERT INTO native_order_tickets VALUES(?,?)",(t+65,json.dumps(dict(
            epoch_sha256="epoch",issued=t+5,fill=dict(market=m)))))
        assert nq.returned_market(a,t+90,{}) is None

@pytest.mark.parametrize("change",[dict(side="sell"),dict(epoch="other"),dict(wrong=True)])
def test_unrelated_results_ignored(tmp_path,monkeypatch,change):
    m,t=populate(tmp_path,monkeypatch,**change)
    with owner(tmp_path) as a, a.executor.transaction() as db:
        db.execute("CREATE TABLE native_order_tickets(expires,payload)")
        assert nq.returned_market(a,t+5,{}) is None

def test_revisit_cannot_displace_holdings_and_deadlines(tmp_path,monkeypatch):
    m,t=populate(tmp_path,monkeypatch)
    strategy=object.__new__(UniverseStrategy)
    products=[row("H","kraken"),row("D"),row("E","gate"),row("X")]
    strategy.engine=SimpleNamespace(universe=Catalog(products))
    strategy.native_focus=()
    strategy.native_focus_until=NOW+30
    strategy.native_retry={}
    strategy.native_cooldown={}
    strategy.native_last_evaluated={m:t+1}
    with owner(tmp_path,[("kraken","kraken:HUSD","H","USD")]) as a, a.executor.transaction() as db, patch(
            "paper_trading.forward_capture.due_native_symbols",return_value=["mexc:DUSDT"]):
        db.execute("CREATE TABLE native_order_tickets(expires,payload)")
        assert list(strategy.native_rows(a,t+5,limit=2))==["kraken:HUSD","mexc:DUSDT"]
        batch=strategy.native_rows(a,t+5,limit=3)
        assert m in batch and batch[m]["readout_followup"]==t+4
        strategy.native_cooldown[m]=t+300
        assert m not in strategy.native_rows(a,t+7,limit=3)

def test_live_panel_shows_idle_and_escaped_market():
    from scripts.strategy_monitor_report import activity
    a=dict(posiciones=0,pausa=False,ciclos=30,motivos={"native_stale":2},
        ultimo_ciclo="2026-12-20T02:05:00+01:00",
        ultima_ejecucion=dict(fecha="2026-12-19T22:34:50+01:00",lado="sell",mercado="<market>",
                   cantidad="4",moneda="USD",bruto="21.30",comision="0.18"))
    s=activity(dict(observado="2026-12-20T02:05:24+01:00",actividad=a))
    assert "Motor en marcha" in s and "Libro caducado" in s and "Venta" in s
    assert "<market>" not in s and "No hay inventario" in s
    assert "Sin ciclo reciente" in activity(dict(observado="2026-12-20T03:00:24+01:00",actividad=a))
