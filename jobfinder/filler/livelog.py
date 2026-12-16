"""The current apply batch as the Bot tab shows it live."""
from __future__ import annotations

import re
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LOGS = ROOT / "logs"

_HEAD = re.compile(r"^# (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\s+(\S+)\s+(.*)$")
# One space after the bar: an indented line quotes a page's own text, which may end like a posting's first line.
_START = re.compile(r"^\[(\d\d:\d\d:\d\d)\] (w\d+)\| (?! )(.+?): (.+)  \(([\w.-]+)\)$")
_DONE = re.compile(r"^\[(\d\d:\d\d:\d\d)\] (w\d+)\|    ([a-z_]+) after (\d+)s$")
_PAGE = re.compile(r"^\[(\d\d:\d\d:\d\d)\] (w\d+)\| .+ page (\d+): (\d+) fields, (\d+) answered")
_HELD = re.compile(r"^\[\d\d:\d\d:\d\d\] (w\d+)\|    held at Submit: (\d+) of (\d+)")
_REASON = re.compile(r"^\[\d\d:\d\d:\d\d\] (w\d+)\|    (?:failed|unconfirmed|not_received|left for you \([a-z_]+\)|"
                     r"gone|ineligible|trap|stopped before Submit)[:]? ?(.*)$")
_STAGE = re.compile(r"^\[(\d\d:\d\d:\d\d)\] (w\d+)\|    (submitted|signing in|resume uploaded|trying it once more|"
                    r"walked|guide: pressed)")
_SUMMARY = re.compile(r"^\[(\d\d:\d\d:\d\d)\] (?:batch|walk): (.*)$")
# A posting the run passed over without opening it (its site failed, refused or repeated a failure earlier).
_SKIPPED = re.compile(r"^\[\d\d:\d\d:\d\d\] w\d+\| (?! ).+?: (?:skipped|left for a later run), ")
_UNTIL = re.compile(r"^\[\d\d:\d\d:\d\d\] until (\d+) submitted: (.*)$")
_FOOT = re.compile(r"^# (finished|crashed: [\w.]+|stopped by [\w.]+) after (\d+)s$")
_TARGET = re.compile(r"--until-submitted[= ](\d+)")


def _nothing() -> dict:
    return {"log": None, "attempts": [], "workers": {}, "tally": {}, "running": False}


def real_run(name: str) -> bool:
    return name.startswith("apply_batch_")


def current(logs: Path = LOGS, now: float | None = None) -> dict:
    files = sorted(logs.glob("apply_batch*.log"), key=lambda f: f.stat().st_mtime, reverse=True)
    if not files:
        return _nothing()
    newest = parse(files[0], now)
    real = next((f for f in files if real_run(f.name)), None)
    if real is None or real == files[0]:
        return newest
    last = parse(real, now)
    if newest["running"] and not last["running"]:
        return {**newest, "other": last}
    return {**last, "other": newest}


