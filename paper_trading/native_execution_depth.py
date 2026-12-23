"""Atomic native L2 terms, shared by quote and commit. Paper rehearsal only."""
from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR
from paper_trading.native_currency import settlement_venue, NativeInputError, decimal
from paper_trading.native_l2_depth88 import L2, fresh


def require(ok,reason):
    if not ok:raise NativeInputError(reason)


def l2_terms(db,q,depth,side,quantity,now,policy,*,lot_step,min_quantity,min_notional):
    q.validate(now);policy.validate()
    require(isinstance(depth,L2) and (depth.venue,depth.market,depth.base,depth.currency)==
            (q.venue,q.market,q.base,q.currency) and depth.top(now)==q.book,"native_l2_identity")
    from paper_trading.native_valuation import price_levels, usage_for
    levels = depth.asks if side == "buy" else depth.bids
    return price_levels(q, side, quantity, levels, now, policy,
                        lot_step=lot_step, min_quantity=min_quantity, min_notional=min_notional,
                        previous=usage_for(db, q, side, levels))


def revalidate(q,depth,parts,now):
    q.validate(now)
    require(depth.top(now)==q.book,"native_l2_identity")
    for item in parts:fresh(item["observed"],now)


def reserve(db,fill,parts):
    for p in parts:
        row=db.execute("SELECT spent,observed FROM native_depth_usage WHERE venue=? AND market=? AND side=? AND price=?",
                       (fill.venue,fill.market,fill.side,p["price"])).fetchone()
        prior=decimal(row[0]) if row else D(0)
        require(prior==decimal(p["previous_spent"]) and (not row or row[1]<=p["observed"]),
                "native_depth_consumed")
        spent=prior+decimal(p["quantity"],positive=True)
        require(spent<=decimal(p["available"]),"native_depth_consumed")
        db.execute("""INSERT INTO native_depth_usage VALUES(?,?,?,?,?,?)
            ON CONFLICT(venue,market,side,price) DO UPDATE SET spent=excluded.spent,observed=excluded.observed""",
            (fill.venue,fill.market,fill.side,p["price"],str(spent),p["observed"]))


def minimum_exit_quantity(q,policy,rules):
    """Necessary minimum at the best bid, never a promise of executable depth."""
    step=decimal(rules["lot_step"],positive=True)
    price=q.book.bid*(1-policy.slippage)
    minimum=max(decimal(rules["min_quantity"],positive=True),
                decimal(rules["min_notional"],positive=True)/price,
                (policy.minimum+policy.increment)/price)
    return (minimum/step).to_integral_value(rounding=ROUND_CEILING)*step

def dust_repair(db,q,depth,policy,rules,fill,now):
    """One minimum valid buy to restore sellability of existing dust.

    Only used for a specifically owner-authorized manual paper order.
    Never qualifies an ordinary new position or a speculative top-up.
    """
    if fill.side!="buy" or fill.venue!=q.venue or fill.market!=q.market:return False
    row=db.execute("SELECT units,scale FROM native_positions WHERE venue=? AND market=?",
                   (q.venue,q.market)).fetchone()
    if not row:return False
    held=D(row[0])/row[1];floor=minimum_exit_quantity(q,policy,rules)
    if not 0<held<floor:return False
    step=decimal(rules["lot_step"],positive=True)
    buy_price=q.book.ask*(1+policy.slippage)
    minimum=max(decimal(rules["min_quantity"],positive=True),
        decimal(rules["min_notional"],positive=True)/buy_price,
        (policy.minimum+policy.increment)/buy_price, floor-held)
    minimum=(minimum/step).to_integral_value(rounding=ROUND_CEILING)*step
    if fill.quantity!=minimum:return False
    try:l2_terms(db,q,depth,"sell",held+fill.quantity,now,policy,**rules)
    except NativeInputError:return False
    return True

