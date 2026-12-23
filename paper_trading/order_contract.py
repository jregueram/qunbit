"""Deterministic paper commit deadline and explicit venue capability subset.

The paper simulator is an immediate, atomic full-depth settlement. A local
authorization deadline is never a brokerage time-in-force. No private API
or live exchange transport is enabled here.
Sources: LEAN 58c3d0e53eae4e39b51afab36c58bba6a5fdd680 (2026-12-08);
Kraken WebSocket v2 add_order; Gate spot API v4; MEXC spot v3 order types;
Alpaca orders. Conservative subsets; unsupported combinations are rejected.
"""
from math import isfinite

CAPABILITIES={
 ("kraken","spot","limit"):frozenset(("GTC","IOC","GTD")),
 ("kraken","spot","market"):frozenset(("IOC",)),
 ("gate","spot","limit"):frozenset(("GTC","IOC","FOK")),
 ("gate","spot","market"):frozenset(("IOC","FOK")),
 ("mexc","spot","limit"):frozenset(("GTC","IOC","FOK")),
 ("mexc","spot","market"):frozenset(("IOC",)),
 ("alpaca_iex","equity","market"):frozenset(("DAY","GTC","IOC","FOK")),
 ("alpaca_iex","equity","limit"):frozenset(("DAY","GTC","IOC","FOK")),
}
# These are LEAN adapter constraints, not claims about direct venue APIs.
LEAN_ADAPTERS=frozenset(("binance","binance_us","binance_coin_m","binance_usds_m","bybit"))

def supported(venue,instrument,order_type,tif,*,adapter="direct",expires_at=None,now=None):
    if adapter=="lean" and venue in LEAN_ADAPTERS:
        return (instrument in ("spot","future") and order_type in ("limit","market","stop_market","stop_limit")
                and tif=="GTC" and expires_at is None)
    if adapter!="direct":return False
    if tif not in CAPABILITIES.get((venue,instrument,order_type),()):return False
    if tif=="GTD":
        return finite(now) and finite(expires_at) and now<expires_at
    return expires_at is None

def finite(n):
    return type(n) in (float,int) and isfinite(n) and n>=0

def commit_error(book,now,*,quote_expires=None,signal_expires=None,grant_issued=None,grant_expires=None):
    """Recheck at commit, not only when the quote or authorization was created."""
    if not finite(now) or not book.current(now):return "stale_quote"
    for label,deadline in (("quote_expired",quote_expires),("signal_expired",signal_expires),("grant_expired",grant_expires)):
        if deadline is not None and (not finite(deadline) or now>=deadline):return label
    if grant_issued is not None and (not finite(grant_issued) or grant_issued>now):return "grant_not_yet_valid"
    return None

def paper_route(venue,order_type="market",tif="IMMEDIATE_ATOMIC",*,mode="paper"):
    """Existing paper routes have no remote order ID or resting exchange order."""
    return mode=="paper" and venue in ("kraken","gate","mexc","alpaca_iex","dukascopy","ibkr_demo","saxo_sim") and order_type=="market" and tif=="IMMEDIATE_ATOMIC"
