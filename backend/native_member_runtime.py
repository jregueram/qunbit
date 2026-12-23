"""Account-local USD ledger and manual paper allocation, integrated with Community.

No public cutover endpoint. Existing CHF source rows are immutable after a
verified account cutover. The official release must coordinate activation.
"""
from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR
import json
from paper_trading.native_currency import NativeInputError, decimal, round_step
from paper_trading.native_cutover_preflight import fingerprint
from paper_trading.native_l2_depth88 import fetch_l2, fresh, L2
from paper_trading.v2_market import SCALE,stamp
from backend.native_member_source import source_in_transaction
from backend.identity import Denied

ASSETS=("BTC","ETH","EUR","USDT")
USD_MARKETS={"BTC":"kraken:XXBTZUSD","ETH":"kraken:XETHZUSD",
             "EUR":"kraken:ZEURZUSD","USDT":"kraken:USDTZUSD"}

def native_default(community):
    try:
        return json.loads((community.path.parent/"native-member-policy.json").read_bytes())=={"reference":"USD","crypto_reference":"USDT"}
    except (OSError,ValueError,TypeError):
        return False

def genesis_source(community,db,user):
    """Prove that a registration placeholder has never funded a trade."""
    from backend.community import INITIAL_CENTS
    row,pending=community.capital_state(db,user["id"])
    require(row["initial_cents"] is None and not row["used"] and row["cash"]==INITIAL_CENTS
            and row["asset"] is None and row["units"]==0,"native_genesis_has_history")
    require(not db.execute("SELECT 1 FROM member_equity_observations WHERE investor=? LIMIT 1",
                           (user["id"],)).fetchone(),"native_genesis_has_history")
    return dict(schema=1,kind="unfunded_registration_placeholder",account_scope="member:"+str(user["id"]),
                placeholder_minor=row["cash"],private=bool(row["private"]))

def genesis_in_transaction(community,db,user,cents,*,private_required=True):
    """USD is new virtual capital, not a renaming or conversion of the placeholder."""
    from backend.community import MIN_MEMBER_CENTS,MAX_MEMBER_CENTS
    require(type(cents) is int and MIN_MEMBER_CENTS<=cents<=MAX_MEMBER_CENTS,"native_genesis_capital")
    source=genesis_source(community,db,user)
    require(source["private"] or (not private_required and cents==10000),"native_genesis_scope")
    sha=fingerprint(source);cash=str(D(cents)/100)
    plan=dict(schema=1,kind="native_usd_genesis",source_sha256=sha,at=community.clock(),markets=dict(USD_MARKETS),
              opening=dict(cash=cash,asset=None,units=0),opening_equity_usd=cash,
              custody="kraken_paper",reference="USD",crypto_reference="USDT")
    old=db.execute("SELECT source_sha,plan_json FROM member_native_epoch WHERE investor=?",(user["id"],)).fetchone()
    if old:
        prior=json.loads(old[1])
        require(old[0]==sha and prior.get("kind")=="native_usd_genesis"
                and decimal(prior["opening_equity_usd"])==D(cents)/100,"native_genesis_conflict")
        return "already_active"
    db.execute("INSERT INTO member_native_epoch VALUES(?,?,?,?,?)",(user["id"],sha,
               json.dumps(source,sort_keys=True),fingerprint(plan),json.dumps(plan,sort_keys=True)))
    return "activated"

def choose_usd(community,user,cents):
    with community.db(True) as db:
        genesis_in_transaction(community,db,user,cents)
    return view(community,user)
