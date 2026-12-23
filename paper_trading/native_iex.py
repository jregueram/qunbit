"""Owner paper only. Consume the displayed IEX top once, no broker orders."""
from decimal import Decimal as D
from paper_trading.native_currency import NativeInputError

VENUE = "alpaca_iex"


def eligible(authority, now):
    if not getattr(authority, "operational", False) or getattr(authority, "scope", None) != "owner":
        return {}
    from backend.alpaca_paper99 import status, SYMBOLS
    from backend.cross_assets import _dated, STOCKS
    if not hasattr(authority,"directory"):return {}
    s = status(authority.directory, now)
    if not (s.get("authenticated") and s.get("market_open") and s.get("state")=="paper_data_ready"
            and 0 <= now-(s.get("asset_checked_at") or 0) < 3600):
        return {}
    end = _dated(s.get("next_close"))
    if not end or now >= end:
        return {}
    from backend.equity_routes124 import catalog
    from backend.alpaca_paper99 import CORE
    matches=catalog(authority.directory,now)
    rows = {}
    for symbol in SYMBOLS:
        if symbol not in STOCKS or symbol not in s.get("eligible_iex", []):
            continue
        key = VENUE+":"+symbol
        rows[key] = dict(venue=VENUE, market_key=key, market_id=symbol, base=symbol,
                         catalog_isin=matches.get(symbol),entry_enabled=symbol in CORE or symbol in matches,
                         quote="USD", asset_class=STOCKS[symbol][1], manual_available=True,
                         quantity_step="1", min_quantity="1", min_quote="1",
                         catalog_observed_at=s["asset_checked_at"], session_end=end)
    return rows


def top(row, clock):
    from backend.cross_assets import _alpaca, STOCKS
    from paper_trading.native_l2_depth88 import Level, L2
    symbol = row["market_id"]
    if symbol not in STOCKS or row["market_key"] != VENUE+":"+symbol:
        raise NativeInputError("native_catalog_identity")
    try:
        quotes = _alpaca([symbol])
        now = clock()
        if not quotes or not quotes[0]["manual_available"]:
            raise NativeInputError("missing_depth")
        q = quotes[0]
        if not _window or _window[1]!=row["session_end"] or not _window[0]<=q["source_at"]<=q["received_at"]<=now:
            raise NativeInputError("native_stale")
        if q["market_key"] != row["market_key"]:
            raise NativeInputError("native_catalog_identity")
        def level(side):
            return Level(D(str(q[side])), D(str(q[side+"_size"])), q["source_at"])
        return L2(VENUE,row["market_key"],symbol,"USD",q["received_at"],
                  (level("bid"),),(level("ask"),),
                  valid_until=min(q["expires_at"], row["session_end"])).validate(now)
    except NativeInputError:
        raise
    except (OSError,ValueError,TypeError,KeyError,ArithmeticError) as exc:
        raise NativeInputError("provider_depth_missing") from exc

# Published by the existing Alpaca worker. No network I/O in authorization.
_window = None


def refresh(now, symbols):
    global _window
    from datetime import datetime, timezone, timedelta
    from zoneinfo import ZoneInfo
    from urllib.parse import urlencode
    from backend.cross_assets import _dated, _read, ALPACA_CALENDAR, _alpaca_headers, number
    if not symbols:
        return
    tz = ZoneInfo("America/New_York")
    day = datetime.fromtimestamp(now,tz).date()
    h = _alpaca_headers()
    if not h:
        return
    cal,_ = _read(ALPACA_CALENDAR+"?"+urlencode(dict(start=day-timedelta(days=12),end=day)),h)
    if len(cal)<3 or cal[-1]["date"]!=day.isoformat():
        return
    def stamp(d,k):
        return int(datetime.fromisoformat(d["date"]+"T"+d[k]).replace(tzinfo=tz).timestamp())
    spans=[(stamp(d,"open"),stamp(d,"close")) for d in cal[-3:]]
    op,end=spans[-1]
    if not op-5400<=now<end or any(a>=b or a%300 or b%300 for a,b in spans):
        return
    last=max(op,int(now//300)*300)
    slots=[t for a,b in spans for t in range(a+300,min(last,b)+1,300)][-142:]
    if _window and _window[:3]==(op,end,last) and all(k in _window[3] for k in symbols):
        return
    def iso(t):
        return datetime.fromtimestamp(t,timezone.utc).isoformat()
    query=urlencode(dict(symbols=",".join(symbols),timeframe="5Min",feed="iex",
        adjustment="raw",limit=10000,start=iso(slots[0]-300),end=iso(slots[-1]-1)))
    data,received=_read("https://data.alpaca.markets/v2/stocks/bars?"+query,h)
    for _ in range(5):
        if not data.get("next_page_token"):break
        more,received=_read("https://data.alpaca.markets/v2/stocks/bars?"+query+"&"+urlencode({"page_token":data["next_page_token"]}),h)
        for k,values in more["bars"].items():data["bars"].setdefault(k,[]).extend(values)
        data["next_page_token"]=more.get("next_page_token")
    if data.get("next_page_token") or received>=end:return
    ready={}
    for sym in symbols:
        prices={}
        for b in data["bars"].get(sym,[]):
            t=(_dated(b["t"]) or 0)+300
            if t not in slots:continue
            if t in prices or not number(b["v"],True) or not number(b["n"],True) or not number(b["c"],True):
                prices={}
                break
            prices[t]=float(b["c"])
        rows=[]
        for t in reversed(slots):
            if t not in prices:break
            rows.append((t,prices[t],received))
        if len(rows)>=52:
            ready[sym]=tuple(reversed(rows))
    _window=(op,end,last,ready,spans[-2][1])


def ready_symbols(now):
    view=_window
    return sorted(view[3]) if view and now<view[1] and view[2]==max(view[0],int(now//300)*300) else []


def history(symbol,now):
    view=_window
    if view and view[0]<=now<view[1] and view[2]==int(now//300)*300:
        return view[3].get(symbol,())
    return ()


def opening(market,closed,observed,now):
    view=_window
    return bool(view and market.startswith("alpaca_iex:") and view[0]<=observed<=now<view[0]+300
                and closed==view[4] and market.split(":",1)[1] in view[3])


def warm_open(now):
    """Use one existing worker slot per probe. Nothing here issues trading signals."""
    view=_window
    if not view or not view[0]-600<=now<view[0]:
        return {}
    from paper_trading.hybrid_allocation import _job
    import hashlib,json
    result={}
    for sym,bars in sorted(view[3].items()):
        if not bars or bars[-1][0]!=view[4] or bars[-1][2]>now:continue
        request=dict(symbol=VENUE+":"+sym,points=[(float(t),float(p)) for t,p,_ in bars])
        key=hashlib.sha256(json.dumps(request,allow_nan=False).encode()).hexdigest()
        task=_job(request,key)
        if task is None:break
        if not task.done():
            result[sym]="pending"
            break
        result[sym]="ready" if not task.cancelled() and task.exception() is None else "unavailable"
    return result