def parse(path: Path | None = None, now: float | None = None) -> dict:
    """{log, real, started, kind, args, running, finished_at, ended, summary, workers: {w: attempt},
    attempts: [...] newest first, tally: {outcome: n}, metrics: {...}}. An attempt is {worker, company, title,
    platform, started, page, fields, answered, stage, outcome, seconds, held, reason}. With no path: `current()`."""
    if path is None:
        return current(now=now)
    if not path.exists():
        return _nothing()
    now = now or time.time()
    out: dict = {"log": path.name, "started": None, "kind": None, "args": "", "summary": None, "finished_at": None}
    attempts: list[dict] = []
    open_by: dict[str, dict] = {}
    skipped, until, foot = 0, None, None
    held: dict[int, list[int]] = {}          # per attempt: answers held, answers read back, over all its pages
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if m := _HEAD.match(line):
            if not out["started"]:
                out.update(started=m.group(1), kind=m.group(2), args=m.group(3)[:300])
            continue
        if m := _FOOT.match(line):
            foot = (m.group(1), int(m.group(2)))
            continue
        if m := _UNTIL.match(line):
            until = (int(m.group(1)), m.group(2))
            continue
        if _SKIPPED.match(line):
            skipped += 1
            continue
        if m := _START.match(line):
            a = {"worker": m.group(2), "company": m.group(3), "title": m.group(4), "platform": m.group(5),
                 "started": m.group(1), "page": 0, "fields": 0, "answered": 0, "stage": "opening",
                 "outcome": None, "seconds": None, "held": None, "reason": ""}
            attempts.append(a)
            open_by[m.group(2)] = a
            continue
        if m := _DONE.match(line):
            a = open_by.pop(m.group(2), None)
            if a:
                a.update(outcome=m.group(3), seconds=int(m.group(4)), stage="done")
            continue
        if m := _PAGE.match(line):
            if a := open_by.get(m.group(2)):
                a.update(page=int(m.group(3)), fields=int(m.group(4)), answered=int(m.group(5)),
                         stage=f"page {m.group(3)} filled")
            continue
        if m := _HELD.match(line):
            if a := open_by.get(m.group(1)):
                a.update(held=f"{m.group(2)} of {m.group(3)}", stage="pressing Submit")
                total = held.setdefault(id(a), [0, 0])
                total[0] += int(m.group(2))
                total[1] += int(m.group(3))
            continue
        if m := _STAGE.match(line):
            if a := open_by.get(m.group(2)):
                a["stage"] = {"submitted": "confirmed", "resume uploaded": "uploading resume",
                              "trying it once more": "retrying in a fresh tab", "guide: pressed": "finding the way on"
                              }.get(m.group(3), m.group(3))
            continue
        if m := _REASON.match(line):
            if (a := open_by.get(m.group(1))) and m.group(2):
                a["reason"] = m.group(2)[:240]
            continue
        if m := _SUMMARY.match(line):
            out.update(summary=m.group(2), finished_at=m.group(1))
    tally: dict[str, int] = {}
    for a in attempts:
        if a["outcome"]:
            tally[a["outcome"]] = tally.get(a["outcome"], 0) + 1
    quiet = now - path.stat().st_mtime
    # Running: no closing summary or last line yet and the log written in the last 15 minutes (a page can take
    # minutes; a run killed outright leaves neither, and is called ended once its log has been quiet that long).
    running = out["summary"] is None and foot is None and quiet < 900
    out.update(real=real_run(path.name), attempts=list(reversed(attempts)), workers=dict(open_by), tally=tally,
               running=running, quiet_s=int(quiet), in_progress=len(open_by) if running else 0,
               ended=None if running else _why(foot, until, out["summary"]),
               metrics=_metrics(out, attempts, held, skipped, foot, path, running, now))
    return out


def _why(foot: tuple | None, until: tuple | None, summary: str | None) -> str:
    """Why an ended batch ended, in the log's own facts."""
    if foot and foot[0].startswith("crashed"):
        return f"it crashed ({foot[0].split(': ', 1)[1]})"
    if foot and foot[0].startswith("stopped by"):
        return "it was interrupted"
    if until:
        return (f"it reached the {until[0]} submissions asked for" if until[1] == "reached" else
                f"it {until[1]}; {until[0]} were asked for")
    if summary is not None or foot:
        return "it went through its postings"
    return "its log stops with no closing lines (closed or killed)"


def _metrics(out: dict, attempts: list, held: dict, skipped: int, foot: tuple | None, path: Path, running: bool,
             now: float) -> dict:
    """The run's totals: {target, submitted, walked, opened, finished, skipped, seconds, per_hour, avg_submit_s,
    held, read_back}. `seconds` is wall time; the last two count the answers of submitted and walked postings."""
    sent = [a for a in attempts if a["outcome"] == "submitted"]
    target = _TARGET.search(out.get("args") or "")
    seconds = foot[1] if foot else None
    if seconds is None and out["started"]:
        try:
            began = time.mktime(time.strptime(out["started"], "%Y-%m-%d %H:%M:%S"))
            seconds = max(0, int((now if running else path.stat().st_mtime) - began))
        except (ValueError, OverflowError):
            seconds = None
    timed = [a["seconds"] for a in sent if a["seconds"] is not None]
    counted = [held[id(a)] for a in attempts if a["outcome"] in ("submitted", "walked") and id(a) in held]
    return {"target": int(target.group(1)) if target else None, "submitted": len(sent),
            "walked": sum(a["outcome"] == "walked" for a in attempts), "opened": len(attempts),
            "finished": sum(a["outcome"] is not None for a in attempts), "skipped": skipped, "seconds": seconds,
            # A rate over the first few minutes says nothing.
            "per_hour": round(len(sent) * 3600 / seconds, 1) if sent and seconds and seconds >= 600 else None,
            "avg_submit_s": round(sum(timed) / len(timed)) if timed else None,
            "held": sum(h for h, _ in counted), "read_back": sum(n for _, n in counted)}
