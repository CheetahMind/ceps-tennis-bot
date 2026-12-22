"""
Leaves a small public note that tonight was handled, so the backup runs know to stop.
Nothing about the times, days or bookings: this repo is public. The real report is in HQ.
"""
from pathlib import Path

HERE = Path(__file__).resolve().parent


def main():
    info = HERE / "run_info.txt"
    if not info.exists():
        return   # a test run, or a copy that had nothing to do
    night = dict(l.split("=", 1) for l in info.read_text(encoding="utf-8").splitlines() if "=" in l)["report"]
    out = HERE / "reports"
    out.mkdir(exist_ok=True)
    text = f"# Tennis bot - {night}\n\nThe bot ran. What it did is on the Tennis bot page in HQ.\n"
    (out / f"{night}.md").write_text(text, encoding="utf-8")
    (out / "LATEST.md").write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
