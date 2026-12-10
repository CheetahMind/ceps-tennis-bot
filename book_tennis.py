"""
CEPS Louis-J.-Robichaud tennis auto-booker  (v2)

Runs every night (GitHub Actions in the cloud, or the laptop's scheduled task). It:
  1. signs in with the email/password in settings.txt (only this file knows them)
  2. from just before midnight, watches only the new day (every ~2 seconds) until it
     opens and logs the exact time it appeared
  3. checks every open day (newest first) on Tennis 1, 2 and 3, skipping days
     you already have a booking on
  4. books the earliest 2-hour block (two back-to-back slots, same court) inside
     your window, or 1 hour if no 2-hour block is free
       Mon-Fri: 5pm-8pm   Sat/Sun: 10am-8pm
  5. keeps watching/retrying the newest day for 30 minutes if nothing is free yet
  6. writes what happened to booking_log.txt (+ screenshots folder)

If the site ever shows its "Please Verify" robot-check box, the script does NOT
try to get past it: it beeps, leaves the window open for 10 minutes so you can
tick it yourself, and logs what happened.

2_test_run.bat: signs in and finds a free slot, but never clicks "Book Now"
(on CEPS that button books instantly). Nothing gets booked.
"""
import re
import sys
import time
import datetime as dt
import traceback
from pathlib import Path

from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

# ----------------------------------------------------------------------------
# Settings you might want to change
# ----------------------------------------------------------------------------
DAYS_AHEAD = 2                  # the site opens bookings 2 days after today
RELEASE_TIME = dt.time(0, 0)    # start watching at midnight; books the moment the new day appears
KEEP_TRYING_MINUTES = 30        # keep watching/retrying this long after midnight
RETRY_EVERY_SECONDS = 15
WATCH_EVERY_SECONDS = 0.5       # until the new day appears, re-check only that day (pause between checks)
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
WANT_TWO_HOURS = True   # book 2 back-to-back slots on the same court when possible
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
    return "ok", best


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


def handle_day(page, day, email, password, test_mode):
    """Returns True when this day is done (booked now, or already had a booking)."""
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
        try:
            login(page, email, password)
            if nightly and dt.datetime.now() < release:
                wait = (release - dt.datetime.now()).total_seconds() + 3
                log(f"Waiting {int(wait)}s until just before midnight...")
                time.sleep(max(0, wait))
                login(page, email, password)

            deadline = time.time() + (KEEP_TRYING_MINUTES * 60 if nightly else 0)
            done = set()
            attempt = 0
            while True:
                attempt += 1
                log(f"--- pass {attempt}")
                for day in days:
                    if day in done:
                        continue
                    # until the new day appears, watch only that day (fast) and skip
                    # the older days, so no time is lost when it opens
                    if NEWEST_SEEN is False and day != days[0]:
                        continue
                    if handle_day(page, day, email, password, test_mode):
                        done.add(day)
                # keep retrying only for the newly opened day
                if days[0] in done or time.time() >= deadline:
                    if NEWEST_SEEN is False:   # new day never appeared: still try the older days once
                        log("New day never appeared - checking the other days once.")
                        for day in days[1:]:
                            handle_day(page, day, email, password, test_mode)
                    break
                time.sleep(WATCH_EVERY_SECONDS if NEWEST_SEEN is False else RETRY_EVERY_SECONDS)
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
