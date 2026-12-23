from datetime import datetime,timezone
from urllib.error import HTTPError
import json
from backend import alpaca_paper99 as a

NOW=1796939700.
def stamp(t):return datetime.fromtimestamp(t,timezone.utc).isoformat()
def fake_headers(monkeypatch):
    monkeypatch.setattr(a,"headers",lambda *args:{"APCA-API-KEY-ID":"fixture-key","APCA-API-SECRET-KEY":"fixture-secret"})
def provider(*,opened=True,quote_age=1):
    calls=[]
    def read(url,h):
        calls.append(url)
        assert url.startswith((a.PAPER+"/",a.DATA+"/"))
        assert "orders" not in url and "transfers" not in url
        if url==a.PAPER+"/account":
            return {"status":"ACTIVE","currency":"USD","trading_blocked":False,"account_blocked":False,"equity":"100000","id":"fixture-private"},NOW
        if url==a.PAPER+"/clock":
            return {"timestamp":stamp(NOW),"is_open":opened,"next_close":stamp(NOW+1800),"next_open":stamp(NOW+86400)},NOW
        if url.startswith(a.PAPER+"/assets/"):
            return {"symbol":url.rsplit("/",1)[1],"class":"us_equity","status":"active","tradable":True,"fractionable":True},NOW
        assert "feed=iex" in url
        return {"quotes":{"AAPL":{"t":stamp(NOW-quote_age),"bp":100,"ap":100.1}}},NOW
    return read,calls

def test_missing_credentials_makes_no_http_call(tmp_path,monkeypatch):
    monkeypatch.setattr(a,"headers",lambda *args:None)
    def denied(*args):raise AssertionError("network used without credentials")
    x=a.probe(tmp_path,read=denied,clock=lambda:NOW)
    assert x["state"]=="credentials_required" and not x["authenticated"] and not x["orders_enabled"]

def test_paper_verified_data_fresh_and_no_private_fields(tmp_path,monkeypatch):
    fake_headers(monkeypatch)
    read,calls=provider()
    x=a.probe(tmp_path,read=read,clock=lambda:NOW)
    assert x["authenticated"] and x["state"]=="paper_data_ready"
    assert x["fresh_symbols"]==1 and x["fractionable_symbols"]==len(a.SYMBOLS)
    assert not x["orders_enabled"] and x["wallet_scope"]=="separate_external_paper"
    a.save(tmp_path,x)
    raw=(tmp_path/a.STATUS).read_text()
    assert not any(t in raw for t in ("fixture-key","fixture-secret","fixture-private","100000"))
    assert a.status(tmp_path,now=NOW)["authenticated"]
    assert a.status(tmp_path,now=NOW+301)["state"]=="verification_stale"
    assert not a.status(tmp_path,now=NOW+301)["authenticated"]
    assert calls[0]==a.PAPER+"/account"

def test_market_closed_and_old_quote_not_executable(tmp_path,monkeypatch):
    fake_headers(monkeypatch)
    read,_=provider(opened=False,quote_age=3600)
    x=a.probe(tmp_path,read=read,clock=lambda:NOW)
    assert x["authenticated"] and x["state"]=="paper_market_closed"
    assert x["fresh_symbols"]==0 and not x["execution_authority"]
    read,_=provider(opened=True,quote_age=3600)
    x=a.probe(tmp_path,read=read,clock=lambda:NOW)
    assert x["state"]=="paper_data_unavailable" and not x["orders_enabled"]

def test_authentication_failed_and_no_fallback_to_live(tmp_path,monkeypatch):
    fake_headers(monkeypatch)
    calls=[]
    def read(url,h):
        calls.append(url);raise HTTPError(url,401,"unauthorized",None,None)
    x=a.probe(tmp_path,read=read,clock=lambda:NOW)
    assert calls==[a.PAPER+"/account"] and x["state"]=="authentication_failed"
    assert not x["authenticated"] and not x["orders_enabled"]

def test_asset_cache_does_not_skip_account_check(tmp_path,monkeypatch):
    fake_headers(monkeypatch);read,calls=provider()
    x=a.probe(tmp_path,read=read,clock=lambda:NOW)
    calls.clear()
    y=a.probe(tmp_path,read=read,clock=lambda:NOW,previous=x)
    assert y["fractionable_symbols"]==len(a.SYMBOLS)
    assert len(calls)==3 and calls[0]==a.PAPER+"/account"
