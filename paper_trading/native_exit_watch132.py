"""Cooperative exits on the existing HP owner thread. No second writer."""
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
import logging
import sqlite3
import time
from paper_trading.native_market_context import market_context
from paper_trading.native_signal_pipeline import run_native_signal

LOG=logging.getLogger(__name__)
ERRORS=(OSError,ValueError,TypeError,KeyError,ArithmeticError,sqlite3.Error)

class ExitWatch:
    def __init__(self,runtime,monotonic=time.monotonic):
        self.engine=runtime.engine
        self.authority=runtime.authority
        self.timer=monotonic
        self.due=0.
        self.cycle=None
        self.active=False
        self.checks=0
        self.last=None
        self.receipts=[]  # Copied into the next completed cycle. Ledger remains authoritative.

    def track(self,cycle):
        self.cycle=str(cycle)
        with self.authority.executor.transaction(write=False) as db:
            self.active=bool(db.execute("SELECT 1 FROM native_positions WHERE units>0 LIMIT 1").fetchone())

    def pulse(self):
        start=self.timer()
        if (not self.active or not self.cycle or self.engine._stop.is_set() or start<self.due
                or not self.authority.operational or self.authority.scope!="owner"):
            return None
        self.due=start+2
        try:
            rows={}
            _,_,marks,fx,depth=market_context(self.authority,self.engine.universe,None,
                                              partial=True,watch_rows=rows)
            for key,row in rows.items():
                identity=(row["venue"],key)
                if self.engine._stop.is_set():break
                if identity not in depth:continue
                book=depth[identity][0]
                now=self.authority.clock()
                if not 0<=now-book.bids[0].at<=5:continue
                result=run_native_signal(self.authority,row,[],book,registry=self.engine.registry,
                    signal_cycle=self.cycle,news_fresh=False,marks=marks,usdt_usd=fx,execute=True,
                    depth_marks=depth,exit_only=True,protection_only=True)
                self.checks+=1
                self.last=dict(market=key,at=now,bid_at=book.bids[0].at,status=result.get("status"))
                if result.get("status")=="native_rehearsal_fill":
                    receipt=result.get("receipt")
                    if receipt:
                        from paper_trading.native_cutover_preflight import fingerprint
                        self.last.update(request_id=receipt["request_id"],ticket_id=receipt["ticket_id"],
                            receipt_sha=fingerprint(receipt),epoch_sha=receipt["epoch_sha256"],
                            decision_sha=fingerprint(result["decision"]),signal_cycle=self.cycle,
                            filled_at=receipt["at"])
                        self.receipts.append(dict(self.last))
                    self.track(self.cycle)
                    LOG.info("HP paper protective exit %s cycle %s",key,self.cycle)
                    return dict(market=key,**result)
        except ERRORS as exc:
            self.last=dict(at=self.authority.clock(),status="unavailable",reason=getattr(exc,"reason",type(exc).__name__))
            LOG.warning("HP exit watch deferred %s",self.last["reason"])
            self.due=max(self.due,self.timer()+2)
        finally:
            self.due=max(self.due,self.timer()+.25)
        return None

    def idle(self,interval):
        stop=self.engine._stop
        end=self.timer()+interval
        while not stop.is_set():
            now=self.timer()
            if now>=end:return False
            if not self.active:return stop.wait(end-now)
            if self.due>now:
                if stop.wait(min(end,self.due)-now):return True
            elif self.pulse():
                # Ledger is committed. A fresh cycle must see the new cash.
                return stop.is_set()
        return True

def histories(strategy,rows,watch):
    """Fan out only the public OHLC reads, keeping the ledger on the caller.
    Use separate reader slots per venue and the scanner's existing bar cache.
    """
    ready={}
    if not rows:return ready,None
    groups={}
    for row in rows:
        groups.setdefault(row["venue"],[]).append(row)
    def read(group):
        data={}
        for row in group:
            if watch.engine._stop.is_set():break
            try:data[row["market_key"]]=strategy.bars(row,include_activity=True)
            except ERRORS:data[row["market_key"]]=None
        return data
    with ThreadPoolExecutor(max_workers=min(len(groups),3),thread_name_prefix="paper-ohlc") as pool:
        pending={pool.submit(read,g) for g in groups.values()}
        while pending:
            done,pending=wait(pending,timeout=.25,return_when=FIRST_COMPLETED)
            for f in done:ready.update(f.result())
            fill=watch.pulse()
            if fill:
                for f in pending:f.cancel()
                return {},fill
    return ready,None
