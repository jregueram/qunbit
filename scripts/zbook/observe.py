"""Bounded, read-only lid/power and paper heartbeat trace. No sleep blocker."""
import ctypes as C, json, sqlite3, time, uuid, sys
from ctypes import wintypes as W
from datetime import datetime
from pathlib import Path
here=Path(__file__).resolve().parent
db=(here.parents[1]/'Qunbit/data/qunbit-v02/paper_v2.sqlite3').as_uri()+'?mode=ro'
class Power(C.Structure):
    _fields_=[('ac',W.BYTE),('flag',W.BYTE),('pct',W.BYTE),('saver',W.BYTE),('remaining',W.DWORD),('full',W.DWORD)]
lid=None
guid=uuid.UUID("ba3e0f4d-b817-4094-a2d1-d56379e6a0f3").bytes_le
CB=C.WINFUNCTYPE(W.DWORD,C.c_void_p,W.DWORD,C.c_void_p)
@CB
def on_change(ctx,kind,ptr):
    global lid
    if kind==0x8013 and ptr and C.string_at(ptr,16)==guid and W.DWORD.from_address(ptr+16).value==4:
        lid={0:"closed",1:"open"}.get(W.DWORD.from_address(ptr+20).value)
    return 0
class Subscription(C.Structure):
    _fields_=[('callback',CB),('context',C.c_void_p)]
handle=C.c_void_p()
sub=Subscription(on_change,None)
power=C.WinDLL("powrprof")
status=power.PowerSettingRegisterNotification(guid,2,C.byref(sub),C.byref(handle))
kernel=C.WinDLL('kernel32')
until=time.monotonic()+min(1800,max(1,int(sys.argv[1])))
path=here/('samples-'+str(time.time_ns())+'.jsonl')
try:
    with path.open('x',encoding='utf8') as out:
        c=sqlite3.connect(db,uri=True,timeout=1)
        c.execute("pragma query_only=1")
        while True:
            p=Power()
            r={"ts":datetime.now().astimezone().isoformat(timespec='milliseconds'),"registration":status,"lid":lid}
            if kernel.GetSystemPowerStatus(C.byref(p)):
                r.update(ac=p.ac,pct=p.pct,saver=p.saver)
            try:
                r['cycle'],r['finish']=c.execute("select id,finished from native_runtime_cycles where status='observed' and finished is not null order by id desc limit 1").fetchone()
            except Exception as ex:r['query_error']=type(ex).__name__
            print(json.dumps(r),file=out,flush=True)
            if time.monotonic()>=until or (here/'stop.observe').exists():break
            time.sleep(min(4,max(0,until-time.monotonic())))
        c.close()
finally:
    if status==0:power.PowerSettingUnregisterNotification(handle)
