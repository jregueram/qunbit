"""Resume only the local research observer after a new Windows session."""
from pathlib import Path
import time,sys,msvcrt
from scripts.strategy_forward import watch,ROOT

def resume(out):
    if not out.is_dir():return
    with (ROOT/'observer.lock').open('a+b') as lock:
        lock.seek(0)
        try:msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        except OSError:return
        # Avoid duplicating an already active pre-upgrade monitor.
        previous=ROOT/'watch.json'
        stamp=previous.stat().st_mtime if previous.exists() else 0
        if time.time()-stamp<120:
            time.sleep(65)
            if previous.exists() and previous.stat().st_mtime>stamp:return
        while True:
            status=ROOT.parent/'station-status.json'
            if status.exists() and time.time()-status.stat().st_mtime<90:break
            time.sleep(45)
        watch(out)
if __name__=='__main__':resume(Path(sys.argv[1]))
