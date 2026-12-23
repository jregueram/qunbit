"""Currency-explicit public comparisons; never reinterpret historical CHF jobs."""
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import json
import logging
import time

# Exact venue pair identities. USD and USDT are different quotations.
MARKETS={
    "BTC/USD":("kraken","XXBTZUSD"),
    "ETH/USD":("kraken","XETHZUSD"),
    "EUR/USD":("kraken","ZEURZUSD"),
    "USDT/USD":("kraken","USDTZUSD"),
    "BTC/USDT":("gate","BTC_USDT"),
    "ETH/USDT":("gate","ETH_USDT"),
}
LOG=logging.getLogger(__name__)

def enabled(directory):
    try:
        return json.loads((Path(directory)/"native-comparison-policy.json").read_bytes())=={"reference":"USD","crypto_reference":"USDT"}
    except (OSError,ValueError,TypeError):
        return False

def source_for(instrument):
    item=MARKETS.get(instrument)
    if not item:return None
    return f"{'Kraken' if item[0]=='kraken' else 'Gate'} OHLC, {instrument}, 5 min"

def is_native(payload):
    source=source_for(payload.get("instrument"))
    return source is not None and payload.get("source")==source

def collect(now,fetch=None):
    from backend.cooperative_compute import _public_payload
    if fetch is None:
        from paper_trading.universe_strategy import candles
        fetch=candles
    def one(item):
        instrument,(venue,market)=item
        try:
            rows=fetch({"venue":venue,"market_id":market,"market_key":venue+":"+market},count=33)
            end=time.time()
            source=source_for(instrument)
            observed=[(t,p,source) for t,p,known,*_ in reversed(rows) if t<=known<=end]
            return instrument,_public_payload(instrument,observed,end,explicit_source=source)
        except (OSError,ValueError,TypeError,KeyError):
            LOG.warning("No fresh native public candles: %s",instrument)
            return instrument,None
    with ThreadPoolExecutor(max_workers=3) as executor:
        return {k:v for k,v in executor.map(one,MARKETS.items()) if v}
