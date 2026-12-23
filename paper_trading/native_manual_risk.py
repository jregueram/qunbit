"""Native counterpart of the existing manual paper session and exposure gate."""
from decimal import Decimal as D, ROUND_FLOOR
from paper_trading.native_currency import NativeInputError,decimal,usd_liquidation_value
from paper_trading.v2_risk import loss_limit
from paper_trading.v2_market import SCALE

def require(ok,reason):
    if not ok:raise NativeInputError(reason)

def check_manual(db,epoch,plan,risk,equity_cents,projected,spend,now,marks,fx):
    from paper_trading.native_eur124 import cross
    cash=sum((usd_liquidation_value(a,c,now,cross(c,marks,fx)) for _,c,a in db.execute("SELECT venue,currency,amount FROM native_cash")),D(0))
    from paper_trading import native_eur124 as eur
    r=eur.receipt(db)
    if r and not eur.wallet_enabled(db):cash+=eur.mark(r["eur"],marks,now)
    after=int(((cash-spend)*100).to_integral_value(rounding=ROUND_FLOOR))
    require(after>=0 and 100*(projected-after)<=40*projected,"portfolio_exposure_limit")

def preview_checks(executor,db,f,marks,fx,depth_marks,now):
    from paper_trading.native_epoch_execution import minor
    epoch,plan=executor.epoch(db)
    require(not executor.control(db,epoch),"emergency_stop")
    cash=db.execute("SELECT amount FROM native_cash WHERE venue=? AND currency=?",(f.venue,f.currency)).fetchone()
    held=db.execute("SELECT units FROM native_positions WHERE venue=? AND market=?",(f.venue,f.market)).fetchone()
    if f.side=="sell":
        require(held and D(held[0])/SCALE>=f.quantity,"insufficient_position")
        return
    require(cash and decimal(cash[0])>=f.gross+f.fee,"native_funds")
    equity,exposure=executor._valuation(db,marks,now,fx)
    risk=executor.observe_risk(db,epoch,plan,equity,now)
    q=marks[(f.venue,f.market)]
    from paper_trading.native_eur124 import cross
    leg=cross(f.currency,marks,fx)
    spend=usd_liquidation_value(f.gross+f.fee,f.currency,now,leg)
    value=usd_liquidation_value(f.quantity*q.book.bid,f.currency,now,leg)
    ec=minor(equity,ROUND_FLOOR);projected=minor(equity-spend+value,ROUND_FLOOR)
    ec,projected=executor.depth_limits(db,marks,depth_marks,now,fx,f,ec,projected)
    require(ec>0 and projected>0 and minor(spend)<=ec*15//100,"order_size_limit")
    require(minor(exposure.get(f.base,D(0))+value)<=projected*25//100,"asset_limit")
    require((q.book.ask-q.book.bid)/q.book.mid<=D(".015"),"wide_spread")
    from paper_trading.native_operational_risk import buy_veto
    from paper_trading.native_execution_depth import dust_repair
    depth,policy,rules=depth_marks[(q.venue,q.market)]
    repair=projected>ec and dust_repair(db,q,depth,policy,rules,f,now)
    reason=buy_veto(db,plan,risk,ec,projected,minor(spend),now,repair=repair,manual=True)
    require(not reason,"native_loss_limit" if reason in ("drawdown_limit","daily_loss_limit") else reason)
    from paper_trading.native_campaign_risk import check_campaign
    check_campaign(db,plan,marks,fx,f,ec,now,manual=True)
    check_manual(db,epoch,plan,risk,ec,projected,spend,now,marks,fx)
