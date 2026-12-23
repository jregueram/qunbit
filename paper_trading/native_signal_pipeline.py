"""Connect the existing universe signal machinery to the native rehearsal ledger."""
from decimal import Decimal as D, ROUND_CEILING
from paper_trading.native_currency import settlement_venue
import logging
import sqlite3
import hashlib
import math
from agents.analysts import technical
from backend.qwen_peer import source_roles
from paper_trading.native_campaign_risk import model_sized_campaign
from paper_trading.native_epoch_authorization import NativeRehearsalAuthority
from paper_trading.native_currency import NativeQuote, NativeInputError, FeePolicy, decimal
from paper_trading.native_cutover_preflight import fingerprint
from paper_trading.native_signal_scan import NativeScanTerms,full_exit_screen,bearish_profit_bars,remaining_entry_return
from paper_trading.v2_opportunities import scan
from paper_trading.v2_market import SCALE
from paper_trading.v2_sizing import FEE, SLIPPAGE, MIN_FEE_CENTS
from paper_trading.entry_fees import entry_reserve

def require(ok, reason):
    if not ok: raise NativeInputError(reason)

def finite(v):
    return type(v) in (float,int) and math.isfinite(v)

def target_side(target,weight):
    """Treat binary floating-point reconstruction noise as unchanged allocation."""
    if math.isclose(target,weight,rel_tol=0.,abs_tol=1e-12):return "hold"
    return "buy" if target>weight else "sell"

def policy_for(plan,row,fx,now,*,operational=False):
    if row["quote"]=="EUR":
        require(row["venue"]=="kraken","unsupported_route")
        rate=max(FEE,D(str(entry_reserve(row,settlement="EUR")[0][0]))/10000)
        return FeePolicy(rate,max(D(".05"),decimal(plan["fee_minima"]["USD"])),SLIPPAGE,D(".01"))
    sealed=plan.get("fee_minima",{}).get(row["quote"])
    if sealed is not None:
        rate=max(FEE,D(str(entry_reserve(row,settlement=row["quote"])[0][0]))/10000) if operational else FEE
        return FeePolicy(rate,decimal(sealed),SLIPPAGE,D(".01"))
    # Historical isolated epochs may predate the USDT fee seal. The release
    # cutover must provide both minima; this fallback is not a production pin.
    anchor=decimal(plan["legacy_cash_conversion"]["book"]["bid"],positive=True)
    minimum=D(MIN_FEE_CENTS)/100/anchor
    if row["quote"]=="USDT":
        require(fx is not None and (fx.base,fx.currency)==("USDT","USD"),"missing_usdt_usd")
        fx.validate(now);minimum/=fx.book.bid
    minimum=(minimum*100).to_integral_value(rounding=ROUND_CEILING)/100
    return FeePolicy(FEE,minimum,SLIPPAGE,D(".01"))

