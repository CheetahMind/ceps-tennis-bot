"""
When the bot may book. The times are set on the Tennis bot page in HQ (private) and are never
written in this public repo.

The bot reads them when it starts and once more at 11:59pm, keeps them in memory, and doesn't
contact HQ again until all booking is done. HQ has the same rules (src/engine/tennis.ts):
change both together.
"""
import datetime as dt
import json
import re
import threading
import time
import urllib.request

TIME = re.compile(r"^(?:([01]\d|2[0-3]):([0-5]\d)|24:00)$")


class ScheduleProblem(Exception):
    """The schedule couldn't be read. The text never holds the key, the address or the times."""


def minutes(text):
    if not isinstance(text, str) or not TIME.match(text):
        raise ScheduleProblem("a time in the schedule doesn't look right")
    return int(text[:2]) * 60 + int(text[3:])


def _hours(x):
    if not isinstance(x, dict) or not isinstance(x.get("on"), bool):
        raise ScheduleProblem("a day in the schedule doesn't look right")
    lo, hi = minutes(x.get("start")), minutes(x.get("end"))
    if x["on"] and hi - lo < 60:
        raise ScheduleProblem("a day in the schedule is shorter than an hour")
    return x["on"], lo, hi


def _date(text):
    try:
        return dt.date.fromisoformat(text)
    except (TypeError, ValueError):
        raise ScheduleProblem("a date in the schedule doesn't look right") from None


class Schedule:
    def __init__(self, answer):
        """answer: what HQ sends. Anything unexpected counts as not loaded: never guess."""
        try:
            s, hold = answer["schedule"], answer["hold"]
            week, dates = s["week"], s["dates"]
        except (TypeError, KeyError):
            raise ScheduleProblem("the schedule doesn't look right") from None
        if not (isinstance(week, list) and len(week) == 7 and isinstance(dates, list) and isinstance(hold, list)):
            raise ScheduleProblem("the schedule doesn't look right")
        self.week = [_hours(x) for x in week]          # 0 = Sunday
        self.dates = []
        for x in dates:
            hours, first, last = _hours(x), _date(x.get("from")), _date(x.get("to"))
            if last < first:
                raise ScheduleProblem("a date in the schedule doesn't look right")
            self.dates.append((first, last, hours))
        self.hold = {_date(d) for d in hold}           # days that already have, or had, a booking

    def hours(self, day):
        """(on, start, end) for this date. Of several changes the shortest wins, then the last one."""
        best = None
        for first, last, hours in self.dates:
            if first <= day <= last and (best is None or last - first <= best[0]):
                best = (last - first, hours)
        return best[1] if best else self.week[(day.weekday() + 1) % 7]

    def is_on(self, day):
        return self.hours(day)[0]

    def may_book(self, day):
        return self.is_on(day) and day not in self.hold

    def window(self, day):
        return self.hours(day)[1:]


class HQ:
    def __init__(self, link):
        """link: "<address>#<key>", made on the Tennis bot page in HQ."""
        self.url, _, self.key = (link or "").strip().partition("#")
        local = re.match(r"^http://127\.0\.0\.1:\d+/", self.url)
        if not (self.url.startswith("https://") or local) or len(self.key) < 40:
            raise ScheduleProblem("the HQ_TENNIS secret is missing or incomplete")

    def _ask(self, body, timeout):
        req = urllib.request.Request(self.url, data=json.dumps(body).encode(), method="POST", headers={
            "Content-Type": "application/json", "x-hq-tennis": self.key, "User-Agent": "tennis-bot"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read(1_000_000))
        except Exception as e:   # only the kind of problem: this text can end up in a public log
            code = getattr(e, "code", None)
            raise ScheduleProblem(f"HQ answered {code}" if code else f"HQ didn't answer ({type(e).__name__})") from None

    def load(self, seconds, tries=3):
        """The schedule, or ScheduleProblem. Never takes longer than `seconds` altogether."""
        end, out = time.monotonic() + seconds, {}

        def work():
            for i in range(tries):
                left = end - time.monotonic()
                if left < 0.5:
                    return
                try:
                    out["ok"] = Schedule(self._ask({"do": "schedule"}, min(left, seconds / 2)))
                    return
                except ScheduleProblem as e:
                    out["problem"] = e
                    time.sleep(min(1 + i, max(0, end - time.monotonic())))

        t = threading.Thread(target=work, daemon=True)
        t.start()
        t.join(seconds)
        if "ok" in out:
            return out["ok"]
        raise out.get("problem") or ScheduleProblem("HQ took too long to answer")

    def ask(self, body, waits=(2, 5)):
        for wait in (*waits, None):
            try:
                return self._ask(body, 15)
            except ScheduleProblem:
                if wait is None:
                    raise
                time.sleep(wait)

    def report(self, waits=(2, 5, 15, 30, 60)):
        """Returns a function that sends the night's result, trying again for about two minutes."""
        def send(body):
            for wait in (*waits, None):
                try:
                    return self._ask({"do": "report", **body}, 20)   # a body with its own "do" keeps it
                except ScheduleProblem:
                    if wait is None:
                        raise
                    time.sleep(wait)
        return send
