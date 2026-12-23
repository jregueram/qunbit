"""Pure, fail-closed planning for the legacy to USD/USDT paper cutover.

This module neither funds nor modifies a wallet. A valid plan binds an exact
reconciled source receipt to observed prices, explicit cash receipts and risk
anchors. Historical fills retain their original currency and timestamps.
"""
from decimal import Decimal as D, ROUND_CEILING
import json
from paper_trading.native_currency import (
    CURRENCIES, NativeInputError, decimal, usd_liquidation_value
)
from paper_trading.native_cutover_preflight import fingerprint, reconcile
from paper_trading.v2_market import SCALE

def require(condition, reason):
    if not condition:
        raise NativeInputError(reason)

def minor_ceil(value):
    return int((value*100).to_integral_value(rounding=ROUND_CEILING))

def plan_cutover(receipt, *, now, usd_chf, cash_receipt, quotes, usdt_usd=None, retain_positions=False, depth_books=None, depth_policies=None, depth_cross=None, depth_cross_policy=None, cash_depth=None,unpriced=None):
    source=receipt["source"]
    require(receipt["source_sha256"]==fingerprint(source),"source_digest_mismatch")
    summary=reconcile(source)
    require(summary==receipt["reconciliation"],"reconciliation_mismatch")
    require(source["legacy_reference"]=="CHF","wrong_legacy_currency")
    # USD/CHF is permitted only at this one migration boundary.
    require((usd_chf.base,usd_chf.currency)==("USD","CHF"),"wrong_cutover_cross")
    require(usd_chf.book.received_at is not None and usd_chf.book.current(now),"stale_cutover_cross")
    require(bool(usd_chf.venue and usd_chf.market),"missing_cutover_cross_identity")
    require(cash_receipt["source_sha256"]==receipt["source_sha256"],"cash_source_mismatch")
    require(cash_receipt["legacy_cash_minor"]==summary["legacy_cash_minor"],"cash_amount_mismatch")
    # A conversion receipt is mandatory, even if the cash is zero. Its units,
    # price, quantity and fee must be explicit, not inferred from a peg.
    cash_chf=D(summary["legacy_cash_minor"])/100
    fee_chf=decimal(cash_receipt["fee_chf"])
    received_usd=decimal(cash_receipt["received_usd"])
    rate=decimal(cash_receipt["usd_chf_price"],positive=True)
    require(cash_receipt["market"]==usd_chf.market and cash_receipt["venue"]==usd_chf.venue,"cash_market_mismatch")
    require(rate>=usd_chf.book.ask,"cash_rate_better_than_observed_ask")
    if cash_receipt.get("kind")=="paper_conversion_l2_v1":
        from paper_trading.native_epoch_rehearsal import cash_conversion_l2
        require(cash_depth is not None,"cash_depth_evidence_missing")
        row=dict(cash_receipt["rules"],venue=usd_chf.venue,market_key=usd_chf.market,
                 base="USD",quote="CHF",manual_available=True)
        require(cash_receipt==cash_conversion_l2(receipt,row,usd_chf,now,cash_depth),
                "cash_l2_receipt_mismatch")
    elif cash_receipt.get("kind")=="paper_conversion_v1":
        require(received_usd<=usd_chf.book.ask_size,"cash_depth_exceeded")
        from paper_trading.v2_sizing import SLIPPAGE,paper_fee
        gross=decimal(cash_receipt["gross_chf"])
        residual=decimal(cash_receipt["rounding_loss_chf"])
        raw=received_usd*rate
        require(rate==usd_chf.book.ask*(1+SLIPPAGE),"cash_price_policy_mismatch")
        require(gross==D(minor_ceil(raw))/100,"cash_gross_mismatch")
        require(fee_chf==D(paper_fee(minor_ceil(raw),1))/100,"cash_fee_policy_mismatch")
        require(residual<=D(".01") and gross+fee_chf+residual==cash_chf,"cash_conversion_not_conserved")
        require(cash_receipt["book"]==usd_chf.book.record(),"cash_book_mismatch")
        rules=cash_receipt["rules"]
        step=decimal(rules["quantity_step"],positive=True)
        require(received_usd%step==0 and received_usd>=decimal(rules["min_quantity"],positive=True)
                and raw>=decimal(rules["min_quote"],positive=True),"cash_lot_mismatch")
        seen=rules["catalog_observed_at"]
        require(type(seen) in (float,int) and 0<=now-seen<21600,"stale_cutover_rules")
    else:
        require(received_usd<=usd_chf.book.ask_size,"cash_depth_exceeded")
        require(received_usd*rate+fee_chf==cash_chf,"cash_conversion_not_conserved")
    require(cash_receipt["at"]==now,"cash_receipt_time_mismatch")
    # Any venue transfer or USD/USDT conversion beyond the opening USD balance
    # requires separately authenticated settlement and custody accounting.
    balances={(usd_chf.venue,"USD"):received_usd}
    position_value=D(0)
    positions=[]
    depth_shortfalls=[]
    unavailable=dict(unpriced or {})
    require(set(unavailable).issubset({p["market_key"] for p in summary["positions"]}),"unexpected_unpriced_market")
    require(not (set(unavailable)&set(quotes)),"conflicting_native_mark")
    for p in summary["positions"]:
        key=p["market_key"]
        require(key is not None and (key in quotes or key in unavailable),"native_market_missing")
        if key in unavailable:
            e=unavailable[key]
            # Only a provider-confirmed absent market may enter quarantine.
            # Network failures or missing cache entries are NOT evidence.
            require(retain_positions is True and e.get("kind")=="mexc_invalid_symbol"
                    and e.get("market")==key and e.get("venue")=="mexc"
                    and e.get("exchange_info_symbols")==0 and e.get("depth_code")==-1121
                    and type(e.get("observed_at")) in (float,int) and 0<=now-e["observed_at"]<=60,
                    "unpriced_market_evidence")
            originals=[json.loads(r["receipt"]) for r in source["market_fills"]
                       if r.get("market_key")==key and r.get("wallet_asset")==p["legacy_asset"]]
            require(bool(originals) and all(r.get("market_key")==key and r.get("asset")==p["base"]
                    and r.get("quote_currency") in CURRENCIES for r in originals),"unpriced_identity_missing")
            currencies={r["quote_currency"] for r in originals}
            require(len(currencies)==1 and e.get("quote")==next(iter(currencies)),"unpriced_currency_conflict")
            positions.append({"market":key,"venue":"mexc","base":p["base"],"units":p["units"],
                              "scale":SCALE,"quote":e["quote"],"usd_bid_mark":None,
                              "usd_liquidation":None,"quarantine":e})
            continue
        q=quotes[key]
        q.validate(now)
        require(q.market==key and q.base==p["base"] and key.startswith(q.venue+":"),"native_market_mismatch")
        qty=D(p["units"])/SCALE
        if qty>q.book.bid_size:
            require(retain_positions is True,"position_exit_depth_missing")
            depth_shortfalls.append({"market":key,"held":str(qty),"best_bid_quantity":str(q.book.bid_size)})
        # A bid mark for retained inventory is not proof of an executable liquidation.
        native_value=qty*q.book.bid
        usd_value=usd_liquidation_value(native_value,q.currency,now,usdt_usd)
        position_value+=usd_value
        positions.append({"market":key,"venue":q.venue,"base":q.base,"units":p["units"],
                          "scale":SCALE,"quote":q.currency,"usd_bid_mark":str(usd_value),
                          "usd_liquidation":str(usd_value) if qty<=q.book.bid_size else None})
    equity=received_usd+position_value
    # Use the bid side to convert historic CHF risk thresholds conservatively.
    # This cannot lower a risk anchor simply because the conversion has a spread.
    risk=source["portfolio"][0]
    peak=minor_ceil(D(risk["peak"])/100/usd_chf.book.bid)
    day_open=minor_ceil(D(risk["day_open"])/100/usd_chf.book.bid)
    from paper_trading.v2_sizing import MIN_FEE_CENTS
    minimum_usd=D(MIN_FEE_CENTS)/100/usd_chf.book.bid
    min_usdt=None
    fee_cross=None
    if usdt_usd is not None:
        require((usdt_usd.base,usdt_usd.currency)==("USDT","USD"),"invalid_usdt_cross")
        usdt_usd.validate(now)
        min_usdt=str(D(minor_ceil(minimum_usd/usdt_usd.book.bid))/100)
        fee_cross={"venue":usdt_usd.venue,"market":usdt_usd.market,"book":usdt_usd.book.record()}
    fee_policy={"USD":str(D(minor_ceil(minimum_usd))/100),"USDT":min_usdt,"usdt_usd_cutoff":fee_cross}
    output={"kind":"native_cutover_plan_not_activation_approval","source_sha256":receipt["source_sha256"],
            "fee_minima":fee_policy,
            "at":now,"reference":"USD","crypto_reference":"USDT",
            "balances":[{"venue":v,"currency":c,"amount":str(a)} for (v,c),a in sorted(balances.items())],
            "positions":positions,"equity_usd_bid_mark":None if unavailable else str(equity),
            "equity_usd_known_subtotal":str(equity),
            "equity_usd_liquidation":None if depth_shortfalls or unavailable else str(equity),
            "exit_depth_shortfalls":depth_shortfalls,
            "legacy_cash_conversion":dict(cash_receipt),
            "risk":{"peak_usd_minor":max(peak,minor_ceil(equity)),
                    "day_open_usd_minor":day_open,"halted":bool(risk["halted"]),
                    "new_buys_blocked":bool(depth_shortfalls or unavailable),
                    "unpriced_markets":sorted(unavailable),
                    "mark_type":"partial_unpriced" if unavailable else "indicative_bid" if depth_shortfalls else "best_bid_depth"},
            "historical_funding_currency":"CHF","history_mode":"immutable_source_epoch",
            "pending":["verify_executable_conversion_receipt_and_lot_rules",
                       "fund_usdt_and_other_venues_using_explicit_settlement",
                       "owner_and_member_runtime_integration","atomic_commit_and_recovery",
                       "full_regression_and_release"]}
    if depth_books is not None:
        require(not unavailable,"unpriced_full_depth_unavailable")
        from paper_trading.native_l2_depth88 import mark_inventory
        depth=mark_inventory(positions,depth_books,depth_policies or {},now,depth_cross,depth_cross_policy)
        # Bind full-depth observations to the same identity and actual top quote.
        for p in positions:
            require(depth_books[p["market"]].top(now)==quotes[p["market"]].book,"depth_top_mismatch")
        if depth["cross"] is not None:
            require(usdt_usd is not None and depth_cross.top(now)==usdt_usd.book,"depth_cross_mismatch")
        output["depth_net_mark"]=depth
        output["equity_usd_liquidation"]=str(received_usd+D(depth["net_usd"]))
        output["risk"]["mark_type"]="multilevel_net_rehearsal"
        # Runtime executor still consumes top-of-book only. Do not remove its
        # protective gate until multi-level execution/risk has been integrated.
        output["risk"]["new_buys_blocked"]=True
        output["pending"].append("runtime_l2_settlement_and_risk")
    return dict(output,plan_sha256=fingerprint(output))
