import sys, os, time, json, types, importlib.util, datetime as dt, io, contextlib, tempfile, shutil
from pathlib import Path
H=Path(__file__).resolve().parent; sys.path.insert(0,str(H)); sys.path.insert(0,str(H.parent))
from ceps import Fake
D=dt.date; WED,THU,FRI=D(2027,1,13),D(2027,1,14),D(2027,1,15); KEY='k'*48
def plan(days={}, dates=()):   # 0=Sunday
    w=[{'on':False,'start':'08:00','end':'20:00'} for _ in range(7)]
    for i,(on,a,b) in days.items(): w[i]={'on':on,'start':a,'end':b}
    return {'week':w,'dates':[{'from':str(f),'to':str(t),'on':on,'start':a,'end':b} for f,t,on,a,b in dates]}
ALL={3:(True,'17:00','20:00'),4:(True,'17:00','20:00'),5:(True,'17:00','20:00')}
EVERY={c:list(range(8,20)) for c in (1,2,3)}
def bot_run(fake, mode='midnight', start=dt.datetime(2027,1,12,23,58,57)):
    """The real program, from start to finish, against the fakes. Its clock starts at 11:58:57pm."""
    os.environ.update(CI='1',CEPS_EMAIL='me@test.invalid',CEPS_PASSWORD='secret-pw',HQ_TENNIS=f'{fake.base}/hq/tennis#{KEY}',GITHUB_EVENT_NAME='workflow_dispatch')
    sp=importlib.util.spec_from_file_location('bot_'+str(id(fake)),H.parent/'book_tennis.py'); m=importlib.util.module_from_spec(sp); sp.loader.exec_module(m)
    m.HERE=Path(tempfile.mkdtemp()); m.BASE=fake.base; m.TENNIS_URL=fake.base+'/booking/'+m.BOOKING_ID
    t0=time.time(); m.clock=lambda: start+dt.timedelta(seconds=(time.time()-t0)*m.RATE); m.RATE=1
    m.WATCH_FROM=dt.time(23,59,8); m.SIGN_IN_AT=dt.time(23,58,58); m.REFRESH_SECONDS=2
    m.SLOW_DOWN_SECONDS=1; m.QUICK_RETRY_SECONDS=2; m.BURST_SECONDS=1.5 if fake.slots_after<1 else 4; m.RETRY_EVERY_SECONDS=.5
    m.settle=lambda page,ms=0: None
    real=m.HQ.load
    def load(self,sec,tries=3): return real(self,min(sec,2),1)
    m.HQ.load=load; lt=m.load_times
    def load_times(hq,sec,which): fake.phase='start' if 'start' in which else 'late'; return lt(hq,sec,which)
    m.load_times=load_times; w=m.watch_new_day
    def watch(*a): fake.start(); a=list(a); a[4]=m.clock()-dt.timedelta(minutes=m.KEEP_TRYING_MINUTES)+dt.timedelta(seconds=fake.open_after+fake.slots_after+5); return w(*a)
    m.watch_new_day=watch; sys.argv=['b',mode]; o=io.StringIO()
    with contextlib.redirect_stdout(o): code=m.main()
    shutil.rmtree(m.HERE); return code,o.getvalue(),m
