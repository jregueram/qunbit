from pathlib import Path
import subprocess as sp,sys
sys.path.insert(0,str(Path.cwd()))
from backend.personal_finance import unseal
d=Path('.tools/dukascopy').resolve()
j=Path('.tools/android/jdk/jdk-17.0.21.1+2/bin').resolve()
cp=(d/'cp.txt').read_text().strip()+';.'
import shutil
shutil.copyfile(Path(__file__).with_name('DemoQuotes.java'),d/'DemoQuotes.java')
sp.check_call([str(j/'javac.exe'),'-proc:none','-cp',cp,'DemoQuotes.java'],cwd=d)
v=unseal(Path('data/qunbit-v02/dukascopy-demo.vault').read_bytes())
r=sp.run([str(j/'java.exe'),'-Djava.awt.headless=true','-cp',cp,'DemoQuotes'],cwd=d,input=v['user']+'\n'+v['password']+'\n',text=True,capture_output=True,timeout=65)
rows=[l for l in r.stdout.splitlines() if l.startswith(('CONNECTED_DEMO','ERROR ','QUOTE '))]
import json
quotes={}
for line in rows:
 if not line.startswith("QUOTE "):continue
 _,symbol,at,bid,ask,bsize,asize=line.split()
 quotes[symbol]=dict(at_ms=int(at),bid=bid,ask=ask,bid_volume=bsize,ask_volume=asize)
print(json.dumps(dict(demo="CONNECTED_DEMO" in rows,orders_enabled=False,
                      usage="diagnostic_only",quotes=quotes)))
sys.exit(0 if r.returncode==0 and "CONNECTED_DEMO" in rows and quotes else 1)