CENT=D(".01")
FEE=D(".001")
SCHEMA="""
CREATE TABLE IF NOT EXISTS member_native_epoch(investor INTEGER PRIMARY KEY REFERENCES investors(id),
 source_sha TEXT NOT NULL,source_json TEXT NOT NULL,plan_sha TEXT NOT NULL,plan_json TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS member_native_events(investor INTEGER NOT NULL REFERENCES investors(id),
 seq INTEGER NOT NULL,request TEXT NOT NULL,digest TEXT NOT NULL,body TEXT NOT NULL,
 PRIMARY KEY(investor,seq),UNIQUE(investor,request));
CREATE TABLE IF NOT EXISTS member_native_equity(investor INTEGER NOT NULL REFERENCES investors(id),
 at REAL NOT NULL,equity TEXT NOT NULL,PRIMARY KEY(investor,at));
CREATE TRIGGER IF NOT EXISTS member_native_legacy_balance BEFORE UPDATE OF cash,asset,units ON investors
 WHEN EXISTS(SELECT 1 FROM member_native_epoch WHERE investor=OLD.id)
 BEGIN SELECT RAISE(ABORT,'native member legacy frozen'); END;
CREATE TRIGGER IF NOT EXISTS member_native_legacy_allocation BEFORE INSERT ON allocations
 WHEN EXISTS(SELECT 1 FROM member_native_epoch WHERE investor=NEW.investor)
 BEGIN SELECT RAISE(ABORT,'native member legacy frozen'); END;
CREATE TRIGGER IF NOT EXISTS member_native_legacy_capital BEFORE INSERT ON member_paper_capital
 WHEN EXISTS(SELECT 1 FROM member_native_epoch WHERE investor=NEW.investor)
 BEGIN SELECT RAISE(ABORT,'native member legacy frozen'); END;
CREATE TRIGGER IF NOT EXISTS member_native_legacy_observation BEFORE INSERT ON member_equity_observations
 WHEN EXISTS(SELECT 1 FROM member_native_epoch WHERE investor=NEW.investor)
 BEGIN SELECT RAISE(ABORT,'native member legacy frozen'); END;
"""
def require(ok,reason):
    if not ok:raise NativeInputError(reason)

def active(community,user):
    with community.db() as db:
        return db.execute("SELECT 1 FROM member_native_epoch WHERE investor=?",(user["id"],)).fetchone() is not None

def catalog_row(catalog,key,base,quote,now):
    require(catalog is not None,"native_member_catalog_unavailable")
    r=catalog.lookup(key,now)
    require(r and r["market_key"]==key and r["venue"]=="kraken" and r["base"]==base
            and r["quote"]==quote and r.get("manual_available") is True,"native_member_market_identity")
    seen=r["catalog_observed_at"]
    require(type(seen) in (float,int) and 0<=now-seen<21600,"native_catalog_stale")
    step=decimal(r["quantity_step"],positive=True)
    require(step*SCALE==int(step*SCALE),"native_member_precision")
    return r

def checked_book(r,b,now):
    require(isinstance(b,L2) and (b.venue,b.market,b.base,b.currency)==
            (r["venue"],r["market_key"],r["base"],r["quote"]),"native_member_market_identity")
    b.validate(now)
    return b

def usable(b,side,now,usage):
    result=[]
    for level in b.asks if side=="buy" else b.bids:
        try:fresh(level.at,now)
        except NativeInputError:break
        key=b.market+"|"+side+"|"+format(level.price.normalize(),"f")
        old=usage.get(key,["0",0])
        require(level.at>=old[1],"native_book_regression")
        free=max(D(0),level.quantity-decimal(old[0]))
        if free:result.append((key,level,free,old[0]))
    return result

def raw_terms(levels,qty):
    raw=D(0);remain=qty;parts=[]
    for key,l,free,previous in levels:
        take=min(free,remain)
        if take:
            raw+=take*l.price;remain-=take
            parts.append(dict(key=key,price=str(l.price),quantity=str(take),observed=l.at,
                              available=str(l.quantity),previous=str(previous)))
        if not remain:break
    require(not remain,"native_member_depth")
    return raw,parts

def costs(raw,side):
    gross=round_step(raw,CENT,ROUND_CEILING if side=="buy" else ROUND_FLOOR)
    fee=round_step(gross*FEE,CENT,ROUND_CEILING)
    return gross,fee

