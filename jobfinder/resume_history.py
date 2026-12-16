"""Every resume revision the bot sends, kept, and how each one did."""
from __future__ import annotations

import csv
import hashlib
import json
import shutil
import subprocess
import threading
import time
from pathlib import Path

from . import resumes

ROOT = resumes.ROOT
INDEX_COLUMNS = ["version", "revision", "sha256", "first_seen", "first_seen_ts", "source", "pdf", "docx",
                 "docx_sha256", "bytes", "pages"]
# The 14-day window pipeline.py uses: an application younger than this with no reply is waiting, not ignored.
ENOUGH = 50          # applications past the window before a version's rates mean much
FAST_DAYS = 2.0      # a rejection this soon is usually a screen (pipeline.fast_rejections)
_LOCK = threading.Lock()
_HASHES: dict[tuple, str] = {}


def history_dir(root: Path | None = None) -> Path:
    return resumes.resume_dir(root) / "history"


def metrics_dir(root: Path | None = None) -> Path:
    return resumes.resume_dir(root) / "metrics"


def index_path(root: Path | None = None) -> Path:
    return history_dir(root) / "index.csv"


def sent_pages() -> list[str]:
    """The PDF names the bot can send: one per page in resumes.MASTERS."""
    return sorted({Path(n).with_suffix(".pdf").name for n in resumes.MASTERS.values()})


# ------------------------------------------------------------------ the archive

def sha_of(path: Path) -> str:
    st = path.stat()
    key = (str(path), st.st_mtime_ns, st.st_size)
    if key not in _HASHES:
        _HASHES[key] = hashlib.sha256(path.read_bytes()).hexdigest()
    return _HASHES[key]


def _pages(data: bytes) -> str:
    try:
        import io
        from pypdf import PdfReader
        return str(len(PdfReader(io.BytesIO(data)).pages))
    except Exception:  # noqa: BLE001 - no pypdf or an odd file: the count is a nicety
        return ""


def read_index(root: Path | None = None) -> list[dict]:
    path = index_path(root)
    if not path.is_file():
        return []
    with path.open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    for r in rows:
        try:
            r["first_seen_ts"] = int(float(r.get("first_seen_ts") or 0))
        except ValueError:
            r["first_seen_ts"] = 0
    return rows


