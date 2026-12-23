"""Run only inside a disposable source copy. No production credentials or engine."""
import os
from pathlib import Path
import sys
import tempfile


def main():
    root=Path(__file__).resolve().parents[1]
    tmp=Path(tempfile.mkdtemp(prefix="qv"))
    if root!=Path.cwd() or (root/"data/qunbit-v02/paper_v2.sqlite3").exists():
        raise SystemExit("Disposable copy only")
    for k in list(os.environ):
        if k.upper().startswith(("QUNBIT","OPENAI","OLLAMA","INVEST_","AWS_","AZURE_","IBM_","GITHUB_","GIT_CONFIG_")):
            del os.environ[k]
    os.environ.update(TMP=str(tmp),TEMP=str(tmp),HOME=str(tmp),USERPROFILE=str(tmp),
        PYTHONPATH=os.pathsep.join([str(root),str(root/"tests")]),
        PYTHONDONTWRITEBYTECODE="1",PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    tempfile.tempdir=str(tmp)
    sys.path[:0]=[str(root),str(root/"tests")]
    local_ports=set()
    child_ports=set()
    def guard(event,args):
        if event=="subprocess.Popen" and "gateway.mjs" in str(args[1]):
            number=int((args[3] or {}).get("QUNBIT_TAILNET_GATEWAY_PORT","0"))
            if 1024<number<65536 and number!=8765:
                child_ports.add(number)
        if event=="socket.bind":
            sock,addr=args
            if not isinstance(addr,tuple) or addr[0] not in ("127.0.0.1","::1") or addr[1]!=0:
                raise PermissionError("Offline regression: ephemeral loopback only")
            local_ports.add(sock)
        if event=="socket.connect":
            addr=args[1]
            def own(s):
                try:
                    return s.getsockname()[1]==addr[1]
                except OSError:
                    return False
            if not isinstance(addr,tuple) or addr[0] not in ("127.0.0.1","::1") or not (addr[1] in child_ports or any(map(own,local_ports))):
                raise PermissionError("Offline regression: external or production connection denied")
        if event=="subprocess.Popen" and "backend.server" in str(args[1]):
            raise PermissionError("No second engine")
    sys.addaudithook(guard)
    import pytest
    # This integration scenario starts two real instances of backend.server.
    return pytest.main(["-q","-rs","--tb=short","--disable-warnings","-p","no:cacheprovider",
        "--ignore=tests/test_process_recovery.py",*(sys.argv[1:] or ["tests"])])


if __name__=="__main__":
    raise SystemExit(main())
