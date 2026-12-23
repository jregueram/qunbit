"""ZBook only. Request Windows HighQoS for the paper service and its inference helpers.
No priority class, affinity, timer resolution, thermal or system-sleep overrides.
"""
from ctypes import (WinDLL, Structure, POINTER, sizeof, byref, get_last_error, WinError,
                    create_unicode_buffer)
from ctypes.wintypes import BOOL,DWORD,HANDLE,LPCWSTR,LPWSTR
import json, os, subprocess, sys, time
from pathlib import Path

K=WinDLL('kernel32',use_last_error=True)
class State(Structure):
    _fields_=[('version',DWORD),('control',DWORD),('state',DWORD)]
K.OpenProcess.argtypes=DWORD,BOOL,DWORD
K.OpenProcess.restype=HANDLE
K.CloseHandle.argtypes=[HANDLE]
K.QueryFullProcessImageNameW.argtypes=HANDLE,DWORD,LPWSTR,POINTER(DWORD)
K.GetProcessTimes.argtypes=HANDLE,*([POINTER(DWORD*2)]*4)
for func in (K.GetProcessInformation,K.SetProcessInformation):
    func.argtypes=HANDLE,DWORD,POINTER(State),DWORD
    func.restype=BOOL
def require(ok):
    if not ok:raise WinError(get_last_error())
def read(h):
    s=State(1,0,0)
    require(K.GetProcessInformation(h,4,byref(s),sizeof(s)))
    return [s.control,s.state]
def process(pid,exe,created,mode,folder):
    h=K.OpenProcess(0x1000 | (0 if mode=='check' else 0x200),False,pid)
    require(h)
    try:
        buf=create_unicode_buffer(32768)
        n=DWORD(len(buf))
        require(K.QueryFullProcessImageNameW(h,0,buf,byref(n)))
        times=[(DWORD*2)() for _ in range(4)]
        require(K.GetProcessTimes(h,*[byref(v) for v in times]))
        birth=times[0][0]+(times[0][1]<<32)
        if Path(buf.value)!=Path(exe) or abs(birth-int(created))>10:
            raise ValueError('Identity changed')
        before=read(h)
        desired=before
        target=folder/f'qos-{pid}-{birth}.json'
        if mode=='apply':
            desired=[before[0]|1,before[1]&~1]
            if before!=desired and not target.exists():
                with target.open('x',encoding='ascii') as f:json.dump(before,f)
        elif mode=='restore' and target.exists():
            old=json.loads(target.read_bytes())
            desired=[(v&~1)|(prior&1) for v,prior in zip(before,old)]
        if before!=desired:
            s=State(1,*desired)
            require(K.SetProcessInformation(h,4,byref(s),sizeof(s)))
        after=read(h)
        if after!=desired:raise ValueError('Verification failed')
        return {'pid':pid,'before':before,'after':after,'high':bool(after[0]&1 and not after[1]&1)}
    finally:K.CloseHandle(h)

def candidates():
    cmd=r"""
    $ErrorActionPreference='Stop'
    $rows=@(Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='ollama.exe' OR Name='llama-server.exe'")
    $engine='C:\QUNBIT\Qunbit\.venv\Scripts\python.exe -m backend.server --autonomous-paper'
    $ollama="$env:LOCALAPPDATA\Programs\Ollama\ollama.exe"
    $entries=foreach($p in $rows){
        if(!$p.ExecutablePath -or !$p.CommandLine){continue}
        $role=$null
        if($p.CommandLine -eq $engine -and $p.ExecutablePath -eq "$env:LOCALAPPDATA\Programs\Python\Python314\python.exe"){$role='paper'}
        elseif($p.ExecutablePath -eq $ollama -and $p.CommandLine -eq "$ollama serve"){$role='inference'}
        elseif($p.ExecutablePath -eq "$env:LOCALAPPDATA\Programs\Ollama\lib\ollama\llama-server.exe" -and ($rows | Where-Object {$_.ProcessId -eq $p.ParentProcessId -and $_.ExecutablePath -eq $ollama -and $_.CommandLine -eq "$ollama serve"})){$role='llama'}
        elseif($p.ExecutablePath -eq "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe" -and $p.CommandLine.EndsWith(' -I C:\QUNBIT\Qunbit\extensions\hybrid\forecast_worker.py --stream')){$role='forecast'}
        if($role){[pscustomobject]@{role=$role;pid=$p.ProcessId;exe=$p.ExecutablePath;created=$p.CreationDate.ToFileTimeUtc().ToString()}}
    }
    ConvertTo-Json -InputObject @($entries) -Compress
    """
    out=subprocess.run([str(Path(os.environ['SystemRoot'])/'System32/WindowsPowerShell/v1.0/powershell.exe'),'-NonInteractive','-NoProfile','-Command',cmd],capture_output=True,timeout=10,check=True,creationflags=subprocess.CREATE_NO_WINDOW)
    return json.loads(out.stdout)
def run(mode='check'):
    if mode not in ('check','apply','restore'):raise ValueError('mode')
    folder=Path(__file__).resolve().parent/'power-backup'
    if mode=='apply':folder.mkdir(exist_ok=True)
    rows=candidates()
    if sum(r['role']=='paper' for r in rows)!=1:return {'status':'paper_identity_unconfirmed'}
    report={'time':time.time(),'mode':mode,'rows':[]}
    for r in rows:
        try:result=process(r['pid'],r['exe'],r['created'],mode,folder)
        except (OSError,ValueError) as e:
            result=dict(error=type(e).__name__,code=getattr(e,'winerror',None))
        report['rows'].append(dict(role=r['role'],**result))
    if mode=='apply':
        # Process policy is lost on exit. Drop only our obsolete snapshots.
        for entry in folder.glob('qos-*-*.json'):
            prefix,pid,stamp=entry.stem.split('-',2)
            if pid.isdecimal() and stamp.isdecimal() and all(row['pid']!=int(pid) for row in rows):
                h=K.OpenProcess(0x1000,False,int(pid))
                if h:K.CloseHandle(h)
                elif get_last_error()==87:entry.unlink(missing_ok=True)
    return report
if __name__=='__main__':
    print(json.dumps(run(sys.argv[1] if len(sys.argv)==2 else 'check')))
