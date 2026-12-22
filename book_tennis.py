"""
CEPS Louis-J.-Robichaud tennis auto-booker  (v4 - times from HQ)

Runs every night on GitHub Actions. It:
  1. reads when it may book from the Tennis bot page in HQ, and signs in to CEPS
  2. signs in freshly at 11:58pm and reads the times once more at 11:59pm. From then on they
     stay in memory: HQ isn't contacted again until all booking is done
  3. watches only the new day until CEPS opens it. If the new day is off, it doesn't wait
  4. books the earliest 2 hours in a row on one court inside that day's times, or 1 hour.
     If someone takes the slot, it goes for the next best at once
  5. then checks the other open days that are on
  6. sends what happened to HQ. This repo is public, so nothing private is printed or saved here

It never books on a day that is off, outside that day's times, or on a day that already has or
had a booking (unless "Book again" was tapped in HQ). If the times couldn't be read, neither at
the start nor at 11:59pm, it books nothing and the run fails, so GitHub sends an email.

Fast mode (on by default, see USE_DIRECT_REQUESTS): instead of clicking through the
page, the bot sends the same requests the CEPS tennis page sends by itself - "which
dates are open", "which slots are free on this court" and the "Book Now" request -
from the signed-in tennis page, with the page's own tools, so CEPS gets exactly what a
click would send. If anything keeps looking different from what is expected, the old
click-through method takes over.

If the site ever shows its "Please Verify" robot-check box, the script does NOT
try to get past it: on a computer it beeps and waits 10 minutes so you can tick it
yourself; on GitHub it stops booking and says so in HQ.

"test" mode: signs in and finds a free slot, but never clicks "Book Now"
(on CEPS that button books instantly) and never sends a booking request.
"""
import json
import os
import re
import sys
import time
import datetime as dt
import traceback
from pathlib import Path

from schedule import HQ, Schedule, ScheduleProblem
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout, Error as PWError

# ----------------------------------------------------------------------------
# Settings you might want to change
# ----------------------------------------------------------------------------
DAYS_AHEAD = 2                  # the site opens bookings 2 days after today
KEEP_TRYING_MINUTES = 30        # keep watching/retrying this long after midnight
SIGN_IN_AT = dt.time(23, 58, 30)   # a fresh sign-in: CEPS signs you out after about 20 minutes
REFRESH_AT = dt.time(23, 59)    # read the times for the last time
REFRESH_SECONDS = 20            # ...and give up after this long (the times from the start still count)
WATCH_FROM = dt.time(23, 59, 30)
# Pauses between checks. Gentle on CEPS: quick only around the usual opening (12:00-12:05am) and
# for the few seconds in which the new day's slots show up; over the night it asks less than before.
WATCH_EVERY = 0.3               # until the new day appears...
WATCH_QUICK_MINUTES = 6         # ...and slower once it is this long after midnight
WATCH_LATER_EVERY = 1
BURST_SECONDS, BURST_EVERY = 6, 0.25   # the new day is there: its slots usually show up within 2 seconds
QUICK_RETRY_SECONDS, QUICK_RETRY_EVERY = 60, 1
RETRY_EVERY_SECONDS = 15
SLOW_DOWN_SECONDS = 15          # CEPS says "too many requests" or refuses one: leave it alone this long
HUMAN_WAIT_MINUTES = 10         # how long to wait for you if a robot check shows up
WANT_TWO_HOURS = True   # book 2 back-to-back slots on the same court when possible
# fast mode: send the tennis page's own requests instead of clicking (click-through stays as
# the backup). To switch it off, set this to False - or set CEPS_FAST=0 in the environment.
USE_DIRECT_REQUESTS = os.environ.get("CEPS_FAST", "1") != "0"
COURTS = {   # name -> the site's id for that court
    "Tennis 1": "2133fc3e-54bb-4129-9c60-29027d10b601",
    "Tennis 2": "28dc016b-e068-44f5-a95d-9d8dddc1dc6a",
    "Tennis 3": "d992de6e-d74f-488b-a578-a84cb1bae98c",
}

# ----------------------------------------------------------------------------
BASE = "https://ceps.umoncton.ca"
TENNIS_URL = BASE + "/booking/1ecb69ef-e9f8-4cb4-bd8d-96ed3bf0c420"
HERE = Path(__file__).resolve().parent
LOG_FILE = HERE / "booking_log.txt"
SHOTS = HERE / "screenshots"
CI = bool(os.environ.get("CI"))   # on GitHub everything printed or uploaded is public
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
TIME_RANGE = re.compile(r"(\d{1,2}):(\d{2})\s*(AM|PM)?\s*-\s*(\d{1,2}):(\d{2})\s*(AM|PM)", re.I)


# ---------------------------------------------------------------- helpers ---
LINES = []        # tonight's private log: goes to HQ


def clock():
    return dt.datetime.now()


