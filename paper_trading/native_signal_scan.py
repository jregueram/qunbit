"""Explicit native currency sizing for the existing opportunity scanner."""
from decimal import Decimal as D, ROUND_FLOOR
from paper_trading.native_currency import NativeInputError, decimal, FeePolicy
from paper_trading.native_execution_depth import l2_terms
from paper_trading.native_valuation import round_trip
from paper_trading.v2_market import SCALE
from paper_trading.v2_sizing import Plan


def remaining_entry_return(model_return, close, mid):
    """Cap a close-to-close forecast by the upside still available at the book midpoint."""
    close = decimal(close, positive=True)
    mid = decimal(mid, positive=True)
    if not model_return.is_finite():
        raise NativeInputError("native_forecast_invalid")
    if mid <= close:
        return model_return
    return min(model_return, close * (1 + model_return) / mid - 1)


class NativeScanTerms:
    def __init__(self,db,q,depth,*,cash,equity,held,policy,rules,now,side,stress_fraction,protect_entry=False,fx=None,on_demand=False):
        if q.currency not in ("USD","USDT","EUR") or q.book!=depth.top(now):
            raise NativeInputError("native_scan_identity")
        if policy.increment!=D(".01") or type(held) is not int or held<0 or side not in ("buy","sell"):
            raise NativeInputError("native_scan_precision")
        policy.validate()
        self.db=db;self.q=q;self.depth=depth;self.currency=q.currency
        self.cash_minor=int((decimal(cash)*100).to_integral_value(rounding=ROUND_FLOOR))
        self.equity_quote=decimal(equity)
        self.equity_minor=int((self.equity_quote*100).to_integral_value(rounding=ROUND_FLOOR))
        self.held=held;self.policy=policy;self.rules=rules;self.now=now;self.side=side
        self.step=decimal(rules["lot_step"],positive=True)
        if self.step*SCALE!=int(self.step*SCALE):raise NativeInputError("native_scan_precision")
        self.stress=FeePolicy(max(policy.fraction,decimal(stress_fraction)),policy.minimum,policy.slippage,policy.increment)
        self.stress.validate()
        self.protect_entry=protect_entry
        self.fx=fx
        self.on_demand=on_demand

    def _settle(self,side,qty,policy,relaxed=False):
        rules=dict(lot_step=self.step,min_quantity=self.step,min_notional=D("0.00000001")) if relaxed else self.rules
        return l2_terms(self.db,self.q,self.depth,side,qty,self.now,policy,**rules)[0]

    def entry_diagnostics(self, quantity, remaining_return):
        """What-if metrics at signal time. Never reads a later observation or authorizes a trade."""
        from paper_trading import usd139
        from paper_trading.native_position_protection import LIMIT
        out = dict(version="entry_friction_v1", execution_authority=False, at=self.now,
                   currency=self.currency, source_at=min(self.q.book.ask_at,self.q.book.bid_at))
        if self.side != "buy":
            return dict(out, status="not_entry")
        try:
            qty = decimal(quantity,positive=True)
            mean = D(str(remaining_return))
            if not mean.is_finite():
                raise NativeInputError("native_forecast_invalid")
            buy = self._settle("buy",qty,self.policy)
            sell, parts = l2_terms(self.db, self.q, self.depth, "sell", qty, self.now,
                                   self.policy, **self.rules)
            # A fully depleted top is skipped by consume_levels. A deeper
            # level cannot supply liquidity at the original price.
            best = parts[0]
            available = (D(best["available"]) - D(best["previous_spent"])
                         if D(best["price"]) == self.q.book.bid else D(0))
            out["best_bid_unspent"] = str(available)
            friction = -round_trip(buy,sell)
            spread = qty*(self.q.book.ask-self.q.book.bid)
            commission = buy.fee+sell.fee
            impact = friction-spread-commission
            out.update(remaining_return=str(mean), quantity=str(qty),
                       spread_quote=str(spread), commissions_quote=str(commission),
                       depth_slippage_rounding_quote=str(impact), roundtrip_quote=str(friction))
            # Keep the historical evidence limitation. A fully covered quote
            # can still be costed for a veto without promoting it to L2 research.
            top_only = min(len(self.depth.asks),len(self.depth.bids)) <= 1
            conversion_reserve = D(0)
            if self.currency == "USD":
                paid, received, fx_mid = -buy.cash_delta, sell.cash_delta, D(1)
            elif self.on_demand and self.fx:
                paid = -usd139.preview(self.db,buy,self.fx,self.now)
                received = usd139.preview(self.db,sell,self.fx,self.now)
                fx_mid = self.fx.book.mid
                conversion_reserve = usd139.fx_reserve(self.fx,-buy.cash_delta)
            else:
                return dict(out, status="missing_fx")
            loss = paid-received
            cost = loss/(qty*self.q.book.mid*fx_mid)
            # The stressed variant mirrors the arbiter's doubled friction.
            # Its buffer is reported separately from the scanner's reserve.
            room = LIMIT-loss/paid
            stressed_room = LIMIT-2*loss/paid
            return dict(out, status="top_only" if top_only else "shadow", fx_reserve_fraction=str(conversion_reserve),
                        estimated_fx_cost_usd=str(loss-friction*fx_mid), normal_cost_fraction=str(cost),
                        stressed_cost_fraction=str(2*cost), stop_distance_fraction=str(room),
                        stressed_stop_distance_fraction=str(stressed_room),
                        normal_net_margin_fraction=str(mean-cost),
                        stressed_net_margin_fraction=str(mean-2*cost),
                        max_error_before_stressed_loss=str(max(D(0),mean-2*cost)),
                        stressed_buffer_positive=stressed_room>0 and mean>2*cost)
        except (ValueError, ArithmeticError, TypeError, KeyError) as exc:
            return dict(out, status=getattr(exc,"reason","invalid_inputs"))

    def _empty(self,reason):
        return Plan(0,self.q.book.mid,0,0,reason),0.,0.,0.,None

    def _exitable_lots(self, lots, held):
        """Largest addition covered by unspent bids after the existing position."""
        def fits(n):
            try:
                self._settle("sell", held + self.step*n, self.policy, relaxed=True)
            except NativeInputError as exc:
                if exc.reason == "native_depth_consumed_or_insufficient_l2":
                    return False
                # Amount minima are checked on the actual order after sizing.
                if exc.reason not in ("min_lot", "min_notional", "cost_exceeds_gross"):
                    raise
            return True

        if fits(lots):
            return lots
        hi, lo = lots, 0
        while hi-lo > 1:
            mid = (hi+lo)//2
            if fits(mid):
                lo = mid
            else:
                hi = mid
        return lo

    def plan(self,target,*,entry_mean=None,resize=None):
        f=decimal(target)
        if f>1:raise NativeInputError("native_target_fraction")
        q=self.q.book;buy=self.side=="buy";held=D(self.held)/SCALE
        target_value=D(self.equity_minor)*f/100
        if buy:
            budget=min(D(self.cash_minor)/100,max(D(0),target_value-held*q.mid))
            cap=budget/(q.ask*(1+self.policy.slippage))
        else:
            # Sell weights and the account equity share the same bid-mark basis.
            # Do not strand an entire lot due to midpoint or minor-unit rounding.
            budget=None;cap=min(held,self.equity_quote*f/q.bid)
            if f==1 or (held-cap)*q.bid<D(".01"):cap=held
        levels=self.depth.asks if buy else self.depth.bids
        cap=min(cap,sum(l.quantity for l in levels))
        hi=int((cap/self.step).to_integral_value(rounding=ROUND_FLOOR));lo=0
        while lo<hi:
            mid=(lo+hi+1)//2
            try:
                trial=self._settle(self.side,self.step*mid,self.policy,relaxed=True)
                fits=not buy or trial.gross+trial.fee<=budget
            except NativeInputError as exc:
                if exc.reason in ("cost_exceeds_gross","min_notional","min_lot"):fits=True
                elif exc.reason=="native_depth_consumed_or_insufficient_l2":fits=False
                else:raise
            if fits:lo=mid
            else:hi=mid-1
        if not lo:return self._empty("size")
        if buy and self.protect_entry:
            lo=self._exitable_lots(lo,held)
            if not lo:return self._empty("exit_depth")
        original=self._price_lots(lo,held,budget)
        if (not buy or held or not self.protect_entry or self.q.venue not in ("gate","mexc","kraken")
                or entry_mean is None or entry_mean<=0 or resize is None or lo<2):
            return original
        reason=original[0].reason
        if reason is None:
            if entry_mean>1.25*original[2]:
                return original
            reason="cost_or_edge"
        elif reason!="initial_liquidation_loss":
            return original
        # The model and committee size is an upper bound. Only reduce the first
        # purchase, never add inventory to rescue a losing position. Reprice both
        # sides against unconsumed depth. The scanner still applies all vetoes.
        floor=(q.ask-q.bid)/q.mid+2*(self.policy.slippage+self.stress.fraction)
        if entry_mean<=1.25*float(floor):
            return original
        touch=int(min(self.depth.bids[0].quantity,self.depth.asks[0].quantity)//self.step)
        smaller={lo//(2**i) for i in range(1,8)}
        if 0<touch<lo:
            smaller.add(touch)
        for lots in sorted(smaller,reverse=True):
            if not lots or self.step*lots<D(str(self.rules["min_quantity"])):
                break
            candidate=self._price_lots(lots,held,budget)
            if candidate[0].reason is None and entry_mean>1.25*candidate[2]:
                resize.update(reason=reason,original_quantity=str(self.step*lo),
                              quantity=str(self.step*lots))
                return candidate
        return original

    def _price_lots(self,lo,held,budget):
        q=self.q.book
        buy=self.side=="buy"
        qty=self.step*lo
        from paper_trading.native_execution_depth import minimum_exit_quantity
        floor=minimum_exit_quantity(self.q,self.policy,self.rules)
        if not buy and D(0)<held-qty<floor:
            # Never sell more than the authorized reduction target to fix
            # rounding. Leave a sellable remainder, or reject this size.
            # An explicitly full target already permits closing all units.
            qty=min(qty,((held-floor)/self.step).to_integral_value(rounding=ROUND_FLOOR)*self.step)
            if qty<=0:return self._empty("residual_below_minimum")
        try:
            a=self._settle(self.side,qty,self.policy)
            c=self._settle(self.side,qty,self.stress)
            if buy:
                b=self._settle("sell",qty,self.policy)
                if self.protect_entry:
                    from paper_trading.native_position_protection import inside_loss_limit
                    try:
                        if self.on_demand and self.currency != "USD":
                            from paper_trading import usd139
                            usd139.preview(self.db,a,self.fx,self.now)
                            usd139.preview(self.db,b,self.fx,self.now)
                        inside=inside_loss_limit(a,b,self.fx,self.now,on_demand=self.on_demand)
                    except NativeInputError as exc:
                        if (self.on_demand and self.currency!="USD"
                                and exc.reason=="native_depth_consumed_or_insufficient_l2"):
                            return self._empty("conversion_unavailable")
                        raise
                    if not inside:return self._empty("initial_liquidation_loss")
                d=self._settle("sell",qty,self.stress)
                self._settle("sell",held+qty,self.policy)
                if a.gross+a.fee>budget:return self._empty("insufficient_cash")
            else:
                # A risk-reducing sale does not require the hypothetical
                # ability to buy back the same amount from the ask side.
                # Keep a conservative quoted round-trip estimate for the
                # scanner, without claiming a hypothetical buy fill.
                midvalue=qty*q.mid
                floor_cost=(q.ask-q.bid)/q.mid+2*self.policy.slippage+2*max(self.stress.fraction,self.stress.minimum/midvalue)
                measured=max(D(0),(midvalue-a.gross+a.fee)/midvalue)
                stress=max(floor_cost,measured*2,(midvalue-c.gross+c.fee)*2/midvalue)
                return Plan(int(qty*SCALE),a.price,int(a.gross*100),int(a.fee*100),None),float(qty*q.bid),float(stress),float(max(floor_cost,measured*2)),None
        except NativeInputError as exc:
            return self._empty("exit_depth" if "depth" in exc.reason else exc.reason)
        midvalue=qty*q.mid
        buy_a,sell_a=(a,b) if buy else (b,a)
        buy_b,sell_b=(c,d) if buy else (d,c)
        floor=(q.ask-q.bid)/q.mid+2*self.policy.slippage+2*max(self.policy.fraction,self.policy.minimum/midvalue)
        ordinary=max(floor,-round_trip(buy_a,sell_a)/midvalue)
        stress=max(ordinary,-round_trip(buy_b,sell_b)/midvalue)
        return Plan(int(qty*SCALE),a.price,int(a.gross*100),int(a.fee*100),None),float(qty*(q.ask if buy else q.bid)),float(stress),float(ordinary),None


def full_exit_screen(terms,mean,*,profit_context=None):
    """An explicit flat target is indivisible when a partial exit leaves dust.

    Price the actual sell, not a fictional repurchase. The caller must first
    obtain a non-vetoed committee verdict and an explicit model target of zero.
    The existing ticket/authority/executor independently verify the order.
    """
    result=dict(candidates=1,unique_feasible=0,rejected={},selected=None,
                execution_basis="native_model_full_exit")
    if terms.side!="sell" or terms.held<=0 or decimal(abs(mean))<=0 or mean>=0:
        result["rejected"]["signal"]=1;return result
    plan,notional,stress,ordinary,_=terms.plan(1.)
    if plan.reason or plan.qty!=terms.held:
        result["lot_blockers"]={plan.reason or "full_exit_depth_or_lot":1}
        result["rejected"]["size"]=1;return result
    qty=D(plan.qty)/SCALE
    mid=qty*terms.q.book.mid
    gross=D(plan.gross)/100;fee=D(plan.fee)/100
    cost=max(D(0),mid-gross+fee)/mid
    result["exit_cost_pct"]=float(cost*100)
    result["forecast_mean_pct"]=float(D(str(mean))*100)
    # A model-approved full exit can protect an already positive *net*
    # position return. Do not charge a second hypothetical exit fee.
    # An unprofitable exit still requires the original avoided-loss hurdle.
    proof=None
    if profit_context is not None:
        basis,net=profit_context(gross-fee)
        proof={"basis_usd":str(basis),"net_exit_usd":str(net),"net_pnl_usd":str(net-basis)}
        result["profit_evidence"]=proof
    profitable=proof is not None and D(proof["net_pnl_usd"])>0
    if -D(str(mean))<=cost and not profitable:
        result["rejected"]["exit_cost"]=1;return result
    trigger="net_profit_on_flat_signal" if profitable else "expected_avoidance_exceeds_exit_cost"
    result["exit_trigger"]=trigger
    result["unique_feasible"]=1
    result["selected"]=dict(asset=terms.q.market,side="sell",currency=terms.currency,
        rule="model_flat_target",window=1,target_fraction=1.,target_pct=100.,
        notional=round(notional,6),gross=float(gross),fee=float(fee),quantity=str(qty),
        edge_pct=float(-D(str(mean))*100),roundtrip_cost_pct=100*stress,
        exit_cost_pct=float(cost*100),execution_basis="native_model_full_exit",exit_trigger=trigger,
        **({"profit_evidence":proof} if proof is not None else {}))
    return result


def bearish_profit_bars(bars,now):
    """Causal price confirmation, not a profit prediction or an order."""
    from math import isfinite
    from statistics import median
    if not isinstance(bars,(list,tuple)) or len(bars)!=6:return False
    if not all(isinstance(row,(list,tuple)) and len(row)==3 and
            all(type(x) in (float,int) and isfinite(x) for x in row) and
            0<row[1] and row[0]<=row[2]<=now for row in bars):return False
    if not 0<=now-bars[-1][0]<330 or any(b[0]-a[0]!=300 for a,b in zip(bars,bars[1:])):return False
    prices=[row[1] for row in bars]
    return prices[-3]>prices[-2]>prices[-1] and median(prices[-3:])<median(prices[:3])
