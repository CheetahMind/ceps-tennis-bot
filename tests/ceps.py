"""A made-up CEPS and HQ on this computer. Nothing here ever reaches the real ones."""
import json, re, threading, time, datetime as dt
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
BID='1ecb69ef-e9f8-4cb4-bd8d-96ed3bf0c420'
C={'2133fc3e-54bb-4129-9c60-29027d10b601':1,'28dc016b-e068-44f5-a95d-9d8dddc1dc6a':2,'d992de6e-d74f-488b-a578-a84cb1bae98c':3}
MON='Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.split()
def t12(h): return f"{(h-1)%12+1}:00"
def slot(h): return f"{t12(h)} - {t12(h+1)} {'PM' if h+1>=12 else 'AM'}" if (h>=12)==(h+1>=12) else f"{t12(h)} AM - {t12(h+1)} PM"
JQ="""window.jQuery={ajax(o){const h={};const p=fetch(o.url,{method:o.type,body:new URLSearchParams(o.data)}).then(async r=>{const j=await r.json();h.d&&h.d(j,'ok',{status:r.status})}).catch(e=>h.f&&h.f({status:0,responseText:''},'error'));const c={done(f){h.d=f;return c},fail(f){h.f=f;return c}};return c}};"""
NOBODY='00000000-0000-0000-0000-000000000000'
def pid(d,c,h): return f'{d.year:04d}{d.month:02d}{d.day:02d}-000{c}-00{h:02d}-0000-00000000abcd'
class Fake:
    def __init__(s, open_days, free, new_day=None, open_after=1.0, slots_after=1.8, mine=None, steal=(), latency=.12, plan=None, hold=(), robot=False, hq_fail=(), flaky=0, signout_at=None, asks=(), clear=False, refuse=(), delete_robot=False, wrong_pw=False, no_id=False, broken=False):
        s.__dict__.update(locals()); s.t0=None; s.opened=None; s.reserves=[]; s.gets=[]; s.hq=[]; s.reports=[]; s.mine=dict(mine or {}); s.stolen=set(); s.signed=0; s.deletes=[]; s.asked=[]; s.captcha='false'; s.kicked=False
        me=s
        class H(BaseHTTPRequestHandler):
            protocol_version='HTTP/1.1'
            def log_message(self,*a): pass
            def out(self,b,ct='text/html',code=200,loc=None,cookie=None):
                b=b.encode() if isinstance(b,str) else b
                self.send_response(code); self.send_header('Content-Type',ct); self.send_header('Content-Length',str(len(b)))
                if loc: self.send_header('Location',loc)
                if cookie: self.send_header('Set-Cookie',cookie)
                self.end_headers(); self.wfile.write(b)
            def do_GET(self): me.get(self)
            def do_POST(self): me.post(self)
        s.srv=ThreadingHTTPServer(('127.0.0.1',0),H); s.srv.daemon_threads=True; s.base=f'http://127.0.0.1:{s.srv.server_port}'
        threading.Thread(target=s.srv.serve_forever,daemon=True).start()
    def start(s): s.t0=time.time()     # the watch begins
    def is_open(s,d):
        if d in s.open_days: return True
        if d==s.new_day and s.t0 and time.time()-s.t0>=s.open_after:
            s.opened=s.opened or s.t0+s.open_after; return True
        return False
    def state(s,d,c):
        if not s.is_open(d) or (d==s.new_day and time.time()-s.opened<s.slots_after): return [],[]
        hours=s.free.get(d,{}).get(c,[]); m=[h for (dd,cc,h) in s.mine if dd==d and cc==c]
        return [h for h in hours if (d,c,h) not in s.stolen and (d,c,h) not in s.mine], m
    def get(s,r):
        p=urlparse(r.path).path; ok='sid=' in (r.headers.get('Cookie') or ''); s.gets.append((time.time(),p))
        if s.signout_at and not s.kicked and s.t0 and time.time()-s.t0>s.signout_at: s.kicked=True; ok=False
        if p=='/account/signin': return r.out("<input type=email><button onclick=\"document.querySelector('#p').hidden=false\">Next</button><form id=p hidden method=post><input type=password name=p><button type=submit>Sign in</button></form>")
        if p.startswith('/booking/') and not ok: return r.out('',code=302,loc='/account/signin')
        time.sleep(s.latency)
        if p==f'/booking/{BID}': return r.out(f"<script>{JQ}</script><input type=hidden id=hdnBookingId value={BID}><input type=hidden id=hdnIsReCaptchaEnabled value={s.captcha}><span id=spanSelectedDate>x</span><span id=spanSelectedFacility>Tennis 1</span><div id=divBookingSlots></div>")
        if s.flaky and s.t0 and '/slots/' in p: s.flaky-=1; return r.out('busy',code=500)
        if p.endswith('/dates'):
            ds=set(s.open_days)|({s.new_day} if s.new_day and s.is_open(s.new_day) else set())
            return r.out(''.join(f'<button data-date-text="{MON[d.month-1]} {d.day}, {d.year}"></button>' for d in ds))
        m=re.search(r'/slots/([\w-]+)/(\d+)/(\d+)/(\d+)$',p)
        if m:
            d=dt.date(*map(int,m.groups()[1:])); c=C[m[1]]; fr,mine=s.state(d,c)
            h=''.join(f'<div class=card data-slot-number={x} data-participant-id={NOBODY}><strong>{slot(x)}</strong><button id="btnOpenSlot_{x}" data-slot-text="{slot(x)}" data-apt-id=a data-timeslot-id=t{x} data-timeslotinstance-id="{x}">Book Now</button></div>' for x in fr)
            h+=''.join(f'<div class=card data-slot-number={x} data-participant-id={NOBODY if s.no_id else pid(d,c,x)}><strong>{slot(x)}</strong> Booked</div>' for x in mine)
            if s.broken: return r.out('<p>new design</p>')
            return r.out(h or '<div class="booking-slot-not-available">none</div>')
        r.out('no',code=404)
    def post(s,r):
        p=urlparse(r.path).path; body=r.rfile.read(int(r.headers.get('Content-Length') or 0))
        if p=='/account/signin': s.signed+=1; return r.out('no') if s.wrong_pw else r.out('',code=302,loc='/',cookie='sid=1; Path=/')
        if p=='/hq/tennis':
            b=json.loads(body); s.hq.append((time.time(),b['do']))
            if b['do']=='asks': return r.out('{}','application/json',500) if 'all' in s.hq_fail else r.out(json.dumps({'asks':list(s.asks),'clear':s.clear}),'application/json')
            if b['do']=='asked': s.asked.append(b); return r.out('{"saved":true}','application/json')
            if b['do']=='report': s.reports.append(b); return r.out('{"saved":true}','application/json')
            n=sum(1 for _,x in s.hq if x=='schedule')
            if 'all' in s.hq_fail or s.phase in s.hq_fail: return r.out('{}','application/json',500)
            return r.out(json.dumps({'schedule':s.plan() if callable(s.plan) else s.plan,'hold':[d.isoformat() for d in s.hold]}),'application/json')
        if p.startswith('/booking/delete/'):
            who=p.rsplit('/',1)[1]; k=next((k for k in s.mine if pid(*k)==who),None); s.deletes.append(k); time.sleep(s.latency)
            if s.delete_robot: return r.out('{"Success":false,"ErrorCode":100}','application/json')
            if k is None or k in s.refuse: return r.out('false','application/json')
            del s.mine[k]; return r.out('true','application/json')
        if p=='/booking/reserve':
            at=time.time(); q={k:v[0] for k,v in parse_qs(body.decode()).items()}; d=dt.date(int(q['y']),int(q['m']),int(q['d'])); c=C[q['fId']]; h=int(q['tsiId'])
            s.reserves.append((at,d,c,h)); time.sleep(s.latency)
            if s.robot: return r.out('{"Success":false,"ErrorCode":100}','application/json')
            if (d,c,h) in s.steal: s.stolen.add((d,c,h)); return r.out('{"Success":false,"ErrorCode":1}','application/json')
            s.mine[(d,c,h)]=1; return r.out('{"Success":true}','application/json')
        r.out('{}','application/json')
    phase='start'
