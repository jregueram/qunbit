"""Native epoch branch of the ordinary owner Engine lifecycle.

The current activation gate accepts only a reconciled isolated epoch. This is
the real Engine branch, not a second production worker. Release activation
remains prohibited until manual orders, all client contracts and learning
consumers pass parity.
"""
from contextlib import closing
from decimal import Decimal as D
import json,logging,sqlite3,time,threading
from paper_trading.native_epoch_authorization import NativeRehearsalAuthority
from paper_trading.native_currency import NativeInputError
from paper_trading.native_cutover_preflight import fingerprint
from paper_trading.native_market_context import portfolio_context
from paper_trading.v2_market import stamp

LOG=logging.getLogger(__name__)
SCHEMA="""CREATE TABLE IF NOT EXISTS native_runtime_cycles(
 id INTEGER PRIMARY KEY,epoch_sha TEXT NOT NULL,started REAL NOT NULL,finished REAL,
 equity_usd TEXT,status TEXT NOT NULL,body TEXT NOT NULL);"""

def retry_capacity(deferred, held, clock, prefetch, statuses):
    """One nonblocking second pass after committee work, before fetching execution books."""
    if held:return
    for key, series, priority in deferred:
        try:
            status=prefetch(key,series,clock(),priority=priority)
        except (OSError,ValueError,TypeError,KeyError,sqlite3.Error) as exc:
            status="unavailable_"+type(exc).__name__
        statuses[key]="retry_"+status

def has_epoch(path):
    if not path.is_file():return False
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=3)) as db:
        return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_epoch'").fetchone())

