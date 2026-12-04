"""Single, preregistered public spot comparison. Default replays the archived inputs offline."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR
import gzip
import hashlib
from itertools import permutations
import json
from pathlib import Path
import time
from urllib.parse import urlencode
from urllib.request import Request, build_opener

from backend.market_sources import lot_rules
from paper_trading.entry_fees import catalog_fee, entry_reserve
from paper_trading.v2_market import Book, FixedEndpoint
from paper_trading.valuation_kraken import KrakenSnapshots, aliases, confirmed

DIR = Path(__file__).resolve().parents[1] / "docs"
IN = DIR / "CROSS_VENUE_INPUT.json.gz"
OUT = DIR / "CROSS_VENUE_STUDY.json"
V = ("gate", "kraken", "mexc")
ASSETS = ("BTC", "ETH")
PAIRS = {"BTC": "XBTUSDT", "ETH": "ETHUSDT", "FX": "USDTCHF"}
FEE_URL = "https://www.kraken.com/pro/fees"
SLIP = D(".0005")
FX_FEE = D(".002")


def json_bytes(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def get(url, params):
    endpoint = url + ("?" + urlencode(params) if params else "")
    started = time.time()
    request = Request(endpoint, headers={"User-Agent": "Qunbit public cross-venue study"})
    with build_opener(FixedEndpoint()).open(request, timeout=5) as response:
        raw = response.read(2_000_001)
    if len(raw) > 2_000_000:
        raise ValueError("Body too large")
    return dict(url=endpoint, started=started, received=time.time(), body=json.loads(raw))


def safe(fun, *args):
    try:
        return fun(*args)
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError, TimeoutError) as err:
        return {"error": type(err).__name__}


def catalogue():
    fields = {"pair": ",".join(PAIRS.values())}
    endpoint = "https://api.kraken.com/0/public/AssetPairs"
    calls = {"kraken": (endpoint, fields), "kraken_ES": (endpoint, {**fields,"country_code":"ES"})}
    for a in ASSETS:
        calls["gate_"+a] = ("https://api.gateio.ws/api/v4/spot/currency_pairs/"+a+"_USDT", {})
        calls["mexc_"+a] = ("https://api.mexc.com/api/v3/exchangeInfo", {"symbol": a+"USDT"})
    with ThreadPoolExecutor(len(calls)) as pool:
        pending = {key:pool.submit(safe, get, *args) for key,args in calls.items()}
        return {key:future.result() for key,future in pending.items()}


def depth_endpoint(venue, asset):
    if asset not in ASSETS or venue not in ("gate", "mexc"):
        raise ValueError("Unexpected spot instrument")
    if venue == "gate":
        return "https://api.gateio.ws/api/v4/spot/order_book", {
            "currency_pair":asset+"_USDT","limit":1,"with_id":"true"}
    return "https://api.mexc.com/api/v3/depth", {"symbol":asset+"USDT","limit":5}


def metadata(records):
    kraken = records["kraken"].get("body",{}).get("result",{})
    local = records["kraken_ES"].get("body",{}).get("result",{})
    es_success = "result" in records["kraken_ES"].get("body",{}) and not records["kraken_ES"]["body"].get("error")
    rules = {}
    for name,pair_id in PAIRS.items():
        base,quote = (name,"USDT") if name != "FX" else ("USDT","CHF")
        for venue in V if name != "FX" else ("kraken",):
            plain = base+"/"+quote
            if venue == "kraken":
                row = next((r for r in kraken.values() if r.get("altname")==pair_id), {})
                if aliases({pair_id:row},{pair_id}).get(pair_id) != plain or row.get("lot_multiplier") != 1:
                    continue
                tier = next((r[1] for r in row.get("fees",[]) if D(str(r[0])) == 0),None)
                pub = str(D(str(tier))*100) if tier is not None else ("20" if name=="FX" else "80")
                fee_source = "AssetPairs" if tier is not None else FEE_URL
                region = (pair_id in aliases(local,{pair_id})) if es_success else None
            elif venue == "gate":
                row = records["gate_"+name].get("body",{})
                if (row.get("id"),row.get("base"),row.get("quote"),row.get("type"),row.get("trade_status")) != (
                        base+"_"+quote,base,quote,"normal","tradable"):
                    continue
                pub, fee_source, region = None,"Gate field deprecated; conservative reserve",None
            else:
                options = records["mexc_"+name].get("body",{}).get("symbols", [])
                if len(options)!=1:
                    continue
                row = options[0]
                if (row.get("symbol"),row.get("baseAsset"),row.get("quoteAsset"),row.get("status"),
                    row.get("tradeSideType"),row.get("isSpotTradingAllowed")) != (
                        base+quote,base,quote,"1",1,True) or "MARKET" not in row.get("orderTypes",[]):
                    continue
                pub = None if row.get("takerCommission") is None else str(D(row["takerCommission"])*10000)
                fee_source, region = "MEXC exchangeInfo",None
            reserve = entry_reserve(dict(venue=venue,base=base,quote=quote,catalog_fee_bps=catalog_fee(venue,row)),
                                    settlement=quote)[0][0]
            r = lot_rules(venue,row)
            if all(r.get(k) is not None for k in ("quantity_step","min_quantity","min_quote")):
                rules[venue+":"+name] = {**r,"pair":plain,"fee_bps":str(max(D(str(reserve)),D(pub or 0))),
                    "published_bps":pub,"fee_source":fee_source,"spain_listed":region}
    return rules


def batch(feed):
    start = time.time()
    with ThreadPoolExecutor(5) as pool:
        kraken = pool.submit(feed, set(PAIRS.values()))
        rest = {}
        for a in ASSETS:
            for venue in ("gate","mexc"):
                rest[venue+":"+a] = pool.submit(safe,get,*depth_endpoint(venue,a))
        snapshots = {k:v[1] for k,v in kraken.result().items()}
        results = {k:v.result() for k,v in rest.items()}
    return {"start":start,"end":time.time(),"kraken":snapshots,"kraken_error":feed.error,"rest":results}


def capture():
    records = catalogue()
    rules = metadata(records)
    feed = KrakenSnapshots()
    now = time.time()
    feed.names = {pid:(now,(rules.get("kraken:"+a) or {}).get("pair")) for a,pid in PAIRS.items()}
    first = batch(feed)
    time.sleep(2)
    return {"catalogues":records,"rounds":[first,batch(feed)]}


def read_books(snapshot, rules):
    books = {}
    for name,pid in PAIRS.items():
        item = snapshot["kraken"].get(pid)
        if not item or "kraken:"+name not in rules:
            continue
        evidence = {"symbol":item["symbol"],"timestamp":item["timestamp"],"checksum":item["checksum"]}
        for side in ("bids","asks"):
            evidence[side] = [{"price":p,"qty":q} for p,q in item["levels"][side]]
        book,_ = confirmed(evidence,{rules["kraken:"+name]["pair"]},item["received_at"])
        books["kraken:"+name] = book
    for key,reply in snapshot["rest"].items():
        if "error" in reply:
            continue
        url,params = depth_endpoint(*key.split(":"))
        if reply.get("url") != url+"?"+urlencode(params):
            raise ValueError("Book URL and venue/asset identity disagree")
        row = reply.get("body",{})
        try:
            b,a = row["bids"][0],row["asks"][0]
            observed = float(row["update"] if key.startswith("gate:") else row["timestamp"])/1000
            books[key] = Book(D(b[0]),D(a[0]),D(b[1]),D(a[1]),observed,observed,reply["received"])
        except (KeyError,IndexError,ValueError,TypeError):
            continue
    return books


def timing(snapshot, selected):
    if any(b is None for b in selected):
        return "missing_book"
    times = [t for b in selected for t in (b.bid_at,b.ask_at,b.received_at)]
    if any(not (0<b.bid<b.ask and b.bid_size>0 and b.ask_size>0) for b in selected):
        return "invalid_bbo"
    if min(times)<snapshot["end"]-5 or max(times)>snapshot["end"]:
        return "stale_or_future"
    if any(b.received_at<snapshot["start"] for b in selected):
        return "prior_reception"
    if max(times)-min(times)>3:
        return "non_simultaneous"
    return None


def compatible_step(rules):
    # All public quantity steps for these six instruments are powers of ten.
    steps = [D(r["quantity_step"]).normalize() for r in rules]
    if any(s.as_tuple().digits!=(1,) for s in steps):
        raise ValueError("Non-decimal common lot requires independent specification")
    return max(steps)


def lot(qty, px, rule):
    return (qty > 0 and qty % D(rule["quantity_step"])==0 and qty >= D(rule["min_quantity"])
            and qty*px >= D(rule["min_quote"]))


def rate(rule):
    return D(rule["fee_bps"])/10000


def route(snapshot, books, rules, asset, buy_venue, sell_venue, *, fixed=None):
    buy_key, sell_key = buy_venue+":"+asset, sell_venue+":"+asset
    keys = (buy_key,sell_key,"kraken:FX")
    if any(k not in rules for k in keys):
        return {"status":"missing_rules"}
    buy,sell,fx = [books.get(k) for k in keys]
    rbuy,rsell,rfx = [rules[k] for k in keys]
    reason = timing(snapshot,[buy,sell])
    if reason:
        return {"status":reason}
    cost = buy.ask*(1+SLIP)*(1+rate(rbuy))
    proceeds = sell.bid*(1-SLIP)*(1-rate(rsell))
    # Upper bound under the archived public rates, granting zero fee wherever unpublished.
    known_buy = D(rbuy["published_bps"] or 0) / 10000
    known_sell = D(rsell["published_bps"] or 0) / 10000
    optimistic = sell.bid*(1-known_sell)/(buy.ask*(1+known_buy))
    out = {"gross_bps":str((sell.bid/buy.ask-1)*10000),"net_bps":str((proceeds/cost-1)*10000),
           "published_fee_upper_bound_zero_slip_bps":str((optimistic-1)*10000)}
    reason = timing(snapshot,[buy,sell,fx])
    if reason:
        return {**out,"status":"FX_"+reason}
    xbuy,xsell = fx.ask*(1+SLIP)*(1+FX_FEE),fx.bid*(1-SLIP)*(1-FX_FEE)
    step = compatible_step([rbuy,rsell])
    qty = (D(100)/(xbuy*cost*step)).to_integral_value(rounding=ROUND_FLOOR)*step if fixed is None else fixed
    spent, gained = qty*cost, qty*proceeds
    fxstep = D(rfx["quantity_step"])
    fx_in = (spent/fxstep).to_integral_value(rounding=ROUND_CEILING)*fxstep
    fx_out = (gained/fxstep).to_integral_value(rounding=ROUND_FLOOR)*fxstep
    if fixed is None and fx_in*xbuy>100:
        qty-=step
        if qty>0:
            return route(snapshot,books,rules,asset,buy_venue,sell_venue,fixed=qty)
    if fx_in*xbuy>100:
        return {**out,"status":"frozen_units_above_budget","fixed_units":str(qty)}
    if not all((lot(qty,buy.ask,rbuy),lot(qty,sell.bid,rsell),lot(fx_in,fx.ask,rfx),lot(fx_out,fx.bid,rfx))):
        return {**out,"status":"below_market_minimum","fixed_units":str(qty)}
    shallow = [leg for leg,shortfall in (("buy_ask",qty>buy.ask_size),("sell_bid",qty>sell.bid_size),
                 ("fx_ask",fx_in>fx.ask_size),("fx_bid",fx_out>fx.bid_size)) if shortfall]
    if shallow:
        return {**out,"status":"insufficient_depth","shallow_levels":shallow,"fixed_units":str(qty)}
    delta = gained-spent
    return {**out,"status":"evaluated","fixed_units":str(qty),"usdt_prefunded":str(spent),
            "base_prefunded":str(qty),"net_usdt":str(delta),"net_marked_chf":str(delta*(fx.bid if delta>=0 else fx.ask)),
            "fx_budget_chf":str(fx_in*xbuy),"fx_full_cycle_net_chf":str(fx_out*xsell-fx_in*xbuy),
            "funding_floor_chf":str(fx_in*xbuy+qty*sell.bid*fx.bid)}


def restore(books,rules,a,buy,sell,qty):
    # Close the initial inventory displacement in round two: buy it back where it was sold.
    r1,r2 = rules[sell+":"+a],rules[buy+":"+a]
    purchase,sale = books[sell+":"+a],books[buy+":"+a]
    if not (lot(qty,purchase.ask,r1) and lot(qty,sale.bid,r2) and
            purchase.ask_size>=qty and sale.bid_size>=qty):
        return None
    return qty*(sale.bid*(1-SLIP)*(1-rate(r2))-purchase.ask*(1+SLIP)*(1+rate(r1)))


def replay(raw):
    rules = metadata(raw["catalogues"])
    snapshots = raw["rounds"]
    if len(snapshots)!=2 or snapshots[1]["start"]<snapshots[0]["end"]+2:
        raise ValueError("Invalid pair of observations")
    books = [read_books(s,rules) for s in snapshots]
    routes = {}
    for a in ASSETS:
        for buy,sell in permutations(V,2):
            first = route(snapshots[0],books[0],rules,a,buy,sell)
            qty = D(first["fixed_units"]) if "fixed_units" in first else None
            second = route(snapshots[1],books[1],rules,a,buy,sell,fixed=qty)
            positive = (qty is not None and all(x["status"]=="evaluated" and D(x["net_usdt"])>0
                                                  for x in (first,second)))
            restored = None
            if positive:
                change = restore(books[1],rules,a,buy,sell,qty)
                if change is not None:
                    restored = str(D(first["net_usdt"])+change)
            routes[a+":"+buy+">"+sell] = {"rounds":[first,second],"positive_twice":positive,
                                           "with_immediate_inventory_restoration_usdt":restored}
    region = raw["catalogues"]["kraken_ES"]
    return {"rules":rules,"routes":routes,"kraken_es_catalogue":{
            "url":region.get("url"),"error":region.get("body",{}).get("error") or region.get("error"),
            "official_restrictions":"https://support.kraken.com/articles/stablecoin-offerings-for-eea-clients"},
            "rounds_utc":[datetime.fromtimestamp(s["end"],UTC).isoformat() for s in snapshots],
            "protocol_sha256":hashlib.sha256((DIR/"CROSS_VENUE_PROTOCOL.md").read_bytes()).hexdigest(),
            "input_sha256":hashlib.sha256(IN.read_bytes()).hexdigest()}


if __name__=="__main__":
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--capture",action="store_true")
    args=cli.parse_args()
    if args.capture:
        if IN.exists():
            cli.error("The frozen observation already exists")
        with IN.open("xb") as target:
            target.write(gzip.compress(json_bytes(capture()),mtime=0))
    result=replay(json.loads(gzip.decompress(IN.read_bytes())))
    OUT.write_text(json.dumps(result,indent=2,allow_nan=False)+"\n",encoding="utf-8")
    print(result["rounds_utc"])
    for k,row in result["routes"].items():
        print(k,[(i["status"],round(float(i["net_bps"]),2) if "net_bps" in i else None)
                 for i in row["rounds"]],row["positive_twice"])
