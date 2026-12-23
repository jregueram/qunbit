"""Alpaca Paper read-only connection and owner-only IEX research.

No submit/cancel/transfer API; never merge an external paper account with
the sealed Qunbit owner ledger. All credentials stay on the HP.
"""
from pathlib import Path
from contextlib import closing
from decimal import Decimal
from urllib.parse import urlencode
from urllib.error import HTTPError
import json,logging,os,sqlite3,threading,time
from tempfile import NamedTemporaryFile

ROOT=Path(__file__).resolve().parents[1]
PAPER="https://paper-api.alpaca.markets/v2"
DATA="https://data.alpaca.markets/v2"
SYMBOLS=("AAPL","MSFT","NVDA","AMZN","GOOGL","META","JPM","SPY","VOO","VTI","VT","QQQ","BND")
from backend.equity_routes124 import EXPECTED
CORE=SYMBOLS+("IEF","GLD","SLV")
SYMBOLS=CORE+tuple(k for k in EXPECTED if k not in CORE)
LOG=logging.getLogger(__name__)
# Discovery hints only. The order path always requests a separate fresh book.
_asks={}


def recent_ask(symbol,now):
    item=_asks.get(symbol)
    if item and 0<=now-item[0]<=90:return item[1]
STATUS="alpaca-paper-status99.json"
VAULT="alpaca-paper.vault"
def headers(directory=None):
    """Use only the established local credential sources; never expose keys."""
    directory=Path(directory) if directory is not None else ROOT/"data/qunbit-v02"
    path=directory/VAULT
    if path.is_file():
        try:
            from backend.personal_finance import unseal
            obj=unseal(path.read_bytes())
            if obj.get("kind")!="alpaca-paper-v1":return None
            key,secret=obj.get("key"),obj.get("secret")
        except (OSError,ValueError,TypeError,RuntimeError,AttributeError):return None
    else:
        key,secret=os.environ.get("APCA_API_KEY_ID"),os.environ.get("APCA_API_SECRET_KEY")
    if not all(isinstance(x,str) and 1<=len(x)<=200 and not any(c.isspace() for c in x) for x in (key,secret)):
        return None
    return {"APCA-API-KEY-ID":key,"APCA-API-SECRET-KEY":secret}

def base_status():
    return {"provider":"Alpaca","environment":"paper","feed":"iex","state":"credentials_required",
            "checked_at":None,"authenticated":False,"market_open":None,"data_available":False,
            "execution_authority":False,"orders_enabled":False,"wallet_scope":"separate_external_paper",
            "symbols_configured":len(SYMBOLS),"symbols_observed":0,"fresh_symbols":0,"tradable_symbols":0,"fractionable_symbols":0}

def save(directory,obj):
    path=Path(directory)/STATUS
    # No account id, credentials, balance, raw quote or response bodies.
    with NamedTemporaryFile(dir=path.parent,delete=False) as f:
        f.write(json.dumps(obj,sort_keys=True,allow_nan=False).encode())
        f.flush();os.fsync(f.fileno())
        tmp=Path(f.name)
    tmp.replace(path)

def status(directory,now=None):
    directory=Path(directory);now=time.time() if now is None else now
    p=directory/STATUS
    try:
        body=json.loads(p.read_bytes())
        allowed=set(base_status())|{"next_open","next_close","error_code","last_quote_at","research","asset_checked_at","eligible_iex","history_ready","opening_forecast"}
        if not isinstance(body,dict) or body.get("environment")!="paper" or body.get("feed")!="iex":
            raise ValueError("invalid status")
        out=base_status()|{k:v for k,v in body.items() if k in allowed}
        out["execution_authority"]=False;out["orders_enabled"]=False
        if not isinstance(out["checked_at"],(int,float)) or not 0<=now-out["checked_at"]<=300:
            out.update(state="verification_stale",authenticated=False,data_available=False,market_open=None)
        return out
    except (OSError,ValueError,TypeError):
        out=base_status()
        if headers(directory):out["state"]="credentials_present_not_verified"
        return out

def verified_clock(at,received,clock):
    """Wait only on the provider worker for small positive session-clock skew."""
    if at is not None and 0<at-received<=.100:
        delay=at-clock()
        if 0<delay<=.100:time.sleep(delay)
        received=clock()
    if at is None or not 0<=received-at<=30:raise ValueError("market_clock")
    return received