class NativeOwnerRuntime:
    def __init__(self,engine):
        self.engine=engine
        self.authority=NativeRehearsalAuthority(engine.db,account_scope="owner",clock=engine.clock)
        self.lock=threading.Lock()
        self.marks={};self.fx=None
        self.last_error=None
        self.allocation_status={"status":"not_checked"}
        self.next_allocation_check=0
        self.cash_trial={}
        self.next_cash_trial=0
        self.next_partial_research=0
        self.quote_sources={}
        self.repair_status={"status":"not_requested"}
        self.next_repair_check=0
        with self.authority.executor.transaction() as db:
            db.execute(SCHEMA)
            db.execute("CREATE INDEX IF NOT EXISTS native_risk_day_order ON native_risk_observations(day,id)")
            # An interrupted cycle is observed as incomplete, never repeated as a
            # new authorization or reconstructed as a successful order.
            db.execute("UPDATE native_runtime_cycles SET status='interrupted_observed' WHERE finished IS NULL AND status='running'")
    def prepare(self):
        if not hasattr(self.engine,"universe") or not hasattr(self.engine,"universe_strategy"):
            raise NativeInputError("native_market_runtime_required")
        self.authority.executor.verify()
    def state(self,*,include_orders=True,depth_marks=None):
        with self.lock:
            marks=dict(self.marks);fx=self.fx
        p=self.authority.portfolio_view(account_scope="owner",marks=marks,usdt_usd=fx,depth_marks=depth_marks)
        with self.authority.executor.transaction(write=False) as db:
            epoch,plan=self.authority.executor.epoch(db)
            latest=db.execute("SELECT id,started,status,body FROM native_runtime_cycles ORDER BY id DESC LIMIT 1").fetchone()
            halted=self.authority.executor.control(db,epoch)
            count=db.execute("SELECT count(*) FROM native_order_fills").fetchone()[0]
        return dict(mode="paper",reference="USD",crypto_reference="USDT",automation="automatic",
                    native_portfolio=p,source="native public books",cycle=latest[0] if latest else 0,
                    asof=p["asof"],running=bool(self.engine._worker and self.engine._worker.is_alive()),
                    halted=halted,last_error=self.last_error,native_status=latest[2] if latest else "waiting",
                    equity_usd=p["equity_usd"],cash_usd=p["cash_usd_mark"],balances=p["balances"],
                    valuation_fresh=p["valuation_fresh"],fill_count=count,
                    aggregate_risk={"paper_recovery_policy":plan["risk"].get("paper_recovery_policy"),
                                    "native_reference":"USD","native_epoch":epoch},
                    native_cycle_report=json.loads(latest[3]) if latest else {},
                    native_venue_allocation=self.allocation_status,native_cash_trial=self.cash_trial,
                    native_quote_sources=dict(self.quote_sources),
                    native_shadow=getattr(getattr(self.engine,"native_shadow",None),"summary",{}),
                    native_lot_repair=dict(self.repair_status),
                    market_positions=p["positions"],orders=self.orders() if include_orders else [])
    def orders(self,limit=100):
        limit=max(1,min(5000,int(limit)))
        with self.authority.executor.transaction(write=False) as db:
            rows=db.execute("SELECT digest,receipt FROM native_order_fills ORDER BY rowid DESC LIMIT ?",(limit,)).fetchall()
            out=[]
            for digest,raw in rows:
                r=json.loads(raw)
                if fingerprint(r)!=digest:raise NativeInputError("native_receipt_mismatch")
                f=r["fill"]
                out.append(dict(id=r["request_id"],request_id=r["request_id"],asset=f["base"],market_key=f["market"],
                    at=stamp(r["at"]),status="filled",origin=r.get("origin","automatic"),
                    source=f["venue"]+" · public paper",**f))
            return out
    def manual_context(self,key):
        from paper_trading.native_market_context import market_context
        from backend.identity import Denied
        catalog=getattr(self.engine,"universe",None)
        if catalog is None or not hasattr(catalog,"lookup"):
            raise Denied(503,"Native market catalog unavailable")
        try:
            row=self.engine.market_orders._row(key)
        except Denied:
            # Fresh independent L2 for an already-held position only.
            with self.authority.executor.transaction(write=False) as db:
                held=db.execute("SELECT 1 FROM native_positions WHERE market=? AND units>0",(key,)).fetchone()
            row=catalog.native_reference(key,self.engine.clock()) if held and hasattr(catalog,"native_reference") else None
            if row is None:raise
        try:
            r,depth,marks,fx,depth_marks=market_context(self.authority,catalog,row)
            q=marks[(r["venue"],r["market_key"])]
            _,policy,rules=depth_marks[(q.venue,q.market)]
            return r,q,depth,marks,fx,depth_marks,policy,rules
        except (NativeInputError,OSError,ValueError,TypeError,KeyError) as exc:
            raise Denied(409,getattr(exc,"reason","Native market unavailable")) from exc

    def manual_preview(self,key,side,quantity):
        from backend.identity import Denied
        from paper_trading.native_execution_depth import l2_terms
        from paper_trading.native_currency import decimal
        from paper_trading.native_epoch_execution import qty_units
        from paper_trading.native_manual_risk import preview_checks
        self.engine.market_orders._digest_inputs(side,quantity)
        r,q,depth,marks,fx,depth_marks,policy,rules=self.manual_context(key)
        try:
            with self.authority.executor.transaction() as db:
                now=self.engine.clock()
                f,_=l2_terms(db,q,depth,side,quantity,now,policy,**rules)
                preview_checks(self.authority.executor,db,f,marks,fx,depth_marks,now)
            ticket=self.authority.executor.quote(q,side,quantity,policy,origin="manual",depth=depth,**rules)
            terms=ticket["intent"]["fill"]
            return dict(market_key=key,side=side,quantity=terms["quantity"],currency=q.currency,
                        price=terms["price"],gross=terms["gross"],fee=terms["fee"],
                        net=str(decimal(terms["gross"])+(decimal(terms["fee"]) if side=="buy" else -decimal(terms["fee"]))),
                        quote_id=ticket["ticket_id"],expires_at=stamp(ticket["intent"]["expires"]),
                        source=r.get("source","Public L2"),execution_legs=1)
        except NativeInputError as exc:raise Denied(409,exc.reason) from exc

    def manual_execute(self,key,side,quantity,request_id,quote_id):
        import re
        from backend.identity import Denied
        from paper_trading.native_currency import decimal
        self.engine.market_orders._digest_inputs(side,quantity)
        if not isinstance(request_id,str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,100}",request_id) or not isinstance(quote_id,str) or not re.fullmatch(r"[a-f0-9]{48}",quote_id):
            raise Denied(400,"Invalid native request")
        def display(receipt):
            return dict(order_id="N-"+request_id,execution="paper",status="filled",origin="manual",
                        quote_id=quote_id,at=stamp(receipt["at"]),**receipt["fill"])
        with self.authority.executor.transaction() as db:
            old=db.execute("SELECT digest,receipt FROM native_order_fills WHERE request_id=?",(request_id,)).fetchone()
            if old:
                receipt=json.loads(old[1]);f=receipt["fill"]
                if fingerprint(receipt)!=old[0] or receipt.get("origin")!="manual" or receipt["ticket_id"]!=quote_id or (f["market"],f["side"],decimal(f["quantity"]))!=(key,side,decimal(quantity)):
                    raise Denied(409,"Native request conflict")
                return display(receipt)
            t=db.execute("SELECT digest,payload,used,expires FROM native_order_tickets WHERE id=?",(quote_id,)).fetchone()
            if t is None:raise Denied(409,"Native quote missing")
            intent=json.loads(t[1]);f=intent["fill"]
            if fingerprint(intent)!=t[0] or intent.get("origin")!="manual" or t[2] or self.engine.clock()>=t[3] or (f["market"],f["side"],decimal(f["quantity"]))!=(key,side,decimal(quantity)):
                raise Denied(409,"Native quote changed or expired")
        r,q,depth,marks,fx,depth_marks,policy,rules=self.manual_context(key)
        try:
            receipt=self.authority.executor.execute(request_id,quote_id,q,policy,depth=depth,marks=marks,
                    usdt_usd=fx,depth_marks=depth_marks,manual_owner=True,**rules)
            return display(receipt)
        except NativeInputError as exc:raise Denied(409,exc.reason) from exc

    def stats(self):
        from paper_trading.campaign_display import owner_history
        with self.authority.executor.transaction(write=False) as db:
            now=self.authority.clock()
            rows=db.execute("""SELECT finished,equity_usd,
                       json_extract(body,'$.valuation.at'),json_extract(body,'$.valuation.exit_value_usd'),
                       json_extract(body,'$.valuation.exit_status'),id
                FROM native_runtime_cycles WHERE epoch_sha=? AND finished IS NOT NULL
                AND equity_usd IS NOT NULL ORDER BY id DESC LIMIT 500""",(self.authority.epoch_sha,)).fetchall()
            counts={}
            fees={"USD":D(0),"USDT":D(0)}
            chart_fills=[]
            for digest,raw in db.execute("SELECT digest,receipt FROM native_order_fills ORDER BY rowid"):
                r=json.loads(raw);f=r["fill"]
                if fingerprint(r)!=digest:raise NativeInputError("native_receipt_mismatch")
                counts.setdefault(f["base"],{"asset":f["base"],"buys":0,"sells":0})[f["side"]+"s"]+=1
                fees.setdefault(f["currency"],D(0))
                fees[f["currency"]]+=D(f["fee"])
                if "usd_conversion" in r:
                    fees["USD"]+=D(r["usd_conversion"]["fee_usd"])
                chart_fills.append(r)
            chart=None
            try:
                from paper_trading import native_window,usd139
                owner=db.execute("SELECT plan_json FROM native_epoch WHERE plan_sha=? AND state='operational_paper'",
                                 (self.authority.epoch_sha,)).fetchone()
                plan=json.loads(owner[0]) if owner else {}
                if usd139.enabled(plan) and plan.get("positions")==[] and all(
                        f["epoch_sha256"]==self.authority.epoch_sha for f in chart_fills):
                    cached=dict(getattr(self,"_recent_decisions",{}))
                    summary,self._recent_decisions=native_window.activity(db,self.authority.epoch_sha,rows,cached)
                    chart=native_window.exposure(rows,chart_fills,summary)
            except (ValueError,ArithmeticError,sqlite3.Error,TypeError,KeyError,AttributeError,IndexError) as exc:
                LOG.warning("Owner chart breakdown deferred: %s",type(exc).__name__)
            from paper_trading.native_cash_allocation95 import receipt
            allocation=receipt(db)
            if allocation:fees["USD"]+=D(allocation["fee_usd"])
            from paper_trading import native_eur124 as eur
            conversion=eur.receipt(db)
            if conversion:fees["USD"]+=D(conversion["fee_usd"])
            cycles=db.execute("SELECT count(*) FROM native_runtime_cycles WHERE epoch_sha=?",
                              (self.authority.epoch_sha,)).fetchone()[0]
            campaign_history=owner_history(db,self.authority.epoch_sha,now)
        equity=[dict(at=at or stamp(t),value_usd=v,exit_value_usd=net,
                     exit_status=reason or "not_sampled",time_source="valuation" if at else "cycle_end")
                for t,v,at,net,reason,_ in reversed(rows)]
        return dict(reference="USD",mode="paper",equity=equity,equity_usd=equity,exposure=chart,
                    epoch_sha256=self.authority.epoch_sha,campaign_history=campaign_history,
                    orders=self.orders(),history_separate=True,allocation=[],activity=list(counts.values()),
                    fills=sum(x["buys"]+x["sells"] for x in counts.values()),cycles=cycles,
                    fees_by_currency={k:str(v) for k,v in fees.items()})
    def tick(self):
        clock=self.engine.clock
        now=clock()
        with self.authority.executor.transaction() as db:
            epoch,plan=self.authority.executor.epoch(db)
            floor=db.execute("SELECT coalesce(max(id),0) FROM cycles").fetchone()[0]
            prev=db.execute("SELECT coalesce(max(id),0) FROM native_runtime_cycles").fetchone()[0]
            timing=db.execute("""SELECT (finished-started)*1000 FROM native_runtime_cycles
                WHERE id=? AND epoch_sha=? AND finished BETWEEN started AND ?""",(prev,epoch,now)).fetchone()
            cycle=max(floor,prev,plan.get("previous_cycle_high_water",0))+1
            db.execute("INSERT INTO native_runtime_cycles VALUES(?,?,?,NULL,NULL,'running','{}')",(cycle,epoch,now))
        status="error";report={};equity=None;valuation=None
        try:
            self.authority.executor.observe_expired()
            if getattr(self.authority,"operational",False) and now>=self.next_allocation_check:
                self.next_allocation_check=now+90
                try:
                    from paper_trading.native_cash_allocation95 import maybe_allocate
                    self.allocation_status=maybe_allocate(self.authority,self.engine.universe)
                except (NativeInputError,ValueError,OSError,sqlite3.Error,ArithmeticError) as e:
                    self.allocation_status={"status":"waiting_verified_conversion","reason":getattr(e,"reason",type(e).__name__)}
            if getattr(self.authority,"operational",False) and now>=self.next_repair_check:
                self.next_repair_check=now+45
                from paper_trading.native_repair98 import run as repair_lot
                self.repair_status=repair_lot(self)
            marks,fx,depth=portfolio_context(self.authority,self.engine.universe,
                                             partial=getattr(self.authority,"operational",False))
            if getattr(self.authority,"operational",False):
                from paper_trading.native_eur124 import requested
                try:
                    if requested(self.authority,marks,fx,depth):
                        marks,fx,depth=portfolio_context(self.authority,self.engine.universe,partial=True)
                except (ValueError,OSError,ArithmeticError,sqlite3.Error) as exc:
                    LOG.warning("Owner EUR deferred %s",getattr(exc,"reason",type(exc).__name__))
            if getattr(self.authority,"operational",False) and fx and now>=self.next_cash_trial:
                self.next_cash_trial=now+300
                from paper_trading.native_cash_trial import quote_trial
                try:
                    row=self.engine.universe.native_reference(fx.market,clock()) if hasattr(self.engine.universe,"native_reference") else self.engine.universe.lookup(fx.market,clock())
                    if row and row.get("manual_available") and row["venue"]==fx.venue:
                        with self.authority.executor.transaction(write=False) as db:
                            cash={(v,c):D(a) for v,c,a in db.execute("SELECT venue,currency,amount FROM native_cash")}
                        self.cash_trial=quote_trial(cash,fx,clock(),plan["fee_minima"]["USD"],
                            dict(lot_step=row["quantity_step"],min_quantity=row["min_quantity"],min_notional=row["min_quote"]))
                    else:self.cash_trial={"status":"missing_conversion_rules"}
                except (NativeInputError,ValueError,KeyError,ArithmeticError) as exc:
                    self.cash_trial={"status":getattr(exc,"reason","missing_conversion_rules")}
            with self.lock:
                self.marks,self.fx=marks,fx
                from paper_trading.native_fx124 import SOURCES
                self.quote_sources={m:{"source":"kraken_ws_v2_snapshot" if b.proof is not None else "Alpaca IEX BBO" if m.startswith("alpaca_iex:") else SOURCES.get(m.split(":")[0],"public_rest_l2"),
                                      "received_at":b.received,"source_at":min(b.bids[0].at,b.asks[0].at)}
                                    for (_,m),(b,_,_) in depth.items()}
            s=self.state(depth_marks=depth)
            equity=s["equity_usd"]
            p=s["native_portfolio"]
            if equity is not None:
                valuation=dict(at=p["asof"],exit_value_usd=p.get("exit_value_usd"),
                               exit_status=p.get("exit_status","not_sampled"))
            if equity is not None:
                with self.authority.executor.transaction() as db:
                    ep,plan=self.authority.executor.epoch(db)
                    self.authority.executor.observe_risk(db,ep,plan,D(equity),clock())
            if s["halted"]:
                status="paused";self.last_error=None
                return dict(cycle=cycle,status=status)
            # No legacy committee is relabelled as a native decision. An
            # independently generated USD-native committee is required here.
            # The integration is safe to run on a copy even if it abstains.
            news=self.engine.registry.news(clock())
            s["cycle"]=cycle;s["asof"]=stamp(clock())
            s["last_cycle_ms"]=round(timing[0],3) if timing else None
            s["native_evidence_required"]=True
            s["books"]={m:dict(bid=float(q.book.bid),ask=float(q.book.ask),
                              age_s=clock()-min(q.book.bid_at,q.book.ask_at),
                              bid_at=stamp(q.book.bid_at),ask_at=stamp(q.book.ask_at),
                              currency=q.currency) for (_,m),q in marks.items()}
            capacity40=8
            if getattr(self.authority,"operational",False):
                from paper_trading.entry_search40 import headroom
                strategy=self.engine.universe_strategy
                scan_at=clock()
                spare=(self.authority.scope=="owner" and news.get("fresh") is True and
                       headroom(s["last_cycle_ms"],scan_at-now,p["positions"],equity))
                rows=strategy.native_rows(self.authority,scan_at,limit=8,**({"spare40":True} if spare else {}))
                if spare and len(rows)==9:
                    capacity40=9
                # Reuse the exact committee input set, including due research
                # markets and existing positions, during the execution cycle.
                strategy.native_committee_rows=(str(cycle),rows)
                rows=list(rows.values())
                histories={}
                prefetch_status={}
                deferred_forecasts=[]
                from paper_trading.hybrid_allocation import prefetch
                held_keys={position["market"] for position in s["native_portfolio"]["positions"]}
                watch=getattr(self.engine,"owner_exit_watch",None)
                batch={}
                if watch:
                    from paper_trading.native_exit_watch132 import histories as read_histories
                    from backend.history_pool132 import offer
                    eligible_rows=[r for r in rows if r and (equity is not None or r["market_key"] in held_keys)]
                    started=time.monotonic()
                    batch,fill=read_histories(strategy,eligible_rows,watch)
                    prefetch_status["_history_ms"]=round((time.monotonic()-started)*1000)
                    strategy.native_history_batch=(str(cycle),batch)
                    if fill:
                        status="observed"
                        report=dict(execute=True,exit_only=True,results=[fill])
                        return dict(cycle=cycle,status=status,report=report)
                for row in rows:
                    if not row or (equity is None and row["market_key"] not in held_keys):continue
                    try:
                        if watch:
                            item=batch.get(row["market_key"])
                            if not item:
                                prefetch_status[row["market_key"]]="history_unavailable"
                                continue
                            series=item[0]
                            offer(self.authority.directory,row,series,clock())
                        else:
                            series=self.engine.universe_strategy.bars(row)
                        if series and (0<=clock()-series[-1][0]<330 or row["venue"]=="alpaca_iex"):
                            histories[row["market_key"]]=[float(p) for t,p,k in series if t<=k<=clock()]
                            s.setdefault("native_market_bars",{})[row["market_key"]]=list(series[-142:])
                            priority = ("holding" if row["market_key"] in held_keys else
                                        "window" if row.get("forward_deadline") else "scan")
                            prefetch_status[row["market_key"]]=prefetch(row["market_key"],series,clock(),priority=priority)
                            if prefetch_status[row["market_key"]]=="capacity":
                                deferred_forecasts.append((row["market_key"],tuple(series[-142:]),priority))
                    except (OSError,ValueError,TypeError,KeyError,sqlite3.Error) as exc:
                        prefetch_status[row["market_key"]]="unavailable_"+type(exc).__name__
                s["history"]=histories;s["history_source"]="Observed native USD/USDT public OHLC"
                s["history_interval_s"]=300
                try:
                    from agents import native_pair_capture
                    s["native_market_pair"]=native_pair_capture.snapshot(self.engine.universe,plan,clock())
                except Exception as exc:
                    prefetch_status["_pair_error"]=type(exc).__name__
                    # A research feed cannot block trading or exit monitoring.
                    s["native_market_pair"]=[]
                s["asof"]=stamp(clock())
            self.engine.registry.cycle(s,cycle_id=str(cycle))
            if getattr(self.authority,"operational",False) and equity is not None:
                retry_capacity(deferred_forecasts,held_keys,clock,prefetch,prefetch_status)
            s.pop("native_market_bars",None)
            s.pop("native_market_pair",None)
            if getattr(self.engine,"owner_exit_watch",None):
                self.engine.owner_exit_watch.track(cycle)
            if equity is None:
                status="valuation_unavailable"
                report={"reason":"incomplete_inventory_valuation","unpriced":s["native_portfolio"].get("unpriced_markets",[]),
                        "missing":s["native_portfolio"].get("missing",[]),"execute":False}
                self.last_error=None
                if getattr(self.authority,"operational",False):
                    from paper_trading.native_signal_pipeline import run_native_signal
                    exits=[]
                    for position in s["native_portfolio"]["positions"]:
                        key=position["market"]
                        row=next((r for r in rows if r and r["market_key"]==key),None)
                        if not row or (row["venue"],key) not in depth:
                            exits.append(dict(market=key,status="native_exit_unavailable",
                                              reason="native_catalog_unavailable" if not row else "missing_depth"))
                            continue
                        try:
                            series,activity=strategy.bars(row,include_activity=True)
                            result=run_native_signal(self.authority,row,series,depth[row["venue"],key][0],
                                registry=self.engine.registry,signal_cycle=str(cycle),news_fresh=news.get("fresh") is True,
                                marks=marks,usdt_usd=fx,traded=activity,execute=True,depth_marks=depth,exit_only=True)
                        except (OSError,ValueError,KeyError,sqlite3.Error) as exc:
                            result={"status":"native_exit_unavailable","reason":getattr(exc,"reason",type(exc).__name__)}
                        exits.append(dict(market=key,**result))
                    report.update(results=exits,execute=any(r["status"]=="native_rehearsal_fill" for r in exits),exit_only=True)
                # Preserve research during a pricing outage. This is a separate
                # non-executing observation, not an order or a risk mark.
                if getattr(self.authority,"operational",False) and clock()>=self.next_partial_research:
                    self.next_partial_research=clock()+60
                    worker=getattr(self.engine,"hybrid_research",None)
                    if worker:
                        from learning.hybrid_tournament_v93 import capture,quote
                        from paper_trading.native_l2_depth88 import fetch_l2
                        for row in rows[:2]:
                            if not row:continue
                            try:
                                bars=strategy.bars(row);book=fetch_l2(row,clock=clock);at=clock()
                                cross=quote(fx.book,at) if fx and row["quote"]=="USDT" else None
                                capture(worker,row,bars,book,self.engine.registry,str(cycle),at,fx=cross)
                            except (OSError,ValueError,TypeError,KeyError,sqlite3.Error) as exc:
                                report.setdefault("research_errors",[]).append(type(exc).__name__)
                return dict(cycle=cycle,status=status,report=report)
            report=self.engine.native_rehearsal_cycle(self.authority,signal_cycle=str(cycle),
                        news_fresh=news.get("fresh") is True,execute=True,**({"limit":9} if capacity40==9 else {}))
            if getattr(self.authority,"operational",False):
                report["forecast_prefetch"]=prefetch_status
                if watch:
                    watch.track(cycle)
                    report["hp_exit_watch"]=dict(checks=watch.checks,last=watch.last,
                                                 fills=list(getattr(watch,"receipts",())))
                if self.cash_trial.get("at",0)>=now:report["cash_trial"]=self.cash_trial
            from learning.discard_followup import eligible
            for event in report.get("results",[]):
                if eligible(event) and "discard_probe" not in event:
                    event["discard_probe"]={"at":clock(),"error":"entry_book_unavailable"}
            status="observed";self.last_error=None
            return dict(cycle=cycle,status=status,report=report)
        except Exception as exc:
            self.last_error=type(exc).__name__+":"+getattr(exc,"reason","native_cycle_failed")
            report=dict(error=self.last_error)
            raise
        finally:
            end=clock()
            if valuation is not None:
                report=dict(report,valuation=valuation)
            if getattr(self.authority,"operational",False):
                report["sizing_policy"]="cap_before_reductions_v1"
            with self.authority.executor.transaction() as db:
                db.execute("UPDATE native_runtime_cycles SET finished=?,equity_usd=?,status=?,body=? WHERE id=? AND status='running'",
                           (end,equity,status,json.dumps(report,sort_keys=True,allow_nan=False),cycle))
            published=(report.get("hp_exit_watch") or {}).get("fills")
            if published:
                del self.engine.owner_exit_watch.receipts[:len(published)]
    def run(self):
        if self.authority.operational:
            from paper_trading.native_exit_watch132 import ExitWatch
            self.engine.owner_exit_watch=ExitWatch(self)
            from learning.discard_followup import run as follow_discards
            threading.Thread(target=follow_discards,args=(self.authority.directory,self.authority.epoch_sha,self.engine.universe,self.engine._stop,self.authority),name="five-minute-paper-probes",daemon=True).start()
            from learning.native_shadow import Observer
            self.engine.native_shadow=Observer(self.authority.directory,self.authority.epoch_sha,self.engine._stop)
        try:
            while not self.engine._stop.is_set():
                try:self.tick()
                except Exception as exc:
                    LOG.warning("Native paper cycle deferred (%s)",type(exc).__name__)
                watch=getattr(self.engine,"owner_exit_watch",None)
                if watch:
                    if watch.idle(self.engine.interval):break
                elif self.engine._stop.wait(self.engine.interval):break
        finally:
            observer=getattr(self.engine,"native_shadow",None)
            if observer:
                observer.close()