def liquidation_equity(db, marks, depth_marks, now, cross=None, fill=None, *, require_full=False):
    # Risk-only full-depth net mark; no cash moves or level reservations.
    cash={(v,c):decimal(a) for v,c,a in db.execute(
        'SELECT venue,currency,amount FROM native_cash')}
    pos={(v,m):(b,c,D(u)/s) for v,m,b,c,u,s in db.execute(
        'SELECT venue,market,base,currency,units,scale FROM native_positions')}
    from paper_trading import usd139, native_eur124
    automatic = usd139.active(db)
    fx_volume = {}
    if fill is not None:
        ck=(settlement_venue(fill.venue,fill.currency),fill.currency);pk=(fill.venue,fill.market)
        if fill.currency!="USD" and automatic:
            ck=usd139.USD
            cash[ck]+=usd139.preview(db,fill,native_eur124.cross(fill.currency,marks,cross),now,
                                     projected=fx_volume)
        else:
            cash[ck]=cash.get(ck,D(0))+fill.cash_delta
        b,c,held=pos.get(pk,(fill.base,fill.currency,D(0)))
        require((b,c)==(fill.base,fill.currency),'native_position_mismatch')
        pos[pk]=(b,c,held+(fill.quantity if fill.side=='buy' else -fill.quantity))
    total={'USD':D(0),'USDT':D(0),'EUR':D(0)}
    for (_,currency),amount in cash.items():
        require(amount>=0 and currency in total,'native_funds')
        total[currency]+=amount
    def terms(q,qty):
        key=(q.venue,q.market)
        require(key in depth_marks,'native_risk_depth_missing')
        depth,policy,rules=depth_marks[key]
        return l2_terms(db,q,depth,'sell',qty,now,policy,**rules)[0]
    from paper_trading import native_eur124 as eur
    r=eur.receipt(db)
    if r and not eur.wallet_enabled(db):
        eur.mark(r["eur"],marks,now)
        require(not pos.get(eur.KEY,(None,None,0))[2],"native_risk_cross_reused_or_missing")
        sold=terms(marks[eur.KEY],D(r["eur"]))
        total["USD"]+=sold.gross-sold.fee
    for key,(base,currency,qty) in sorted(pos.items()):
        require(qty>=0,'insufficient_position')
        if not qty:continue
        q=marks.get(key)
        require(q is not None and (q.venue,q.market,q.base,q.currency)==
                (*key,base,currency),'native_mark_missing')
        require(key in depth_marks,'native_risk_depth_missing')
        depth,policy,rules=depth_marks[key]
        q.validate(now);depth.validate(now);policy.validate()
        require(depth.top(now)==q.book,"native_l2_identity")
        # A remainder below the exchange minimum is still owned and
        # bid-marked, but has ZERO immediate liquidation value. Do not
        # fabricate an order or ignore missing/consumed market depth.
        step=decimal(rules["lot_step"],positive=True)
        executable=(qty/step).to_integral_value(rounding=ROUND_FLOOR)*step
        minimum=minimum_exit_quantity(q,policy,rules)
        if require_full:
            require(executable==qty and executable>=minimum,"native_incomplete_exit_lot")
        if executable<minimum:continue
        sold=terms(q,executable)
        if automatic and currency != "USD":
            # On-demand accounts settle EACH sale to USD. Each incurs its own
            # minimum commission and shares the same already depleted FX bid.
            fx = eur.cross(currency,marks,cross)
            require(fx is not None, "native_risk_cross_reused_or_missing")
            fx_key = (fx.venue, fx.market)
            require(fx_key not in pos and fx_key in depth_marks, "native_risk_cross_reused_or_missing")
            require(depth_marks[fx_key][0].top(now) == fx.book, "native_l2_identity")
            total["USD"] += usd139.preview(db, sold, fx, now, projected=fx_volume)
        else:
            total[currency]+=sold.gross-sold.fee
    if total["EUR"]:
        from paper_trading import usd139
        require((r or usd139.active(db)) and eur.KEY not in pos,"native_risk_cross_reused_or_missing")
        sold=terms(eur.cross("EUR",marks,None),total["EUR"])
        total["USD"]+=sold.gross-sold.fee
    if total['USDT']:
        require(cross is not None and (cross.base,cross.currency)==('USDT','USD'),
                'missing_usdt_usd')
        key=(cross.venue,cross.market)
        require(key not in pos and key in depth_marks,'native_risk_cross_reused_or_missing')
        depth,policy,rules=depth_marks[key]
        step=decimal(rules['lot_step'],positive=True)
        qty=(total['USDT']/step).to_integral_value(rounding=ROUND_FLOOR)*step
        sold=terms(cross,qty)
        total['USD']+=sold.gross-sold.fee
    return total['USD']
