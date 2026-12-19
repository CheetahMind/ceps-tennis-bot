"""
CEPS Louis-J.-Robichaud tennis auto-booker  (v3 - fast mode)

Runs every night (GitHub Actions in the cloud, or the laptop's scheduled task). It:
  1. signs in with the email/password in settings.txt (only this file knows them)
  2. from just before midnight, watches only the new day (about twice a second in
     fast mode) until it opens and logs the exact time it appeared
  3. checks every open day (newest first) on Tennis 1, 2 and 3, skipping days
     you already have a booking on
  4. books the earliest 2-hour block (two back-to-back slots, same court) inside
     your window, or 1 hour if no 2-hour block is free
       Mon-Fri: 5pm-8pm   Sat/Sun: 10am-8pm
  5. keeps watching/retrying the newest day for 30 minutes if nothing is free yet
  6. writes what happened to booking_log.txt (+ screenshots folder)

Fast mode (on by default, see USE_DIRECT_REQUESTS): instead of clicking through the
page, the bot sends the same requests the CEPS tennis page sends by itself - "which
dates are open", "which slots are free on this court" and the "Book Now" request -
from the signed-in tennis page, with the page's own tools, so CEPS gets exactly what a
click would send. No page reloads, all three courts are read at once, and a booking is
one request, so it books within about a second of the new day appearing. If anything
looks different from what is expected, the old click-through method takes over.

If the site ever shows its "Please Verify" robot-check box, the script does NOT
try to get past it: it beeps, leaves the window open for 10 minutes so you can
tick it yourself, and logs what happened. (In fast mode, if CEPS answers that it
wants the robot check, the bot switches to the click-through method so that box
shows up for you - it never tries to skip it.)

2_test_run.bat: signs in and finds a free slot, but never clicks "Book Now"
(on CEPS that button books instantly) and never sends a booking request.
Nothing gets booked.
"""
import json
import os
import re
import sys
import time
import datetime as dt
import traceback
from pathlib import Path

from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout, Error as PWError

# ----------------------------------------------------------------------------
# Settings you might want to change
# ----------------------------------------------------------------------------
DAYS_AHEAD = 2                  # the site opens bookings 2 days after today
RELEASE_TIME = dt.time(0, 0)    # start watching at midnight; books the moment the new day appears
KEEP_TRYING_MINUTES = 30        # keep watching/retrying this long after midnight
RETRY_EVERY_SECONDS = 15
WATCH_EVERY_SECONDS = 0.5       # until the new day appears, re-check only that day (pause between checks)
QUICK_RETRY_SECONDS = 60        # fast mode: for the first minute after the new day appears, if it isn't
QUICK_RETRY_EVERY = 1           # booked yet, re-check only that day every second (not every 15 s)
HUMAN_WAIT_MINUTES = 10         # how long to wait for you if a robot check shows up
# Allowed playing window for each day (a slot must start and end inside it)
WINDOWS = {
    "Monday":    ("17:00", "20:00"),
    "Tuesday":   ("17:00", "20:00"),
    "Wednesday": ("17:00", "20:00"),
    "Thursday":  ("17:00", "20:00"),
    "Friday":    ("17:00", "20:00"),
    "Saturday":  ("10:00", "20:00"),
    "Sunday":    ("10:00", "20:00"),
}
# Temporary hours: every playing day from the first date to the last (both included) uses
# these instead of WINDOWS; after that the normal hours come back by themselves
SPECIAL_WINDOWS = [
    (dt.date(2026, 12, 19), dt.date(2027, 1, 3), ("08:00", "20:00")),
]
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
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
TIME_RANGE = re.compile(r"(\d{1,2}):(\d{2})\s*(AM|PM)?\s*-\s*(\d{1,2}):(\d{2})\s*(AM|PM)", re.I)


# ---------------------------------------------------------------- helpers ---
def log(msg):
    line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
    print(line, flush=True)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def beep():
    try:
        import winsound
        for _ in range(3):
            winsound.Beep(1000, 400)
            time.sleep(0.2)
    except Exception:
        print("\a", flush=True)


def read_settings():
    import os
    if os.environ.get("CEPS_EMAIL") and os.environ.get("CEPS_PASSWORD"):
        return {"EMAIL": os.environ["CEPS_EMAIL"], "PASSWORD": os.environ["CEPS_PASSWORD"]}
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


def window_for(day):
    lo, hi = WINDOWS[DAYS[day.weekday()]]
    for first, last, hours in SPECIAL_WINDOWS:
        if first <= day <= last:
            lo, hi = hours
    f = lambda s: int(s[:2]) * 60 + int(s[3:])
    return f(lo), f(hi)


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


