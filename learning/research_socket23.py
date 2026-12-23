"""One bounded, synchronous public data transport for the shadow consumers."""
import atexit
from collections import deque
import json
import threading
import time
from paper_trading import kraken_snapshot97 as snapshot


def _open():
    from websockets.sync.client import connect
    # Global socket budget, including emergency and discovery priority.
    snapshot._reserve(time.time(),shadow=True)
    return connect("wss://ws.kraken.com/v2",open_timeout=3,close_timeout=1,max_size=262144,
                   ping_interval=None,max_queue=64)


def _detach(ws,symbols,key):
    outstanding=set(symbols)
    ws.send(json.dumps(dict(method="unsubscribe",req_id=key,params=dict(
        channel="book",depth=10,symbol=list(symbols)))))
    end=time.monotonic()+2
    for _ in range(256):
        if time.monotonic()>=end:break
        item=json.loads(ws.recv(timeout=max(.01,end-time.monotonic())))
        if item.get("method")!="unsubscribe" or item.get("req_id")!=key:continue
        ack=item.get("result") or {}
        if (item.get("success") is not True or ack.get("channel")!="book"
                or ack.get("depth",10)!=10 or ack.get("symbol") not in outstanding):
            return False
        outstanding.remove(ack["symbol"])
        if not outstanding:return True
    return False


class Session:
    def __init__(self):
        self.lock=threading.Lock()
        self.ws=None
        self.seq=150
        self.calls=deque()
        self.since=time.time()
        self.exit=threading.Event()
        self.last_use=0
        self.keeper=None
        self.ready_after=0
        self.stats=dict(opened=0,reused=0,batches=0,returned=0,deferred=0,errors=0,
                        detached=0,pongs=0,heartbeat_errors=0)

    def discard(self):
        ws,self.ws=self.ws,None
        if ws is not None:
            try:ws.close()
            except Exception:pass

    def heartbeat(self):
        if not self.lock.acquire(blocking=False):return
        try:
            if self.ws is None:return
            if time.monotonic()-self.last_use>=180:
                self.discard()
                return
            self.seq+=2
            self.ws.send(json.dumps(dict(method="ping",req_id=self.seq)))
            end=time.monotonic()+2
            for _ in range(64):
                if time.monotonic()>=end:break
                x=json.loads(self.ws.recv(timeout=max(.01,end-time.monotonic())))
                if x.get("method")=="pong" and x.get("req_id")==self.seq:
                    self.stats["pongs"]+=1
                    return
            raise ValueError("no_pong")
        except Exception:
            self.discard()
            self.stats["heartbeat_errors"]+=1
            self.ready_after=time.monotonic()+15
        finally:
            self.lock.release()

    def maintain(self):
        while not self.exit.wait(12):self.heartbeat()

    def close(self):
        self.exit.set()
        if self.lock.acquire(timeout=2.5):
            try:self.discard()
            finally:self.lock.release()

    def fetch(self,table,receive):
        if not self.lock.acquire(timeout=.25):
            raise ValueError("snapshot_rate_limit")
        try:
            if self.exit.is_set():raise OSError("closed")
            now=time.monotonic()
            while self.calls and now-self.calls[0]>=60:self.calls.popleft()
            # Small variations in the first REST attempt can otherwise skip a
            # full minute of FX. Still at most two subscriptions in any 60 s.
            grace=3 if "USDT/USD" in table else 1
            if len(self.calls)==2 and 0<self.calls[0]+60-now<=grace:
                time.sleep(self.calls[0]+60-now)
                now=time.monotonic()
                while self.calls and now-self.calls[0]>=60:self.calls.popleft()
            if len(self.calls)>=2 or now<self.ready_after:
                self.stats["deferred"]+=1
                raise ValueError("snapshot_rate_limit")
            try:
                if self.ws is None:
                    self.ws=_open()
                    self.stats["opened"]+=1
                else:
                    self.stats["reused"]+=1
                self.calls.append(time.monotonic())
                self.seq+=2
                self.stats["batches"]+=1
                rows=receive(self.ws,table,req_id=self.seq)
                # No second subscriber until every symbol has confirmed teardown.
                if not _detach(self.ws,table,self.seq+1):raise ValueError("incomplete_detach")
                self.last_use=time.monotonic()
                if self.keeper is None:
                    self.keeper=threading.Thread(target=self.maintain,daemon=True,name="research-public-ping")
                    self.keeper.start()
                self.stats["detached"]+=1
                self.stats["returned"]+=len(rows)
                return rows
            except Exception as exc:
                self.discard()
                if getattr(exc,"reason",None)=="snapshot_rate_limit":
                    self.stats["deferred"]+=1
                    raise
                self.stats["errors"]+=1
                self.ready_after=time.monotonic()+15
                raise OSError("batch_transport") from exc
        finally:
            self.lock.release()


SESSION=Session()
atexit.register(SESSION.close)


def panel(root):
    return dict(version="23",since=SESSION.since,connected=SESSION.ws is not None,**SESSION.stats)
