"""Paper only. Compare two executable exits of the same inventory, net of fees."""
from decimal import Decimal as D
from paper_trading.native_campaign_risk import remaining_basis_usd
from paper_trading.native_currency import usd_liquidation_value
from paper_trading.v2_market import SCALE

KIND = "native_position_protection_v115"
LIMIT = D("0.03")
# Owner paper only. Absolute profit on the remaining position, after both
# trading fees, slippage and the contemporaneous USD mark. Never portfolio NAV.
TARGET_USD = D("10.00")


def target_reached(basis, pnl):
    return basis > 0 and pnl >= TARGET_USD


def confirmed(previous, latest):
    """Rows are (checked, units, basis_usd, profit_usd), in time order."""
    t0, n0, b0, p0 = previous
    t1, n1, b1, p1 = latest
    return (n0 == n1 and n1 > 0 and D(b0) == D(b1) > 0 and 10 <= t1-t0 <= 180
            and D(p0) <= -LIMIT*D(b0) and D(p1) <= -LIMIT*D(b1))


def proof(db, epoch, market, units, checked):
    receipt = db.execute("""SELECT request_id FROM native_order_fills
        WHERE json_extract(receipt,'$.epoch_sha256')=? AND json_extract(receipt,'$.fill.market')=?
        ORDER BY rowid DESC LIMIT 1""", (epoch, market)).fetchone()
    if not receipt:
        return None
    marks = db.execute("""SELECT checked,units,basis_usd,profit_usd,peak_usd FROM native_exit_marks
        WHERE receipt=? ORDER BY checked DESC LIMIT 2""", receipt).fetchall()
    if not marks or units <= 0 or marks[0][:2] != (checked, units):
        return None
    basis,pnl,peak=map(D,marks[0][2:])
    # More frequent checks must neither postpone the stop indefinitely nor
    # shorten its confirmation. Every intervening mark must still qualify.
    if len(marks)==2 and checked-marks[1][0]<10 and basis>0 and pnl<=-LIMIT*basis:
        for older in db.execute("""SELECT checked,units,basis_usd,profit_usd,peak_usd
                FROM native_exit_marks WHERE receipt=? AND checked<? AND checked>=?
                ORDER BY checked DESC""",(receipt[0],checked,checked-180)):
            if older[1]!=units or D(older[2])!=basis or D(older[3]) > -LIMIT*basis:
                break
            if confirmed(older[:4],marks[0][:4]):
                marks[1]=older
                break
    if target_reached(basis, pnl):
        trigger="intraday_net_target"
    elif len(marks)!=2:
        return None
    elif confirmed(marks[1][:4],marks[0][:4]):
        trigger="confirmed_net_loss"
    elif basis>0 and peak>=basis*D(".02") and 0<pnl<=peak/2:
        trigger="net_profit_retracement"
    else:
        return None
    prev = marks[1] if len(marks)>1 else None
    return dict(kind=KIND, receipt=receipt[0], units=units, trigger=trigger, peak_usd=str(peak),
                checked=checked, previous_at=prev[0] if prev else None, previous_pnl_usd=prev[3] if prev else None,
                basis_usd=marks[0][2], net_pnl_usd=marks[0][3])


def valid(db, epoch, plan, fill, held, evidence, issued, now, fx):
    if not isinstance(evidence,dict) or fill["side"]!="sell" or held<=0:
        return False
    checked=evidence.get("checked")
    if type(checked) not in (float,int) or not checked<=issued<=now<=checked+10:
        return False
    if D(fill["quantity"])*SCALE != held or evidence!=proof(db,epoch,fill["market"],held,checked):
        return False
    basis=remaining_basis_usd(db,plan,fill["venue"],fill["market"],held)
    net=usd_liquidation_value(D(fill["gross"])-D(fill["fee"]),fill["currency"],now,fx)
    from paper_trading import usd139
    if usd139.enabled(plan) and fill["currency"]!="USD":
        net=D(usd139.convert(fill["currency"],D(fill["gross"])-D(fill["fee"]),fx,now)["delta_usd"])
    if basis!=D(evidence["basis_usd"]) or net-basis!=D(evidence["net_pnl_usd"]):
        return False
    if evidence["trigger"]=="intraday_net_target":
        return target_reached(basis, net-basis)
    if evidence["trigger"]=="confirmed_net_loss":
        return 0<net<=basis*(1-LIMIT)
    peak=D(evidence["peak_usd"])
    return peak>=basis*D(".02") and 0<net-basis<=peak/2


def last_asset_sale(db, epoch, base):
    """Use settled fills across venues. A rejected sell cannot block a new buy."""
    row=db.execute("""SELECT max(json_extract(receipt,'$.at')) FROM native_order_fills
        WHERE json_extract(receipt,'$.epoch_sha256')=?
        AND json_extract(receipt,'$.fill.side')='sell'
        AND upper(json_extract(receipt,'$.fill.base'))=upper(?)""",(epoch,base)).fetchone()
    return row[0] if row else None


def inside_loss_limit(buy, sale, fx, now, *, on_demand=False):
    """The executable round trip of the proposed lot must start outside the stop."""
    from paper_trading.native_campaign_risk import acquisition_cost
    if on_demand and buy.currency!="USD":
        from paper_trading import usd139
        basis=-usd139.delta(buy,fx,now)
        return usd139.delta(sale,fx,now)>basis*(1-LIMIT)
    basis = D(acquisition_cost(buy,fx,now)["cost_usd"])
    net = usd_liquidation_value(sale.gross-sale.fee,buy.currency,now,fx)
    return net > basis*(1-LIMIT)