def upcoming_count(page):
    page.goto(BASE + "/booking", wait_until="domcontentloaded")
    settle(page, 800)
    m = re.search(r"Upcoming\s*\((\d+)\)", page.inner_text("body"))
    return int(m.group(1)) if m else None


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


NEWEST_DAY = None
NEWEST_SEEN = None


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

    def __init__(self, msg, signed_out=False):
        super().__init__(msg)
        self.signed_out = signed_out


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
    return dt.datetime.now().strftime("%H:%M:%S.%f")[:-3]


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
            raise DirectProblem(f"{r['url']} answered {r['status']} {r.get('error', '')}".strip())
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
    data = {"bId": BOOKING_ID, "fId": COURTS[court], "aId": slot["aId"], "tsId": slot["tsId"],
            "tsiId": slot["tsiId"], "y": str(day.year), "m": str(day.month), "d": str(day.day),
            "t": "", "v": 0}
    try:
        r = page.evaluate(_RESERVE_JS, data)
    except PWError as e:
        log(f"  booking request for {slot['text']} on {court}: no answer ({str(e).splitlines()[0][:120]})")
        return "unclear"
    j = r.get("json") if isinstance(r.get("json"), dict) else {}
    log(f"  booking request for {slot['text']} on {court}: HTTP {r['status']} in {r['ms']} ms"
        f" (answer at {now_ms()}) -> {json.dumps(j)[:200] if j else repr(r.get('text', ''))[:200]}")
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


def handle_day(page, day, email, password, test_mode, quiet=False):
    """Returns True when this day is done (booked now, or already had a booking)."""
    if FAST.on:
        try:
            return handle_day_fast(page, day, email, password, test_mode, quiet)
        except DirectProblem as e:
            FAST.problem(e)
        except PWError as e:   # e.g. the page was busy reloading
            FAST.problem(DirectProblem(f"browser error: {str(e).splitlines()[0][:150]}"))
    return handle_day_click(page, day, email, password, test_mode)


def handle_day_fast(page, day, email, password, test_mode, quiet=False):
    """quiet=True: a quick re-check just after the new day appeared - logs only when
    something is free (or every 10 seconds), so the log stays short."""
    global NEWEST_SEEN
    label = f"{DAYS[day.weekday()]} {date_text(day)}"
    fast_ready(page, email, password)
    open_dates = fast_open_dates(page)
    FAST.checks += 1
    if date_text(day) not in open_dates:
        # while watching for the new day this runs about twice a second - log it now and then
        if NEWEST_SEEN is not False or FAST.every("not-open", 10):
            log(f"{label}: not open yet")
        return False
    if NEWEST_SEEN is False and day == NEWEST_DAY:
        NEWEST_SEEN = True
        log(f"*** {label} opened for booking (seen at {now_ms()}, after {FAST.checks} quick checks)")
    lo, hi = window_for(day)
    courts, ms = fast_slots(page, day)
    if any(r["bookedTimes"] for r in courts.values()):
        log(f"{label} (window {fmt(lo)}-{fmt(hi)}):")
        log(f"  you already have a booking on {label} - skipping")
        return True
    per_court, slot_info = fast_plan(courts, day)
    plan = best_plan(per_court)
    if quiet and not plan and not FAST.every("quiet", 10):
        return False
    log(f"{label} (window {fmt(lo)}-{fmt(hi)}):")
    for name, r in courts.items():
        every = [s["text"] for s in r["open"]]
        log(f"  {name}: {len(per_court[name])} free slot(s) in your window"
            f" | free all day: {', '.join(every) if every else 'none'}")
    log(f"  (fast mode: all {len(courts)} courts read at once in {ms} ms)")

    if test_mode:   # compare with what the click-through method sees, then stop
        if plan:
            court, texts, a, b = plan
            log(f"  TEST: would book {court}, {label}, {fmt(a)}-{fmt(b)}  (not clicked - nothing booked)")
            for t in texts:
                s = slot_info[(court, t)]
                log(f"  TEST: booking request it would send for {t}: POST /booking/reserve "
                    f"bId={BOOKING_ID} fId={COURTS[court]} aId={s['aId']} tsId={s['tsId']} "
                    f"tsiId={s['tsiId']} y={day.year} m={day.month} d={day.day} t= v=0  (NOT sent)")
        else:
            log(f"  nothing free in your window")
        t0 = time.time()
        seen = click_look(page, day, email, password)
        secs = time.time() - t0
        fast_seen = {n: {"booked": bool(r["bookedTimes"]), "open": [s["text"] for s in r["open"]]}
                     for n, r in courts.items()}
        if seen == fast_seen:
            log(f"  TEST check: the click-through method sees exactly the same on all courts "
                f"(it needed {secs:.1f}s to look, fast mode {ms / 1000:.1f}s)")
        else:
            log(f"  TEST check: DIFFERENT - click-through sees {seen}, fast mode sees {fast_seen}")
        return plan is not None

    if not plan:
        log(f"  nothing free in your window")
        return False
    for round_no in range(3):   # someone took it first: look again at once, go for the next best
        if round_no:
            courts, ms = fast_slots(page, day)
            if any(r["bookedTimes"] for r in courts.values()):
                log(f"  you have a booking on {label} now - stopping")
                return True
            per_court, slot_info = fast_plan(courts, day)
            plan = best_plan(per_court)
            if not plan:
                log(f"  looked again ({ms} ms): nothing else free in your window")
                break
            log(f"  looked again ({ms} ms): next best is {plan[0]}, {fmt(plan[2])}-{fmt(plan[3])}")
        court, texts, a, b = plan
        desc = f"{court}, {label}, {fmt(a)}-{fmt(b)}"
        got, taken = [], False
        for i, t in enumerate(texts):
            result = fast_reserve(page, day, court, slot_info[(court, t)], test_mode)
            if result == "unclear":
                result = fast_recheck(page, day, court, t)
            if result == "booked":
                got.append(t)
                continue
            if result == "taken":
                log(f"  {t} on {court} was taken meanwhile")
                TAKEN.add((day, court, t))
                taken = True
                break
            if result == "robot":
                log("  CEPS wants its robot check (\"Please Verify\") for this booking - not trying to get "
                    "around it; switching to the click-through method so the box shows up for you")
            else:
                log("  no clear answer - trying the click-through method for this slot")
            for t2 in texts[i:]:   # click-through takes over for this slot and the rest
                try:
                    ok = book_one(page, day, court, t2, email, password)
                except Exception as e:   # keep going, so what did get booked is still reported
                    log(f"  click-through booking of {t2} failed: {str(e).splitlines()[0][:150]}")
                    ok = False
                if ok:
                    got.append(t2)
                else:
                    break
            break
        if got:
            log(f"BOOKED: {court}, {label}, {' + '.join(got)}")
            if len(got) < len(texts):
                log("  (only got the first hour - the second one couldn't be booked)")
            try:   # a picture of the page showing the booking, like the click-through method takes
                open_tennis(page, email, password)
                if pick_date(page, day) and pick_court(page, court, COURTS[court]):
                    shot(page, "booked")
            except Exception:
                pass
            return True
        if not taken:   # robot check or no clear answer: the click-through method already had its go
            break
    log(f"  couldn't book {desc} - see screenshots")
    return False


