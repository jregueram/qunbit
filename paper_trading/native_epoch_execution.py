"""Native-currency execution backend for a reconciled rehearsal epoch.

This implements the quote -> currency-bound authorization -> atomic settlement
path on an isolated copy only. It cannot activate a production account. The
existing authority must supply a verified native grant before promotion.
"""
from contextlib import closing,contextmanager
from dataclasses import asdict
from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR
from paper_trading.native_fx124 import SOURCES,identity as fx_step
from paper_trading.native_currency import settlement_venue
import json,math,re,secrets,sqlite3
from pathlib import Path
from paper_trading.native_campaign_risk import model_sized_campaign
from paper_trading.native_currency import NativeInputError,decimal,usd_liquidation_value
from paper_trading.native_valuation import top_terms as settle, from_notional, check_lot
from paper_trading.native_cutover_preflight import fingerprint, snapshot_in_transaction
from paper_trading.v2_market import SCALE
from paper_trading import native_order_lifecycle as lifecycle

def require(ok,reason):
    if not ok:raise NativeInputError(reason)

def minor(value,rounding=ROUND_CEILING):
    return int((value*100).to_integral_value(rounding=rounding))

def entry_filled(db, epoch, market, digest):
    """Only a committed automatic buy consumes a forecast. Tickets alone do not."""
    require(isinstance(digest,str) and re.fullmatch(r"[a-f0-9]{64}",digest),
            "native_entry_digest_invalid")
    return db.execute("""
        SELECT 1 FROM native_order_fills f JOIN native_order_tickets t ON t.id=f.ticket_id
        WHERE json_extract(t.payload,'$.entry_digest')=?
          AND json_extract(t.payload,'$.epoch_sha256')=?
          AND json_extract(t.payload,'$.fill.market')=?
          AND json_extract(t.payload,'$.fill.side')='buy' LIMIT 1
        """,(digest,epoch,market)).fetchone() is not None


def qty_units(q):
    n=q*SCALE
    require(n==int(n) and n>0,"invalid_native_precision")
    return int(n)

def identity(quote):
    return (quote.venue,quote.market,quote.base,quote.currency)

def payload(fill):
    return {k:str(v) for k,v in asdict(fill).items()}

SCHEMA=(
"""CREATE TABLE IF NOT EXISTS native_control(
 id INTEGER PRIMARY KEY CHECK(id=1),epoch_sha TEXT NOT NULL,halted INTEGER NOT NULL CHECK(halted IN (0,1)))""",
"""CREATE TABLE IF NOT EXISTS native_risk_observations(
 id INTEGER PRIMARY KEY,epoch_sha TEXT NOT NULL,at REAL NOT NULL,
 equity_minor INTEGER NOT NULL CHECK(equity_minor>=0),
 peak_minor INTEGER NOT NULL CHECK(peak_minor>=equity_minor),
 day INTEGER NOT NULL,day_open_minor INTEGER NOT NULL CHECK(day_open_minor>0))""",
"""CREATE TABLE IF NOT EXISTS native_order_tickets(
 id TEXT PRIMARY KEY, digest TEXT NOT NULL, payload TEXT NOT NULL, expires REAL NOT NULL, used INTEGER NOT NULL DEFAULT 0)""",
"""CREATE TABLE IF NOT EXISTS native_order_fills(
 request_id TEXT PRIMARY KEY, ticket_id TEXT NOT NULL UNIQUE, digest TEXT NOT NULL, receipt TEXT NOT NULL)""",
"""CREATE TABLE IF NOT EXISTS native_depth_usage(
 venue TEXT NOT NULL,market TEXT NOT NULL,side TEXT NOT NULL,price TEXT NOT NULL,spent TEXT NOT NULL,
 observed REAL NOT NULL,PRIMARY KEY(venue,market,side,price))""",
)


