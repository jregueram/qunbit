import sys, tempfile,os,ctypes as c
from pathlib import Path
sys.path.insert(0,str(Path(__file__).parent))
from performance39 import *
with tempfile.TemporaryDirectory() as tmp:
    pid=os.getpid()
    h=K.OpenProcess(0x1000,False,pid)
    t=[(DWORD*2)() for _ in range(4)]
    require(K.GetProcessTimes(h,*[byref(v) for v in t]))
    birth=t[0][0]+(t[0][1]<<32)
    buf=create_unicode_buffer(32768)
    n=DWORD(len(buf))
    require(K.QueryFullProcessImageNameW(h,0,buf,byref(n)))
    old=read(h)
    for exe,b in ((buf.value,birth-10000),('other.exe',birth)):
        try:process(pid,exe,b,'apply',Path(tmp))
        except ValueError:pass
        else:raise AssertionError('Mismatch accepted')
    assert read(h)==old
    def run1(m):return process(pid,buf.value,birth,m,Path(tmp))
    try:
        assert run1('check')['before']==old
        assert run1('apply')['high']
        r=run1('apply')
        assert r['before']==r['after'] and r['high']
        assert run1('check')['after']==[old[0]|1,old[1]&~1]
    finally:
        assert run1('restore')['after']==old
        K.CloseHandle(h)
    print("OK: PID and executable mismatch, check, apply, repeat, read-back, restore")
