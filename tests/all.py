"""Made-up nights against a fake CEPS and a fake HQ on this computer. Run: python tests/all.py"""
import re,subprocess,sys,time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
H=Path(__file__).resolve().parent
names=re.findall(r"if name=='([^']+)'",(H/'run.py').read_text(encoding='utf-8'))
t=time.time()
def go(n): 
    try: r=subprocess.run([sys.executable,str(H/'run.py'),n],capture_output=True,text=True,timeout=100,encoding='utf-8',env={**__import__('os').environ,'PYTHONIOENCODING':'utf-8'}); return r.returncode,r.stdout+r.stderr[-1500:]
    except subprocess.TimeoutExpired: return 1,'TIMEOUT '+n+'\n'
with ThreadPoolExecutor(5) as p: R=list(p.map(go,names))
for c,o in R: print(o,end='')
print(f"{sum(c==0 for c,_ in R)} of {len(R)} passed in {time.time()-t:.0f}s")