def got(f): return [(d.day,c,h) for _,d,c,h in f.reserves]
def booked(f): return sorted((d.day,c,h) for d,c,h in f.mine)
def case(name):
    kw=dict(new_day=FRI,open_after=.5,slots_after=.4,latency=.03,open_days=[WED,THU],plan=plan(ALL),free={FRI:EVERY}); exp=None; code=0
    if name=='books the earliest 2 hours in the interval': exp=[(15,1,17),(15,1,18)]
    if name=='1 hour when no 2 in a row': kw['free']={FRI:{1:[9,10],2:[18],3:[17,19]}}; exp=[(15,3,17)]
    if name=='never outside the interval': kw['free']={FRI:{1:[8,15,16,20],2:[21]}}; exp=[]
    if name=='new day off: no waiting, checks the others': kw.update(plan=plan({**ALL,5:(False,'17:00','20:00')}),free={WED:EVERY,FRI:EVERY,THU:{2:[18,19]}}); exp=[(13,1,17),(13,1,18),(14,2,18),(14,2,19)]
    if name=='every day off': kw.update(plan=plan(),free={WED:EVERY,THU:EVERY,FRI:EVERY}); exp=[]
    if name=='one date off, week unchanged': kw.update(plan=plan(ALL,[(FRI,FRI,False,'08:00','20:00')]),free={FRI:EVERY}); exp=[]
    if name=='one date with other hours': kw.update(plan=plan(ALL,[(FRI,FRI,True,'09:00','11:00')])); exp=[(15,1,9),(15,1,10)]
    if name=='slot taken: next best at once': kw['steal']={(FRI,1,17),(FRI,2,17)}; exp=[(15,3,17),(15,3,18)]
    if name=='second hour taken: keeps the first': kw['steal']={(FRI,1,18)}; exp=[(15,1,17)]
    if name=='every slot taken: books nothing, no loop': kw.update(free={FRI:{1:[17]}},steal={(FRI,1,17)}); exp=[]
    if name=='11:59 refresh fails: uses the first times': kw['hq_fail']={'late'}; exp=[(15,1,17),(15,1,18)]
    if name=='first load fails: uses 11:59 times': kw['hq_fail']={'start'}; exp=[(15,1,17),(15,1,18)]
    if name=='both loads fail: books nothing, alerts': kw['hq_fail']={'all'}; kw['free']={WED:EVERY,THU:EVERY,FRI:EVERY}; exp=[]; code=2
    if name=='broken schedule: books nothing, alerts': kw['plan']={'week':[],'dates':[]}; exp=[]; code=2
    if name=='day turned off before 11:59 counts': kw['plan']=None; exp=[]
    if name=='gone booking is not booked again': kw.update(hold=[THU],free={THU:EVERY,FRI:EVERY}); exp=[(15,1,17),(15,1,18)]
    if name=='already booked day is skipped': kw.update(mine={(THU,2,9):1},free={THU:EVERY,FRI:EVERY}); exp=[(14,2,9),(15,1,17),(15,1,18)]
    if name=='robot check: stops, alerts': kw.update(robot=True,free={WED:EVERY,FRI:EVERY}); exp=[]; code=2
    if name=='CEPS hiccup: tries again, still books': kw['flaky']=4; exp=[(15,1,17),(15,1,18)]
    if name=='signed out while waiting: signs in, books': kw.update(signout_at=.2); exp=[(15,1,17),(15,1,18)]
    if name=='look-only test never books': kw.update(free={WED:EVERY,THU:EVERY}); exp=[]
    f=Fake(**kw)
    if name.startswith('day turned off'): f.plan=lambda: plan(ALL) if f.phase=='start' else plan({**ALL,5:(False,'17:00','20:00')})
    if name.startswith('look-only'): c,out,m=bot_run(f,'test',dt.datetime(2027,1,13,14,0))
    else: c,out,m=bot_run(f)
    bad=[]
    if booked(f)!=sorted(exp): bad.append(f'booked {booked(f)}, wanted {exp}')
    if c!=code: bad.append(f'exit {c}, wanted {code}')
    if 'not outside' and any(h<17 or h>19 for d,ct,h in got(f)) and 'other hours' not in name: bad.append('asked for a slot outside the hours')
    if name.startswith(('look','robot')) is False and len(got(f))>12: bad.append('too many tries')
    if name.startswith('robot') and len(got(f))!=1: bad.append(f'{len(got(f))} requests after a robot check')
    if name.startswith('look') and got(f): bad.append('a test sent a booking request')
    if name.startswith('look') and 'nothing free' in f.reports[0]['log'] and 'open.' in f.reports[0]['result']: bad.append('wrong wording')
    if any(d==14 for d,*_ in got(f)) and ('gone' in name or 'already' in name): bad.append('tried a day it must leave alone')
    if len(f.reports)!=1: bad.append(f'{len(f.reports)} reports')
    else:
        rp=f.reports[0]
        if rp['ok']!=(code==0): bad.append('report says '+rp['result'])
        if 'gone' in name and {'date':'2027-01-14','state':'gone'} not in rp['days']: bad.append(f"days {rp['days']}")
        if 'secret-pw' in json.dumps(rp) or 'me@test' in json.dumps(rp) or KEY in json.dumps(rp): bad.append('SECRET IN REPORT')
    leak=[w for w in ('5:00','17:','Tennis 1','Jan 1','BOOKED','Booked','me@test','secret-pw',KEY,'Friday','127.0') if w in out]
    if leak: bad.append(f'public log shows {leak}')
    if f.reserves and f.t0:
        during=[x for t,x in f.hq if f.t0<=t<=f.reserves[-1][0]]
        if during: bad.append('contacted HQ while booking')
    return bad, (f.reports[0]['result'] if f.reports else ''), (f.reports[0]['log'] if f.reports else out)
if __name__=='__main__':
    n=sys.argv[1]; bad,res,lg=case(n); print(('ok   ' if not bad else 'BAD  ')+n+'  ->  '+res); 
    if bad: print('   ',bad); print(lg[-2500:])
    sys.exit(bool(bad))
