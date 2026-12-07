"""
Turns booking_log.txt from one run into a readable review report.

Writes:
  reports/<night>.md   (nightly runs: the date right after midnight, e.g. 2026-12-08.md)
  reports/LATEST.md    (always the most recent run)
and prints the same report, which GitHub shows on the run's summary page.
"""
import os
import re
import datetime as dt
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOG = HERE / "booking_log.txt"
INFO = HERE / "run_info.txt"
OUT = HERE / "reports"

LINE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})  (.*)$")


def parse_time(s):
    return dt.datetime.strptime(s, "%Y-%m-%d %H:%M:%S")


def main():
    if not LOG.exists() or not INFO.exists():
        return  # this run did nothing (a duplicate run that skipped)
    info = dict(l.split("=", 1) for l in INFO.read_text().splitlines() if "=" in l)
    run_type = info.get("type", "?")
    lines = []
    for raw in LOG.read_text(encoding="utf-8").splitlines():
        m = LINE.match(raw)
        if m:
            lines.append((parse_time(m.group(1)), m.group(2)))
    if not lines:
        return

    start = lines[0][0]
    end = lines[-1][0]
    text = [t for _, t in lines]
    signed_in = any(t.startswith("Signed in") or t.startswith("Already signed in") for t in text)
    login_failed = any("Login failed" in t for t in text)
    errors = [f"{w:%H:%M:%S} {t}" for w, t in lines if t.startswith("ERROR")]
    robot = any("robot check" in t for t in text)
    opened = next((f"{w:%H:%M:%S}" for w, t in lines if t.startswith("***")), None)
    not_open_count = sum(1 for t in text if t.endswith("not open yet"))
    booked = [f"{w:%H:%M:%S} {t[len('BOOKED: '):]}" for w, t in lines if t.startswith("BOOKED:")]
    partial = any("only got the first hour" in t for t in text)
    failed_books = [t.strip() for t in text if t.strip().startswith("couldn't book")]
    taken = [t.strip() for t in text if "was taken meanwhile" in t]
    passes = sum(1 for t in text if t.startswith("--- pass"))

    # per-day summary (last pass wins)
    days = {}
    current = None
    for _, t in lines:
        m = re.match(r"^(\w+day \w{3} \d+, \d{4}) \(window ([^)]*)\):", t)
        if m:
            current = m.group(1)
            days[current] = {"window": m.group(2), "courts": {}, "result": ""}
            continue
        m = re.match(r"^(\w+day \w{3} \d+, \d{4}): not open yet", t)
        if m:
            days.setdefault(m.group(1), {"window": "", "courts": {}, "result": "not open yet"})
            continue
        if current:
            m = re.match(r"^\s+(Tennis \d): (\d+) free", t)
            if m:
                days[current]["courts"][m.group(1)] = int(m.group(2))
            elif "nothing free" in t:
                days[current]["result"] = "nothing free in window"
            elif "already have a booking" in t:
                days[current]["result"] = "already booked - skipped"
            elif t.strip().startswith("TEST: would book"):
                days[current]["result"] = t.strip()[len("TEST: "):]
            elif t.startswith("BOOKED:"):
                days[current]["result"] = "BOOKED " + t[len("BOOKED: "):]

    # ---- assessment ----
    issues, notes = [], []
    if run_type == "nightly":
        midnight = dt.datetime.combine(start.date() + dt.timedelta(days=1 if start.hour >= 12 else 0), dt.time())
        if start > midnight:
            issues.append(f"Started late ({start:%H:%M}), after midnight - GitHub launched it late. "
                          f"Others may have taken slots first.")
        else:
            notes.append(f"Started on time ({start:%H:%M}), before midnight.")
        if opened:
            notes.append(f"CEPS released the new day at about **{opened}** (first seen).")
        elif start <= midnight:
            issues.append("The new day never appeared during the watch window.")
    elif run_type == "daytime":
        issues.append(f"Ran during the day ({start:%H:%M}) instead of at midnight - "
                      f"GitHub started it very late.")
    if login_failed:
        issues.append("Sign-in FAILED - check the CEPS_PASSWORD secret (password changed?).")
    elif not signed_in:
        issues.append("Never confirmed sign-in.")
    if errors:
        issues.append("Errors happened: " + "; ".join(errors))
    if robot:
        issues.append("CEPS showed a robot check - automatic booking was blocked.")
    if partial:
        issues.append("Only got 1 of the 2 hours wanted.")
    if taken:
        issues.append(f"{len(taken)} slot(s) were taken by someone else while booking.")
    if failed_books:
        issues.append("Booking attempts failed: " + "; ".join(failed_books))
    empty_days = [d for d, v in days.items()
                  if v["result"] == "nothing free in window" and v["courts"]
                  and all(n == 0 for n in v["courts"].values())]
    if empty_days and not booked:
        notes.append("No free slots in your window on: " + ", ".join(empty_days) +
                     " (on many weekdays CEPS lists no tennis after mid-afternoon).")

    if booked:
        headline = "✅ Booked: " + "; ".join(b.split(" ", 1)[1] for b in booked)
    elif run_type == "test":
        headline = "🧪 Test run (nothing booked by design)"
    elif login_failed or errors:
        headline = "❌ Run failed"
    else:
        headline = "➖ Nothing booked"

    status = "Needs attention" if issues else "Looks fine"
    title = info.get("report") or f"{run_type} run {start:%Y-%m-%d %H:%M}"
    run_url = ""
    if os.environ.get("GITHUB_RUN_ID"):
        run_url = (f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/"
                   f"{os.environ.get('GITHUB_REPOSITORY')}/actions/runs/{os.environ['GITHUB_RUN_ID']}")

    md = [f"# Tennis bot report - {title}", "",
          f"**{headline}**  ", f"**Review:** {status}", "",
          "| | |", "|---|---|",
          f"| Run type | {run_type} |",
          f"| Started | {start:%Y-%m-%d %H:%M:%S} (Halifax) |",
          f"| Finished | {end:%H:%M:%S} ({int((end - start).total_seconds() // 60)} min) |",
          f"| Signed in | {'yes' if signed_in and not login_failed else 'NO'} |",
          f"| New day seen at | {opened or '-'} |",
          f"| Checks before it opened | {not_open_count} |",
          f"| Passes | {passes} |"]
    if run_url:
        md.append(f"| Full run | [open on GitHub]({run_url}) |")
    md += ["", "## Problems", ""]
    md += [f"- {i}" for i in issues] or ["- None"]
    md += ["", "## Notes", ""]
    md += [f"- {n}" for n in notes] or ["- None"]
    md += ["", "## Days checked", "", "| Day | Window | Free slots per court | Result |", "|---|---|---|---|"]
    for d, v in days.items():
        courts = ", ".join(f"{c[-1]}: {n}" for c, n in v["courts"].items()) or "-"
        md.append(f"| {d} | {v['window'] or '-'} | {courts} | {v['result'] or '-'} |")
    md += ["", "<details><summary>Full log</summary>", "", "```",
           LOG.read_text(encoding="utf-8").strip(), "```", "</details>", ""]
    report = "\n".join(md)

    OUT.mkdir(exist_ok=True)
    name = info.get("report") or f"{run_type}-{start:%Y-%m-%d-%H%M}"
    (OUT / f"{name}.md").write_text(report, encoding="utf-8")
    (OUT / "LATEST.md").write_text(report, encoding="utf-8")
    print(report)


if __name__ == "__main__":
    main()
