"""Bundle due research quotes with active requests. No public price cache for new decisions."""
from collections import deque
import threading
import time


class Shared:
    def __init__(self):
        self.lock=threading.Lock()
        self.reset(())

    def reset(self,subscribers):
        with self.lock:
            self.subscribers=tuple(x for x in subscribers if x is not None)
            self.next_scan=self.scanned=self.observed=0
            self.pending=[]
            self.queue=deque(maxlen=40)
            self.counts=dict(bundles=0,added=0,returned=0,matched=0,expired=0,fx_calls=0,fx_returned=0,fx_updates=0,
                             fx_absent=0,fx_deferred=0,fx_errors=0,fx_clock=0)

    def fetch(self,table,send,clock=time.time):
        from learning import shadow_books as books
        now=clock()
        if threading.current_thread() not in self.subscribers:
            return send(table)
        batch=dict(table)
        fx="USDT/USD" in table
        with self.lock:
            if fx:self.counts["fx_calls"]+=1
            if 0<=now-self.scanned<12:
                for row in self.pending:
                    if len(batch)>=books.LIMIT:break
                    batch.setdefault(books.snapshot.symbol_for(row),row)
            if len(batch)>len(table):
                self.counts["bundles"]+=1
                self.counts["added"]+=len(batch)-len(table)
        try:
            answers=send(batch)
        except Exception as exc:
            if fx:
                with self.lock:
                    key="fx_deferred" if str(exc)=="snapshot_rate_limit" else "fx_errors"
                    self.counts[key]+=1
            raise
        requested={r["market_key"] for r in table.values()}
        extras={r["market_key"] for k,r in batch.items() if k not in table}
        with self.lock:
            self.observed=now
            if fx and not any(r[0]==table["USDT/USD"]["market_key"] for r in answers):
                self.counts["fx_absent"]+=1
            for row in answers:
                if fx and row[0]==table["USDT/USD"]["market_key"]:
                    self.counts["fx_returned"]+=1
                    proof=row[3].get("l2_proof",{})
                    if proof.get("source")==books.fx.SOURCE:
                        if proof["events"]:self.counts["fx_updates"]+=1
                        if (proof["wire"]!=proof["seed"]["received"] or
                            any(x["wire"]!=x["received"] for x in proof["events"])):
                            self.counts["fx_clock"]+=1
                if row[0] in extras:
                    self.queue.append(row)
                    self.counts["returned"]+=1
        return [r for r in answers if r[0] in requested]

    def coordinate(self,db,collector,now):
        from learning import paired15 as pair
        if not self.subscribers:return
        # Only the existing collector thread can persist matched observations.
        with self.lock:
            readings=list(self.queue)
            self.queue.clear()
        for r in readings:
            if not 0<=now-r[-2]<=30:
                self.counts["expired"]+=1
                continue
            with db:
                before=db.execute("SELECT count(*) FROM paired15 WHERE market=? AND measured IS NULL AND due BETWEEN ? AND ?",
                                  (r[0],r[-2]-pair.MAX_LAG,r[-2])).fetchone()[0]
                pair.mark(db,*r)
                after=db.execute("SELECT count(*) FROM paired15 WHERE market=? AND measured IS NULL AND due BETWEEN ? AND ?",
                                 (r[0],r[-2]-pair.MAX_LAG,r[-2])).fetchone()[0]
            self.counts["matched"]+=before-after
        if now>=self.next_scan:
            self.next_scan=now+5
            pending=pair.shadow_books.due(db,collector.universe,now,pair.MAX_LAG)
            with self.lock:
                self.pending=pending
                self.scanned=now
        # Active subscribers already make a fresh batch each minute. If they
        # disappear, standalone websocket collection resumes. REST is unaffected.
        if (self.pending and self.observed and 0<=now-self.observed<64
            and any(t.is_alive() for t in self.subscribers)):
            collector.next_snapshot=max(collector.next_snapshot,now+1)


SHARED=Shared()


def panel(root):
    with SHARED.lock:
        return dict(SHARED.counts)
