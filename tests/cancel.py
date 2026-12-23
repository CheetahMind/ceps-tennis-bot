"""Made-up cancels against the fake CEPS and HQ. Run: python tests/cancel.py"""
import sys, os, time, json, importlib.util, datetime as dt, io, contextlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
H=Path(__file__).resolve().parent; sys.path.insert(0,str(H)); sys.path.insert(0,str(H.parent))
from ceps import Fake
D=dt.date; WED,THU,FRI=D(2027,1,13),D(2027,1,14),D(2027,1,15); KEY='k'*48; NOON=dt.datetime(2027,1,13,12,0)
def ask(d=THU,a='17:00',b='19:00',court='Court 1',id='x',kind='cancel'): return {'id':id,'kind':kind,'date':str(d),'start':a,'end':b,'court':court}
TWO={(THU,1,17):1,(THU,1,18):1}; OTHER={(FRI,2,9):1}
# name: (settings, clock, hours cancelled, answers by id, exit code, [seconds per real second])
CASES={
 'both hours': (dict(mine={**TWO,**OTHER},asks=[ask()]),NOON,[(14,1,17),(14,1,18)],{'x':True},0),
 'only the first hour': (dict(mine=TWO,asks=[ask(b='18:00')]),NOON,[(14,1,17)],{'x':True},0),
 'only the second hour': (dict(mine=TWO,asks=[ask(a='18:00')]),NOON,[(14,1,18)],{'x':True},0),
 'court not known in HQ': (dict(mine=TWO,asks=[ask(court=None)]),NOON,[(14,1,17),(14,1,18)],{'x':True},0),
 'other court on CEPS: cancels nothing': (dict(mine={(THU,3,17):1},asks=[ask()]),NOON,[],{'x':False},0),
 'two courts at that time, court not known: cancels nothing': (dict(mine={(THU,1,17):1,(THU,2,17):1},asks=[ask(court=None)]),NOON,[],{'x':False},0),
 'already gone': (dict(mine=OTHER,asks=[ask()]),NOON,[],{'x':True},0),
 'refused: tries twice, then says so': (dict(mine=TWO,refuse=set(TWO),asks=[ask()]),NOON,[(14,1,17),(14,1,18)]*2,{'x':False},0),
 'half refused: says what is left': (dict(mine=TWO,refuse={(THU,1,18)},asks=[ask()]),NOON,[(14,1,17),(14,1,18),(14,1,18)],{'x':False},0),
 'two requests at once': (dict(mine={**TWO,**OTHER},asks=[ask(),ask(FRI,'09:00','10:00','Court 2','y')]),NOON,[(14,1,17),(14,1,18),(15,2,9)],{'x':True,'y':True},0),
 'only looks': (dict(mine={**TWO,**OTHER},asks=[ask(kind='check')]),NOON,[],{'x':True},0),
 'robot check on the page': (dict(mine=TWO,asks=[ask()],captcha='true'),NOON,[],{'x':False},0),
 'robot check on the answer: stops at once': (dict(mine=TWO,asks=[ask()],delete_robot=True),NOON,[(14,1,17)],{'x':False},0),
 'wrong password': (dict(mine=TWO,asks=[ask()],wrong_pw=True),NOON,[],{'x':False},0),
 'CEPS changed its page': (dict(mine=TWO,asks=[ask()],broken=True),NOON,[],{'x':False},0),
 'no cancel id on the page': (dict(mine=TWO,asks=[ask()],no_id=True),NOON,[],{'x':False},0),
 'started too late: 11:50pm': (dict(mine=TWO,asks=[ask()]),dt.datetime(2027,1,13,23,50),[],{'x':False},0),
 'just after midnight, booking bot still busy': (dict(mine=TWO,asks=[ask()]),dt.datetime(2027,1,14,0,10),[],{'x':False},0),
 'just after midnight, booking bot finished': (dict(mine=TWO,asks=[ask()],clear=True),dt.datetime(2027,1,14,0,20),[(14,1,17),(14,1,18)],{'x':True},0),
 'slow evening: stops at 11:55pm': (dict(mine=TWO,asks=[ask()]),dt.datetime(2027,1,13,23,49,50),[],{'x':False},0,600),
 'nothing to do': (dict(mine=TWO),NOON,[],None,0),
 'HQ is down: does nothing': (dict(mine=TWO,asks=[ask()],hq_fail={'all'}),NOON,[],None,3),
}
def run(name):
    kw,start,want,answers,code,*fast=CASES[name]; kw=dict(kw); cap=kw.pop('captcha','false'); before=dict(kw['mine'])
    f=Fake(open_days=[WED,THU,FRI],free={THU:{1:[19],2:[17]}},latency=.02,**kw); f.captcha=cap
    os.environ.update(CI='1',CEPS_EMAIL='me@test.invalid',CEPS_PASSWORD='secret-pw',HQ_TENNIS=f'{f.base}/hq/tennis#{KEY}')
    import book_tennis as b, cancel_tennis as c, schedule
    b.BASE=f.base; b.TENNIS_URL=f.base+'/booking/'+b.BOOKING_ID; b.settle=lambda page,ms=0: None; t0=time.time()
    b.clock=lambda: start+dt.timedelta(seconds=(time.time()-t0)*(fast[0] if fast else 1))
    real=schedule.time.sleep; o=io.StringIO()
    if 'HQ is down' in name: schedule.time.sleep=lambda s: None
    if 'wrong password' in name:
        from playwright.sync_api import Page; w=Page.wait_for_url; Page.wait_for_url=lambda self,u,timeout=0: w(self,u,timeout=1500)
    with contextlib.redirect_stdout(o): got=c.main()
    schedule.time.sleep=real; out=o.getvalue(); bad=[]
    did=[(k[0].day,k[1],k[2]) if k else None for k in f.deletes]
    if did!=want: bad.append(f'cancelled {did}, wanted {want}')
    if got!=code: bad.append(f'exit {got}, wanted {code}')
    if f.reserves: bad.append('BOOKED SOMETHING')
    touched={(k[0].day,k[1],k[2]) for k in before if k not in f.mine}
    if not touched<=set(want): bad.append(f'lost {touched}')
    if answers is None: bad+=['told HQ something'] if f.asked else []
    elif len(f.asked)!=1: bad.append(f'{len(f.asked)} answers')
    else:
        r=f.asked[0]; note='; '.join(x['note'] for x in r['results'])
        if {x['id']:x['ok'] for x in r['results']}!=answers: bad.append(f"said {r['results']}")
        if any(not x['ok'] and not x['note'] for x in r['results']): bad.append('no reason given')
        if r['days']:
            says={(int(d['date'][-2:]),int(h['court']),int(h['start'][:2])) for d in r['days'] for h in d['hours']}
            if says!={(k[0].day,k[1],k[2]) for k in f.mine}: bad.append(f'HQ would show {says}')
        if any(w in json.dumps(r) for w in ('me@test','secret-pw',KEY)): bad.append('SECRET IN REPORT')
    if ('11:50' in name or 'still busy' in name) and f.signed: bad.append('visited CEPS')
    leak=[w for w in ('17:','18:','5:00','ourt','Jan','2027','me@test','secret-pw',KEY,'127.0') if w in out]
    if leak: bad.append(f'public log shows {leak}: {out}')
    print(('ok   ' if not bad else 'BAD  ')+name+'  ->  '+(note if f.asked else out.strip())); 
    if bad: print('    ',bad); print('\n'.join(b.LINES)[-1500:])
    return bool(bad)
if __name__=='__main__':
    if len(sys.argv)>1: sys.exit(run(sys.argv[1]))
    import subprocess
    def go(n): r=subprocess.run([sys.executable,__file__,n],capture_output=True,text=True,encoding='utf-8',timeout=90,env={**os.environ,'PYTHONIOENCODING':'utf-8'}); return r.returncode,r.stdout+r.stderr[-1500:]
    with ThreadPoolExecutor(5) as p: R=list(p.map(go,CASES))
    for _,o in R: print(o,end='')
    print(f"{sum(c==0 for c,_ in R)} of {len(R)} passed"); sys.exit(any(c for c,_ in R))
