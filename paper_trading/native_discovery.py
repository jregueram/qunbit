"""Read-only routing of the owner's spare research slots, before L2 and the committee."""
import math
from paper_trading.entry_fees import entry_reserve
from paper_trading.v2_sizing import FEE, SLIPPAGE


def _score(row, now):
    from backend.markets import market_status
    if (market_status(row, now) not in ("candidate", "below_cost")
            or row.get("manual_available") is not True
            or row.get("venue") not in ("kraken", "gate", "mexc")):
        return None
    changes = (row.get("batch_model") or {}).get("changes", [])
    if not isinstance(changes, list) or len(changes) < 4:
        return None
    # The screen stores log changes in bps/second. Compare velocities over
    # a common 30s scan interval, never extrapolate them into an order target.
    trail = changes[-8:]
    spread, volume = row.get("spread_bps"), row.get("quote_volume_24h")
    if (not all(type(x) in (int, float) and math.isfinite(x)
                for x in [spread, volume, *trail])
            or not 0 <= spread <= 75 or volume < 50000):
        return None
    fee = max(float(FEE) * 10000, entry_reserve(row, settlement=row["quote"])[0][0])
    hurdle = spread + 2 * (fee + 10000 * float(SLIPPAGE))
    # Long-only. Demand more than one positive observation. A spike which
    # has already reversed should not dominate the entire exploration pool.
    move = 30 * math.fsum(trail)
    if (move <= hurdle or math.fsum(trail[-3:]) <= 0
            or sum(x > 0 for x in trail) < 2):
        return None
    return move / hurdle


class ClosingWatch:
    """Shortlist events at the next close, even when the live ticker has since flattened.

    Store the observed time and price, never reuse an old quote for execution.
    The scanner must still fetch the exchange's actual final candle and a fresh book.
    """
    def __init__(self):
        self.endpoints = {}
        self.batch = None

    def observe(self, items, now, batch):
        if batch is not None and batch == self.batch:
            return
        self.batch = batch
        bar = int(now//300)*300
        self.endpoints = {t:p for t,p in self.endpoints.items() if bar-600 <= t <= bar+300}
        for key,row in items:
            if row.get("venue") not in ("kraken","gate","mexc"):
                continue
            at = row.get("received_at")
            if (type(at) not in (float,int) or not 0 <= now-at <= 90 or
                    row.get("manual_available") is not True or row.get("market_key") != key):
                continue
            closing = (int(at//300)+1)*300
            if closing-at > 90:
                continue
            bid,ask = row.get("bid"),row.get("ask")
            if not all(type(p) in (int,float) and math.isfinite(p) and p>0 for p in (bid,ask)) or ask<bid:
                continue
            bucket=self.endpoints.setdefault(closing,{})
            if key not in bucket or bucket[key][0] < at:
                bucket[key]=(at,(bid+ask)/2)

    def move(self, key, now):
        bar=int(now//300)*300
        newer=self.endpoints.get(bar,{}).get(key)
        older=self.endpoints.get(bar-300,{}).get(key)
        if not older or not newer or not 240<=newer[0]-older[0]<=360:
            return None
        return 10000*(newer[1]/older[1]-1)


def discover(catalog, now, funded, skip, last, cooldown, cash_short, slots, watch=None, research_root=None):
    """One evaluation per market and closed bar on this route only."""
    if slots < 1 or not hasattr(catalog, "by_key") or not hasattr(catalog, "lock"):
        return []
    with catalog.lock:
        items = tuple(catalog.by_key.items())
        batch = getattr(catalog,"batches",None)
    if watch is not None:
        watch.observe(items,now,batch)
    ranked = []
    for key, row in items:
        if (key in skip or row.get("market_key") != key
                or (row.get("venue"), row.get("quote")) not in funded
                or key in ("kraken:USDTZUSD", "kraken:ZEURZUSD")
                or cooldown.get(key, 0) > now or last.get(key, -1) >= int(now//300)*300):
            continue
        score = _score(row, now)
        if watch is not None:
            move=watch.move(key,now)
            if move is not None and move>0:
                from backend.markets import market_status
                if (market_status(row,now) in ("candidate","below_cost") and row.get("manual_available") is True
                        and (row.get("quote_volume_24h") or 0)>=50000 and 0<=row["spread_bps"]<=75):
                    fee=max(float(FEE)*10000,entry_reserve(row,settlement=row["quote"])[0][0])
                    cost=row["spread_bps"]+2*(fee+10000*float(SLIPPAGE))
                    if move>cost:
                        score=max(score or 0,move/cost)
                        row=dict(row,previous_move_bps=round(move,3))
        if score is not None and not cash_short(row):
            original=score
            evidence=None
            if research_root is not None:
                from backend.quant_context import consult
                evidence=consult(research_root,row,now)
                if evidence:score*=evidence["exploration_factor"]
            ranked.append((-score, row["spread_bps"], -row["quote_volume_24h"], key, row, -original,evidence))
    baseline=[]
    baseline_bases=set()
    for item in sorted(ranked,key=lambda x:(x[5],x[1],x[2],x[3])):
        if item[4]["base"] not in baseline_bases:
            baseline.append(item[3]);baseline_bases.add(item[4]["base"])
        if len(baseline)==slots:break
    selected, bases = [], set()
    for negative, _, _, key, row, original, evidence in sorted(ranked,key=lambda x:x[:4]):
        if row["base"] in bases:
            continue
        picked=dict(row, discovery_ratio=round(-negative, 4))
        if evidence:
            picked["quant_research"]=dict(evidence,original_ratio=round(-original,4),
                adjusted_ratio=round(-negative,4),rank_changed=key not in baseline or baseline.index(key)!=len(selected))
        selected.append(picked)
        bases.add(row["base"])
        if len(selected) == slots:
            break
    return selected


def cool_down(failures, key, now, result):
    """Slow repeated missing/stale books for discovery, never for an exit."""
    if (result.get("status") == "native_market_unavailable" and result.get("reason") in
            ("native_stale", "stale", "missing_depth", "provider_depth_missing",
             "snapshot_timestamp", "snapshot_unavailable")):
        last, attempts = failures.get(key, (0, 0))
        count = min(3, attempts + 1) if 0 <= now-last < 3600 else 1
        failures[key] = (now, count)
        return (90, 300, 900)[count - 1]
    if result.get("status") != "native_market_unavailable":
        failures.pop(key, None)
    return 0