def replay_integrity(db,epoch,plan):
    """Check accounting consistency of the native epoch, without repairing data.

    L2 replay checks the consumed levels recorded in the receipt, not the
    availability of unrecorded levels or independent venue execution.
    """
    from paper_trading.native_currency import NativeQuote,FeePolicy
    from paper_trading.native_l2_depth88 import fresh
    from paper_trading.v2_market import Book
    cash={(b["venue"],b["currency"]):decimal(b["amount"]) for b in plan["balances"]}
    from paper_trading.native_cash_allocation95 import replay as replay_allocation
    cash=replay_allocation(db,epoch,plan,cash)
    positions={(p["venue"],p["market"]):(p["base"],p["quote"],p["units"],p["scale"]) for p in plan["positions"]}
    from paper_trading import native_eur124 as eur
    from paper_trading import usd139
    reserve=eur.receipt(db)
    if usd139.enabled(plan):
        require(not reserve and set(cash)=={usd139.USD},"native_cash_replay_mismatch")
    depth={}; consumed=set();count=0
    if reserve and eur.wallet_enabled(db):cash[eur.EUR]=D(reserve["eur"])
    if reserve and reserve["after_fills"]==0:eur.replay(reserve,epoch,plan,cash,depth)
    for request,ticket,digest,raw in db.execute("SELECT request_id,ticket_id,digest,receipt FROM native_order_fills ORDER BY rowid"):
        receipt=json.loads(raw)
        require(fingerprint(receipt)==digest and receipt["request_id"]==request and receipt["ticket_id"]==ticket
                and receipt["epoch_sha256"]==epoch and receipt["kind"]=="native_rehearsal_fill","native_receipt_mismatch")
        require(re.fullmatch(r"[a-f0-9]{64}",receipt["grant_sha256"]) is not None,"native_grant_receipt_missing")
        t=db.execute("SELECT digest,payload,expires,used FROM native_order_tickets WHERE id=?",(ticket,)).fetchone()
        require(t is not None and t[3]==1 and ticket not in consumed,"native_ticket_mismatch")
        intent=json.loads(t[1]);f=receipt["fill"];original=intent["fill"];at=receipt["at"]
        require(receipt.get("origin","automatic")==intent.get("origin","automatic"),"native_order_origin")
        if receipt.get("origin")=="manual":
            grant=lifecycle.read_manual(db,ticket,request)
            require(grant is not None and grant["intent_sha256"]==t[0] and grant["epoch_sha256"]==epoch
                    and grant["issued"]<=at<grant["expires"] and fingerprint(grant)==receipt["grant_sha256"],
                    "native_manual_receipt_mismatch")
        require(fingerprint(intent)==t[0]==receipt["intent_sha256"] and intent["epoch_sha256"]==epoch
                and intent["expires"]==t[2] and type(at) in (float,int) and math.isfinite(at)
                and intent["issued"]<=at<t[2],"native_ticket_mismatch")
        keys=("venue","market","base","currency","side")
        require(all(f[k]==original[k] for k in keys)
                and decimal(f["quantity"],positive=True)==decimal(original["quantity"],positive=True),"native_fill_identity")
        b=receipt["book"]
        book=Book(*(D(b[k]) for k in ("bid","ask","bid_size","ask_size")),*(b[k] for k in ("bid_at","ask_at","received_at")))
        q=NativeQuote(f["venue"],f["market"],f["base"],f["currency"],book)
        q.validate(at)
        if q.venue in ("alpaca_iex",*SOURCES):
            require(receipt.get("paper_cash_key")==["kraken","USD"] and q.currency=="USD"
                    and receipt.get("source")==SOURCES.get(q.venue,"Alpaca IEX BBO") and "depth_levels" in receipt
                    and D(intent["rules"]["lot_step"])==(fx_step(q.venue,q.market,q.base) if q.venue in SOURCES else D(1)),"native_receipt_mismatch")
        policy=FeePolicy(**{k:D(v) for k,v in intent["policy"].items()});policy.validate()
        require(("depth_levels" in intent)==("depth_levels" in receipt),"native_depth_mode_changed")
        from paper_trading.kraken_snapshot97 import verify_terms
        if "depth_snapshot" in intent:
            b0=intent["book"];oldbook=Book(*(D(b0[k]) for k in ("bid","ask","bid_size","ask_size")),*(b0[k] for k in ("bid_at","ask_at","received_at")))
            verify_terms(intent["depth_snapshot"],identity(q),oldbook,intent.get("depth_levels"),f["side"],intent["issued"])
        if "depth_snapshot" in receipt:
            verify_terms(receipt["depth_snapshot"],identity(q),book,receipt.get("depth_levels"),f["side"],at)
        if "depth_levels" not in receipt:
            fill=settle(q,f["side"],f["quantity"],at,policy,**intent["rules"])
            touch=book.ask if fill.side=="buy" else book.bid
            stamp=book.ask_at if fill.side=="buy" else book.bid_at
            dk=(fill.venue,fill.market,fill.side,format(touch.normalize(),"f"))
            spent,last=depth.get(dk,(D(0),0))
            require(stamp>=last and spent+fill.quantity<=(book.ask_size if fill.side=="buy" else book.bid_size),
                    "native_replay_depth_mismatch")
            depth[dk]=(spent+fill.quantity,stamp)
        else:
            side=f["side"];buy=side=="buy";require(side in ("buy","sell"),"invalid_side")
            quantity=decimal(f["quantity"],positive=True)
            rules=intent["rules"]
            check_lot(quantity, rules["lot_step"], rules["min_quantity"])
            parts=receipt["depth_levels"]
            require(isinstance(parts,list) and 0<len(parts)<=100,"native_replay_depth_mismatch")
            total=D(0);notional=D(0);last_price=None
            touch=book.ask if buy else book.bid
            for part in parts:
                price=decimal(part["price"],positive=True);take=decimal(part["quantity"],positive=True)
                level=format(price.normalize(),"f");stamp=part["observed"];fresh(stamp,at)
                require(part["price"]==level and (price>=touch if buy else price<=touch)
                        and (last_price is None or (price>last_price if buy else price<last_price)),
                        "native_replay_depth_mismatch")
                dk=(q.venue,q.market,side,level);spent,last=depth.get(dk,(D(0),0))
                available=decimal(part["available"],positive=True)
                require(stamp>=last and decimal(part["previous_spent"])==spent and spent+take<=available,
                        "native_replay_depth_mismatch")
                if price==touch:
                    require(stamp==(book.ask_at if buy else book.bid_at) and available==(book.ask_size if buy else book.bid_size),
                            "native_replay_depth_mismatch")
                depth[dk]=(spent+take,stamp);total+=take;notional+=price*take;last_price=price
            require(total==quantity,"native_replay_depth_mismatch")
            fill=from_notional(q, side, quantity, notional, policy, rules["min_notional"])
        actual=payload(fill)
        if q.currency=="EUR" and not usd139.enabled(plan):
            require(reserve and at>=reserve["at"] and count>=reserve["after_fills"] and q.venue=="kraken"
                    and (f["side"]=="sell" or "cost_usd" in receipt),"eur_fill_unfunded")
        if "cost_usd" in receipt:
            from paper_trading.native_campaign_risk import verified_cost
            verified_cost(receipt)
        require(all(actual[k]==f[k] for k in keys)
                and all(D(actual[k])==D(f[k]) for k in ("quantity","price","gross","fee")),"native_fill_amount_mismatch")
        gross_limit=decimal(original["gross"],positive=True);fee_limit=decimal(original["fee"])
        require(fill.fee<=fee_limit and
                ((fill.price<=D(original["price"]) and fill.gross<=gross_limit) if fill.side=="buy"
                 else (fill.price>=D(original["price"]) and fill.gross-fill.fee>=gross_limit-fee_limit)),
                "native_fill_price_mismatch")
        ck=(settlement_venue(fill.venue,fill.currency),fill.currency);pk=(fill.venue,fill.market)
        auto=usd139.enabled(plan) and fill.currency!="USD"
        require(auto==("usd_conversion" in receipt),"native_cash_replay_mismatch")
        if auto:
            ck=usd139.USD
            cash[ck]+=usd139.replay(receipt,fill,depth)
        else:
            cash[ck]=cash.get(ck,D(0))+fill.cash_delta
        prior=positions.get(pk,(fill.base,fill.currency,0,SCALE))
        require((prior[0],prior[1],prior[3])==(fill.base,fill.currency,SCALE),"native_position_mismatch")
        units=prior[2]+(qty_units(fill.quantity) if fill.side=="buy" else -qty_units(fill.quantity))
        require(cash[ck]>=0 and units>=0,"native_replay_negative_balance")
        if units:positions[pk]=(fill.base,fill.currency,units,SCALE)
        else:positions.pop(pk,None)
        consumed.add(ticket);count+=1
        if reserve and reserve["after_fills"]==count:eur.replay(reserve,epoch,plan,cash,depth)
    require(not reserve or 0<=reserve["after_fills"]<=count,"eur_ordering")
    require(consumed=={r[0] for r in db.execute("SELECT id FROM native_order_tickets WHERE used=1")},"native_orphan_consumed_ticket")
    actual_cash={(v,c):decimal(a) for v,c,a in db.execute("SELECT venue,currency,amount FROM native_cash")}
    actual_positions={(v,m):(b,c,u,s) for v,m,b,c,u,s in db.execute("SELECT venue,market,base,currency,units,scale FROM native_positions")}
    actual_depth={(v,m,side,p):(decimal(n),t) for v,m,side,p,n,t in db.execute(
            "SELECT venue,market,side,price,spent,observed FROM native_depth_usage")}
    require(cash==actual_cash,"native_cash_replay_mismatch")
    require(positions==actual_positions,"native_positions_replay_mismatch")
    require(depth==actual_depth,"native_depth_replay_mismatch")
    prior=None
    for ep,at,ec,peak,day,opening in db.execute(
            "SELECT epoch_sha,at,equity_minor,peak_minor,day,day_open_minor FROM native_risk_observations ORDER BY id"):
        require(ep==epoch and math.isfinite(at) and at>=plan["at"] and day==int(at//86400)
                and ec>0 and (prior is None or at>=prior[0]),"native_risk_history_mismatch")
        expect_peak=max(plan["risk"]["peak_usd_minor"],ec,prior[2] if prior else 0)
        expect_open=(prior[4] if prior and day==prior[3] else
                     plan["risk"]["day_open_usd_minor"] if not prior and day==int(plan["at"]//86400) else ec)
        require(peak==expect_peak and opening==expect_open,"native_risk_anchor_mismatch")
        prior=(at,ec,peak,day,opening)
    lifecycle.verify(db)
    return {"fills":count,"balances":len(cash),"positions":len(positions),"epoch_sha256":epoch}


class NativeEpochExecutor:
    def __init__(self,path,*,clock,grant_reader,require_lifecycle=False):
        self.path=Path(path).resolve(strict=True)
        from paper_trading.native_owner_activation import admit
        self.operational=admit(self.path)
        require(callable(clock) and callable(grant_reader),"native_authority_required")
        self.clock=clock;self.grant_reader=grant_reader
        self.require_lifecycle=require_lifecycle
        with self.transaction() as db:
            epoch,plan=self.epoch(db)
            for sql in SCHEMA+lifecycle.SCHEMA:db.execute(sql)
            db.execute("INSERT OR IGNORE INTO native_control VALUES(1,?,?)",(epoch,int(plan["risk"]["halted"])))
            self.control(db,epoch)
            self.verify_source(db,plan)
            replay_integrity(db,epoch,plan)
            from paper_trading import native_eur124 as eur
            if self.operational and eur.receipt(db) and not eur.wallet_enabled(db):
                eur.enable_wallet(db,epoch)
                replay_integrity(db,epoch,plan)
    @staticmethod
    def control(db,epoch):
        row=db.execute("SELECT epoch_sha,halted FROM native_control WHERE id=1").fetchone()
        require(row is not None and row[0]==epoch and row[1] in (0,1),"native_control_mismatch")
        return bool(row[1])

    def set_halted(self,halted):
        require(type(halted) is bool,"native_control_invalid")
        with self.transaction() as db:
            epoch,plan=self.epoch(db)
            self.control(db,epoch)
            self.verify_source(db,plan)
            replay_integrity(db,epoch,plan)
            db.execute("UPDATE native_control SET halted=? WHERE id=1",(int(halted),))
        return halted

    @staticmethod
    def verify_source(db,plan):
        from paper_trading.native_epoch_rehearsal import verify_legacy_fences
        verify_legacy_fences(db)
        row=db.execute("SELECT source_sha,source_json FROM native_epoch WHERE id=1").fetchone()
        source=json.loads(row[1])
        require(fingerprint(source)==row[0]==plan["source_sha256"],"native_source_receipt_mismatch")
        current=snapshot_in_transaction(db)
        require(current["source_sha256"]==row[0] and current["source"]==source,"legacy_source_changed")
    def verify(self):
        with self.transaction() as db:
            epoch,plan=self.epoch(db)
            self.verify_source(db,plan)
            self.control(db,epoch)
            return replay_integrity(db,epoch,plan)
    @contextmanager
    def transaction(self,*,write=True):
        target=self.path if write else self.path.as_uri()+"?mode=ro"
        with closing(sqlite3.connect(target,uri=not write,timeout=3,isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise
    @staticmethod
    def epoch(db):
        row=db.execute("SELECT source_sha,plan_sha,plan_json,state FROM native_epoch WHERE id=1").fetchone()
        require(row is not None and row[3] in ("rehearsal","operational_paper"),"native_epoch_required")
        if row[3]=="operational_paper":
            from paper_trading.native_owner_activation import validate_activation
            validate_activation(db,row[0],row[1])
        plan=json.loads(row[2])
        require(plan["source_sha256"]==row[0] and plan["plan_sha256"]==row[1]
                and fingerprint({k:v for k,v in plan.items() if k!="plan_sha256"})==row[1],"epoch_digest_mismatch")
        return row[1],plan
    @staticmethod
    def observe_risk(db,epoch,plan,equity,now):
        # This is an actual marked observation, not the projected value of an
        # unfilled order. All anchors are denominated in USD minor units.
        require(type(now) in (float,int) and math.isfinite(now) and now>=plan["at"],
                "native_risk_clock_regression")
        ec=minor(decimal(equity),ROUND_FLOOR)
        require(ec>0,"insolvent")
        initial=plan["risk"]
        day=int(now//86400)
        prior=db.execute("SELECT epoch_sha,at,equity_minor,peak_minor,day,day_open_minor "
                         "FROM native_risk_observations ORDER BY id DESC LIMIT 1").fetchone()
        if prior is not None:
            require(prior[0]==epoch and now>=prior[1] and day>=prior[4]
                    and prior[3]>=initial["peak_usd_minor"],"native_risk_history_mismatch")
            peak=max(initial["peak_usd_minor"],prior[3],ec)
            opening=prior[5] if day==prior[4] else ec
        else:
            peak=max(initial["peak_usd_minor"],ec)
            opening=initial["day_open_usd_minor"] if day==int(plan["at"]//86400) else ec
        require(opening>0,"native_risk_anchor_missing")
        if prior is None or tuple(prior[1:])!=(now,ec,peak,day,opening):
            db.execute("INSERT INTO native_risk_observations(epoch_sha,at,equity_minor,peak_minor,day,day_open_minor) "
                       "VALUES(?,?,?,?,?,?)",(epoch,now,ec,peak,day,opening))
        return dict(initial,halted=NativeEpochExecutor.control(db,epoch),peak_usd_minor=peak,day_open_usd_minor=opening,
                    observed_equity_usd_minor=ec,utc_day=day)

    def observe_expired(self):
        with self.transaction() as db:
            return lifecycle.expire_due(db,self.clock())

    def _entry_reference(self,db,epoch,plan,side,currency):
        if not self.operational or side!="buy":return
        from paper_trading import usd139
        if not usd139.entry_allowed(plan,currency):
            scope=db.execute("SELECT scope FROM native_authority_scope WHERE id=1 AND epoch_sha=?",(epoch,)).fetchone()
            require(scope and scope[0]!="owner","entry_currency_restricted")

    def quote(self,q,side,quantity,policy,*,lot_step,min_quantity,min_notional,depth=None,origin="automatic",entry_digest=None):
        require(origin in ("automatic","manual"),"native_order_origin")
        now=self.clock()
        with self.transaction() as db:
            parts=None
            if q.venue in ("alpaca_iex",*SOURCES):
                require(origin=="automatic" and depth is not None and q.currency=="USD"
                        and D(lot_step)==(fx_step(q.venue,q.market,q.base) if q.venue in SOURCES else D(1)) and policy.fraction>=D(".001"),"native_market_not_executable")
            if depth is None:
                f=settle(q,side,quantity,now,policy,lot_step=lot_step,min_quantity=min_quantity,min_notional=min_notional)
            else:
                from paper_trading.native_execution_depth import l2_terms
                f,parts=l2_terms(db,q,depth,side,quantity,now,policy,lot_step=lot_step,min_quantity=min_quantity,min_notional=min_notional)
            qty_units(f.quantity)
            expires=min(now+30,q.book.bid_at+60,q.book.ask_at+60,q.book.received_at+60,
                        *(p["observed"]+60 for p in parts or ()))
            if q.venue in ("alpaca_iex",*SOURCES):
                expires=min(expires,depth.valid_until,q.book.bid_at+30,q.book.ask_at+30)
            require(expires>now,"native_quote_expired")
            epoch,plan=self.epoch(db)
            require(not self.control(db,epoch),"emergency_stop")
            self._entry_reference(db,epoch,plan,side,q.currency)
            intent=dict(epoch_sha256=epoch,fill=payload(f),book=q.book.record(),
                        policy={k:str(v) for k,v in asdict(policy).items()},
                        rules={"lot_step":str(lot_step),"min_quantity":str(min_quantity),"min_notional":str(min_notional)},
                        issued=now,expires=expires)
            if parts is not None:
                intent["depth_levels"]=parts
                if depth.proof is not None:intent["depth_snapshot"]=depth.proof
            if entry_digest is not None:
                require(origin=="automatic" and side=="buy","native_entry_digest_scope")
                require(not entry_filled(db,epoch,q.market,entry_digest),"native_entry_already_filled")
                intent["entry_digest"]=entry_digest
            if origin=="manual":intent["origin"]="manual"
            digest=fingerprint(intent);ticket=secrets.token_hex(24)
            db.execute("INSERT INTO native_order_tickets VALUES(?,?,?,?,0)",(ticket,digest,json.dumps(intent,sort_keys=True),expires))
            lifecycle.opened(db,ticket,digest,intent)
            lifecycle.expire_due(db,now)
        return {"ticket_id":ticket,"intent_sha256":digest,"intent":intent}
    @staticmethod
    def _valuation(db,marks,now,fx):
        equity=D(0);exposures={}
        from paper_trading import native_eur124 as eur
        r=eur.receipt(db)
        if r and not eur.wallet_enabled(db):
            equity=eur.mark(r["eur"],marks,now)
            exposures["EUR"]=equity
        for venue,c,amount in db.execute("SELECT venue,currency,amount FROM native_cash"):
            value=usd_liquidation_value(decimal(amount),c,now,eur.cross(c,marks,fx))
            equity+=value
            if c=="EUR":exposures["EUR"]=value
        for v,m,b,c,units,scale in db.execute("SELECT venue,market,base,currency,units,scale FROM native_positions"):
            if not units:continue
            q=marks.get((v,m))
            require(q is not None and identity(q)==(v,m,b,c),"native_mark_missing")
            q.validate(now)
            amount=usd_liquidation_value(D(units)/scale*q.book.bid,c,now,eur.cross(c,marks,fx))
            equity+=amount
            exposures[b]=exposures.get(b,D(0))+amount
        return equity,exposures
    @staticmethod
    def depth_limits(db,marks,depth_marks,now,cross,fill,equity_cents,projected):
        from paper_trading.native_execution_depth import liquidation_equity
        return (min(equity_cents,minor(liquidation_equity(db,marks,depth_marks,now,cross),ROUND_FLOOR)),
                min(projected,minor(liquidation_equity(db,marks,depth_marks,now,cross,fill),ROUND_FLOOR)))
    def execute(self,request_id,ticket,q,policy,*,lot_step,min_quantity,min_notional,marks=None,usdt_usd=None,depth=None,depth_marks=None,manual_owner=False):
        require(type(manual_owner) is bool,"native_order_origin")
        require(isinstance(request_id,str) and re.fullmatch(r"[A-Za-z0-9_-]{8,100}",request_id),"invalid_request")
        self.observe_expired()
        with self.transaction() as db:
            old=db.execute("SELECT ticket_id,receipt,digest FROM native_order_fills WHERE request_id=?",(request_id,)).fetchone()
            if old:
                receipt=lifecycle.verified_ack(old,request_id,ticket,self.epoch(db)[0])
                require(old[0]==ticket and (receipt.get("origin","automatic")=="manual")==manual_owner,"request_conflict")
                return receipt
            row=db.execute("SELECT digest,payload,expires,used FROM native_order_tickets WHERE id=?",(ticket,)).fetchone()
            now=self.clock()
            require(row is not None and not row[3] and now<row[2],"native_quote_expired_or_used")
            digest,intent=row[0],json.loads(row[1]);require(fingerprint(intent)==digest,"ticket_digest_mismatch")
            epoch,plan=self.epoch(db);require(intent["epoch_sha256"]==epoch,"native_epoch_changed")
            require((intent.get("origin","automatic")=="manual")==manual_owner,"native_order_origin")
            original=intent["fill"];side=original["side"]
            self._entry_reference(db,epoch,plan,side,q.currency)
            require(identity(q)==tuple(original[k] for k in ("venue","market","base","currency")),"native_market_mismatch")
            require({k:str(v) for k,v in asdict(policy).items()}==intent["policy"] and
                {"lot_step":str(lot_step),"min_quantity":str(min_quantity),"min_notional":str(min_notional)}==intent["rules"],"native_terms_changed")
            require(("depth_levels" in intent)==(depth is not None),"native_depth_mode_changed")
            parts=None
            if q.venue in ("alpaca_iex",*SOURCES):
                require(intent.get("origin","automatic")=="automatic" and depth is not None and q.currency=="USD"
                        and D(lot_step)==(fx_step(q.venue,q.market,q.base) if q.venue in SOURCES else D(1)) and policy.fraction>=D(".001"),"native_market_not_executable")
            if depth is None:
                f=settle(q,side,original["quantity"],now,policy,lot_step=lot_step,min_quantity=min_quantity,min_notional=min_notional)
            else:
                from paper_trading.native_execution_depth import l2_terms
                f,parts=l2_terms(db,q,depth,side,original["quantity"],now,policy,lot_step=lot_step,min_quantity=min_quantity,min_notional=min_notional)
            require((f.price<=D(original["price"]) if side=="buy" else f.price>=D(original["price"]))
                    and f.fee<=D(original["fee"]),"native_requote")
            # This reader must be backed by the authoritative grant journal.
            # A legacy CHF grant has no currency/epoch binding and fails closed.
            if manual_owner:
                require(db.execute("SELECT epoch_sha,scope FROM native_authority_scope WHERE id=1").fetchone()==(epoch,"owner"),"native_owner_scope_required")
                grant=lifecycle.manual_authorization(db,ticket,request_id,epoch,digest,intent,now)
            else:
                grant=self.grant_reader(request_id)
            require(isinstance(grant,dict) and grant.get("approved") is True
                    and grant.get("intent_sha256")==digest and grant.get("epoch_sha256")==epoch
                    and grant.get("currency")==f.currency and grant.get("venue")==f.venue
                    and grant.get("market")==f.market and grant.get("side")==side
                    and grant.get("quantity")==original["quantity"],"native_grant_mismatch")
            start=grant.get("issued");end=grant.get("expires")
            require(type(start) in (float,int) and type(end) in (float,int) and math.isfinite(start) and math.isfinite(end)
                    and intent["issued"]<=start<=now<end,"native_grant_expired")
            lifecycle.assert_ready(db,ticket,request_id,grant,now,self.require_lifecycle)
            # BEGIN IMMEDIATE serializes two grants prepared before either fill.
            # Lost-ACK replay returns the original receipt above this check.
            if "entry_digest" in intent:
                require(not entry_filled(db,epoch,q.market,intent["entry_digest"]),
                        "native_entry_already_filled")
            gross_limit=decimal(grant.get("max_gross"),positive=True)
            fee_limit=decimal(grant.get("max_fee"))
            require(f.fee<=fee_limit and (f.gross<=gross_limit if side=="buy"
                    else f.gross-f.fee>=gross_limit-fee_limit),"native_grant_budget")
            risk=plan["risk"]
            require(not self.control(db,epoch),"emergency_stop")
            from paper_trading import usd139
            auto=usd139.enabled(plan) and f.currency!="USD"
            cash_key=usd139.USD if auto else (settlement_venue(f.venue,f.currency),f.currency)
            balance=db.execute("SELECT amount FROM native_cash WHERE venue=? AND currency=?",cash_key).fetchone()
            cash=decimal(balance[0]) if balance else D(0)
            pos=db.execute("SELECT base,currency,units,scale FROM native_positions WHERE venue=? AND market=?",(f.venue,f.market)).fetchone()
            if pos:require(pos[0]==f.base and pos[1]==f.currency and pos[3]==SCALE,"native_position_mismatch")
            held=pos[2] if pos else 0;units=qty_units(f.quantity)
            from paper_trading.native_eur124 import cross
            leg=cross(f.currency,marks,usdt_usd)
            movement=usd139.preview(db,f,leg,now) if auto else f.cash_delta
            new_cash=cash+movement;new_units=held+(units if side=="buy" else -units)
            require(new_cash>=0,"native_funds");require(new_units>=0,"insufficient_position")
            if side=="buy":
                require(not risk.get("new_buys_blocked") or depth_marks is not None,"native_depth_risk")
                if not manual_owner:require(decimal(grant.get("expected_net"),positive=True)>0,"native_negative_edge")
                if not manual_owner and model_sized_campaign(plan) and depth is not None:
                    # Re-evaluate the actual L2 bids on commit, not only the pre-scan book.
                    from paper_trading.native_position_protection import inside_loss_limit
                    sale,_=l2_terms(db,q,depth,"sell",f.quantity,now,policy,lot_step=lot_step,
                                    min_quantity=min_quantity,min_notional=min_notional)
                    if auto:
                        usd139.preview(db, sale, leg, now)
                    require(inside_loss_limit(f,sale,leg,now,on_demand=auto),"entry_initial_liquidation_loss")
                # Conservative existing long-only risk ceiling in USD; the
                # native ledger never treats USDT as a dollar.
                m=dict(marks or {});m[(q.venue,q.market)]=q
                equity,exposure=self._valuation(db,m,now,usdt_usd)
                risk=self.observe_risk(db,epoch,plan,equity,now)
                from paper_trading.v2_risk import loss_limit
                equity_cents=minor(equity,ROUND_FLOOR)
                spend=-movement if auto else usd_liquidation_value(f.gross+f.fee,f.currency,now,leg)
                value=usd_liquidation_value(f.quantity*q.book.bid,f.currency,now,leg)
                projected=minor(equity-spend+value,ROUND_FLOOR)
                if depth_marks is not None:
                    equity_cents,projected=self.depth_limits(db,m,depth_marks,now,usdt_usd,f,equity_cents,projected)
                require(equity_cents>0 and projected>0,"insolvent")
                if not manual_owner and usd139.crypto_entry(plan,f.venue):
                    require(spend<=usd139.headroom(equity,exposure.get(f.base,D(0))),"asset_limit")
                if manual_owner or not model_sized_campaign(plan):
                    require(minor(spend)<=equity_cents*15//100,"order_size_limit")
                    require(minor(exposure.get(f.base,D(0))+value)<=projected*25//100,"asset_limit")
                require((q.book.ask-q.book.bid)/q.book.mid<=D(".015"),"wide_spread")
                from paper_trading.native_operational_risk import buy_veto
                from paper_trading.native_execution_depth import dust_repair
                repair=(manual_owner and request_id.startswith("owner-repair-") and depth is not None and depth_marks is not None and projected>equity_cents
                        and dust_repair(db,q,depth,policy,dict(lot_step=lot_step,min_quantity=min_quantity,min_notional=min_notional),f,now))
                if request_id.startswith("owner-repair-"):
                    from paper_trading.native_repair98 import policy as repair_policy
                    rp=repair_policy(self.path.parent)
                    existing=db.execute("SELECT units FROM native_positions WHERE market=? AND venue=?",(q.market,q.venue)).fetchone()
                    require(repair and rp is not None and rp["request_id"]==request_id and rp["epoch"]==epoch
                            and rp["market"]==q.market and existing is not None and existing[0]==rp["expected_units"]
                            and f.currency=="USD" and f.gross+f.fee<=D(rp["max_usd"]) and now<rp["expires"],
                            "owner_repair_policy_mismatch")
                reason=buy_veto(db,plan,risk,equity_cents,projected,minor(spend),now,repair=repair,manual=manual_owner)
                require(not reason,"native_loss_limit" if reason in ("drawdown_limit","daily_loss_limit") else reason)
                from paper_trading.native_campaign_risk import check_campaign
                check_campaign(db,plan,m,usdt_usd,f,equity_cents,now,manual=manual_owner)
                if manual_owner:
                    from paper_trading.native_manual_risk import check_manual
                    check_manual(db,epoch,plan,risk,equity_cents,projected,spend,now,m,usdt_usd)

            if parts is None:
                touch=q.book.ask if side=="buy" else q.book.bid
                stamp=q.book.ask_at if side=="buy" else q.book.bid_at
                depth=q.book.ask_size if side=="buy" else q.book.bid_size
                level=format(touch.normalize(),"f")
                prior=db.execute("SELECT spent,observed FROM native_depth_usage WHERE venue=? AND market=? AND side=? AND price=?",
                                 (f.venue,f.market,side,level)).fetchone()
                spent=decimal(prior[0]) if prior else D(0)
                require(not prior or stamp>=prior[1],"native_book_regression")
                require(spent+f.quantity<=depth,"native_depth_consumed")
            commit=self.clock();q.validate(commit)
            from paper_trading.order_contract import commit_error,paper_route
            require(paper_route(q.venue),"unsupported_paper_route")
            require(not commit_error(q.book,commit,quote_expires=row[2],grant_issued=start,grant_expires=end),
                    "native_quote_or_grant_expired")
            if parts is not None:
                from paper_trading.native_execution_depth import revalidate
                revalidate(q,depth,parts,commit)
            if side=="buy":
                self._valuation(db,m,commit,usdt_usd)
                if depth_marks is not None:self.depth_limits(db,m,depth_marks,commit,usdt_usd,f,equity_cents,projected)
            require(now<=commit<min(row[2],end),"native_quote_or_grant_expired")
            if request_id.startswith("owner-repair-"):
                require(side=="buy" and manual_owner and repair and commit<rp["expires"],"owner_repair_policy_mismatch")
            latest=lifecycle.read_manual(db,ticket,request_id) if manual_owner else self.grant_reader(request_id)
            require(latest==grant,"native_grant_changed")
            # Ticket, cash, inventory, depth and receipt commit as one unit.
            db.execute("UPDATE native_order_tickets SET used=1 WHERE id=? AND used=0",(ticket,))
            db.execute("INSERT INTO native_cash VALUES(?,?,?) ON CONFLICT(venue,currency) DO UPDATE SET amount=excluded.amount",
                       (*cash_key,str(new_cash)))
            if new_units:
                db.execute("INSERT INTO native_positions VALUES(?,?,?,?,?,?) ON CONFLICT(venue,market) DO UPDATE SET units=excluded.units",
                           (f.venue,f.market,f.base,f.currency,new_units,SCALE))
            else:db.execute("DELETE FROM native_positions WHERE venue=? AND market=?",(f.venue,f.market))
            if parts is None:
                db.execute("INSERT INTO native_depth_usage VALUES(?,?,?,?,?,?) ON CONFLICT(venue,market,side,price) DO UPDATE SET spent=excluded.spent,observed=excluded.observed",
                           (f.venue,f.market,side,level,str(spent+f.quantity),stamp))
            else:
                from paper_trading.native_execution_depth import reserve
                reserve(db,f,parts)
            receipt=dict(kind="native_rehearsal_fill",request_id=request_id,ticket_id=ticket,epoch_sha256=epoch,
                         intent_sha256=digest,grant_sha256=fingerprint(grant),at=commit,fill=payload(f),book=q.book.record())
            if f.venue in ("alpaca_iex",*SOURCES):
                receipt["paper_cash_key"]=["kraken","USD"]
                receipt["source"]=SOURCES.get(f.venue,"Alpaca IEX BBO")
            if parts is not None:
                receipt["depth_levels"]=parts
                if depth.proof is not None:receipt["depth_snapshot"]=depth.proof
            if manual_owner:receipt["origin"]="manual"
            if side=="buy":
                from paper_trading.native_campaign_risk import acquisition_cost
                receipt.update(acquisition_cost(f,leg,commit))
            if auto:
                conversion=usd139.convert(f.currency,f.cash_delta,leg,commit)
                usd139.reserve(db,conversion)
                receipt["usd_conversion"]=conversion
                if side=="buy":receipt["cost_usd"]=str(-movement)
            db.execute("INSERT INTO native_order_fills VALUES(?,?,?,?)",(request_id,ticket,fingerprint(receipt),json.dumps(receipt,sort_keys=True)))
            lifecycle.filled(db,ticket,request_id,receipt)
            return receipt