def _append(root: Path | None, row: dict) -> None:
    path = index_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.is_file()
    with path.open("a", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=INDEX_COLUMNS, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerow(row)


def _rel(path: Path, root: Path | None) -> str:
    try:
        return path.relative_to(Path(root or ROOT)).as_posix()
    except ValueError:
        return str(path)


def keep(version: str, pdf: bytes, at: float, source: str, docx: bytes | None = None,
         root: Path | None = None) -> dict:
    """Archive one state of a page (its PDF bytes) unless that revision is archived already, and return its index
    row. `at` is when that state came to be (file time, commit time or the moment the bot first sent it)."""
    sha = hashlib.sha256(pdf).hexdigest()
    rev = sha[:12]
    with _LOCK:
        for r in read_index(root):
            if r["version"] == version and r["revision"] == rev:
                return r
        day = time.strftime("%Y-%m-%d", time.localtime(at))
        folder = history_dir(root) / version
        folder.mkdir(parents=True, exist_ok=True)
        dest = folder / f"{day}_{rev}.pdf"
        if not dest.exists():
            dest.write_bytes(pdf)
        ddest, dsha = None, ""
        if docx:
            dsha = hashlib.sha256(docx).hexdigest()
            ddest = folder / f"{day}_{rev}.docx"
            if not ddest.exists():
                ddest.write_bytes(docx)
        row = {"version": version, "revision": rev, "sha256": sha,
               "first_seen": time.strftime("%Y-%m-%d %H:%M", time.localtime(at)), "first_seen_ts": int(at),
               "source": source, "pdf": _rel(dest, root), "docx": _rel(ddest, root) if ddest else "",
               "docx_sha256": dsha, "bytes": len(pdf), "pages": _pages(pdf)}
        _append(root, row)
        return row


def register(pdf: Path | str, source: str = "bot", root: Path | None = None) -> dict | None:
    """The revision of the PDF about to be sent, archived the first time it is seen (with the .docx beside it). The
    first-seen time is the PDF's own file time: Word's export, so when that wording came to be. None when there is
    no such file."""
    pdf = Path(pdf)
    if not pdf.is_file():
        return None
    sha = sha_of(pdf)
    for r in read_index(root):
        if r["version"] == pdf.stem and r["sha256"] == sha:
            return r
    docx = pdf.with_suffix(".docx")
    return keep(pdf.stem, pdf.read_bytes(), min(pdf.stat().st_mtime, time.time()), source,
                docx.read_bytes() if docx.is_file() else None, root)


def register_current(root: Path | None = None, source: str = "working tree") -> list[dict]:
    """Archive the pages as they are now."""
    out = []
    for name in sent_pages():
        row = register(resumes.path_of(name, root), source, root)
        if row:
            out.append(row)
    return out


def _git(root: Path, *args: str) -> bytes | None:
    try:
        r = subprocess.run(["git", *args], cwd=str(root), capture_output=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 else None


def backfill(root: Path | None = None, log=print) -> list[dict]:
    """Archive every committed revision of each page the bot can send, oldest first, from either of its places in the
    tree, then the pages as they are now. Returns the new rows."""
    root = Path(root or ROOT)
    before = {(r["version"], r["revision"]) for r in read_index(root)}
    for name in sent_pages():
        stem = Path(name).stem
        paths = [name, f"{resumes.RESUME_DIR_NAME}/{name}"]
        out = _git(root, "log", "--format=%H %ct", "--", *paths)
        commits = [ln.split() for ln in (out or b"").decode().splitlines() if ln.strip()]
        for sha, ct in reversed(commits):
            for path in paths:
                data = _git(root, "show", f"{sha}:{path}")
                if data:
                    docx = _git(root, "show", f"{sha}:{path[:-4]}.docx")
                    keep(stem, data, int(ct), f"git {sha[:8]}", docx or None, root)
                    break
        log(f"{stem}: {len(commits)} commit(s) in git")
    register_current(root)
    return [r for r in read_index(root) if (r["version"], r["revision"]) not in before]


# Spans in which the pages were edited and none of those states was committed, so an application sent then cannot be
# matched to a revision.
UNRECORDED_EDITS: list[tuple[float, float]] = []      # (from, to) spans in which the pages changed unrecorded


def revision_at(rows: list[dict], version: str, at: float | None) -> str:
    """The revision of `version` in place at time `at`: the newest one first seen at or before it; "" in a span of
    unrecorded edits (UNRECORDED_EDITS) or before the first revision kept."""
    if not at or any(a <= at < b for a, b in UNRECORDED_EDITS):
        return ""
    best = None
    for r in rows:
        if r["version"] == version and r["first_seen_ts"] <= at and (best is None or r["first_seen_ts"] >= best["first_seen_ts"]):
            best = r
    return best["revision"] if best else ""


def version_of(resume: str) -> str:
    name = (resume or "").split(" (")[0].strip()
    return Path(name).stem if name else ""


# ------------------------------------------------------------------ metrics

def metrics(store, root: Path | None = None, now: float | None = None, recs: list[dict] | None = None) -> dict:
    """How each version, and each revision of it, did with the bot's applications. Reads jobs.db only."""
    from . import pipeline
    now = now or time.time()
    recs = recs if recs is not None else pipeline.records(store, now)
    bot = [r for r in recs if r["how"] == pipeline.HOW_BOT]
    index = {(r["version"], r["revision"]): r for r in read_index(root)}
    window = pipeline.REPLY_WINDOW_DAYS * 86400

    def blank(version: str, revision: str) -> dict:
        info = index.get((version, revision), {})
        return {"version": version, "revision": revision or "(unknown)", "revision_first_seen": info.get("first_seen", ""),
                "applications": 0, "recorded": 0, "inferred": 0, "past_window": 0, "acknowledged": 0, "replied": 0,
                "assessment": 0,
                "interview": 0, "offer": 0, "rejected": 0, "fast_rejected": 0, "waiting": 0, "no_reply": 0,
                "first_sent": None, "last_sent": None}

    groups: dict[tuple, dict] = {}
    for r in bot:
        version = version_of(r["resume"]) or "(not recorded)"
        for key in ((version, "(all)"), (version, r.get("resume_rev") or "")):
            g = groups.setdefault(key, blank(*key))
            g["applications"] += 1
            g["recorded"] += r.get("resume_rev_how") == "recorded"
            g["inferred"] += r.get("resume_rev_how") == "inferred"
            g["past_window"] += bool(r["applied_at"] and now - r["applied_at"] >= window)
            # "Thanks for applying" is not a response: replied counts a test, interview, offer, rejection or follow-up.
            g["acknowledged"] += any(m["kind"] == "applied" for m in r["emails"])
            g["replied"] += any(m["kind"] != "applied" for m in r["emails"])
            g["assessment"] += pipeline.ASSESS in r["stages"]
            g["interview"] += pipeline.INTERVIEW in r["stages"]
            g["offer"] += pipeline.OFFER in r["stages"]
            g["rejected"] += r["outcome"] == pipeline.REJECTED
            g["fast_rejected"] += r.get("rejected_days") is not None and r["rejected_days"] <= FAST_DAYS
            g["waiting"] += r["outcome"] == pipeline.WAITING
            g["no_reply"] += r["outcome"] == pipeline.NO_REPLY
            at = r["applied_at"]
            if at:
                g["first_sent"] = min(g["first_sent"] or at, at)
                g["last_sent"] = max(g["last_sent"] or at, at)
    rows = []
    for g in groups.values():
        n = g["past_window"]
        positive = g["assessment"] + g["interview"] + g["offer"]
        g["positive_rate"] = round(positive / g["applications"], 4) if g["applications"] else None
        g["interview_rate"] = round(g["interview"] / g["applications"], 4) if g["applications"] else None
        g["rejection_rate"] = round(g["rejected"] / g["applications"], 4) if g["applications"] else None
        g["enough_data"] = n >= ENOUGH
        g["first_sent"] = time.strftime("%Y-%m-%d", time.localtime(g["first_sent"])) if g["first_sent"] else ""
        g["last_sent"] = time.strftime("%Y-%m-%d", time.localtime(g["last_sent"])) if g["last_sent"] else ""
        rows.append(g)
    rows.sort(key=lambda g: (g["version"], g["revision"] != "(all)", g["revision_first_seen"] or "~", g["revision"]))
    return {"generated_at": int(now), "generated": time.strftime("%Y-%m-%d %H:%M", time.localtime(now)),
            "window_days": pipeline.REPLY_WINDOW_DAYS, "enough": ENOUGH, "rows": rows,
            "bot_applications": len(bot), "all_applications": len(recs),
            "notes": ["acknowledged = a \"thanks for applying\" email; replied = a test, interview, offer, rejection "
                      "or follow-up email",
                      "positive = reached an assessment, interview or offer",
                      "inferred = sent before revisions were recorded, taken from the archive by date (can be one edit off)",
                      f"rates are per application; judge a revision only once {ENOUGH}+ of its applications are older "
                      f"than {pipeline.REPLY_WINDOW_DAYS} days (enough_data)"]}


METRIC_COLUMNS = ["version", "revision", "revision_first_seen", "applications", "recorded", "inferred", "past_window",
                  "acknowledged", "replied", "assessment", "interview", "offer", "rejected", "fast_rejected", "waiting", "no_reply",
                  "positive_rate", "interview_rate", "rejection_rate", "enough_data", "first_sent", "last_sent"]
SENT_COLUMNS = ["applied_on", "company", "role", "family", "version", "revision", "revision_how", "outcome",
                "furthest_stage", "first_reply_days", "rejected_days", "job_id"]


def _pct(x) -> str:
    return "" if x is None else f"{x * 100:.1f}%"


def markdown(m: dict) -> str:
    lines = ["# Resume versions: how each did", "",
             f"Generated {m['generated']} from jobs.db by `python -m jobfinder resumes snapshot` "
             f"({m['bot_applications']} bot applications). Do not edit by hand; dated copies sit beside this file.", ""]
    lines += [f"- {n}" for n in m["notes"]] + [""]
    lines += ["| Version | Revision | First seen | Sent | Past 14 d | Acknowledged | Replied | Test | Interview | Offer "
              "| Rejected | Rejected within 2 d | Positive | Enough data |",
              "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|"]
    for g in m["rows"]:
        rev = g["revision"] + (f" ({g['inferred']} inferred)" if g["inferred"] and g["revision"] != "(all)" else "")
        lines.append(f"| {g['version']} | {rev} | {g['revision_first_seen']} "
                     f"| {g['applications']} | {g['past_window']} | {g['acknowledged']} | {g['replied']} "
                     f"| {g['assessment']} | {g['interview']} "
                     f"| {g['offer']} | {g['rejected']} | {g['fast_rejected']} | {_pct(g['positive_rate'])} "
                     f"| {'yes' if g['enough_data'] else 'not yet'} |")
    return "\n".join(lines) + "\n"


def snapshot(store, root: Path | None = None, now: float | None = None, mirror: Path | str | None = None) -> dict:
    """Archive the current pages, then write today's metrics (CSV, JSON, latest.md) and the sent log. A second
    snapshot the same day replaces that day's files; earlier days are never touched. `mirror` copies history/ and
    metrics/ to a second folder (only files it lacks, and the day's metric files)."""
    from . import pipeline
    now = now or time.time()
    register_current(root)
    recs = pipeline.records(store, now)
    m = metrics(store, root, now, recs)
    out = metrics_dir(root)
    out.mkdir(parents=True, exist_ok=True)
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    paths = {"csv": out / f"{day}.csv", "json": out / f"{day}.json", "md": out / "latest.md",
             "sent": out / "sent_log.csv"}
    with paths["csv"].open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=METRIC_COLUMNS, extrasaction="ignore")
        w.writeheader()
        w.writerows(m["rows"])
    paths["json"].write_text(json.dumps(m, indent=1), encoding="utf-8")
    paths["md"].write_text(markdown(m), encoding="utf-8")
    with paths["sent"].open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(SENT_COLUMNS)
        for r in sorted((r for r in recs if r["how"] == pipeline.HOW_BOT), key=lambda r: r["applied_at"] or 0):
            w.writerow([time.strftime("%Y-%m-%d", time.localtime(r["applied_at"])) if r["applied_at"] else "",
                        r["company"], r["title"], r["family"], version_of(r["resume"]), r.get("resume_rev") or "",
                        r.get("resume_rev_how") or "", r["outcome"], r["stages"][-1] if r["stages"] else "",
                        "" if r["first_reply_days"] is None else r["first_reply_days"],
                        "" if r["rejected_days"] is None else r["rejected_days"], r["job_id"]])
    result = {k: str(v) for k, v in paths.items()}
    if mirror:
        result["mirrored"] = str(copy_to(Path(mirror), root, refresh=[p.name for p in paths.values()]))
    return result


def copy_to(dest: Path, root: Path | None = None, refresh: list[str] | None = None) -> int:
    """Copy resumes/history and resumes/metrics into `dest` (a backup folder on another drive). Archive files are
    copied once; the metric files named in `refresh` are copied again. Returns how many files were written."""
    n = 0
    refresh = set(refresh or [])
    for sub in ("history", "metrics"):
        src = resumes.resume_dir(root) / sub
        if not src.is_dir():
            continue
        for f in src.rglob("*"):
            if not f.is_file():
                continue
            target = dest / sub / f.relative_to(src)
            if target.exists() and f.name not in refresh and f.name != "index.csv":
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, target)
            n += 1
    return n


def snapshot_quietly(store, log=print) -> None:
    """The end of a real batch: today's snapshot, never an error that reaches the batch."""
    try:
        res = snapshot(store)
        log(f"resume metrics: {res['md']}")
    except Exception as e:  # noqa: BLE001 - a metrics file must never cost a run anything
        log(f"resume metrics not written: {type(e).__name__}: {e}")