def probe(directory,*,read=None,clock=time.time,previous=None):
    """Only GETs to fixed paper/data endpoints; fail closed on every error."""
    if read is None:
        from backend.cross_assets import _read
        read=_read
    out=base_status();out["checked_at"]=clock()
    h=headers(directory)
    if not h:return out
    try:
        account,_=read(PAPER+"/account",h)
        if account.get("status")!="ACTIVE" or account.get("currency")!="USD":
            out["state"]="paper_account_unavailable";return out
        out.update(state="paper_authenticated",authenticated=True)
        if account.get("trading_blocked") is not False or account.get("account_blocked") is not False:
            out["state"]="paper_account_restricted"
        market,t=read(PAPER+"/clock",h)
        from backend.cross_assets import _dated
        at=_dated(market.get("timestamp"));close=_dated(market.get("next_close"))
        t=verified_clock(at,t,clock)
        out["market_open"]=bool(market.get("is_open") is True and close and t<close)
        for k in ("next_open","next_close"):
            v=market.get(k)
            if _dated(v) is not None:out[k]=v
        # Asset metadata is not inferred from the ticker symbol.
        old=previous or {}
        if "eligible_iex" in old and old.get("asset_checked_at") is not None and 0<=t-old["asset_checked_at"]<3600:
            for k in ("asset_checked_at","tradable_symbols","fractionable_symbols","eligible_iex"):
                out[k]=old[k]
        else:
            tradable=fractionable=0
            out["eligible_iex"]=[]
            for symbol in SYMBOLS:
                try:asset,_=read(PAPER+"/assets/"+symbol,h)
                except HTTPError as exc:
                    if exc.code==404:continue
                    raise
                if (asset.get("symbol")==symbol and asset.get("class")=="us_equity"
                        and asset.get("status")=="active" and asset.get("tradable") is True):
                    out["eligible_iex"].append(symbol)
                    tradable+=1
                    fractionable+=asset.get("fractionable") is True
            out.update(asset_checked_at=clock(),tradable_symbols=tradable,fractionable_symbols=fractionable)
        payload,received=read(DATA+"/stocks/quotes/latest?"+urlencode({"symbols":",".join(SYMBOLS),"feed":"iex"}),h)
        quotes=payload.get("quotes")
        if not isinstance(quotes,dict):raise ValueError("quote_schema")
        observed=[]
        for symbol in SYMBOLS:
            q=quotes.get(symbol) or {};qt=_dated(q.get("t"))
            if qt is None or not 0<=received-qt:continue
            try:
                bid,ask=Decimal(str(q.get("bp"))),Decimal(str(q.get("ap")))
                if not bid.is_finite() or not ask.is_finite() or not 0<bid<=ask:continue
            except (ArithmeticError,ValueError):continue
            if 0<=received-qt<=30:_asks[symbol]=(qt,ask)
            observed.append(qt)
        out["symbols_observed"]=len(observed)
        out["fresh_symbols"]=sum(0<=received-t<=30 for t in observed)
        out["data_available"]=bool(observed)
        if observed:out["last_quote_at"]=max(observed)
        if out["state"]=="paper_authenticated":
            out["state"]="paper_data_ready" if out["fresh_symbols"] and out["market_open"] else "paper_market_closed" if not out["market_open"] else "paper_data_unavailable"
    except HTTPError as e:
        out.update(state="authentication_failed" if e.code==401 else "data_permission_denied" if e.code==403 else "rate_limited" if e.code==429 else "provider_unavailable",
                   error_code=e.code,data_available=False)
        if e.code==401:out["authenticated"]=False
    except (OSError,ValueError,TypeError,KeyError,AttributeError,ArithmeticError):
        out.update(state="provider_unavailable",data_available=False)
    out["checked_at"]=clock()
    return out

def collect_research(directory,out,index,*,clock=time.time):
    if out.get("state")!="paper_data_ready" or not out.get("market_open"):return
    from backend.cross_assets import closed_bars
    from learning.native_horizons95 import observe,report
    folder=Path(directory)/"alpaca-research99"
    folder.mkdir(exist_ok=True)
    # Rotate two symbols per cycle. No paid feed, no future labels, no fills.
    for offset in range(2):
        symbol=SYMBOLS[(index+offset)%len(SYMBOLS)]
        try:
            bars=closed_bars(dict(venue="alpaca_iex",market_id=symbol,market_key="alpaca_iex:"+symbol),clock(),count=64)
            if bars:
                observe(folder,dict(at=clock(),market="alpaca_iex:"+symbol,currency="USD",
                    closed_bars=[list(b) for b in bars],fee_fraction=0.))
        except (OSError,ValueError,TypeError,KeyError,sqlite3.Error,ArithmeticError):continue
    out["research"]=report(folder)
class Worker:
    def __init__(self,directory):
        self.directory=Path(directory);self.stop=threading.Event()
        self.thread=threading.Thread(target=self.run,name="alpaca-paper-readonly",daemon=True)
    def start(self):self.thread.start()
    def close(self):self.stop.set();self.thread.join(3)
    def run(self):
        previous={};index=0;metadata={}
        while not self.stop.is_set():
            try:
                out=probe(self.directory,previous=metadata)
                if out.get("asset_checked_at") and out.get("eligible_iex"):metadata=out
                # Publish account/connectivity independently of research delays.
                save(self.directory,out)
                try:
                    from paper_trading.native_iex import refresh,ready_symbols,warm_open
                    refresh(time.time(),out.get("eligible_iex",[]))
                    out["history_ready"]=ready_symbols(time.time())
                    out["opening_forecast"]=warm_open(time.time())
                except Exception as exc:
                    LOG.warning("IEX history unavailable: %s",type(exc).__name__)
                collect_research(self.directory,out,index)
                if "research" not in out:
                    from learning.native_horizons95 import report
                    out["research"]=report(self.directory/"alpaca-research99")
                save(self.directory,out)
                previous=out;index=(index+2)%len(SYMBOLS)
            except Exception as e:LOG.warning("Alpaca paper check deferred: %s",type(e).__name__)
            now=time.time()
            from backend.cross_assets import _dated
            opening=_dated(previous.get("next_open")) or 0
            wait= min(120,max(.5,opening-now+.25)) if opening>now else 120
            if 0<=now-opening<300:wait=3
            if previous.get("market_open"):
                wait=min(30,max(2,302-now%300))
                if previous.get("state")=="paper_data_unavailable":wait=5
            if self.stop.wait(wait):break
