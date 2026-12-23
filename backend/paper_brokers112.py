"""Private, read-only broker sessions. Independent of order and valuation threads."""
import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from urllib.error import HTTPError

from backend import alpaca_paper99 as alpaca
from backend.cross_assets import _read, _dated
from backend.personal_finance import unseal
from backend.global_quotes114 import sample, iex_book

ROOT = Path(__file__).resolve().parents[1]
DEMO = "https://demo.trading212.com/api/v0/equity"
SIM = "https://gateway.saxobank.com/sim/openapi"


_calendar_cache={}

def trading212(directory):
    saved = unseal((directory/"trading212-demo.vault").read_bytes())
    if saved["kind"] != "trading212-demo":
        raise ValueError("demo identity")
    key, secret = saved["values"]
    headers = {"Authorization":"Basic "+base64.b64encode(f"{key}:{secret}".encode()).decode()}
    account, _ = _read(DEMO+"/account/summary",headers)
    if not isinstance(account.get("cash"),dict):
        raise ValueError("account schema")
    status=dict(authenticated=True,currency=account["currency"],quote="no_verified_book")
    if time.monotonic()>=_calendar_cache.get("next_instruments",0):
        rows,_=_read(DEMO+"/metadata/instruments",headers)
        from backend.equity_routes124 import matched
        _calendar_cache.update(matches=matched(rows),next_instruments=time.monotonic()+3600,observed=time.time())
    status.update(iex_matches=_calendar_cache["matches"],catalog_at=_calendar_cache["observed"])
    try:
        if time.monotonic() >= _calendar_cache.get("expires",0):
            venues,_=_read(DEMO+"/metadata/exchanges",headers)
            _calendar_cache.update(venues=venues,expires=time.monotonic()+3600)
        venues=_calendar_cache["venues"]
        status["calendars"]=[v["name"] for v in venues if v.get("workingSchedules")]
    except (OSError,ValueError,TypeError,KeyError) as exc:
        status["catalog_error"]=type(exc).__name__
    return status


def saxo(directory):
    token = unseal((directory/"saxo-sim.vault").read_bytes())
    if token["kind"] != "saxo-sim":
        raise ValueError("sim identity")
    headers = {"Authorization":"Bearer "+token["access_token"]}
    account, _ = _read(SIM+"/port/v1/accounts/me",headers)
    if not account.get("Data"):
        raise ValueError("SIM account missing")
    quote, _ = _read(SIM+"/trade/v1/infoprices?Uic=211&AssetType=Stock&FieldGroups=Quote",headers)
    return dict(authenticated=True,shadow=sample(directory,SIM,headers),quote=(quote.get("Quote") or {}).get("PriceTypeBid","unavailable"))


def tws(directory):
    script = ROOT/"backend/ibkr_demo112.py"
    python = ROOT/".venv/Scripts/python.exe"
    proc = subprocess.run([str(python),str(script)],capture_output=True,timeout=50,
                          creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0),check=True)
    return json.loads(proc.stdout)


def iex(directory):
    headers = alpaca.headers(directory)
    if not headers:
        raise FileNotFoundError()
    account, _ = _read(alpaca.PAPER+"/account",headers)
    if account.get("status") != "ACTIVE":
        raise ValueError("inactive")
    market, _ = _read(alpaca.PAPER+"/clock",headers)
    payload, received = _read(alpaca.DATA+"/stocks/quotes/latest?symbols=AAPL,MSFT,SPY,VOO,VEA,VWO,EWJ,EWG,EWP,EWU,EWC,EWA,EWH,INDA,EWZ,GLD,SLV,USO,DBA&feed=iex",headers)
    books = {}
    shadow = {}
    for symbol, row in payload["quotes"].items():
        at = _dated(row.get("t"))
        if at and 0 <= received-at <= 30 and 0 < (row.get("bp") or 0) <= (row.get("ap") or 0):
            if market.get("is_open") is True and symbol not in alpaca.SYMBOLS:
                shadow[symbol]=iex_book(directory,symbol,row)
            books[symbol] = dict(bid=row["bp"],ask=row["ap"],at=at,source="Alpaca IEX")
    return dict(authenticated=True,open=market.get("is_open"),fresh=books,
                usage="owner_paper_iex_and_research",shadow=shadow,received=received)


def global_sim(directory):
    from scripts.global_markets import scan
    venues,countries=scan(directory,limit=2)
    return dict(state="research_only",venues=venues,countries=countries)


class Worker:
    def __init__(self,directory):
        self.directory = Path(directory)
        self.stop = threading.Event()
        self.threads = []

    def start(self):
        from backend.broker_feeds124 import supervise,tws as stream,dukascopy
        self.duk_process=None
        for provider,name in ((stream,"ibkr_demo"),(dukascopy,"dukascopy")):
            t=threading.Thread(target=supervise,args=(self,provider,name),daemon=True,name="paper-"+name)
            self.threads.append(t)
            t.start()
        for provider in (iex,trading212,saxo,global_sim):
            t = threading.Thread(target=self.run,args=(provider,),daemon=True,name="paper-"+provider.__name__)
            self.threads.append(t)
            t.start()

    def close(self):
        self.stop.set()
        if self.duk_process and self.duk_process.poll() is None:self.duk_process.terminate()
        for thread in self.threads:
            thread.join(1)

    def run(self,provider):
        path = self.directory/("paper-"+provider.__name__+"-112.json")
        delay = 120
        while not self.stop.is_set():
            try:
                status = provider(self.directory)
                delay = 300 if provider in (tws,global_sim) else 120
            except FileNotFoundError:
                status = {"state":"configuration_required"}
            except HTTPError as exc:
                status = {"state":"http_error","code":exc.code}
                delay = min(delay*2,900)
            except Exception as exc:
                status = {"state":type(exc).__name__}
                delay = min(delay*2,900)
            status.update(checked=time.time(),orders_enabled=False,retry_seconds=delay)
            try:
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps(status,allow_nan=False),encoding="utf-8")
                os.replace(tmp,path)
            except (OSError,ValueError):
                import logging
                logging.exception("Could not save broker status for %s",provider.__name__)
            self.stop.wait(delay)