def log(msg):
    line = f"{clock():%Y-%m-%d %H:%M:%S}  {msg}"
    LINES.append(line)
    if not CI:
        print(line, flush=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")


def say(msg):
    """For everyone to see (GitHub's public log): never times, days, courts or bookings."""
    log(msg)
    if CI:
        print(msg, flush=True)


def beep():
    try:
        import winsound
        for _ in range(3):
            winsound.Beep(1000, 400)
            time.sleep(0.2)
    except Exception:
        print("\a", flush=True)


def read_settings():
    if os.environ.get("CEPS_EMAIL") and os.environ.get("CEPS_PASSWORD"):
        return {"EMAIL": os.environ["CEPS_EMAIL"], "PASSWORD": os.environ["CEPS_PASSWORD"],
                "HQ_TENNIS": os.environ.get("HQ_TENNIS", "")}
    path = HERE / "settings.txt"
    if not path.exists():
        raise RuntimeError("settings.txt is missing - it must sit next to book_tennis.py")
    s = {}
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        s[key.strip().upper()] = val.strip()
    if not s.get("EMAIL") or not s.get("PASSWORD") or s.get("PASSWORD") == "your-password":
        raise RuntimeError("Put your CEPS email and password in settings.txt first")
    return s


def shot(page, name):
    if CI:   # pictures from a public repo can be opened by others
        return None
    SHOTS.mkdir(exist_ok=True)
    path = SHOTS / f"{dt.datetime.now():%Y%m%d-%H%M%S}-{name}.png"
    try:
        page.screenshot(path=str(path), full_page=True)
    except Exception:
        pass
    return path


def to_minutes(hh, mm, ampm):
    h = int(hh) % 12
    if ampm.upper() == "PM":
        h += 12
    return h * 60 + int(mm)


def parse_range(text):
    m = TIME_RANGE.search(text or "")
    if not m:
        return None
    h1, m1, ap1, h2, m2, ap2 = m.groups()
    return to_minutes(h1, m1, ap1 or ap2), to_minutes(h2, m2, ap2)


SCHEDULE = None   # the Schedule in use; empty means: book nothing


def window_for(day):
    if SCHEDULE is None or not SCHEDULE.may_book(day):
        raise RuntimeError("this day may not be booked")
    return SCHEDULE.window(day)


def guard(day, text):
    """The last check before every booking, whichever method makes it."""
    lo, hi = window_for(day)
    rng = parse_range(text)
    if not rng or rng[0] < lo or rng[1] > hi or rng[1] <= rng[0]:
        raise RuntimeError("this slot is outside the chosen times")


def fmt(mins):
    h, m = divmod(mins, 60)
    return f"{(h - 1) % 12 + 1}:{m:02d}{'pm' if h >= 12 else 'am'}"


def date_text(day):          # matches the site's own label, e.g. "Dec 8, 2026"
    return f"{MONTHS[day.month - 1]} {day.day}, {day.year}"


def wait_for_queue(page, max_minutes=15):
    end = time.time() + max_minutes * 60
    while "queue-fair" in page.url and time.time() < end:
        log("Site has a waiting room open - waiting in line...")
        page.wait_for_timeout(10_000)


def settle(page, ms=1200):
    try:
        page.wait_for_load_state("networkidle", timeout=15_000)
    except PWTimeout:
        pass
    page.wait_for_timeout(ms)


# ------------------------------------------------------------------ steps ---
def login(page, email, password):
    page.goto(BASE + "/account/signin", wait_until="domcontentloaded")
    wait_for_queue(page)
    settle(page)
    if "/account/signin" not in page.url.lower():
        log("Already signed in.")
        return
    box = page.locator("input[type=email]:visible, input[type=text]:visible").first
    box.fill(email)
    page.get_by_role("button", name=re.compile(r"^\s*(next|suivant)\s*$", re.I)).first.click()
    pw = page.locator("input[type=password]").first
    pw.wait_for(state="visible", timeout=20_000)
    pw.fill(password)
    page.locator("button[type=submit]:visible").first.click()
    try:
        page.wait_for_url(lambda url: "/account/signin" not in url.lower(), timeout=30_000)
    except PWTimeout:
        shot(page, "login-failed")
        raise RuntimeError("Login failed - check EMAIL and PASSWORD in settings.txt")
    log("Signed in.")


def open_tennis(page, email, password):
    page.goto(TENNIS_URL, wait_until="domcontentloaded")
    wait_for_queue(page)
    if "/account/signin" in page.url.lower():
        log("Got signed out - signing in again.")
        login(page, email, password)
        page.goto(TENNIS_URL, wait_until="domcontentloaded")
    settle(page)
    page.locator("#spanSelectedDate").wait_for(state="attached", timeout=20_000)


def pick_date(page, day):
    want = date_text(day)
    if page.locator("#spanSelectedDate").inner_text().strip() == want:
        return True
    found = page.evaluate(
        """(want) => {
            const b = document.querySelector(`[data-date-text="${want}"]`);
            if (!b) return false;
            b.click();
            const a = document.querySelector('[id^="btnApplySelectedDate"]');
            if (a) a.click();
            return true;
        }""", want)
    if not found:
        return False
    try:
        page.wait_for_function(
            "(w) => document.querySelector('#spanSelectedDate')?.innerText.trim() === w",
            arg=want, timeout=15_000)
    except PWTimeout:
        return False
    settle(page)
    return True


def pick_court(page, name, fac_id):
    if page.locator("#spanSelectedFacility").inner_text().strip() == name:
        return True
    page.evaluate(
        """(id) => {
            const b = document.getElementById('btnBookingFacChanged_' + id);
            if (b) b.click();
            const a = document.getElementById('btnBookingFacApplyChange');
            if (a) a.click();
        }""", fac_id)
    try:
        page.wait_for_function(
            "(n) => document.querySelector('#spanSelectedFacility')?.innerText.trim() === n",
            arg=name, timeout=15_000)
    except PWTimeout:
        return False
    settle(page)
    return True


def free_slots(page, day):
    lo, hi = window_for(day)
    found = []
    btns = page.locator('#divBookingSlots button[id^="btnOpenSlot_"]:not(.disabled)')
    for i in range(btns.count()):
        b = btns.nth(i)
        rng = parse_range(b.get_attribute("data-slot-text"))
        if rng and rng[0] >= lo and rng[1] <= hi:
            found.append((rng[0], rng[1], b))
    found.sort(key=lambda x: x[0])
    return found


def already_booked_here(page):
    return page.locator("#divBookingSlots .card").filter(
        has_text=re.compile(r"\bBooked\b")).count() > 0


def scan_day(page, day):
    """Look at all courts for one day.
    Returns ("booked", None) if you already have a booking that day,
    otherwise ("ok", plan) where plan is (court, [slot texts], start, end) or None."""
    per_court = {}
    for name, fac_id in COURTS.items():
        if not pick_court(page, name, fac_id):
            log(f"  couldn't switch to {name}, skipping it")
            continue
        if already_booked_here(page):
            return "booked", None
        slots = [(a, b, btn.get_attribute("data-slot-text")) for a, b, btn in free_slots(page, day)]
        per_court[name] = slots
        try:   # every free time on this court, inside the window or not (for the report)
            every = page.eval_on_selector_all(
                '#divBookingSlots button[id^="btnOpenSlot_"]:not(.disabled)',
                "bs => bs.map(b => b.getAttribute('data-slot-text'))")
        except Exception:
            every = []
        log(f"  {name}: {len(slots)} free slot(s) in your window"
            f" | free all day: {', '.join(every) if every else 'none'}")
        # this court already has the best possible block (2 hours from the very start
        # of your window) - no other court can beat it, so book now without checking the rest
        lo = window_for(day)[0]
        starts = {a: b for a, b, _ in slots}
        if WANT_TWO_HOURS and lo in starts and starts[lo] in starts:
            log(f"  {name} has the earliest possible 2 hours - booking it right away")
            break
    return "ok", best_plan(per_court)


def best_plan(per_court):
    """per_court = {court: [(start, end, slot text), ...] sorted by start}.
    Returns (court, [slot texts], start, end) or None (used by both methods)."""
    best = None
    if WANT_TWO_HOURS:   # earliest 2-hour block (two back-to-back slots, same court)
        for name, slots in per_court.items():
            for (a1, b1, t1) in slots:
                for (a2, b2, t2) in slots:
                    if a2 == b1 and (best is None or a1 < best[2]):
                        best = (name, [t1, t2], a1, b2)
    if best is None:     # otherwise the earliest single hour
        for name, slots in per_court.items():
            if slots and (best is None or slots[0][0] < best[2]):
                best = (name, [slots[0][2]], slots[0][0], slots[0][1])
    return best


def book_one(page, day, court, slot_text, email, password, fresh=False):
    """Click Book Now on one slot. True if CEPS says it worked.
    fresh=True: the page is already showing this day (right after the scan), so skip
    reloading it - saves a few seconds on the first booking."""
    guard(day, slot_text)
    if not fresh:
        open_tennis(page, email, password)
    if not pick_date(page, day) or not pick_court(page, court, COURTS[court]):
        return False
    btn = page.locator(f'#divBookingSlots button[id^="btnOpenSlot_"][data-slot-text="{slot_text}"]:not(.disabled)')
    if not btn.count():
        log(f"  {slot_text} on {court} was taken meanwhile")
        return False
    btn.first.click()
    # move on as soon as CEPS answers (success message or robot check), instead of
    # always waiting 2.5 seconds
    success = page.get_by_text(re.compile(r"Booking Successful", re.I))
    end = time.time() + 6
    page.wait_for_timeout(300)
    while time.time() < end and success.count() == 0 and not robot_check_showing(page):
        page.wait_for_timeout(150)
    if robot_check_showing(page):
        if CI:   # nobody is there to tick it, and the bot never tries to get past it
            RESULT["robot"] = True
            log("  CEPS is asking for its robot check - stopping here")
            return False
        log(f"The site is asking for a robot check. Waiting {HUMAN_WAIT_MINUTES} min "
            f"for you to tick it and press Confirm...")
        beep()
        try:
            page.locator("#modal-captcha-confirm").wait_for(
                state="hidden", timeout=HUMAN_WAIT_MINUTES * 60_000)
        except PWTimeout:
            shot(page, "robot-check-timeout")
            return False
        page.wait_for_timeout(2500)
    ok = page.get_by_text(re.compile(r"Booking Successful", re.I)).count() > 0
    shot(page, "booked" if ok else "booking-failed")
    return ok


def robot_check_showing(page):
    modal = page.locator("#modal-captcha-confirm")
    try:
        return modal.count() > 0 and modal.is_visible() and \
            page.locator("#modal-captcha-confirm iframe").count() > 0
    except Exception:
        return False


RESULT = {"booked": [], "robot": False, "seen": None}   # for the report
NOTES = {}    # day -> what the report tells HQ about it


def note_booked(day, court, ranges, fresh):
    d = {"date": day.isoformat(), "state": "booked", "fresh": fresh}
    if ranges:
        hm = lambda m: f"{m // 60:02d}:{m % 60:02d}"
        d.update(court=court.split()[-1], start=hm(min(a for a, _ in ranges)), end=hm(max(b for _, b in ranges)))
    NOTES[day] = d


def label_of(day):
    return f"{DAYS[day.weekday()]} {date_text(day)}"


# --------------------------------------------------------------- fast mode ---
# What the CEPS tennis page itself sends (its InnoSoftBooking.js, and its traffic):
#   open dates:  GET  /booking/<booking id>/dates
#   free slots:  GET  /booking/<booking id>/slots/<court id>/<year>/<month>/<day>
#   Book Now:    POST /booking/reserve  bId fId aId tsId tsiId y m d t v
#                (t and v carry the robot-check answer; while CEPS has the robot check
#                switched off for tennis - as now - the page itself sends t="" and v=0)
# CEPS answers Book Now with {"Success": true} when booked, ErrorCode 1 when the spot is
# gone, and ErrorCode 100 when it wants the "Please Verify" robot check.
# Rules: fast mode only runs on the normally loaded, signed-in tennis page; a day counts
# as open only once CEPS's own date list shows it; it never sends a robot-check answer
# and never retries around a robot-check request; anything unexpected -> click-through.
BOOKING_ID = TENNIS_URL.rsplit("/", 1)[1]


class DirectProblem(Exception):
    """Fast mode can't be used for this step - the click-through method takes over."""

    def __init__(self, msg, signed_out=False, slow=False):
        super().__init__(msg)
        self.signed_out = signed_out
        self.slow = slow   # CEPS wants fewer requests


class FastMode:
    def __init__(self):
        self.on = USE_DIRECT_REQUESTS
        self.problems = 0
        self.checks = 0
        self._last = {}

    def problem(self, e):
        if e.signed_out:
            log("  fast mode: got signed out - signing in again")
            return
        self.problems += 1
        log(f"  fast mode problem: {e} - using the click-through method for this step")
        if self.problems >= 3 and self.on:
            self.on = False
            log("Fast mode keeps having problems - using only the click-through method from now on.")

    def every(self, key, seconds):
        """True at most once every `seconds` for this key (keeps the log short)."""
        now = time.time()
        if now - self._last.get(key, 0) >= seconds:
            self._last[key] = now
            return True
        return False


FAST = FastMode()

_PAGE_STATE_JS = """() => ({
    jquery: !!(window.jQuery && window.jQuery.ajax),
    bookingId: (document.getElementById('hdnBookingId') || {}).value || '',
    robotCheck: ((document.getElementById('hdnIsReCaptchaEnabled') || {}).value || '').toLowerCase(),
    path: location.pathname,
})"""

# Read-only: GET some CEPS addresses at once (what the page's own $.get calls ask for) and
# read the answers with the browser's own HTML parser. Nothing here changes anything.
_GET_JS = """async ({urls, what}) => {
    const parse = (html) => {
        const doc = new DOMParser().parseFromString(html, 'text/html');
        const out = {signin: !!doc.querySelector('input[type=password]')};
        if (what === 'dates') {
            out.dates = [...doc.querySelectorAll('[data-date-text]')].map(b => b.getAttribute('data-date-text'));
            return out;
        }
        const cards = [...doc.querySelectorAll('.card')];
        const buttons = [...doc.querySelectorAll('button[id^="btnOpenSlot_"]')];
        out.cards = cards.length;
        out.buttons = buttons.length;
        out.noTimes = !!doc.querySelector('.booking-slot-not-available');
        out.bookedTimes = cards.filter(c => /\\bBooked\\b/.test(c.textContent))
            .map(c => ((c.querySelector('strong') || {}).textContent || '').trim());
        out.open = buttons.filter(b => !b.classList.contains('disabled') && !b.disabled)
            .map(b => ({text: b.getAttribute('data-slot-text'), aId: b.getAttribute('data-apt-id'),
                        tsId: b.getAttribute('data-timeslot-id'),
                        tsiId: b.getAttribute('data-timeslotinstance-id')}));
        return out;
    };
    return await Promise.all(urls.map(async (url) => {
        const t0 = performance.now();
        const stop = new AbortController();
        const timer = setTimeout(() => stop.abort(), 10000);
        try {
            const r = await fetch(url, {credentials: 'same-origin', cache: 'no-store', signal: stop.signal,
                                        headers: {'X-Requested-With': 'XMLHttpRequest'}});
            const html = await r.text();
            return Object.assign({url, status: r.status, finalUrl: r.url,
                                  ms: Math.round(performance.now() - t0)}, parse(html));
        } catch (e) {
            return {url, status: 0, error: String(e), ms: Math.round(performance.now() - t0)};
        } finally {
            clearTimeout(timer);
        }
    }));
}"""

# The request the "Book Now" button sends (InnoSoftBooking.js, reserveSpot), sent with the
# page's own jQuery so it goes out exactly the same way. Real bookings only.
_RESERVE_JS = """async (data) => {
    const t0 = performance.now();
    return await new Promise((done) => {
        jQuery.ajax({url: '/booking/reserve', type: 'POST', data: data, timeout: 15000})
            .done((r, s, x) => {
                let j = r;
                if (typeof r === 'string') { try { j = JSON.parse(r); } catch (e) { j = null; } }
                done({status: x.status, ms: Math.round(performance.now() - t0), json: j,
                      text: typeof r === 'string' ? r.slice(0, 200) : ''});
            })
            .fail((x, s) => done({status: x.status, ms: Math.round(performance.now() - t0), json: null,
                                  text: (s || '') + ' ' + (x.responseText || '').slice(0, 200)}));
    });
}"""


def now_ms():
    return clock().strftime("%H:%M:%S.%f")[:-3]


def fast_ready(page, email, password):
    """The tennis page must be loaded normally (signed in, not in a waiting room) and
    CEPS's robot check must be off for tennis - otherwise fast mode isn't used."""
    st = page.evaluate(_PAGE_STATE_JS) if page.url.startswith(TENNIS_URL) else None
    if not st or not st["jquery"] or st["bookingId"] != BOOKING_ID:
        open_tennis(page, email, password)
        st = page.evaluate(_PAGE_STATE_JS)
        if not st["jquery"] or st["bookingId"] != BOOKING_ID:
            raise DirectProblem("the tennis page doesn't look as expected")
    if st["robotCheck"] != "false":
        FAST.on = False
        log("CEPS has switched on its robot check (reCAPTCHA) for tennis bookings, so fast mode "
            "is off for this run - using the click-through method.")
        raise DirectProblem("robot check is switched on")


def fast_get(page, urls, what):
    res = page.evaluate(_GET_JS, {"urls": urls, "what": what})
    for r in res:
        if r.get("signin") or "/account/signin" in (r.get("finalUrl") or "").lower():
            raise DirectProblem("signed out", signed_out=True)
        if r["status"] != 200:
            raise DirectProblem(f"{r['url']} answered {r['status']} {r.get('error', '')}".strip(),
                                slow=r["status"] in (403, 429))
    return res


def fast_open_dates(page):
    r = fast_get(page, [f"/booking/{BOOKING_ID}/dates"], "dates")[0]
    if not r["dates"]:
        raise DirectProblem("CEPS's date list came back empty")
    return set(r["dates"])


def fast_slots(page, day):
    """Free slots on every court for one day, all asked for at the same time."""
    names = list(COURTS)
    urls = [f"/booking/{BOOKING_ID}/slots/{COURTS[n]}/{day.year}/{day.month}/{day.day}" for n in names]
    res = fast_get(page, urls, "slots")
    for n, r in zip(names, res):
        if not (r["noTimes"] or r["cards"] or r["buttons"]):
            raise DirectProblem(f"the {n} slot list looks different than expected")
    return dict(zip(names, res)), max(r["ms"] for r in res)


def fast_reserve(page, day, court, slot, test_mode):
    """Send the "Book Now" request for one slot.
    Returns "booked", "taken", "robot" (CEPS wants its robot check) or "unclear"."""
    if test_mode:
        raise RuntimeError("test runs never send booking requests")
    guard(day, slot["text"])
    data = {"bId": BOOKING_ID, "fId": COURTS[court], "aId": slot["aId"], "tsId": slot["tsId"],
            "tsiId": slot["tsiId"], "y": str(day.year), "m": str(day.month), "d": str(day.day),
            "t": "", "v": 0}
    sent = now_ms()
    try:
        r = page.evaluate(_RESERVE_JS, data)
    except PWError as e:
        log(f"  booking request for {slot['text']} on {court}: no answer ({str(e).splitlines()[0][:120]})")
        return "unclear"
    j = r.get("json") if isinstance(r.get("json"), dict) else {}
    log(f"  booking request for {slot['text']} on {court}: HTTP {r['status']} in {r['ms']} ms"
        f" (sent {sent}, answer {now_ms()}) -> {json.dumps(j)[:200] if j else repr(r.get('text', ''))[:200]}")
    if r["status"] == 200 and j.get("Success") is True:
        return "booked"
    if j.get("ErrorCode") == 100:
        return "robot"
    if j.get("ErrorCode") == 1:
        return "taken"
    return "unclear"


def fast_recheck(page, day, court, text):
    """After a booking request without a clear answer: did it go through after all?"""
    try:
        courts, _ = fast_slots(page, day)
    except (DirectProblem, PWError):
        return "unclear"
    want = parse_range(text)
    if any(parse_range(t) == want for t in courts[court]["bookedTimes"]):
        log(f"  {text} on {court} now shows as Booked - it went through")
        return "booked"
    return "unclear"


def click_look(page, day, email, password):
    """Test runs only: what the click-through method sees for this day, court by court."""
    open_tennis(page, email, password)
    if not pick_date(page, day):
        return None
    seen = {}
    for name, fac_id in COURTS.items():
        if not pick_court(page, name, fac_id):
            seen[name] = None
            continue
        seen[name] = {
            "booked": already_booked_here(page),
            "open": page.eval_on_selector_all(
                '#divBookingSlots button[id^="btnOpenSlot_"]:not(.disabled)',
                "bs => bs.map(b => b.getAttribute('data-slot-text'))"),
        }
    return seen


TAKEN = set()   # (day, court, slot text) that CEPS said someone else took - never tried twice


def fast_plan(courts, day):
    """From fast_slots' answers: the free slots inside your window per court, as
    (start, end, text) sorted by start - leaving out any already taken - and their ids."""
    lo, hi = window_for(day)
    per_court, slot_info = {}, {}
    for name, r in courts.items():
        slots = []
        for s in r["open"]:
            rng = parse_range(s["text"])
            if rng and rng[0] >= lo and rng[1] <= hi and (day, name, s["text"]) not in TAKEN:
                slots.append((rng[0], rng[1], s["text"]))
                slot_info[(name, s["text"])] = s
        slots.sort(key=lambda x: x[0])
        per_court[name] = slots
    return per_court, slot_info


def look(page, day):
    """Read all courts for one open day. Returns (courts, plan, slot ids, ms); notes what is booked."""
    courts, ms = fast_slots(page, day)
    mine = {n: [r for r in map(parse_range, c["bookedTimes"]) if r] for n, c in courts.items() if c["bookedTimes"]}
    if mine:
        court = next(iter(mine))
        note_booked(day, court, mine[court], fresh=False)
        return courts, "booked", {}, ms
    if day in SCHEDULE.hold:
        if day > clock().date() or clock().hour < 6:   # later today it may simply be over
            NOTES[day] = {"date": day.isoformat(), "state": "gone"}
        return courts, None, {}, ms
    per_court, slot_info = fast_plan(courts, day)
    return courts, best_plan(per_court), slot_info, ms


def log_courts(day, courts, ms):
    log(f"{label_of(day)}: " + "; ".join(
        f"{n} free: {', '.join(s['text'] for s in c['open']) or 'none'}" for n, c in courts.items()) + f"  ({ms} ms)")


def fast_book(page, day, courts, plan, slot_info, ms, email, password):
    """Send the booking requests at once; everything else (even logging) comes after the first one.
    A slot that turns out to be taken: the next best from the same reading at once, then read again."""
    first_read, rereads = (courts, ms), 0
    while plan:
        court, texts, a, b = plan
        got, why = [], None
        for t in texts:
            why = fast_reserve(page, day, court, slot_info[(court, t)], False)
            if why == "unclear":
                why = fast_recheck(page, day, court, t)
            if why != "booked":
                break
            got.append(t)
        if first_read:
            log_courts(day, *first_read)
            first_read = None
        if why == "unclear" and not got:   # one try the old way, for this slot only
            log("  no clear answer - trying the click-through method for this slot")
            try:
                if book_one(page, day, court, t, email, password):
                    got.append(t)
            except Exception as e:
                log(f"  that didn't work either: {type(e).__name__}")
        if got:
            log(f"BOOKED: {court}, {label_of(day)}, {' + '.join(got)}")
            if len(got) < len(texts):
                log("  (only got the first hour - the second one couldn't be booked)")
            note_booked(day, court, [parse_range(t) for t in got], fresh=True)
            RESULT["booked"].append(f"{court} on {label_of(day)}, {fmt(a)}-{fmt(parse_range(got[-1])[1])}")
            AFTER.append(lambda: picture(page, day, court, email, password))
            return True
        if why == "robot":
            RESULT["robot"] = True
            log("  CEPS wants its robot check for this booking - not trying to get around it")
            return False
        if why != "taken":
            return False
        TAKEN.add((day, court, t))
        log(f"  {t} on {court} was taken by someone else - going for the next best")
        per_court, slot_info = fast_plan(courts, day)
        plan = best_plan(per_court)
        if not plan and rereads < 2:
            rereads += 1
            courts, plan, slot_info, ms = look(page, day)
            if plan == "booked":
                return True
    return False


AFTER = []   # pictures and the like: only once all booking is done


def picture(page, day, court, email, password):
    if CI:
        return
    open_tennis(page, email, password)
    if pick_date(page, day) and pick_court(page, court, COURTS[court]):
        shot(page, "booked")


def handle_day(page, day, email, password, test_mode):
    """One look at one day, and book it if something is free. True when the day is done."""
    if not SCHEDULE.is_on(day):
        log(f"{label_of(day)}: off - not booking")
        return True
    if RESULT["robot"]:
        return False
    if FAST.on:
        for go in (1, 2):
            try:
                fast_ready(page, email, password)
                if date_text(day) not in fast_open_dates(page):
                    log(f"{label_of(day)}: not open yet")
                    return False
                if day == NEWEST_DAY:
                    RESULT["seen"] = RESULT["seen"] or now_ms()
                courts, plan, slot_info, ms = look(page, day)
                if plan == "booked" or day in SCHEDULE.hold or not plan or test_mode:
                    log_courts(day, courts, ms)
                    if plan == "booked":
                        log("  there already is a booking - skipping")
                    elif day in SCHEDULE.hold:
                        log("  this day had a booking that no longer shows - leaving the day alone")
                    elif not plan:
                        log("  nothing free in the chosen times")
                    else:
                        court, texts, a, b = plan
                        log(f"  TEST: would book {court}, {fmt(a)}-{fmt(b)}  (not clicked - nothing booked)")
                    if test_mode:
                        compare(page, day, courts, email, password)
                    return plan == "booked" or day in SCHEDULE.hold
                return fast_book(page, day, courts, plan, slot_info, ms, email, password)
            except (DirectProblem, PWError) as e:
                e = as_problem(e)
                log(f"  fast mode: {e}")
                if e.signed_out:
                    open_tennis(page, email, password)
                elif e.slow:
                    time.sleep(SLOW_DOWN_SECONDS)
                elif go == 2 and FAST.on:
                    FAST.problem(e)
    if not SCHEDULE.may_book(day):
        return True
    return handle_day_click(page, day, email, password, test_mode)


def compare(page, day, courts, email, password):
    """Test runs: does the click-through method see the same?"""
    seen = click_look(page, day, email, password)
    fast_seen = {n: {"booked": bool(r["bookedTimes"]), "open": [s["text"] for s in r["open"]]} for n, r in courts.items()}
    log("  TEST check: the click-through method sees " +
        ("exactly the same" if seen == fast_seen else f"something DIFFERENT: {seen}"))


def as_problem(e):
    return e if isinstance(e, DirectProblem) else DirectProblem(f"browser error: {str(e).splitlines()[0][:150]}")


def handle_day_click(page, day, email, password, test_mode):
    """The original click-through method (the backup for fast mode)."""
    open_tennis(page, email, password)
    if not pick_date(page, day):
        return False
    if RESULT["seen"] is None and day == NEWEST_DAY:
        RESULT["seen"] = now_ms()
        log(f"*** {label_of(day)} opened for booking (seen at {now_ms()})")
    status, plan = scan_day(page, day)
    if status == "booked":
        log("  there already is a booking - skipping")
        note_booked(day, "", [], fresh=False)
        return True
    if not plan:
        log("  nothing free in the chosen times")
        return False
    court, texts, a, b = plan
    if test_mode:
        log(f"  TEST: would book {court}, {fmt(a)}-{fmt(b)}  (not clicked - nothing booked)")
        return True
    got = []
    for i, t in enumerate(texts):
        if not book_one(page, day, court, t, email, password, fresh=(i == 0)):
            break
        got.append(t)
    if got:
        log(f"BOOKED: {court}, {label_of(day)}, {' + '.join(got)}")
        note_booked(day, court, [parse_range(t) for t in got], fresh=True)
        RESULT["booked"].append(f"{court} on {label_of(day)}, {fmt(a)}-{fmt(parse_range(got[-1])[1])}")
        return True
    log("  couldn't book it")
    return False


NEWEST_DAY = None


def carry_on(what, *args):
    """Slower steps that may fail (signing in again, clicking): one failure must not end the night."""
    try:
        return what(*args)
    except Exception as e:
        log(f"  {what.__name__} failed ({type(e).__name__}) - carrying on")
        time.sleep(1)
        return None


def watch_pause(midnight):
    return WATCH_EVERY if (clock() - midnight).total_seconds() < WATCH_QUICK_MINUTES * 60 else WATCH_LATER_EVERY


def watch_new_day(page, day, email, password, midnight, others):
    """Watch for the new day, book it the moment its slots show up, keep trying until 12:30am.
    others(): checks the other days; runs once, only when the new day no longer needs every second."""
    label, deadline = label_of(day), midnight + dt.timedelta(minutes=KEEP_TRYING_MINUTES)
    seen_at, ready, misses, looks = None, False, 0, 0
    while clock() < deadline and not RESULT["robot"]:
        if not FAST.on:   # the backup: clicking through the page
            if carry_on(handle_day_click, page, day, email, password, False):
                return True
            seen_at = seen_at or (time.monotonic() if RESULT["seen"] else None)
        else:
            try:
                if not ready:
                    fast_ready(page, email, password)
                    ready = True
                if seen_at is None:
                    FAST.checks += 1
                    if date_text(day) not in fast_open_dates(page):
                        misses = 0
                        if FAST.every("not-open", 60):
                            log(f"{label}: not open yet")
                        time.sleep(watch_pause(midnight))
                        continue
                    seen_at, RESULT["seen"] = time.monotonic(), now_ms()
                courts, plan, slot_info, ms = look(page, day)   # from here only the 3 courts, no dates
                looks += 1
                if plan == "booked":
                    log(f"{label}: there already is a booking")
                    return True
                if plan:
                    done = fast_book(page, day, courts, plan, slot_info, ms, email, password)
                    log(f"*** {label} opened for booking (seen at {RESULT['seen']}, after {FAST.checks} checks; "
                        f"free slots on look {looks})")
                    if done:
                        return True
                elif FAST.every("empty", 30):
                    log_courts(day, courts, ms)
                misses = 0
            except (DirectProblem, PWError) as e:
                e, ready, misses = as_problem(e), False, misses + 1
                log(f"  fast mode: {e}")
                if e.signed_out:
                    carry_on(open_tennis, page, email, password)
                elif e.slow:
                    time.sleep(SLOW_DOWN_SECONDS)
                elif misses < 3:   # a hiccup: the same again beats the slow way
                    ready = True
                    time.sleep(BURST_EVERY * misses)
                else:
                    misses = 0
                    FAST.problem(e)
                    if carry_on(handle_day_click, page, day, email, password, False):
                        return True
                continue
        since = time.monotonic() - seen_at if seen_at else 0
        if seen_at and since >= QUICK_RETRY_SECONDS and others:
            others()
            others, ready = None, False
        time.sleep(watch_pause(midnight) if not seen_at else BURST_EVERY if since < BURST_SECONDS
                   else QUICK_RETRY_EVERY if since < QUICK_RETRY_SECONDS else RETRY_EVERY_SECONDS)
    if seen_at is None:
        log(f"{label} never opened")
    return False


# ------------------------------------------------------------------- main ---
def sleep_until(when):
    wait = (when - clock()).total_seconds()
    if wait > 0:
        time.sleep(wait)


def sign_in_again(page, email, password):
    """A full new sign-in, so CEPS's 20 minutes start now."""
    page.context.clear_cookies()
    for go in (1, 2, 3):
        try:
            login(page, email, password)
            open_tennis(page, email, password)
            return
        except Exception as e:
            log(f"  signing in again, try {go}: {type(e).__name__}")
            if go == 3:
                raise
            time.sleep(3)


def load_times(hq, seconds, which):
    global SCHEDULE
    try:
        SCHEDULE = hq.load(seconds)
        say(f"Times loaded from HQ ({which}).")
        return True
    except ScheduleProblem as e:
        say(f"Couldn't load the times from HQ ({which}): {e}.")
        return False


def night(page, hq, days, midnight, nightly, test_mode, email, password):
    """The whole evening, in order. Returns True when nothing went wrong."""
    global NEWEST_DAY
    NEWEST_DAY = days[0]
    before = nightly and clock() < midnight
    at = lambda t: dt.datetime.combine(midnight.date() - dt.timedelta(days=1), t)
    load_times(hq, 60 if before and clock() < at(SIGN_IN_AT) - dt.timedelta(minutes=2) else REFRESH_SECONDS, "at the start")
    if before:
        if clock() < at(SIGN_IN_AT):
            carry_on(login, page, email, password)   # early, so a wrong password shows up in the log
            sleep_until(at(SIGN_IN_AT))
        sign_in_again(page, email, password)
        if clock() < at(REFRESH_AT) or SCHEDULE is None:
            sleep_until(at(REFRESH_AT))
            load_times(hq, REFRESH_SECONDS, "at 11:59pm")
    if SCHEDULE is None:
        RESULT["problem"] = "The bot couldn't read your times, so it booked nothing."
        return False
    if not before:
        login(page, email, password)

    def the_rest():
        for day in days[1:]:
            carry_on(handle_day, page, day, email, password, test_mode)

    if not nightly:
        for day in days:
            handle_day(page, day, email, password, test_mode)
    elif not SCHEDULE.may_book(days[0]):
        log(f"{label_of(days[0])} is off, so there is nothing to wait for.")
        the_rest()
    else:
        if before:
            sleep_until(at(WATCH_FROM))
        left = [the_rest]
        others = lambda: left.pop()() if left else None
        watch_new_day(page, days[0], email, password, midnight, others)
        others()
    return not RESULT["robot"]


def result_text(days, ok):
    if RESULT.get("problem"):
        return RESULT["problem"]
    if RESULT["booked"]:
        text = "Booked " + " and ".join(RESULT["booked"]) + "."
    elif not ok:
        text = "Nothing booked."
    elif SCHEDULE.may_book(days[0]):
        text = f"Nothing booked. {label_of(days[0])} " + ("had nothing free in your times." if RESULT["seen"] else "wasn't open.")
    else:
        text = f"Nothing booked. {label_of(days[0])} was off."
    return text + (" CEPS asked for its robot check, so the bot stopped." if RESULT["robot"] else "")


def main():
    mode = sys.argv[1].lower() if len(sys.argv) > 1 else ""
    test_mode = mode == "test"
    midnight_mode = mode == "midnight"   # started by the 11pm alarm: wait for midnight
    s = read_settings()
    email, password = s["EMAIL"], s["PASSWORD"]
    now = clock()
    # an evening start means "wait for midnight" - for scheduled runs and the 11pm
    # alarm; a manual "book" run books straight away
    event = os.environ.get("GITHUB_EVENT_NAME", "schedule")
    evening = now.hour >= 12 and not test_mode and (midnight_mode or event == "schedule")
    base_day = now.date() + dt.timedelta(days=1) if evening else now.date()
    midnight = dt.datetime.combine(base_day, dt.time())
    nightly = (not test_mode) and (evening or (now.hour == 0 and now.minute < 30))
    # the night this run belongs to = the date right after midnight
    night_name = base_day.isoformat() if nightly else now.date().isoformat()
    if CI and (midnight_mode or os.environ.get("GITHUB_EVENT_NAME") == "schedule"):
        # GitHub starts several copies each evening (its timing is unreliable);
        # only the first one does the work.
        if (HERE / "reports" / f"{night_name}.md").exists():
            print("Tonight was already handled by an earlier run - nothing to do.")
            return 0
        if nightly and (midnight - now).total_seconds() > 5 * 3600:
            print("Too early to start waiting - a later scheduled run will handle tonight.")
            return 0
    if not test_mode:
        (HERE / "run_info.txt").write_text(f"report={night_name}\n", encoding="utf-8")
    # newest day first (it just opened), then the earlier ones
    days = [base_day + dt.timedelta(days=k) for k in range(DAYS_AHEAD, -1, -1)]
    log("=" * 60)
    say("Test run: looks only, never books." if test_mode else "Booking run.")
    ok, hq = False, None
    try:
        hq = HQ(s.get("HQ_TENNIS"))
        with sync_playwright() as p:
            # visible window on a computer, so you can step in if the site asks for a robot check
            browser = p.chromium.launch(headless=CI)
            try:
                page = browser.new_page(viewport={"width": 480, "height": 900})
                page.set_default_timeout(20_000)
                if test_mode:   # extra safety: a test run can never send a booking request
                    page.route(lambda url: "/booking/reserve" in url.lower(), lambda route, _: route.abort())
                ok = night(page, hq, days, midnight, nightly, test_mode, email, password)
                for job in AFTER:
                    try:
                        job()
                    except Exception:
                        pass
            finally:
                browser.close()
    except Exception as e:   # the details can hold private things: they only go to HQ
        log("ERROR: " + traceback.format_exc()[-3000:].replace(email, "<email>").replace(password, "<password>"))
        ok = False
        RESULT.setdefault("problem", f"Something went wrong{', but it did book ' + ' and '.join(RESULT['booked']) if RESULT['booked'] else ''}: "
                          + ("CEPS sign-in failed." if "Login failed" in str(e) else f"{type(e).__name__}."))
    say("Finished." if ok else "Finished with a problem. The details are in HQ.")
    if test_mode and not CI:
        return 0 if ok else 2
    try:
        if hq is None:
            raise ScheduleProblem("the HQ_TENNIS secret is missing or incomplete")
        # a test shows up under tonight, so it doesn't replace last night; tonight's run replaces it
        shown = (now.date() + dt.timedelta(days=1)).isoformat() if test_mode else night_name
        hq.report()({"night": shown, "ok": ok, "log": "\n".join(LINES), "days": list(NOTES.values()),
                     "result": ("Test: " if test_mode else "") + result_text(days, ok)})
    except ScheduleProblem as e:
        print(f"Couldn't send the report to HQ: {e}.")
        return 3
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
