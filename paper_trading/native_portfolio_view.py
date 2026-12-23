"""Account-scoped projection of a reconciled native epoch. No funding or FX orders."""
from decimal import Decimal as D
from paper_trading.native_currency import NativeInputError, decimal, usd_liquidation_value
from paper_trading.native_epoch_execution import replay_integrity, identity
from paper_trading.native_cutover_preflight import fingerprint
from paper_trading.v2_market import stamp

def require(ok,reason):
    if not ok:raise NativeInputError(reason)

def portfolio_view(authority, *, account_scope, marks, usdt_usd=None, depth_marks=None):
    from paper_trading.campaign_display import conversion_cost, summary
    require(authority.scope==account_scope,"native_account_scope_mismatch")
    with authority.executor.transaction(write=False) as db:
        epoch,plan=authority.executor.epoch(db)
        require(epoch==authority.epoch_sha and db.execute(
            "SELECT epoch_sha,scope FROM native_authority_scope WHERE id=1").fetchone()==
            (epoch,account_scope),"native_account_epoch_conflict")
        replay_integrity(db,epoch,plan)
        now=authority.clock()
        balances=[dict(venue=v,currency=ccy,amount=str(decimal(a))) for v,ccy,a in
                  db.execute("SELECT venue,currency,amount FROM native_cash ORDER BY venue,currency")]
        positions=[];cash=D(0);value=D(0);fees={"USD":D(0),"USDT":D(0)}
        from paper_trading.native_cash_allocation95 import receipt
        allocation=receipt(db)
        if allocation:fees["USD"]+=D(allocation["fee_usd"])
        from paper_trading import native_eur124 as eur
        reserve=eur.receipt(db)
        if reserve:
            fees["USD"]+=D(reserve["fee_usd"])
            fees["EUR"]=D(0)
            if not eur.wallet_enabled(db):balances.append(dict(venue="kraken",currency="EUR",amount=reserve["eur"]))
        conversion_fees=fees["USD"]
        conversion_spend=D(0)
        if allocation:
            conversion_spend+=conversion_cost("buy",D(allocation["converted_usdt"])*D(allocation["book"]["ask"]),
                                               allocation["usd_gross"],allocation["fee_usd"])
        if reserve:
            conversion_spend+=conversion_cost("buy",D(reserve["eur"])*D(reserve["book"]["ask"]),
                                               reserve["gross_usd"],reserve["fee_usd"])
        missing=[];cash_missing=[];unpriced=[]
        for r in balances:
            try:cash+=eur.mark(r["amount"],marks,now) if r["currency"]=="EUR" else usd_liquidation_value(r["amount"],r["currency"],now,usdt_usd)
            except NativeInputError as exc:
                cash_missing.append(exc.reason);missing.append(exc.reason)
        for v,m,b,ccy,units,scale in db.execute(
                "SELECT venue,market,base,currency,units,scale FROM native_positions ORDER BY venue,market"):
            q=marks.get((v,m))
            row=dict(venue=v,market=m,base=b,currency=ccy,quantity=str(D(units)/scale),value_usd=None)
            try:
                require(q is not None and identity(q)==(v,m,b,ccy),"native_mark_missing")
                q.validate(now)
                mark=usd_liquidation_value(D(units)/scale*q.book.bid,ccy,now,eur.cross(ccy,marks,usdt_usd))
                row["value_usd"]=str(mark);value+=mark
            except NativeInputError as exc:
                missing.append(exc.reason);unpriced.append(m)
                row["valuation_status"]="unpriced";row["reason"]=exc.reason
            positions.append(row)
        fills=[]
        realized={"USD":D(0),"USDT":D(0)}
        from paper_trading import usd139
        if usd139.enabled(plan):fees["EUR"]=D(0)
        if reserve or usd139.enabled(plan):realized["EUR"]=D(0)
        inventory={}
        closed=[]
        flows={}
        fresh_campaign=plan.get("kind")=="native_owner_fresh_paper_v1"
        import json
        for request,digest,raw in db.execute("SELECT request_id,digest,receipt FROM native_order_fills ORDER BY rowid"):
            receipt=json.loads(raw);f=receipt["fill"]
            require(fingerprint(receipt)==digest,"native_receipt_mismatch")
            fees[f["currency"]]+=decimal(f["fee"])
            if "usd_conversion" in receipt:
                fx=receipt["usd_conversion"]
                conversion_fees+=D(fx["fee_usd"])
                fees["USD"]+=D(fx["fee_usd"])
                conversion_spend+=conversion_cost(fx["side"],D(fx["quantity"])*D(fx["level"]),
                                                  fx["gross_usd"],fx["fee_usd"])
            if fresh_campaign:
                m=f["market"];qty=D(f["quantity"])
                old,cost=inventory.get(m,(D(0),D(0)))
                # One result per flat-to-flat trade, including every leg and fee.
                flow=flows.get(m,D(0))
                gross,fee=D(f["gross"]),D(f["fee"])
                pnl_currency=f["currency"]
                if "usd_conversion" in receipt:
                    fx=receipt["usd_conversion"]
                    gross,fee=abs(D(fx["delta_usd"])),D(0)
                    pnl_currency="USD"
                flows[m]=flow+(gross if f["side"]=="sell" else -gross)-fee
                if f["side"]=="buy":
                    inventory[m]=(old+qty,cost+gross+fee)
                else:
                    used=cost if old==qty else cost*qty/old
                    realized[pnl_currency]+=gross-fee-used
                    inventory[m]=(old-qty,cost-used)
                    if old==qty:
                        closed.append(dict(at=stamp(receipt["at"]),market=m,
                                           net=str(flows.pop(m)),currency=pnl_currency))
            fills.append(dict(request_id=request,at=stamp(receipt["at"]),venue=f["venue"],
                              market=f["market"],side=f["side"],quantity=f["quantity"],
                              currency=f["currency"],gross=f["gross"],fee=f["fee"]))
        split_available=db.execute("SELECT 1 FROM sqlite_master WHERE name='native_exit_study'").fetchone()
        last_fill={f["market"]:f["request_id"] for f in fills}
        for pos in positions:
            last=db.execute("SELECT last_profit_usd,checked,peak_profit_usd FROM native_exit_study WHERE receipt=?",
                            (last_fill.get(pos["market"]),)).fetchone() if split_available else None
            if last and last[1]<=now:
                pos["peak_exit_profit_usd"]=last[2]
            if last and 0<=now-last[1]<=60:
                pos.update(liquidation_profit_usd=last[0],liquidation_asof=stamp(last[1]))
        all_marked=all("liquidation_profit_usd" in p for p in positions)
        baseline=decimal(plan["equity_usd_bid_mark"]) if plan["equity_usd_bid_mark"] is not None else None
        # Opening and current valuations use the same bid-mark convention, not a
        # hypothetical net liquidation. Historic contribution/PnL is not rebased.
        available=not missing
        equity=cash+value if available else None
        # Sample the very same books and inventory as the chart, before the
        # scan. Neither reserve levels nor feed a synthetic trade to the policy.
        exit_value=None
        exit_status="not_sampled"
        if depth_marks is not None and available:
            from paper_trading.native_execution_depth import liquidation_equity
            try:
                exit_value=str(liquidation_equity(db,marks,depth_marks,now,usdt_usd,require_full=True))
                exit_status="l2_estimate"
            except NativeInputError as exc:
                exit_status=exc.reason
        euro_quote=None
        if reserve and eur.KEY in (marks or {}):
            try:
                eur.mark("1",marks,now)
                b=marks[eur.KEY].book
                euro_quote=dict(bid=str(b.bid),ask=str(b.ask),at=stamp(min(b.bid_at,b.ask_at)))
            except NativeInputError:
                pass
        peg=None
        if usdt_usd is not None:
            try:
                require((usdt_usd.base,usdt_usd.currency)==("USDT","USD"),"invalid_usdt_cross")
                usdt_usd.validate(now)
                peg={"bid":str(usdt_usd.book.bid),"ask":str(usdt_usd.book.ask),
                     "at":stamp(min(usdt_usd.book.bid_at,usdt_usd.book.ask_at))}
            except NativeInputError:pass
        from paper_trading.native_position_protection import TARGET_USD, LIMIT
        owner_paper=account_scope=="owner" and getattr(authority,"operational",False)
        flat_usd=not positions and all(b["currency"]=="USD" or not D(b["amount"]) for b in balances)
        campaign=summary("owner_reference" if owner_paper else "rehearsal",plan["at"],baseline,
                         equity,value if not unpriced else None,flat_usd,conversion_fees,exit_value)
        campaign["conversion_cost_usd"]=str(conversion_spend)
        if owner_paper:
            campaign["confirmed_loss_pct"]=str(100*LIMIT)
        return dict(intraday_target_usd=str(TARGET_USD) if owner_paper else None,kind="native_portfolio_v1",mode="paper" if getattr(authority,"operational",False) else "rehearsal",reference="USD",crypto_reference="USDT",
                    campaign=campaign,
                    epoch_sha256=epoch,asof=stamp(now),valuation_fresh=available,
                    exit_value_usd=exit_value,exit_status=exit_status,
                    valuation_kind="bid_mark_not_liquidation",opening_equity_usd=str(baseline) if baseline is not None else None,
                    equity_usd=str(equity) if available else None,
                    pnl_since_cutover_usd=str(equity-baseline) if available and baseline is not None else None,
                    cash_usd_mark=str(cash) if not cash_missing else None,
                    positions_usd_mark=str(value) if not unpriced else None,
                    known_subtotal_usd=str(cash+value),unpriced_markets=unpriced,
                    closed_trades=list(reversed(closed[-8:])),
                    euro_conversion=reserve,balances=balances,positions=positions,orders=list(reversed(fills[-100:])),
                    fees_by_currency={k:str(v) for k,v in fees.items()},
                    virtual_allocation_fee_usd=allocation["fee_usd"] if allocation else "0",
                    virtual_allocation=allocation,
                    realized_by_currency={k:str(v) for k,v in realized.items()} if fresh_campaign else None,
                    open_liquidation_profit_usd=str(sum((D(p["liquidation_profit_usd"]) for p in positions),D(0))) if all_marked else None,
                    usdt_usd=peg,eur_usd=euro_quote,missing=sorted(set(missing)),history_separate=True)
