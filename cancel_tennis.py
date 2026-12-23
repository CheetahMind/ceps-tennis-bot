"""
Cancels tennis bookings that were cancelled in HQ (Tennis page), or just looks which ones CEPS has.
HQ starts it. It asks HQ what to do, because this repo is public: nothing about it is written here.

It only cancels an hour that is on the tennis page of CEPS, on that date, at that time, booked by
this account. It never books, and it stays away while the nightly bot needs CEPS (HQ has the same
hours in src/engine/tennis.ts).
"""
import datetime as dt
import os
import re
import sys
import time
import traceback

from playwright.sync_api import sync_playwright

import book_tennis as bot
from schedule import HQ, ScheduleProblem

LAST_START = 23 * 60 + 50   # no new visit to CEPS from 11:50pm...
LAST_CANCEL = 23 * 60 + 55  # ...and nothing at all from 11:55pm: the nightly bot signs in at 11:58:30
SAFE_AGAIN = 35             # 12:35am. HQ says so earlier when the nightly bot has finished
NOBODY = "00000000-0000-0000-0000-000000000000"
ID = re.compile(r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$", re.I)

# Read-only: every hour on some courts, with the id CEPS uses to cancel it when it is ours.
_MINE_JS = """async (urls) => await Promise.all(urls.map(async (url) => {
    const stop = new AbortController(), timer = setTimeout(() => stop.abort(), 10000);
    try {
        const r = await fetch(url, {credentials: 'same-origin', cache: 'no-store', signal: stop.signal,
                                    headers: {'X-Requested-With': 'XMLHttpRequest'}});
        const doc = new DOMParser().parseFromString(await r.text(), 'text/html');
        return {status: r.status, signin: !!doc.querySelector('input[type=password]') || /account.signin/i.test(r.url),
                none: !!doc.querySelector('.booking-slot-not-available'),
                cards: [...doc.querySelectorAll('.card')].map(c => ({
                    id: c.getAttribute('data-participant-id') || (c.querySelector('[data-participant-id]') || c).getAttribute('data-participant-id') || '',
                    time: ((c.querySelector('strong') || {}).textContent || '').trim(),
                    booked: /\\bBooked\\b/.test(c.textContent)}))};
    } catch (e) { return {status: 0}; } finally { clearTimeout(timer); }
}))"""

# The request behind "Yes, Cancel" (InnoSoftBooking.js, CancelBooking), sent with the page's own jQuery.
_CANCEL_JS = """async (id) => await new Promise((done) => {
    jQuery.ajax({url: '/booking/delete/' + id, type: 'POST', timeout: 15000})
        .done((r, s, x) => done({status: x.status, ok: r === true || r === 'true', robot: !!(r && r.ErrorCode === 100)}))
        .fail((x) => done({status: x.status, ok: false, robot: false}));
})"""


SENT = []   # cancel requests that went out


class Stop(Exception):
    """Can't go on. The text is for the user."""


def minute():
    now = bot.clock()
    return now.hour * 60 + now.minute


def hhmm(mins):
    return f"{mins // 60:02d}:{mins % 60:02d}"


def mine(page, days):
    """{(date, court number, start): (end, id)} for every hour this account has on those days."""
    asked = [(d, n) for d in days for n in bot.COURTS]
    for go in (1, 2):
        res = page.evaluate(_MINE_JS, [f"/booking/{bot.BOOKING_ID}/slots/{bot.COURTS[n]}/{d.year}/{d.month}/{d.day}" for d, n in asked])
        if any(r.get("signin") for r in res):
            raise Stop("CEPS signed the bot out.")
        if all(r["status"] == 200 and (r["cards"] or r["none"]) for r in res):
            break
        if go == 2:
            raise Stop("CEPS didn't show the courts.")
        time.sleep(2)
    out = {}
    for (d, n), r in zip(asked, res):
        for c in r["cards"]:
            ours = bool(ID.match(c["id"])) and c["id"] != NOBODY
            if not ours and not c["booked"]:
                continue
            hours = bot.parse_range(c["time"])
            if not hours:
                raise Stop("CEPS's page looks different than expected.")
            out[(d, n.split()[-1], hours[0])] = (hours[1] or 24 * 60, c["id"] if ours else "")
    return out


def cancel(page, ask, have, days):
    """Cancels one request. Returns (ok, what to tell the user, what CEPS has now)."""
    d, lo, hi, court = ask["date"], ask["start"], ask["end"], ask["court"]

    def wanted(have):
        return {k: v for k, v in have.items() if k[0] == d and k[2] >= lo and v[0] <= hi}
    if d not in days:
        return False, "CEPS doesn't show that day.", have
    todo = wanted(have)
    if not todo:
        return True, "It was already off CEPS.", have
    if len({k[1] for k in todo}) > 1 or (court and {k[1] for k in todo} != {court}):
        return False, "It is on another court on CEPS than HQ showed. Look at it again first.", have
    if not all(who for _, who in todo.values()):      # never guess
        return False, "CEPS's page looks different than expected.", have
    total = len(todo)
    for go in (1, 2):
        for key, (_, who) in sorted(todo.items(), key=lambda x: x[0][2]):
            if LAST_CANCEL <= minute() or minute() < SAFE_AGAIN and not ask["clear"]:
                return False, "It got too close to midnight, when the booking bot needs CEPS.", mine(page, days) if SENT else have
            SENT.append(who)
            r = page.evaluate(_CANCEL_JS, who)
            bot.log(f"  cancel {key[0]} court {key[1]} {hhmm(key[2])}: CEPS answered {r['status']} {'yes' if r['ok'] else 'no'}")
            if r["robot"]:
                raise Stop("CEPS asked for its robot check.")
        time.sleep(1)
        have = mine(page, days)      # only CEPS's own list counts, not its answer
        todo = wanted(have)
        if not todo:
            return True, "", have
    left = " and ".join(bot.fmt(k[2]) for k in sorted(todo, key=lambda k: k[2]))
    return False, ("CEPS didn't cancel it." if len(todo) == total else f"CEPS cancelled only part of it. Still booked: {left}."), have


def read_asks(answer):
    out = []
    for a in answer["asks"]:
        court = re.search(r"\d+$", a.get("court") or "")
        out.append({"id": str(a["id"]), "check": a["kind"] == "check", "clear": answer.get("clear") is True, "court": court.group() if court else None,
                    **({} if a["kind"] == "check" else {"date": dt.date.fromisoformat(a["date"]), "start": bot_minutes(a["start"]), "end": bot_minutes(a["end"])})})
    return out


def bot_minutes(text):
    if not re.match(r"^\d\d:\d\d$", text):
        raise ValueError("time")
    return int(text[:2]) * 60 + int(text[3:])


def work(asks, email, password, results):
    """Does all requests in one visit. Returns the days it looked at and what CEPS has on them."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=bot.CI)
        try:
            page = browser.new_page(viewport={"width": 480, "height": 900})
            page.set_default_timeout(20_000)
            page.route(lambda url: "/booking/reserve" in url.lower(), lambda route, _: route.abort())      # it never books
            if all(a["check"] for a in asks):
                page.route(lambda url: "/booking/delete" in url.lower(), lambda route, _: route.abort())   # nor cancels when it only looks
            try:
                bot.login(page, email, password)
                bot.open_tennis(page, email, password)
            except Exception:
                raise Stop("The bot couldn't sign in to CEPS.") from None
            state = page.evaluate(bot._PAGE_STATE_JS)
            if not state["jquery"] or state["bookingId"] != bot.BOOKING_ID:
                raise Stop("CEPS's page looks different than expected.")
            if state["robotCheck"] != "false" and not all(a["check"] for a in asks):
                raise Stop("CEPS asked for its robot check.")
            today = bot.clock().date()
            shown = bot.fast_open_dates(page)
            days = [d for d in (today + dt.timedelta(days=i) for i in range(bot.DAYS_AHEAD + 1)) if bot.date_text(d) in shown]
            have = mine(page, days)
            bot.log(f"CEPS has {len(have)} hour(s): " + ", ".join(f"{d} court {c} {hhmm(s)}" for d, c, s in sorted(have)))
            for a in asks:
                if a["check"]:
                    results[a["id"]] = (True, "")
                    continue
                ok, note, have = cancel(page, a, have, days)
                results[a["id"]] = (ok, note)
            return days, have
        finally:
            browser.close()


def main():
    s = bot.read_settings()
    email, password = s["EMAIL"], s["PASSWORD"]
    try:
        hq = HQ(s.get("HQ_TENNIS"))
        answer = hq.ask({"do": "asks"})
        asks = read_asks(answer)
    except (ScheduleProblem, KeyError, TypeError, ValueError) as e:
        bot.say(f"Couldn't read the requests from HQ ({type(e).__name__}).")
        return 3
    if not asks:
        bot.say("Nothing to do.")
        return 0
    results, days, have, problem = {}, [], {}, ""
    try:
        if LAST_START <= minute() or minute() < SAFE_AGAIN and not asks[0]["clear"]:
            raise Stop("It got too close to midnight, when the booking bot needs CEPS.")
        days, have = work(asks, email, password, results)
    except Stop as e:
        problem = str(e)
    except Exception:   # the details can hold private things: they only go to HQ
        bot.log("ERROR: " + traceback.format_exc()[-3000:].replace(email, "<email>").replace(password, "<password>"))
        problem = "Something went wrong on CEPS."
    if problem and SENT:
        problem += " Check CEPS to see what is still booked."
    for a in asks:
        results.setdefault(a["id"], (False, problem))
    ok = all(r[0] for r in results.values())
    body = {"do": "asked", "results": [{"id": i, "ok": r[0], "note": r[1]} for i, r in results.items()], "log": "\n".join(bot.LINES),
            # only when it saw everything: HQ takes this as the truth
            "days": [{"date": d.isoformat(), "hours": [{"court": c, "start": hhmm(st), "end": hhmm(end)} for (dd, c, st), (end, _) in sorted(have.items()) if dd == d]} for d in days]}
    try:
        hq.report()(body)
    except ScheduleProblem as e:
        bot.say(f"Couldn't tell HQ: {e}.")
        return 3
    bot.say("Finished." if ok else "Finished with a problem. The details are in HQ.")
    return 0   # HQ has told him already


if __name__ == "__main__":
    sys.exit(main())
