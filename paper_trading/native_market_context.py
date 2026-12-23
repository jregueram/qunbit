"""Build the native scanner context from catalog-backed public books."""
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from paper_trading.native_currency import NativeInputError,NativeQuote,decimal
from paper_trading.native_l2_depth88 import fetch_l2
from paper_trading.native_signal_pipeline import policy_for

_CACHE_LOCK = Lock()
_CACHE_LIMIT = 64

def require(ok,reason):
    if not ok: raise NativeInputError(reason)

def conversion_age(book, now):
    return now-min(book.bids[0].at, book.asks[0].at)


TRANSIENT={"native_conversion_stale","native_stale","stale","missing_depth","provider_depth_missing","native_catalog_stale",
           "native_catalog_identity","future_timestamp","native_quote_expired",
           "snapshot_unavailable","snapshot_rate_limit","snapshot_timestamp"}

def market_context(authority,catalog,row,*,fetch=fetch_l2,partial=False,watch_rows=None):
    if partial and row is not None:raise NativeInputError("partial_context_cannot_execute")
    operational=getattr(authority,"operational",False)
    with authority.executor.transaction(write=False) as db:
        epoch,plan=authority.executor.epoch(db)
        require(epoch==authority.epoch_sha,"native_epoch_changed")
        held=db.execute("SELECT venue,market,base,currency FROM native_positions WHERE units>0").fetchall()
        usdt=any(decimal(a)>0 for a, in db.execute("SELECT amount FROM native_cash WHERE currency='USDT'"))
        from paper_trading import native_eur124 as eur
        euro=eur.receipt(db)
        quarantine=set(plan["risk"].get("unpriced_markets",[]))
    # Quote callbacks may advance during the wallet read. Validate against
    # the actual time of selection, then revalidate the book after fetching.
    now=authority.clock()
    wanted={m:(v,b,c) for v,m,b,c in held}
    key=None
    if row is not None:
        key=row["market_key"]; ident=(row["venue"],row["base"],row["quote"])
        require(wanted.get(key,ident)==ident,"native_market_mismatch")
        wanted[key]=ident
    from paper_trading import usd139
    automatic_fx=operational and usd139.enabled(plan)
    def settlement(m):
        return automatic_fx and m in (cross,eur.KEY[1])
    if usd139.enabled(plan):
        require(key not in usd139.ROUTES.values(),"native_market_not_executable")
        euro=any(c=="EUR" for v,b,c in wanted.values())
    if euro:
        require(key!=eur.KEY[1],"native_market_not_executable")
        wanted[eur.KEY[1]]=("kraken","EUR","USD")
    cross="kraken:USDTZUSD"
    need=usdt or any(c=="USDT" for v,b,c in wanted.values())
    if need:
        require(wanted.get(cross,("kraken","USDT","USD"))==("kraken","USDT","USD"),"native_cross_identity")
        wanted[cross]=("kraken","USDT","USD")
    require(len(wanted)<=32,"native_context_capacity")
    rows={}
    for m,expected in wanted.items():
        if euro and m==eur.KEY[1]:r=eur.row(now)
        elif expected[0] in ("alpaca_iex","ibkr_demo","dukascopy","saxo_sim"):
            if expected[0]=="alpaca_iex":
                from paper_trading.native_iex import eligible
            else:
                from paper_trading.native_fx124 import eligible
            r=eligible(authority,now).get(m)
            if not r:
                if partial:continue
                raise NativeInputError("native_catalog_identity")
        else:
            r=catalog.lookup(m,now)
        if operational and (m in {x[1] for x in held} or m==cross or m==eur.KEY[1]) and hasattr(catalog,"native_reference"):
            if not r or r.get("manual_available") is not True:r=catalog.native_reference(m,now)
        if m in quarantine and m!=key and (r is None or r.get("manual_available") is not True):
            continue
        if not r or r.get("manual_available") is not True:
            if partial:continue
            raise NativeInputError("native_conversion_identity" if settlement(m) else "native_catalog_identity")
        require((r["venue"],r["base"],r["quote"])==expected and r["market_key"]==m and
                r["quote"] in ("USD","USDT","EUR"),"native_catalog_identity")
        seen=r.get("catalog_observed_at")
        if not (type(seen) in (float,int) and 0<=now-seen<21600):
            if partial:continue
            raise NativeInputError("native_catalog_stale")
        rows[m]=r
    if watch_rows is not None:
        require(row is None and partial and operational,"invalid_watch_context")
        watch_rows.update({m:rows[m] for _,m,_,_ in held if m in rows})
    # A short cache avoids refetching the same conversion book for every
    # instrument. The original source timestamps and L2 depth remain intact.
    if fetch is fetch_l2 and getattr(authority,"operational",False):
        protected = set(wanted).union(usd139.ROUTES.values())
        with _CACHE_LOCK:
            cache=getattr(catalog,"_native_depth_cache",None)
            if cache is None:cache={};catalog._native_depth_cache=cache
        def read(r):
            key=r["market_key"]
            with _CACHE_LOCK:
                item=cache.get(key)
            at=authority.clock()
            ttl=20 if item is not None and item.proof is not None else 4
            if (item is not None and 0<=at-item.received<=ttl
                    and (not settlement(key) or conversion_age(item,at)<23)
                    and (watch_rows is None or key not in watch_rows)):
                try:return item.validate(at)
                except NativeInputError:pass
            fresh=fetch_retry(r,prefer_snapshot=bool(item is not None and item.proof is not None))
            if fresh is not None:
                # Refreshing a holding must not evict its conversion book.
                # At most 32 requested instruments plus two routes are pinned.
                with _CACHE_LOCK:
                    if key not in cache and len(cache)>=_CACHE_LIMIT:
                        oldest=min((k for k in cache if k not in protected),
                                   key=lambda k:cache[k].received)
                        del cache[oldest]
                    cache[key]=fresh
            return fresh
    else:
        def read(r):return fetch_retry(r)
    def fetch_retry(r,prefer_snapshot=False):
        can_snapshot=(operational and fetch is fetch_l2 and r["venue"]=="kraken"
                      and (r["market_key"] in (cross,eur.KEY[1]) or r["market_key"] in {x[1] for x in held}))
        fallback=None
        last=None
        def usable(book):
            if settlement(r["market_key"]) and conversion_age(book,authority.clock())>=30:
                raise NativeInputError("native_conversion_stale")
            return book
        for attempt in range(2 if operational else 1):
            try:
                if can_snapshot and attempt == (0 if prefer_snapshot else 1):
                    from paper_trading.kraken_snapshot97 import fetch_snapshot
                    return usable(fetch_snapshot(r,clock=authority.clock))
                # Only replace the second stale REST read. Existing holdings
                # and conversion routes retain exclusive priority when invested.
                if (attempt==1 and last is not None and last.reason in ("native_stale","stale")
                        and not can_snapshot and not held and r["market_key"]==key
                        and getattr(authority,"scope",None)=="owner"
                        and fetch is fetch_l2 and r["venue"]=="kraken"):
                    from paper_trading.kraken_snapshot97 import fetch_snapshot
                    try:
                        return fetch_snapshot(r,clock=authority.clock,entry=True)
                    except NativeInputError as exc:
                        if exc.reason!="snapshot_rate_limit":raise
                book=usable(fetch(r,clock=authority.clock))
                # The USD settlement leg has a stricter clock than spot L2.
                # Refresh early to leave time for the proposal and confirmation.
                if (can_snapshot and attempt==0 and settlement(r["market_key"])
                        and conversion_age(book,authority.clock())>=23):
                    fallback=book
                    continue
                return book
            except NativeInputError as exc:
                if exc.reason=="provider_depth_invalid" and partial:
                    return None
                # A bad checksum or identity is never treated as trustworthy.
                # Partial valuation may omit that source; execution fails closed.
                if exc.reason not in TRANSIENT and not exc.reason.startswith("snapshot_"):raise
                last=exc
                if exc.reason in ("snapshot_checksum","snapshot_identity","snapshot_level_mismatch"):
                    fallback=None
                    break
            except (OSError,TimeoutError) as exc:
                last=NativeInputError("provider_depth_missing")
        if fallback is not None and conversion_age(fallback,authority.clock())<30:
            return fallback
        if partial:return None
        raise last or NativeInputError("provider_depth_missing")
    with ThreadPoolExecutor(max_workers=4) as pool:
        books=dict(zip(rows,pool.map(read,rows.values())))
    end=authority.clock()
    marks={}
    for m,book in books.items():
        if book is None:continue
        v,b,c=wanted[m]
        require((book.venue,book.market,book.base,book.currency)==(v,m,b,c),"native_market_mismatch")
        try:
            if settlement(m):require(conversion_age(book,end)<30,"native_conversion_stale")
            marks[v,m]=NativeQuote(v,m,b,c,book.top(end)).validate(end)
        except NativeInputError as exc:
            if not partial or exc.reason not in TRANSIENT:raise
    fx=marks.get(("kraken",cross)) if need else None
    depth={}
    for m,r in rows.items():
        if (r["venue"],m) not in marks:continue
        if r["quote"]=="USDT" and fx is None and partial:continue
        rules=dict(lot_step=r["quantity_step"],min_quantity=r["min_quantity"],min_notional=r["min_quote"])
        depth[r["venue"],m]=(books[m],policy_for(plan,r,fx,end,operational=operational),rules)
    return (rows[key],books[key],marks,fx,depth) if key is not None else (None,None,marks,fx,depth)

def portfolio_context(authority,catalog,*,fetch=fetch_l2,partial=False):
    _,_,marks,fx,depth=market_context(authority,catalog,None,fetch=fetch,partial=partial)
    return marks,fx,depth
