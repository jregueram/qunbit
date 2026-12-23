"""Connect the native rehearsal ledger to the existing HP decision producer.

No web endpoint, production cutover or fabricated grant. Only an internal
screened signal can reach the existing final_decision/await_pretrade path.
"""
from contextlib import closing
from decimal import Decimal as D, ROUND_FLOOR
from paper_trading.native_currency import settlement_venue
import json
import math
from pathlib import Path
import re
import sqlite3

from backend.native_epoch_grants import NativeGrantReader, SCHEMA
from backend.qwen_peer import await_pretrade
from learning.qwen_rules import final_decision
from paper_trading.native_campaign_risk import model_sized_campaign
from paper_trading.native_currency import NativeInputError, decimal, expected_net, usd_liquidation_value
from paper_trading.native_cutover_preflight import fingerprint, read_snapshot
from paper_trading.native_epoch_execution import NativeEpochExecutor, identity, minor, qty_units
from paper_trading.v2_market import Book, SCALE
from paper_trading import native_order_lifecycle as lifecycle
from paper_trading.v2_risk import loss_limit


def require(ok, reason):
    if not ok:
        raise NativeInputError(reason)


def finite(v):
    return type(v) in (float, int) and math.isfinite(v)


def read_book(raw):
    return Book(*(D(raw[k]) for k in ("bid","ask","bid_size","ask_size")),
                *(raw[k] for k in ("bid_at","ask_at","received_at")))