def fitting_buy(b,r,budget,now,usage):
    step=decimal(r["quantity_step"],positive=True)
    levels=usable(b,"buy",now,usage)
    hi=int(sum((x[2] for x in levels),D(0))//step);lo=0
    while lo<hi:
        mid=(lo+hi+1)//2
        raw,_=raw_terms(levels,D(mid)*step);g,f=costs(raw,"buy")
        if g+f<=budget:lo=mid
        else:hi=mid-1
    return D(lo)*step

def fill(b,r,side,qty,now,usage):
    step=decimal(r["quantity_step"],positive=True)
    require(qty>0 and qty%step==0 and qty>=decimal(r["min_quantity"],positive=True),"min_lot")
    raw,parts=raw_terms(usable(b,side,now,usage),qty)
    require(raw>=decimal(r["min_quote"],positive=True),"min_notional")
    gross,fee=costs(raw,side)
    require(gross>fee,"cost_exceeds_gross")
    return dict(market=b.market,asset=b.base,currency=b.currency,side=side,quantity=str(qty),
                gross=str(gross),fee=str(fee),at=now,levels=parts)

def apply_fill(state,f,usage):
    qty=decimal(f["quantity"],positive=True)
    require(qty*SCALE==int(qty*SCALE) and f["currency"]=="USD" and f["side"] in ("buy","sell"),
            "native_member_fill")
    raw=D(0);total=D(0)
    for p in f["levels"]:
        key=p["key"];old=usage.get(key,["0",0]);take=decimal(p["quantity"],positive=True)
        require(key==f["market"]+"|"+f["side"]+"|"+format(decimal(p["price"],positive=True).normalize(),"f")
                and decimal(old[0])==decimal(p["previous"]) and p["observed"]>=old[1]
                and decimal(old[0])+take<=decimal(p["available"]),"native_member_depth_replay")
        fresh(p["observed"],f["at"])
        raw+=take*decimal(p["price"],positive=True);total+=take
        usage[key]=[str(decimal(old[0])+take),p["observed"]]
    require(total==qty and costs(raw,f["side"])==(decimal(f["gross"]),decimal(f["fee"])),"native_member_fill_amount")
    cash=decimal(state["cash"]);units=state["units"];asset=state["asset"]
    u=int(qty*SCALE);g=decimal(f["gross"]);fee=decimal(f["fee"])
    if f["side"]=="buy":
        require(not units or asset==f["asset"],"native_member_single_asset")
        cash-=g+fee;units+=u;asset=f["asset"]
    else:
        require(asset==f["asset"] and units>=u,"insufficient_position")
        cash+=g-fee;units-=u
        if not units:asset=None
    require(cash>=0,"native_funds")
    return dict(cash=str(cash),units=units,asset=asset)

def load(community,db,user):
    row=db.execute("SELECT * FROM member_native_epoch WHERE investor=?",(user["id"],)).fetchone()
    require(row is not None,"native_member_epoch_missing")
    source=json.loads(row["source_json"]);plan=json.loads(row["plan_json"])
    require(fingerprint(source)==row["source_sha"]==plan["source_sha256"]
            and fingerprint(plan)==row["plan_sha"] and source["account_scope"]=="member:"+str(user["id"]),
            "native_member_epoch_corrupt")
    current=(fingerprint(genesis_source(community,db,user)) if plan.get("kind")=="native_usd_genesis"
             else source_in_transaction(community,db,user)["source_sha256"])
    require(current==row["source_sha"],"native_member_source_changed")
    state=dict(plan["opening"]);prior=row["plan_sha"];seq=0;usage={};trades=[]
    for r in db.execute("SELECT * FROM member_native_events WHERE investor=? ORDER BY seq",(user["id"],)):
        e=json.loads(r["body"]);seq+=1
        require(r["seq"]==seq and e["prior"]==prior and fingerprint(e)==r["digest"]
                and e["request"]==r["request"] and e["seq"]==seq,"native_member_event_corrupt")
        for f in e["fills"]:
            require(plan["markets"].get(f["asset"])==f["market"],"native_member_market_identity")
            state=apply_fill(state,f,usage);trades.append(f)
        require(state==e["state"],"native_member_replay_mismatch")
        prior=r["digest"]
    return plan,state,prior,seq,usage,trades

def install(community,user,source_sha,*,catalog,mapping,books,cross_key):
    """Internal, explicitly invoked cutover. No client calls this function."""
    now=community.clock()
    require(set(mapping)==set(ASSETS) and len(set(mapping.values()))==len(ASSETS),"native_member_mapping")
    rows={a:catalog_row(catalog,k,a,"USD",now) for a,k in mapping.items()}
    with community.db(True) as db:
        source=source_in_transaction(community,db,user)
        require(source["source_sha256"]==source_sha,"native_member_source_changed")
        previous=db.execute("SELECT source_sha FROM member_native_epoch WHERE investor=?",(user["id"],)).fetchone()
        if previous:
            require(previous[0]==source_sha,"native_member_epoch_conflict")
            load(community,db,user)
            return "already_active"
        s=source["source"];positions=s["positions"]
        require(len(positions)<=1,"native_member_single_asset")
        asset,units=next(iter(positions.items()),(None,0))
        cash=D(s["cash_minor"])/100;converted=D(0);conversion=None
        if cash:
            r=catalog_row(catalog,cross_key,"USD","CHF",now)
            b=checked_book(r,books[cross_key],now)
            converted=fitting_buy(b,r,cash,now,{})
            conversion=fill(b,r,"buy",converted,now,{})
            residual=cash-decimal(conversion["gross"])-decimal(conversion["fee"])
            require(0<=residual<=CENT,"native_member_conversion_residual")
            conversion["residual"]=str(residual)
        native_cash=converted
        if asset=="USD":
            native_cash+=D(units)/SCALE;asset=None;units=0
        value=D(0)
        if asset:
            require(asset in rows,"native_member_market_identity")
            b=checked_book(rows[asset],books[mapping[asset]],now)
            value=D(units)/SCALE*b.top(now).bid
        plan=dict(schema=1,source_sha256=source_sha,at=now,markets=dict(mapping),
                  opening=dict(cash=str(native_cash),asset=asset,units=units),
                  opening_equity_usd=str(native_cash+value),conversion=conversion,
                  custody="kraken_paper",reference="USD",crypto_reference="USDT")
        require(community.clock()-now<=5,"native_member_cutover_stale")
        db.execute("INSERT INTO member_native_epoch VALUES(?,?,?,?,?)",(user["id"],source_sha,
                   json.dumps(s,sort_keys=True),fingerprint(plan),json.dumps(plan,sort_keys=True)))
    return "activated"

def _read(community,user):
    with community.db() as db:
        db.execute("BEGIN")
        return load(community,db,user)

def _book(community,plan,asset):
    now=community.clock()
    r=catalog_row(getattr(community,"native_catalog",None),plan["markets"][asset],asset,"USD",now)
    fetch=getattr(community,"native_fetch",fetch_l2)
    b=fetch(r,clock=community.clock)
    return r,checked_book(r,b,community.clock())

def allocate(community,user,body):
    from backend.community import request_id
    target=body.get("asset");pct=body.get("percent")
    if set(body)!={"asset","percent","request_id"} or target not in (*ASSETS,"USD") or type(pct) is not int or not 0<=pct<=100:
        raise Denied(400,"Invalid native paper allocation")
    request=request_id(body)
    with community.db() as db:
        db.execute("BEGIN")
        previous=db.execute("SELECT seq,body FROM member_native_events WHERE investor=? AND request=?",(user["id"],request)).fetchone()
        if previous:
            old=json.loads(previous["body"])
            if (old["target"],old["percent"])!=(target,pct):raise Denied(409,"Native request conflict")
            return dict(allocation_id=previous["seq"],asset=target,percent=pct)
        plan,state,prior,seq,usage,_=load(community,db,user)
    needed={a for a in (state["asset"],target) if a and a!="USD"}
    quotes={a:_book(community,plan,a) for a in needed}
    with community.db(True) as db:
        plan,state,actual,seq,usage,_=load(community,db,user)
        require(actual==prior,"native_member_state_changed")
        now=community.clock();fills=[]
        require(db.execute("SELECT count(*) FROM member_native_events WHERE investor=? AND json_extract(body,'$.at')>?",
                           (user["id"],now-60)).fetchone()[0]<12,"native_member_rate_limit")
        def order(asset,side,qty):
            nonlocal state
            r,b=quotes[asset];checked_book(r,b,now)
            f=fill(b,r,side,qty,now,usage);state=apply_fill(state,f,usage);fills.append(f)
        held=state["asset"]
        if held and target not in (held,"USD"):
            order(held,"sell",D(state["units"])/SCALE)
        held=state["asset"];cash=decimal(state["cash"])
        symbol=held if target=="USD" else target
        if symbol:
            r,b=quotes[symbol];top=b.top(now)
            quantity=D(state["units"])/SCALE if held==symbol else D(0)
            value=quantity*top.bid
            desired=(cash+value)*D(100-pct if target=="USD" else pct)/100
            step=decimal(r["quantity_step"],positive=True)
            if desired>value and target!="USD":
                qty=fitting_buy(b,r,min(cash,desired-value),now,usage)
                if qty>=decimal(r["min_quantity"],positive=True) and qty*top.ask>=decimal(r["min_quote"],positive=True):
                    order(symbol,"buy",qty)
            elif desired<value:
                qty=quantity if desired==0 else ((value-desired)/top.bid//step)*step
                if qty:order(symbol,"sell",qty)
        commit=community.clock()
        for f in fills:
            for part in f["levels"]:fresh(part["observed"],commit)
            quotes[f["asset"]][1].validate(commit)
        event=dict(seq=seq+1,request=request,prior=prior,target=target,percent=pct,at=now,
                   fills=fills,state=state)
        db.execute("INSERT INTO member_native_events VALUES(?,?,?,?,?)",(user["id"],seq+1,request,fingerprint(event),
                   json.dumps(event,sort_keys=True)))
    return dict(allocation_id=seq+1,asset=target,percent=pct)

def view(community,user,*,chart=False):
    from paper_trading.campaign_display import member_conversion, member_history, member_realized, summary
    plan,state,prior,seq,usage,trades=_read(community,user)
    cash=decimal(state["cash"]);qty=D(state["units"])/SCALE;asset=state["asset"];mark=D(0);peg=None
    if asset:
        try:
            r,b=_book(community,plan,asset);top=b.top(community.clock());mark=qty*top.bid
            if asset=="USDT":peg=dict(bid=str(top.bid),ask=str(top.ask),at=stamp(min(top.bid_at,top.ask_at)))
        except (NativeInputError,OSError,ValueError,KeyError,TypeError):mark=None
    now=community.clock();equity=cash+mark if mark is not None else None
    opening=decimal(plan["opening_equity_usd"])
    epoch=fingerprint(plan)
    conversion_fees,conversion_spend=member_conversion(trades)
    campaign=summary("member_reference",plan["at"],opening,equity,mark,not asset,conversion_fees)
    campaign["conversion_cost_usd"]=str(conversion_spend)
    portfolio=dict(kind="native_portfolio_v1",mode="paper",reference="USD",crypto_reference="USDT",
                   campaign=campaign,
                   epoch_sha256=epoch,realized_by_currency=member_realized(plan,trades),
                   valuation_fresh=equity is not None,opening_equity_usd=str(opening),
                   equity_usd=str(equity) if equity is not None else None,
                   pnl_since_cutover_usd=str(equity-opening) if equity is not None else None,
                   cash_usd_mark=str(cash),positions_usd_mark=str(mark) if mark is not None else None,
                   balances=[dict(venue="kraken",currency="USD",amount=str(cash))]+
                            ([dict(venue="kraken",currency="USDT",amount=str(qty))] if asset=="USDT" else []),
                   positions=[dict(market=plan["markets"][asset],quantity=str(qty),currency="USD",
                                   value_usd=str(mark) if mark is not None else None)] if asset and asset!="USDT" else [],
                   usdt_usd=peg,history_separate=True)
    if chart:
        with community.db(True) as db:
            _,_,current,*_=load(community,db,user)
            require(current==prior,"native_member_state_changed")
            if equity is not None:
                db.execute("INSERT OR IGNORE INTO member_native_equity VALUES(?,?,?)",(user["id"],now,str(equity)))
            points=[dict(at=stamp(t),value_usd=v) for t,v in db.execute(
                "SELECT at,equity FROM member_native_equity WHERE investor=? AND at BETWEEN ? AND ? ORDER BY at",
                (user["id"],plan["at"],now))]
        portfolio["asof"]=stamp(now)
        return dict(state=dict(native_portfolio=portfolio,valuation_fresh=equity is not None,asof=stamp(now)),
                    stats=dict(equity=points,epoch_sha256=epoch,campaign_history=member_history(points,opening,now)))
    return dict(nickname=user["nickname"],joined_at=stamp(user["joined"]),reference="USD",
                capital_setup_required=False,capital_prompt_pending=False,capital_usd=str(opening),cash_usd=str(cash),
                asset=asset,units=str(qty),native_portfolio=portfolio,
                trades=[dict(f,gross_usd=f["gross"],fee_usd=f["fee"],at=stamp(f["at"])) for f in reversed(trades[-20:])])