def run_native_signal(authority,row,bars,depth,*,registry,signal_cycle,news_fresh,marks,
                      usdt_usd=None,traded=None,forecast=None,execute=False,depth_marks=None,exit_only=False,protection_only=False):
    """Use existing selectors; only the isolated rehearsal may be written."""
    from time import monotonic
    started141=monotonic()
    require(isinstance(authority,NativeRehearsalAuthority),"native_rehearsal_required")
    require(type(execute) is bool,"native_execute_flag")
    authority.executor.observe_expired()
    now=authority.clock()
    require(row.get("manual_available") is True and row.get("quote") in ("USD","USDT","EUR"),"native_market_not_executable")
    observed=row.get("catalog_observed_at")
    require(finite(observed) and 0<=now-observed<21600,"native_catalog_stale")
    q=NativeQuote(row["venue"],row["market_key"],row["base"],row["quote"],depth.top(now));q.validate(now)
    require((depth.venue,depth.market,depth.base,depth.currency)==(q.venue,q.market,q.base,q.currency),"native_market_mismatch")
    from paper_trading.native_eur124 import cross
    leg=cross(q.currency,marks,usdt_usd)
    protection=None
    sold_at=None
    money=dict(marks or {});money[(q.venue,q.market)]=q
    with authority.executor.transaction() as db:
        epoch,plan=authority.executor.epoch(db)
        require(epoch==authority.epoch_sha,"native_epoch_changed")
        if exit_only:
            previous=db.execute("SELECT equity_minor FROM native_risk_observations WHERE epoch_sha=? ORDER BY id DESC LIMIT 1",(epoch,)).fetchone()
            if not previous:return {"status":"native_exit_reference_unavailable"}
            equity_usd=D(previous[0])/100
            exposure={}
            risk={"halted":authority.executor.control(db,epoch)}
        else:
            equity_usd,exposure=authority.executor._valuation(db,money,now,usdt_usd)
            risk=authority.executor.observe_risk(db,epoch,plan,equity_usd,now)
        r=db.execute("SELECT amount FROM native_cash WHERE venue=? AND currency=?",(settlement_venue(q.venue,q.currency),q.currency)).fetchone()
        cash=decimal(r[0]) if r else D(0)
        from paper_trading import usd139
        if usd139.enabled(plan) and q.currency!="USD":
            usd=db.execute("SELECT amount FROM native_cash WHERE venue='kraken' AND currency='USD'").fetchone()
            cash=usd139.capacity(decimal(usd[0]),q.currency,leg,now)
        r=db.execute("SELECT units FROM native_positions WHERE venue=? AND market=?",(q.venue,q.market)).fetchone()
        held=r[0] if r else 0
        if not held and not exit_only and getattr(authority,"operational",False) and authority.scope=="owner":
            from paper_trading.native_position_protection import last_asset_sale
            sold_at=last_asset_sale(db,epoch,q.base)
        if held and execute and getattr(authority,"operational",False):
            from paper_trading.native_exit_study import sample
            try:
                protection=sample(db,epoch,plan,q,depth,held,policy_for(plan,row,usdt_usd,now,operational=True),
                       row,now,leg)
            except (NativeInputError,sqlite3.Error,ArithmeticError,ValueError) as exc:
                logging.getLogger(__name__).warning("Exit study deferred: %s",type(exc).__name__)

    if protection and protection["trigger"]=="intraday_net_target" and authority.scope!="owner":
        protection=None
    if protection and not risk["halted"]:
        from paper_trading.native_position_protection import KIND
        # Only the ledger-confirmed loss route may tolerate an absent snapshot.
        # A veto, malformed result, expired proof or missing authority never passes.
        try:
            verdict,refusal=committee(registry,signal_cycle,q,"sell",now)
        except TimeoutError:
            verdict,refusal=None,dict(status="native_committee_veto",reason="committee_timeout",side="sell")
        absent=refusal and refusal["reason"] in ("committee_snapshot_unavailable","committee_timeout")
        if refusal and not (absent and protection["trigger"]=="confirmed_net_loss"):
            return dict(refusal,position_protection=protection)
        policy=policy_for(plan,row,usdt_usd,now,operational=True)
        rules=dict(lot_step=row["quantity_step"],min_quantity=row["min_quantity"],min_notional=row["min_quote"])
        qty=D(held)/SCALE
        if authority.clock()>=now+10:return {"status":"native_signal_expired"}
        ticket=authority.executor.quote(q,"sell",qty,policy,depth=depth,**rules)
        signal=dict(intent_sha256=ticket["intent_sha256"],currency=q.currency,market=q.market,
                    side="sell",at=authority.clock(),expires=min(now+10,ticket["intent"]["expires"]),
                    eligible=True,economic_basis=KIND,position_protection=protection,source_roles=source_roles(verdict))
        if absent:signal["protection_review"]=refusal["reason"]
        result=dict(execution_basis=KIND,exit_trigger=protection["trigger"],position_protection=protection,
                    selected=dict(side="sell",quantity=str(qty),currency=q.currency,rule=KIND))
        if absent:result["protection_review"]=refusal["reason"]
        return timed141(started141,authority,ticket,signal,q,policy,depth,money,usdt_usd,depth_marks,rules,result)

    if protection_only:
        return {"status":"native_position_checked","halted":bool(risk["halted"])}
    series=list(bars)
    from paper_trading.native_fx124 import SOURCES,history as spot_history
    if q.venue in SOURCES and (not series or series!=spot_history(q.venue,row["market_id"],now)):
        return {"status":"native_bars_stale"}
    iex=q.venue=="alpaca_iex"
    from paper_trading.native_iex import history,opening
    if iex and (not series or tuple(series)!=history(q.base,now)):
        return {"status":"native_bars_stale"}
    at_open=bool(iex and opening(q.market,series[-1][0],min(q.book.bid_at,q.book.ask_at),now))
    require(len(series)>=3 and all(finite(t) and finite(k) and finite(p) and p>0 and t<=k<=now
                for t,p,k in series) and (iex or all(b[0]-a[0]==300 for a,b in zip(series,series[1:]))),"native_bars_invalid")
    if not at_open and now-series[-1][0]>=330:return {"status":"native_bars_stale"}
    if sold_at is not None and series[-1][0]<=sold_at:
        return {"status":"native_hold","reason":"entry_bar_predates_sale","sold_at":sold_at,
                "closed_at":series[-1][0]}
    # The technical label is an observation, never a requested order.
    observed=technical({"history":{q.market:[r[1] for r in series[-32:]]+[float(q.book.mid)]}})
    metrics=observed[1] if isinstance(observed,tuple) and len(observed)==2 else None
    labels=metrics.get("signals") if isinstance(metrics,dict) else None
    side0=labels.get(q.market) if isinstance(labels,dict) else None
    valid_label=type(side0) is str and side0 in ("buy","sell","hold")
    probe=dict(source="agents.analysts.technical",label=side0 if valid_label else "invalid",
               confidence=None,rule="forecast_target_vs_position",as_of=now)
    if not valid_label:
        return dict(status="native_hold",reason="invalid_technical_signal",technical_probe=probe)
    equity=equity_usd
    if q.currency in ("USDT","EUR"):
        require(leg is not None and (leg.base,leg.currency)==(q.currency,"USD"),"missing_usdt_usd")
        leg.validate(now);equity/=leg.book.bid
    if exit_only:
        equity=max(equity,cash+D(held)/SCALE*q.book.bid)  # Sizing reference only; never recorded as NAV.
    if equity<=0:return {"status":"native_no_capital"}
    weight=float(D(held)/SCALE*q.book.bid/equity);cash_fraction=float(cash/equity)
    if not 0<=weight<=1 or not 0<=cash_fraction<=1 or weight+cash_fraction>1.00000001:
        return {"status":"native_sleeve_unreconciled"}
    from paper_trading.hybrid_allocation import propose
    predict=forecast or propose
    operational=getattr(authority,"operational",False)
    policy=policy_for(plan,row,usdt_usd,now,operational=operational)
    floor=max(D(str(row["min_quote"])),D(str(row["min_quantity"]))*q.book.ask)
    minimum_debit=floor+max(policy.minimum,floor*policy.fraction)
    if operational and not held and cash<minimum_debit:
        return {"status":"native_no_feasible_order","reason":"entry_venue_cash_below_minimum",
                "venue_cash":str(cash),"required_quote_floor":str(minimum_debit)}
    stress=max(policy.fraction,D(str(entry_reserve(row,settlement=q.currency)[0][0]))/10000)
    args=dict(symbol=q.market,closes=[(float(t),float(p)) for t,p,_ in series],as_of=now,
              position_fraction=weight,cash_fraction=cash_fraction,
              spread_fraction=float((q.book.ask-q.book.bid)/q.book.mid),fee_fraction=float(stress))
    if forecast is None and getattr(authority,"operational",False):
        # Native studies keep their own quote-denominated capital and receipts.
        # The old CHF-valued ledger remains archived, never relabelled as USD.
        args["arbiter_path"]=authority.directory/"forward-model-native-v94.sqlite3"
        book=q.book
        reference_budget=100. if q.currency=="USD" else float(D(100)/leg.book.ask)
        args["capture_quote"]={"book":dict(bid=float(book.bid),ask=float(book.ask),
                bid_size=float(book.bid_size),ask_size=float(book.ask_size),
                bid_at=book.bid_at,ask_at=book.ask_at,observed_at=book.received_at),
            "equity":reference_budget,"source":SOURCES[q.venue] if q.venue in SOURCES else "Alpaca IEX BBO USD" if iex else q.market+" · observed native L2 "+q.currency,
            "reference":q.currency,"native_cost":dict(minimum_fee=str(policy.minimum),
                slippage=str(policy.slippage),step=str(row["quantity_step"]),
                min_quantity=str(row["min_quantity"]),min_notional=str(row["min_quote"]))}
        # Seal depletion at observation time, never by replaying the later wallet.
        # Protection-only exits return above, before any forecasting or research.
        args["capture_quote"].update(owner_open29=(authority.scope=="owner" and not held
            and q.currency in ("USD","USDT") and usd139.crypto_entry(plan,q.venue)),
            deadline=bool(row.get("forward_deadline")),
            priority="holding" if held else "window" if row.get("forward_deadline") else "scan")
        try:
            from paper_trading.native_valuation import capture_inputs
            with authority.executor.transaction(write=False) as snapshot_db:
                args["capture_quote"]["native_cost"].update(
                    capture_inputs(q,depth,policy,now,leg,db=snapshot_db,account_usd=100))
        except (OSError,sqlite3.Error,ArithmeticError,KeyError,ValueError,TypeError) as exc:
            logging.getLogger(__name__).warning("Forward depth unavailable: %s",type(exc).__name__)
    first=predict(**args,committee={},side=side0)
    if not isinstance(first,dict) or not first:
        return dict(status="native_forecast_wait",reason="invalid_model_response",technical_probe=probe)
    first=dict(first,technical_probe=probe)
    target=first.get("target_fraction")
    if target is None:return {"status":"native_forecast_wait","forecast":first}
    require(finite(target) and 0<=target<=1,"native_target_fraction")
    side=target_side(target,weight)
    probe.update(target=target,weight=weight,proposed_side=side)
    if exit_only and side=="buy":return {"status":"native_exit_only_hold"}
    if (operational and authority.scope=="owner" and side=="buy"
            and not usd139.entry_allowed(plan,q.currency)):
        return {"status":"native_no_feasible_order","reason":"entry_currency_restricted"}
    if side=="buy" and operational and cash<minimum_debit:
        return {"status":"native_no_feasible_order","reason":"entry_venue_cash_below_minimum"}
    first_mean=first.get("forecast_used")
    # Explicit, general paper exit policy: a position may protect accrued
    # profit when a negative forecast and actual descending closed prices
    # confirm deterioration, even if the continuous optimizer is in its
    # turnover deadband. Never turn a buy proposal into a liquidation.
    protect=(operational and side=="hold" and held>0 and finite(first_mean) and first_mean<0
             and bearish_profit_bars(series[-6:],now))
    if protect:side="sell"
    elif side=="hold":return {"status":"native_hold","reason":"allocation_unchanged","forecast":first,
        "cost_per_leg":float(policy.fraction),"stress_per_leg":float(stress)}
    if risk["halted"]:return {"status":"native_halted"}
    if side=="sell":
        from paper_trading.native_execution_depth import minimum_exit_quantity
        rules=dict(lot_step=row["quantity_step"],min_quantity=row["min_quantity"],min_notional=row["min_quote"])
        minimum=minimum_exit_quantity(q,policy,rules)
        if D(held)/SCALE<minimum:
            return {"status":"native_residual_below_minimum","reason":"exchange_minimum",
                    "held":str(D(held)/SCALE),"minimum_exit_quantity":str(minimum),"forecast":first}
    if side=="buy":
        from paper_trading.v2_risk import loss_limit
        if not model_sized_campaign(plan) and loss_limit(risk["observed_equity_usd_minor"],risk["peak_usd_minor"],risk["day_open_usd_minor"],
                      policy=plan["risk"].get("paper_recovery_policy")):
            return {"status":"native_loss_limit"}
        if risk.get("new_buys_blocked") and depth_marks is None:return {"status":"native_depth_or_risk_veto"}
        if not news_fresh:return {"status":"native_news_veto"}
        if operational and iex and authority.scope=="owner":
            from agents.issuer34 import hold as issuer_hold
            pause=issuer_hold(registry,q.market,side,now)
            if pause:return pause
        if iex and row.get("entry_enabled") is False:return {"status":"native_catalog_stale"}
        if iex and now>=row["session_end"]-900:return {"status":"native_entry_cutoff"}
        if (not at_open and series[-1][0]!=int(now//300)*300) or not traded or traded[-1]!=1 or sum(x==1 for x in traded)<2:
            return {"status":"native_trade_activity_veto"}
    if operational and authority.scope=="owner" and execute and not protect and not iex:
        from backend.native_quantum import offer as offer_physical
        offer_physical(authority,q.market,side,series,now,getattr(registry,"physical",None))
    verdict,refusal=committee(registry,signal_cycle,q,side,now)
    if refusal:return refusal
    final=predict(**args,committee=verdict,side=side)
    if not isinstance(final,dict) or not final:
        return dict(status="native_forecast_wait",reason="invalid_model_response",technical_probe=probe)
    final=dict(final,technical_probe=probe)
    target=final.get("target_fraction")
    if target is None:return {"status":"native_forecast_wait","forecast":final}
    require(finite(target) and 0<=target<=1,"native_target_fraction")
    model_target=target
    mean=final.get("forecast_used")
    if not finite(mean):return {"status":"native_forecast_missing"}
    entry_reference = None
    execution_mean = D(str(mean))
    if operational and side == "buy" and final.get("method") in ("ridge_cpu", "ridge_pqfm_cpu"):
        # These models predict the next close relative to the final input close.
        # The L2 round-trip estimate already includes crossing the spread.
        closed_at, close, known_at = series[-1]
        execution_mean = remaining_entry_return(execution_mean, close, q.book.mid)
        entry_reference = dict(close=str(close), closed_at=closed_at, known_at=known_at,
                               midpoint=str(q.book.mid), remaining_return=str(execution_mean))
    # A full exit explicitly requested by both model evaluations is atomic.
    # Soft size votes cannot turn it into an impossible partial lot. Hard
    # committee vetoes, emergency stop and independent authorization stay.
    if protect and (mean>=0 or target_side(model_target,weight)=="buy"):
        return {"status":"native_hold","reason":"profit_protection_not_confirmed","forecast":final}
    explicit_full_exit=(side=="sell" and first.get("target_fraction")==0 and model_target==0 and mean<0)
    full_exit=explicit_full_exit or protect
    if operational and side=="buy":
        other_weight=max(0.,float(exposure.get(q.base,D(0))/equity_usd)-weight)
        model_target=max(weight,model_target-other_weight)
        if other_weight and model_target<=weight:
            return {"status":"native_hold","reason":"asset_target_met_across_venues","other_weight":other_weight}
    # Clip the requested exposure BEFORE reducing it. A 90% model target
    # multiplied by a haircut used to saturate at the same 25% as a full vote.
    # Preserve the existing position, and protect headroom across all venues.
    budget143=None
    if operational and side=="buy" and authority.scope=="owner" and usd139.crypto_entry(plan,q.venue):
        used=exposure.get(q.base,D(0))
        room=usd139.entry_cash(equity_usd,used,q.currency,leg,now)
        limit=weight+float(min(room,cash)/equity)
        budget143=dict(limit_fraction=.25,exposure_usd=str(used),
                       available_quote=str(room),before_target=model_target,
                       ceiling=limit,sizing_order="cap_before_reductions_v1")
        model_target=min(model_target,limit)
        budget143["capped_target"]=model_target
        if model_target<=weight or room<minimum_debit:
            return dict(status="native_hold",reason="asset_budget_143",risk143=budget143,forecast=final)
    memory=None
    if operational and side=="buy" and authority.scope=="owner" and model_sized_campaign(plan):
        from paper_trading.market_feedback119 import read
        with authority.executor.transaction(write=False) as history:
            memory=read(history,authority.directory,epoch,q.market,q.base,now)
        # Repeated signals cannot accumulate beyond the reduced target.
        model_target=max(weight,model_target*memory["size_factor"])
    factor=verdict["factor"]
    # Apply the committee haircut to the requested CHANGE, not the existing
    # inventory. The scanner must not apply it a second time.
    target=0. if full_exit else weight+(model_target-weight)*factor
    if operational and side=="buy" and not model_sized_campaign(plan):
        ratio=float(leg.book.bid/leg.book.ask) if q.currency!="USD" else 1.
        target=min(target,.149*ratio)
    from learning.quote_forecast138 import adjust_entry
    target, hybrid_budget = adjust_entry(side,getattr(authority,"scope",None),operational,
                                         final,series,q.book,now,stress,weight,target)
    if budget143:
        # Defend the final bound even if an upstream model changes in the future.
        mem_factor=memory["size_factor"] if memory else 1.
        anchor_factor=hybrid_budget["factor"] if hybrid_budget else 1.
        # A later bar or another venue must not refill a previously discounted
        # sleeve up to the undiscounted 25%. This is a ceiling, not a second vote.
        combined=D(str(mem_factor))*D(str(factor))*D(str(anchor_factor))
        guarded=usd139.entry_cash(equity_usd*combined,used,q.currency,leg,now)
        target=min(target,budget143["capped_target"],weight+float(guarded/equity))
        budget143.update(memory_factor=mem_factor,committee_factor=factor,
                         anchor_factor=anchor_factor,adjusted_room=str(guarded),
                         effective_target=target)
        from paper_trading.native_valuation import prudent_ceiling
        budget143["prudent_ceiling"]=prudent_ceiling(equity_usd,used,final.get("target_fraction"),
            combined,target,weight,equity,q.currency,leg,now)
        if target<=weight:
            return dict(status="native_hold",reason="asset_budget_143",risk143=budget143,forecast=final)
    fraction=target if side=="buy" else max(0.,weight-target)
    if target_side(target,weight)!=side or fraction<=0:return {"status":"native_hold","forecast":final,
        "reason":"allocation_at_limit","effective_target":target}
    rules=dict(lot_step=row["quantity_step"],min_quantity=row["min_quantity"],min_notional=row["min_quote"])
    if depth_marks is not None:
        depth_marks=dict(depth_marks);depth_marks[(q.venue,q.market)]=(depth,policy,rules)
    with authority.executor.transaction() as db:
        terms=NativeScanTerms(db,q,depth,cash=cash,equity=equity,held=held,policy=policy,rules=rules,
                              now=now,side=side,stress_fraction=stress,
                              protect_entry=operational and authority.scope=="owner",fx=leg,
                              on_demand=usd139.enabled(plan))
        if full_exit:
            from paper_trading.native_campaign_risk import remaining_basis_usd
            from paper_trading.native_currency import usd_liquidation_value
            def measured_profit(net):
                basis=remaining_basis_usd(db,plan,q.venue,q.market,held)
                if usd139.enabled(plan):
                    return basis,usd139.liquidation(q.currency,net,leg,now)
                return basis,usd_liquidation_value(net,q.currency,now,leg)
            result=full_exit_screen(terms,mean,profit_context=measured_profit if operational else None)
            if protect:
                if not result.get("selected") or result.get("exit_trigger")!="net_profit_on_flat_signal":
                    return {"status":"native_hold","reason":"profit_protection_no_verified_net_profit_or_depth",
                            "screen":result,"forecast":final}
                result["execution_basis"]="native_bearish_profit_exit"
                result["exit_trigger"]="net_profit_on_bearish_hold"
                result["selected"].update(execution_basis=result["execution_basis"],exit_trigger=result["exit_trigger"],
                                          rule="bearish_net_profit_protection")
        else:
            result=scan(q.market,[r[1] for r in series[-32:]],q.book,now=now,signal=side,
                        cash_chf=None,equity_chf=None,held_units=D(held)/SCALE,can_buy=bool(news_fresh),
                        committee_factor=1.,quantity_step=rules["lot_step"],cost_guard=True,
                        confirm_signal_cost=True,legs=1,autonomous=True,allocation_fraction=fraction,native_terms=terms,
                        native_forecast_mean=float(execution_mean) if operational and side=="buy" else None)
        if entry_reference is not None:
            result["entry_reference"] = entry_reference
        if memory is not None:
            result["market_feedback"]=memory
        # Seal the requested change before cash, lot and depth clipping.
        requested_cash=equity*D(str(abs(target-weight)))
        price=q.book.ask if side=="buy" else q.book.bid
        requested_qty=(requested_cash/price//terms.step)*terms.step
        if full_exit:requested_qty=D(held)/SCALE
        result["sizing"]={"side":side,"requested_quantity":str(requested_qty),
            "requested_quote":str(requested_cash),"venue_cash":str(cash),
            "minimum_quote":str(rules["min_notional"]),"currency":q.currency}
        result["allocation_trace"]={"before":weight,"model_target":model_target,"effective_target":target,
                                    "committee_factor":factor,"explicit_full_exit":explicit_full_exit,
                                    "profit_protection":protect}
        if (operational and authority.scope=="owner" and side=="buy" and not held
                and usd139.crypto_entry(plan,q.venue) and q.currency in usd139.ENTRY_QUOTES):
            from paper_trading.entry_cost40 import explain
            chosen = result.get("selected")
            result["allocation_trace"]["entry_cost40"] = explain(
                terms, chosen["quantity"] if chosen else requested_qty, selected=bool(chosen))
        if side=="buy" and final.get("entry_calibration29"):
            result["allocation_trace"]["entry_calibration29"]=final["entry_calibration29"]
        if side=="buy" and result.get("selected"):
            result["allocation_trace"]["entry_risk_shadow"]=terms.entry_diagnostics(result["selected"]["quantity"], execution_mean)
            if (operational and authority.scope=="owner" and not held
                    and q.currency in usd139.ENTRY_QUOTES and usd139.crypto_entry(plan,q.venue)):
                from paper_trading.entry_loss27 import assess
                result["allocation_trace"]["liquidation27"]=assess(terms,series,result["selected"]["quantity"])
    if budget143:
        result["allocation_trace"]["risk143"]=budget143
    if hybrid_budget:
        result["allocation_trace"]["hybrid_budget138"] = hybrid_budget
    order=result.get("selected")
    if not order:
        reason=None
        if side=="buy":
            rejected=result.get("rejected",{})
            lots=result.get("lot_blockers",{})
            if lots:reason="entry_"+max(lots,key=lots.get)
            elif rejected.get("cost_or_edge"):reason="entry_forecast_below_net_cost"
            elif rejected.get("confirmation"):reason="entry_direction_not_confirmed"
            elif rejected.get("signal_cost"):reason="entry_price_deterioration"
            elif rejected.get("quotes_or_risk"):reason="entry_quote_or_risk"
            elif rejected.get("signal"):reason="entry_no_direction_agreement"
            if reason in ("entry_size","entry_min_lot","entry_min_notional","entry_insufficient_cash"):
                floor=max(D(str(rules["min_notional"])),D(str(rules["min_quantity"]))*q.book.ask)
                debit=floor+max(policy.minimum,floor*policy.fraction)
                result["sizing"]["required_quote_floor"]=str(debit)
                if cash<debit:reason="entry_venue_cash_below_minimum"
                elif requested_cash<debit:reason="entry_model_size_below_minimum"
        if side=="sell":
            from paper_trading.native_execution_depth import minimum_exit_quantity
            floor=minimum_exit_quantity(q,policy,rules)
            held_qty=D(held)/SCALE
            requested=held_qty if full_exit else equity*D(str(fraction))/q.book.bid
            if full_exit and result["rejected"].get("exit_cost"):reason="exit_cost_exceeds_expected_avoidance"
            elif requested<floor:reason="adjustment_below_exchange_minimum"
            elif held_qty<2*floor and requested<held_qty:reason="partial_exit_would_leave_dust"
            elif full_exit:reason="full_exit_depth_or_lot"
            else:
                blockers = result.get("lot_blockers", {})
                rejected = result.get("rejected", {})
                if blockers:reason="exit_"+max(blockers,key=blockers.get)
                elif rejected.get("signal_cost"):reason="exit_momentum_below_cost_confirmation"
                elif rejected.get("sell_band"):reason="exit_signal_below_cost_band"
                elif rejected.get("quotes_or_risk"):reason="exit_quote_or_risk"
                elif rejected.get("signal")==result.get("candidates"):reason="exit_no_direction_agreement"
                else:reason="exit_no_feasible_candidate"
        return {"status":"native_no_feasible_order","reason":reason,"screen":result,"forecast":final,
            "side":side,"held":str(D(held)/SCALE),"min_quantity":str(rules["min_quantity"]),"min_notional":str(rules["min_notional"])}
    require(order["currency"]==q.currency and order["side"]==side,"native_scan_identity")
    qty=decimal(order["quantity"],positive=True)
    cost=decimal(order["roundtrip_cost_pct"])/100
    margin=(execution_mean if side=="buy" else -D(str(mean)))-cost*D("1.25")
    if side=="buy" and usd139.enabled(plan) and q.currency!="USD":
        reserve=usd139.fx_reserve(leg,D(str(order["gross"]))+D(str(order["fee"])))
        margin-=reserve
        result["allocation_trace"]["fx_reserve_fraction"]=str(reserve)
        result["allocation_trace"]["after_reserve_fraction"]=str(margin)
    if side=="buy" and margin<=0:return {"status":"native_forecast_cost_veto","screen":result}
    if (operational and authority.scope=="owner" and side=="buy" and not held
            and q.currency in ("USD","USDT") and usd139.crypto_entry(plan,q.venue)):
        from paper_trading.entry_guard19 import check
        trace = result["allocation_trace"]
        guard = check(trace["entry_risk_shadow"], series, qty, q.currency, now)
        trace["entry_guard"] = guard
        # Prospective only. No action, size, priority, or expiry change.
        guard["shadow_only"] = True
        loss_check = trace["liquidation27"]
        if loss_check["reason"]:
            result["selected"] = None
            return dict(status="native_no_feasible_order", reason=loss_check["reason"],
                        side=side, screen=result, forecast=final)
    if not execute:return {"status":"native_screened_rehearsal","screen":result,"forecast_mean":str(mean),"net_mean_fraction":str(margin)}
    signal_deadline=min(now+120,(now//300+1)*300 if at_open else series[-1][0]+330)
    if authority.clock()>=signal_deadline:return {"status":"native_signal_expired"}
    binding={}
    entry_study=None
    if operational and authority.scope=="owner" and side=="buy":
        from paper_trading.native_epoch_execution import entry_filled
        digest=final.get("input_digest")
        with authority.executor.transaction(write=False) as history:
            if entry_filled(history,epoch,q.market,digest):
                return {"status":"native_hold","reason":"native_entry_already_filled",
                        "input_digest":digest,"closed_at":series[-1][0]}
        if not held and usd139.crypto_entry(plan,q.venue):
            from learning.native_combinations import consult as entry_filter
            entry_study=entry_filter(authority.directory,epoch,series,now)
            if entry_study and entry_study["wait"]:
                return dict(status="native_hold",reason="prospective_entry_filter",entry_study=entry_study)
        from paper_trading.network141 import entry_budget
        expires=min(depth.received,depth.asks[0].at,depth.bids[0].at)+entry_budget(q.venue)
        if usd139.enabled(plan) and q.currency!="USD":
            expires=min(expires,min(leg.book.ask_at,leg.book.bid_at)+30)
        if authority.clock()>=expires:return {"status":"native_signal_expired","reason":"network_book_age"}
        signal_deadline=min(signal_deadline,expires)
        binding["entry_digest"]=digest
    ticket=authority.executor.quote(q,side,qty,policy,depth=depth,**rules,**binding)
    evidence=dict(market=q.market,currency=q.currency,side=side,bar_sha256=fingerprint(series),
                  model_method=final.get("method"),model_input_digest=final.get("input_digest"),
                  mean=str(mean),roundtrip_cost_fraction=str(cost),selected=order,
                  source_roles=source_roles(verdict),signal_cycle=str(signal_cycle),
                  learning_selection=final.get("selection_basis"),
                  learned_version=final.get("learned_version"),
                  allocation_trace=result["allocation_trace"],
                  technical_probe=probe,initial_model_target=first.get("target_fraction"))
    if side=="buy" and operational and forecast is None:
        from learning.prudent_arbiter import snapshot
        evidence["signal_review"]=snapshot(final.get("model_arbiter"))
    if entry_study:
        evidence["entry_study"]=entry_study
    if operational and authority.scope=="owner":
        from backend.quant_context import consult as consult_quant
        quant=row.get("quant_research") or consult_quant(authority.directory,row,now)
        if quant:
            evidence["quant_research"]=quant
    if row.get("catalog_isin"):
        evidence["security_catalog"]={"venue":"trading212_demo","isin":row["catalog_isin"],
                                      "ticker":row["market_id"]+"_US_EQ","pricing":"alpaca_iex"}
    if entry_reference is not None:
        evidence["entry_reference"] = entry_reference
    if memory is not None:
        evidence["market_feedback"]=memory
    if protect:
        observed=[list(row) for row in series[-6:]]
        evidence["profit_protection"]={"kind":"native_bearish_profit_exit_v102","initial_mean":str(first_mean),
                                      "bars":observed,"bars_sha256":fingerprint(observed)}
    signal=dict(intent_sha256=ticket["intent_sha256"],currency=q.currency,market=q.market,side=side,
                at=authority.clock(),expires=signal_deadline,eligible=True,
                economic_basis="forecast_mean_v1",forecast=evidence)
    return timed141(started141,authority,ticket,signal,q,policy,depth,money,usdt_usd,depth_marks,rules,result)


def committee(registry,signal_cycle,q,side,now):
    verdict=registry.committee_for_external(str(signal_cycle),q.market,side,now=now,base=q.base,venue=q.venue)
    if verdict is None:
        return None,{"status":"native_committee_veto","reason":"committee_snapshot_unavailable","side":side}
    if not isinstance(verdict,dict) or type(verdict.get("veto")) is not bool:
        return None,{"status":"native_committee_veto","reason":"invalid_committee_vote","side":side}
    if verdict.get("veto"):
        blockers=[{"role":vote.get("id"),"reason":vote.get("reason")}
                  for vote in verdict.get("contributors",()) if vote.get("veto")]
        return None,{"status":"native_committee_veto","reason":"committee_role_veto","side":side,"blockers":blockers}
    if not finite(verdict.get("factor")) or not 0<verdict["factor"]<=1:
        return None,{"status":"native_committee_veto","reason":"committee_size_unavailable","side":side}
    return verdict,None


def submit(authority,ticket,signal,q,policy,depth,money,usdt_usd,depth_marks,rules,result):
    request="native-"+hashlib.sha256((authority.epoch_sha+":"+ticket["intent_sha256"]).encode()).hexdigest()[:48]
    authorized=authority.authorize(request,ticket["ticket_id"],signal,marks=money,usdt_usd=usdt_usd,depth_marks=depth_marks)
    if authorized["grant"] is None:return {"status":"native_authority_wait","decision":authorized["decision"]}
    receipt=authority.executor.execute(request,ticket["ticket_id"],q,policy,depth=depth,
                                      marks=money,usdt_usd=usdt_usd,depth_marks=depth_marks,**rules)
    return {"status":"native_rehearsal_fill","receipt":receipt,"decision":authorized["decision"],"screen":result}


def timed141(started,*args):
    from time import monotonic
    result=submit(*args)
    result["signal_to_result_ms"]=round((monotonic()-started)*1000,2)
    return result