class NativeRehearsalAuthority:
    """Bind the existing decision journal to one account and one rehearsed epoch."""
    def __init__(self, path, *, account_scope, clock):
        path=Path(path).resolve(strict=True)
        from paper_trading.native_owner_activation import admit
        self.operational=admit(path)
        if self.operational:require(account_scope=="owner","native_owner_scope_required")
        require(isinstance(account_scope,str) and 0<len(account_scope)<=160,"invalid_account_scope")
        self.directory=path.parent
        self.clock=clock
        self.scope=account_scope
        self.reader=NativeGrantReader(self.directory,account_scope=account_scope,clock=clock)
        self.executor=NativeEpochExecutor(path,clock=clock,grant_reader=self.reader,require_lifecycle=True)
        source=read_snapshot(path)
        with self.executor.transaction() as db:
            epoch,plan=self.executor.epoch(db)
            require(source["source_sha256"]==plan["source_sha256"],"legacy_source_changed")
            self.executor.verify_source(db,plan)
            db.execute("""CREATE TABLE IF NOT EXISTS native_authority_scope(
                 id INTEGER PRIMARY KEY CHECK(id=1),epoch_sha TEXT NOT NULL,scope TEXT NOT NULL)""")
            old=db.execute("SELECT epoch_sha,scope FROM native_authority_scope WHERE id=1").fetchone()
            if old:
                require(old==(epoch,account_scope),"native_account_epoch_conflict")
                self.activation="already_bound"
            else:
                db.execute("INSERT INTO native_authority_scope VALUES(1,?,?)",(epoch,account_scope))
                self.activation="bound_rehearsal"
            from paper_trading import usd139,native_eur124
            if self.operational and usd139.enabled(plan):
                native_eur124.enable_wallet(db,epoch)
            self.epoch_sha=epoch

    def portfolio_view(self, *, account_scope, marks, usdt_usd=None, depth_marks=None):
        from paper_trading.native_portfolio_view import portfolio_view
        return portfolio_view(self,account_scope=account_scope,marks=marks,usdt_usd=usdt_usd,depth_marks=depth_marks)

    def authorize(self, request_id, ticket_id, signal, *, marks=None, usdt_usd=None, depth_marks=None):
        """Produce a genuine journal authorization from a sealed internal signal.

        The caller is the trusted, already-screened native engine, not a client.
        Signal inputs remain explicit for rehearsal; no live strategy is implied.
        """
        require(isinstance(request_id,str) and re.fullmatch(r"[A-Za-z0-9_-]{8,100}",request_id),"invalid_request")
        require(isinstance(ticket_id,str) and re.fullmatch(r"[a-f0-9]{48}",ticket_id),"invalid_ticket")
        # Never recycle an already journaled request as a different proposal.
        if self.reader.path.is_file():
            with closing(sqlite3.connect(self.reader.path.as_uri()+"?mode=ro",uri=True,timeout=.5)) as db:
                require(not db.execute("SELECT 1 FROM decisions WHERE id=?",(request_id,)).fetchone(),
                        "request_already_journaled")
        with self.executor.transaction() as db:
            epoch,plan=self.executor.epoch(db)
            require(epoch==self.epoch_sha and db.execute("SELECT epoch_sha,scope FROM native_authority_scope WHERE id=1").fetchone()
                    ==(epoch,self.scope),"native_account_epoch_conflict")
            r=db.execute("SELECT digest,payload,expires,used FROM native_order_tickets WHERE id=?",(ticket_id,)).fetchone()
            now=self.clock()
            require(finite(now) and r is not None and not r[3] and now<r[2],"native_quote_expired_or_used")
            digest,intent=r[0],json.loads(r[1])
            require(intent.get("origin","automatic")=="automatic","native_order_origin")
            require(fingerprint(intent)==digest and intent["epoch_sha256"]==epoch,"native_intent_mismatch")
            f=intent["fill"];side=f["side"]
            require(isinstance(signal,dict) and signal.get("intent_sha256")==digest
                    and signal.get("currency")==f["currency"] and signal.get("market")==f["market"]
                    and signal.get("side")==side,"native_signal_identity")
            start,end=signal.get("at"),signal.get("expires")
            require(finite(start) and finite(end) and intent["issued"]<=start<=now<end
                    ,"native_signal_stale")
            require(type(signal.get("eligible")) is bool,"native_screen_required")
            if f["venue"] in ("alpaca_iex","ibkr_demo","dukascopy","saxo_sim"):
                require(self.operational and self.scope=="owner" and depth_marks is not None
                        and "depth_levels" in intent,"native_owner_scope_required")
            from paper_trading.native_eur124 import cross
            leg=cross(f["currency"],marks,usdt_usd)
            book=read_book(intent["book"])
            require(book.current(now),"native_quote_expired")
            # Explicit, same-currency economic inputs. The screen must account for
            # at least the quoted entry fee. Risk-reducing sells need not show gain.
            forecast=signal.get("forecast") if signal.get("economic_basis")=="forecast_mean_v1" else None
            from paper_trading.native_position_protection import KIND, valid
            if "entry_digest" in intent:
                require(side=="buy" and isinstance(forecast,dict)
                        and forecast.get("model_input_digest")==intent["entry_digest"],
                        "native_entry_digest_mismatch")
            risk_exit=signal.get("economic_basis")==KIND
            if risk_exit:
                require(self.operational and self.scope=="owner" and side=="sell" and forecast is None,
                        "native_loss_exit_scope")
                edge=D(0)  # No expected return is asserted by a risk close.
            elif forecast is None:
                entry=decimal(signal["entry_cost"])
                require(entry>=decimal(f["fee"]),"native_cost_understated")
                edge=expected_net(signal["probability"],signal["gain"],signal["loss"],entry,signal["exit_cost"])
            else:
                require(isinstance(forecast,dict) and (forecast.get("market"),forecast.get("currency"),forecast.get("side"))==
                        (f["market"],f["currency"],side),"native_forecast_identity")
                selected=forecast["selected"]
                require(selected["currency"]==f["currency"] and selected["side"]==side and
                        decimal(selected["quantity"],positive=True)==decimal(f["quantity"],positive=True) and
                        decimal(selected["fee"])==decimal(f["fee"]) and decimal(selected["gross"])==decimal(f["gross"]),
                        "native_screen_terms_mismatch")
                mean=D(str(forecast["mean"]));cost=decimal(forecast["roundtrip_cost_fraction"])
                require(mean.is_finite() and cost==decimal(selected["roundtrip_cost_pct"])/100,"native_forecast_invalid")
                notional=decimal(f["quantity"],positive=True)*book.mid
                require(cost*notional>=decimal(f["fee"]),"native_cost_understated")
                require(all(isinstance(forecast.get(k),str) and re.fullmatch(r"[a-f0-9]{64}",forecast[k])
                            for k in ("bar_sha256","model_input_digest")) and
                        isinstance(forecast.get("model_method"),str),"native_forecast_provenance")
                effective_mean = mean
                if self.operational and side == "buy" and forecast["model_method"] in ("ridge_cpu", "ridge_pqfm_cpu"):
                    from paper_trading.native_signal_scan import remaining_entry_return
                    reference = forecast.get("entry_reference") or {}
                    from paper_trading.native_iex import opening
                    closed, known = reference.get("closed_at"), reference.get("known_at")
                    require(finite(closed) and finite(known) and closed <= known <= start
                            and (0 <= now-closed < 330 or opening(f["market"],closed,min(book.bid_at,book.ask_at),now)), "native_entry_price_reference")
                    if self.scope=="owner":
                        from paper_trading.native_position_protection import last_asset_sale
                        sold_at=last_asset_sale(db,epoch,f["base"])
                        require(sold_at is None or closed>sold_at,"entry_bar_predates_sale")
                    effective_mean = remaining_entry_return(mean, reference.get("close"), book.mid)
                    require(str(book.mid) == reference.get("midpoint") and
                            str(effective_mean) == reference.get("remaining_return"), "native_entry_price_reference")
                edge=notional*((effective_mean if side=="buy" else -mean)-D("1.25")*cost)
            reason=None
            risk=plan["risk"]
            if not signal["eligible"]:reason="native_signal_veto"
            elif self.executor.control(db,epoch):reason="emergency_stop"
            elif side=="buy" and edge<=0:reason="native_negative_edge"
            elif side=="buy" and risk.get("new_buys_blocked") and depth_marks is None:reason="native_depth_risk"
            from paper_trading import usd139
            auto=usd139.enabled(plan) and f["currency"]!="USD"
            cash_key=usd139.USD if auto else (settlement_venue(f["venue"],f["currency"]),f["currency"])
            balance=db.execute("SELECT amount FROM native_cash WHERE venue=? AND currency=?",cash_key).fetchone()
            cash=decimal(balance[0]) if balance else D(0)
            pos=db.execute("SELECT base,currency,units,scale FROM native_positions WHERE venue=? AND market=?",
                           (f["venue"],f["market"])).fetchone()
            if pos:require((pos[0],pos[1],pos[3])==(f["base"],f["currency"],SCALE),"native_position_mismatch")
            held=pos[2] if pos else 0
            qty=decimal(f["quantity"],positive=True)
            gross,fee=decimal(f["gross"],positive=True),decimal(f["fee"])
            if risk_exit:
                require(valid(db,epoch,plan,f,held,signal.get("position_protection"),intent["issued"],now,leg),
                        "native_loss_exit_evidence")
            if auto and side=="buy":
                cash=usd139.capacity(cash,f["currency"],leg,now)
                fx_cost=usd139.fx_reserve(leg,gross+fee)
                # The grant must carry the same margin as the screen after
                # allowing for conversion in both directions. This is a
                # planning reserve, never another debit to the USD ledger.
                allowance=qty*book.mid*fx_cost
                edge-=allowance
                if edge<=0:reason=reason or "native_negative_edge"
            if side=="buy" and cash<gross+fee:reason=reason or "native_funds"
            if side=="sell" and held<qty_units(qty):reason=reason or "insufficient_position"
            if forecast is not None and forecast["selected"].get("execution_basis") in ("native_model_full_exit","native_bearish_profit_exit"):
                trace=forecast.get("allocation_trace") or {}
                mode=forecast["selected"]["execution_basis"]
                midvalue=qty*book.mid
                one_way=max(D(0),midvalue-gross+fee)/midvalue
                require(side=="sell" and held==qty_units(qty) and trace.get("effective_target")==0
                        and 0<trace.get("committee_factor",0)<=1 and mean<0,"native_full_exit_evidence")
                if mode=="native_model_full_exit":
                    require(trace.get("explicit_full_exit") is True
                            and trace.get("model_target")==forecast.get("initial_model_target")==0,"native_full_exit_evidence")
                else:
                    from paper_trading.native_signal_scan import bearish_profit_bars
                    x=forecast.get("profit_protection") or {}
                    from math import isfinite,isclose
                    before=trace.get("before");initial=forecast.get("initial_model_target");target=trace.get("model_target")
                    require(trace.get("profit_protection") is True and trace.get("explicit_full_exit") is False
                            and all(type(v) in (int,float) and isfinite(v) and 0<=v<=1 for v in (before,initial,target))
                            and isclose(before,initial,rel_tol=0.,abs_tol=1e-12) and target<=before+1e-12
                            and x.get("kind")=="native_bearish_profit_exit_v102"
                            and x.get("bars_sha256")==fingerprint(x.get("bars"))
                            and bearish_profit_bars(x.get("bars"),now)
                            and D(x.get("initial_mean","0")).is_finite() and D(x.get("initial_mean","0"))<0
                            and forecast["selected"].get("exit_trigger")=="net_profit_on_bearish_hold",
                            "native_profit_protection_evidence")
                if forecast["selected"].get("exit_trigger") in ("net_profit_on_flat_signal","net_profit_on_bearish_hold"):
                    from paper_trading.native_campaign_risk import remaining_basis_usd
                    basis=remaining_basis_usd(db,plan,f["venue"],f["market"],held)
                    net=(usd139.liquidation(f["currency"],gross-fee,leg,now) if auto else
                         usd_liquidation_value(gross-fee,f["currency"],now,leg))
                    proof=forecast["selected"].get("profit_evidence") or {}
                    require(net>basis and D(proof.get("basis_usd","0"))==basis
                            and D(proof.get("net_exit_usd","0"))==net
                            and D(proof.get("net_pnl_usd","0"))==net-basis,"native_full_exit_profit_evidence")
                else:
                    require(-mean>one_way,"native_full_exit_evidence")
            if side=="buy" and reason is None:
                # The executor independently repeats these checks at commit.
                from paper_trading.native_currency import NativeQuote
                q=NativeQuote(f["venue"],f["market"],f["base"],f["currency"],book)
                m=dict(marks or {});m[(q.venue,q.market)]=q
                equity,exposure=self.executor._valuation(db,m,now,usdt_usd)
                risk=self.executor.observe_risk(db,epoch,plan,equity,now)
                spend=(-usd139.liquidation(f["currency"],-gross-fee,leg,now) if auto else
                       usd_liquidation_value(gross+fee,f["currency"],now,leg))
                if usd139.crypto_entry(plan,f["venue"]) and spend>usd139.headroom(equity,exposure.get(f["base"],D(0))):
                    reason="asset_limit"
                value=usd_liquidation_value(qty*book.bid,f["currency"],now,leg)
                ec=minor(equity,ROUND_FLOOR);projected=minor(equity-spend+value,ROUND_FLOOR)
                if depth_marks is not None:
                    from paper_trading.native_currency import Settlement
                    fill=Settlement(f["venue"],f["market"],f["base"],f["currency"],side,qty,D(f["price"]),gross,fee)
                    try:ec,projected=self.executor.depth_limits(db,m,depth_marks,now,usdt_usd,fill,ec,projected)
                    except NativeInputError as exc:reason=exc.reason
                if reason is not None:pass
                elif ec<=0 or projected<=0:reason="insolvent"
                elif not model_sized_campaign(plan) and minor(spend)>ec*15//100:reason="order_size_limit"
                elif not model_sized_campaign(plan) and minor(exposure.get(f["base"],D(0))+value)>projected*25//100:reason="asset_limit"
                elif (book.ask-book.bid)/book.mid>D(".015"):reason="wide_spread"
                else:
                    from paper_trading.native_operational_risk import buy_veto
                    reason=buy_veto(db,plan,risk,ec,projected,minor(spend),now)
                    if reason in ("drawdown_limit","daily_loss_limit"):reason="native_loss_limit"
                if reason is None:
                    from paper_trading.native_campaign_risk import check_campaign
                    from paper_trading.native_currency import Settlement
                    fill=Settlement(f["venue"],f["market"],f["base"],f["currency"],side,qty,D(f["price"]),gross,fee)
                    try:check_campaign(db,plan,m,usdt_usd,fill,ec,now)
                    except NativeInputError as exc:reason=exc.reason
            lifecycle.bind(db,ticket_id,request_id,self.scope,digest,start,end)
        # This is the SAME decision producer as the two legacy paper routes,
        # not direct inserts of PASS rows. The rehearsal is separately scoped.
        from backend.native_quantum import consult
        rows,review=[],dict(status="not_eligible",binding=False)
        if self.operational and self.scope=="owner" and reason is None:
            try:
                rows,review=consult(self,f["market"],side,forecast,now,
                    risk_exit or bool((forecast or {}).get("profit_protection")))
            except (OSError,sqlite3.Error,KeyError,TypeError,ValueError,ArithmeticError):
                review=dict(status="readout_unavailable",binding=False)
        decision=final_decision(f["market"],side,now,f["quantity"],rows)
        if rows:
            if side=="buy":
                review.update(policy="physical-buy-ceiling-v1",binding=review["status"]=="disagree")
            decision["reason"]="Consulta física registrada antes de la revisión del motor." if decision["action"]=="pass" else decision["reason"]
        if reason is not None:
            decision.update(action="wait",reason=reason,authority="native_epoch_screen")
        decision["evidence"]={"route":"native_epoch_rehearsal","base":f["base"],"book":intent["book"],
                              "expires":min(end,intent["expires"]),"native_currency":f["currency"],
                              "source_roles":[],"signal_sha256":fingerprint(signal)}
        if risk_exit:
            decision["evidence"]["position_protection"]=signal["position_protection"]
            decision["evidence"]["source_roles"]=signal["source_roles"]
        if forecast is not None:
            decision["evidence"]["native_forecast"]=forecast
            decision["evidence"]["source_roles"]=forecast.get("source_roles",[])
            if side=="buy" and self.operational and "signal_review" in forecast:
                # Metadata for the isolated counterfactual only, never an authorization.
                from learning.prudent_arbiter import authority_snapshot
                decision["evidence"]["authorization_review"]=authority_snapshot(self.directory,f["market"],now)
        decision["evidence"]["quantum_review"]=review
        decision["evidence"]["signal_at"]=start
        decision["evidence"]["signal_expires"]=end
        decision["native_authorization"]={"kind":SCHEMA,"account_scope":self.scope,
                                          "intent":intent,"intent_sha256":digest,"expected_net":str(edge)}
        if auto and side=="buy":
            decision["native_authorization"].update(fx_allowance=str(allowance),expected_currency=f["currency"])
        final=await_pretrade(self.directory,request_id,decision,self.clock)
        grant=self.reader(request_id)
        with self.executor.transaction() as db:
            admitted=lifecycle.decision_observed(db,ticket_id,request_id,final,grant,self.clock())
        if not admitted:grant=None
        require(final.get("action")!="pass" or grant is not None,"native_producer_receipt_invalid")
        return {"decision":final,"grant":grant}