def handle_day_click(page, day, email, password, test_mode):
    """The original click-through method (and the backup for fast mode)."""
    label = f"{DAYS[day.weekday()]} {date_text(day)}"
    open_tennis(page, email, password)
    if not pick_date(page, day):
        log(f"{label}: not open yet")
        return False
    global NEWEST_SEEN
    if NEWEST_SEEN is False and day == NEWEST_DAY:
        NEWEST_SEEN = True
        log(f"*** {label} opened for booking (seen at {dt.datetime.now():%H:%M:%S})")
    lo, hi = window_for(day)
    log(f"{label} (window {fmt(lo)}-{fmt(hi)}):")
    status, plan = scan_day(page, day)
    if status == "booked":
        log(f"  you already have a booking on {label} - skipping")
        return True
    if not plan:
        log(f"  nothing free in your window")
        return False
    court, texts, a, b = plan
    desc = f"{court}, {label}, {fmt(a)}-{fmt(b)}"
    if test_mode:
        log(f"  TEST: would book {desc}  (not clicked - nothing booked)")
        return True
    got = []
    for i, t in enumerate(texts):
        if book_one(page, day, court, t, email, password, fresh=(i == 0)):
            got.append(t)
        else:
            break
    if got:
        log(f"BOOKED: {court}, {label}, {' + '.join(got)}")
        if len(got) < len(texts):
            log("  (only got the first hour - the second one couldn't be booked)")
        return True
    log(f"  couldn't book {desc} - see screenshots")
    return False


def watch_and_book(page, days, email, password, test_mode, deadline):
    """The passes: watch for the new day (days[0]), book it, keep retrying until it is
    done or the deadline passes; the older days are tried along the way."""
    done = set()
    attempt = 0
    seen_at = None   # when the new day was first seen

    def quick():   # fast mode, just after the new day appeared, while it isn't booked yet
        return (FAST.on and seen_at is not None and days[0] not in done
                and time.time() - seen_at < QUICK_RETRY_SECONDS)

    while True:
        attempt += 1
        # fast mode checks about twice a second while waiting for the new day (and every
        # second just after it appears): only log a pass line every 10 seconds then
        if not (FAST.on and (NEWEST_SEEN is False or quick())) or FAST.every("pass", 10):
            log(f"--- pass {attempt}")
        for day in days:
            if day in done:
                continue
            # until the new day appears - and while re-checking it quickly just after -
            # watch only that day and skip the older days, so no time is lost
            if (NEWEST_SEEN is False or quick()) and day != days[0]:
                continue
            if handle_day(page, day, email, password, test_mode, quiet=quick()):
                done.add(day)
            if NEWEST_SEEN is True and seen_at is None:
                seen_at = time.time()
        # keep retrying only for the newly opened day
        if days[0] in done or time.time() >= deadline:
            if NEWEST_SEEN is False:   # new day never appeared: still try the older days once
                log("New day never appeared - checking the other days once.")
                for day in days[1:]:
                    handle_day(page, day, email, password, test_mode)
            break
        time.sleep(WATCH_EVERY_SECONDS if NEWEST_SEEN is False
                   else QUICK_RETRY_EVERY if quick() else RETRY_EVERY_SECONDS)


# ------------------------------------------------------------------- main ---
def main():
    mode = sys.argv[1].lower() if len(sys.argv) > 1 else ""
    test_mode = mode == "test"
    midnight_mode = mode == "midnight"   # started by the 11pm alarm: wait for midnight
    s = read_settings()
    email, password = s["EMAIL"], s["PASSWORD"]

    import os
    now = dt.datetime.now()
    # an evening start means "wait for midnight" - for scheduled runs and the 11pm
    # alarm; a manual "book" run books straight away
    evening = now.hour >= 12 and (midnight_mode or
                                  os.environ.get("GITHUB_EVENT_NAME", "schedule") == "schedule")
    base_day = now.date() + dt.timedelta(days=1) if evening else now.date()
    release = dt.datetime.combine(base_day, RELEASE_TIME) - dt.timedelta(seconds=30)
    nightly = (not test_mode) and (evening or (now.hour == 0 and now.minute < 30))
    # the night this run belongs to = the date right after midnight
    report_name = None if test_mode else (base_day.isoformat() if nightly else now.date().isoformat())
    scheduled = os.environ.get("CI") and (midnight_mode or os.environ.get("GITHUB_EVENT_NAME") == "schedule")
    if scheduled:
        # GitHub starts several copies each evening (its timing is unreliable);
        # only the first one does the work.
        if (HERE / "reports" / f"{report_name}.md").exists():
            print(f"Tonight ({report_name}) was already handled by an earlier run - nothing to do.")
            return 0
        if nightly and (release - now).total_seconds() > 5 * 3600:
            print("Too early to start waiting - a later scheduled run will handle tonight.")
            return 0
    (HERE / "run_info.txt").write_text(
        f"type={'nightly' if nightly else ('test' if test_mode else 'daytime')}\n"
        f"report={report_name or ''}\nstarted={now:%Y-%m-%d %H:%M:%S}\n", encoding="utf-8")
    # newest day first (it just opened), then the earlier ones
    days = [base_day + dt.timedelta(days=k) for k in range(DAYS_AHEAD, -1, -1)]
    global NEWEST_DAY, NEWEST_SEEN
    NEWEST_DAY, NEWEST_SEEN = days[0], (False if nightly else None)

    log("=" * 60)
    log(f"{'TEST RUN (will not book)' if test_mode else 'Booking run'}: checking "
        + ", ".join(date_text(d) for d in days))

    with sync_playwright() as p:
        # visible window, so you can step in if the site ever asks for a robot check
        import os
        browser = p.chromium.launch(headless=bool(os.environ.get("CI")))
        page = browser.new_page(viewport={"width": 480, "height": 900})
        page.set_default_timeout(20_000)
        if test_mode:   # extra safety: a test run can never send a booking request
            def never_book(route, request):
                log("TEST GUARD: stopped a booking request before it left - test runs never book")
                route.abort()
            page.route(lambda url: "/booking/reserve" in url.lower(), never_book)
        log("Fast mode: " + ("on (sends the tennis page's own requests; click-through is the backup)"
                             if FAST.on else "off (click-through method only)"))
        try:
            login(page, email, password)
            if nightly and dt.datetime.now() < release:
                wait = (release - dt.datetime.now()).total_seconds() + 3
                log(f"Waiting {int(wait)}s until just before midnight...")
                time.sleep(max(0, wait))
                login(page, email, password)

            deadline = time.time() + (KEEP_TRYING_MINUTES * 60 if nightly else 0)
            watch_and_book(page, days, email, password, test_mode, deadline)
            log("Finished.")
            return 0
        except Exception as e:
            log(f"ERROR: {e}")
            shot(page, "error")
            return 2
        finally:
            browser.close()


if __name__ == "__main__":
    sys.exit(main())
