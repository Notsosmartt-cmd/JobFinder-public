"""A saved log for every run of the application bot.

`python -m jobfinder apply batch` (from the terminal or the dashboard's Bot
tab), a test run, `apply resume` and `apply <job>` each write what they print
to logs/apply_<kind>_<date>_<time>.log, one line per print with a clock time
in front, flushed line by line so a crash or a killed run still leaves its
log. The console and the dashboard's log panel show the same text as before.

Nothing secret is saved: every line goes through redact() first. The bot does
not print passwords, emailed codes or verification links in the first place
(see CLAUDE.md); redact() is the second lock, for text it does not control
(an error message that quotes a page's address, a site's own error text).

    python -m jobfinder apply log            # the newest log's last lines, and the list
"""
from __future__ import annotations

import contextlib
import os
import re
import sys
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
DIR = ROOT / "logs"
KEEP = 200                      # newest logs kept; older ones are deleted when a run starts

_SECRET_KEYS = r"(?:token|code|key|secret|auth|session|sig|signature|verify|verification|activate|activation|ticket|otp|" \
               r"password|passwd|pwd|nonce|state|jwt|bearer|credential|invite|reset)"
_URL = re.compile(r"https?://[^\s'\"<>)\]]+", re.I)
_PARAM = re.compile(rf"([?&;#/]\w*{_SECRET_KEYS}\w*=)([^&#\s'\"]+)", re.I)
# A path segment that is a token (mixed case with digits, or a long hex run), not a readable slug.
_SEGMENT = re.compile(r"/(?:(?=[^/?#\s]*\d)(?=[^/?#\s]*[A-Z])(?=[^/?#\s]*[a-z])[A-Za-z0-9_\-~.%]{24,}"
                      r"|[0-9a-fA-F]{24,})(?=[/?#\s]|$)")
_WORD_SECRET = re.compile(r"(?i)\b(password|passwd|pwd|passcode|secret|api[_ -]?key)\b(\s*[:=]\s*)(\S+)")
_BEARER = re.compile(r"(?i)\b(bearer)(\s+)(\S+)")
_CODE = re.compile(r"(?i)\b(code|otp|pin|passcode|one[- ]time)\b([^\n]{0,24}?)\b(\d{4,8})\b")
# Any other long mixed token. Slugs ("software-engineer-new-grad-2027-remote") have many hyphens; tokens do not.
_LONG = re.compile(r"(?<![A-Za-z0-9])(?!(?:[^-\s]*-){3})(?=[A-Za-z0-9_\-]{32,})(?=[A-Za-z0-9_\-]*\d)(?=[A-Za-z0-9_\-]*[A-Za-z])"
                   r"[A-Za-z0-9_\-]{32,}(?![A-Za-z0-9])")
_JOB_ID = re.compile(r"^[0-9a-f]{40}$")
# Where someone lives: "100 Main Street" and "VA 12345". The bot logs address answers as private; this is the second lock.
_STREET = re.compile(r"\b\d{1,6}\s+(?:[A-Z][A-Za-z.'-]*\s+){1,4}(?:Street|St|Place|Pl|Avenue|Ave|Road|Rd|Drive|Dr|Lane|Ln|Court|Ct|"
                     r"Boulevard|Blvd|Way|Circle|Cir|Terrace|Ter|Parkway|Pkwy|Trail|Trl)\b\.?(?:\s*(?:#|Apt\.?|Unit|Suite|Ste\.?)\s*\w+)?")
_ZIP = re.compile(r"\b(?:A[LKZR]|C[AOT]|D[EC]|FL|GA|HI|I[DLNA]|K[SY]|LA|M[EDAINSOT]|N[EVHJMYCD]|O[HKR]|PA|RI|S[CD]|T[NX]|UT|V[AT]|W[AVIY])\s+\d{5}(?:-\d{4})?\b")


def _url(m: re.Match) -> str:
    u = _PARAM.sub(lambda p: p.group(1) + "[redacted]", m.group(0))
    return _SEGMENT.sub("/[redacted]", u)


def redact(line: str) -> str:
    """The line with anything that looks like a secret replaced by [redacted]:
    values of token-like address parameters, long token-like address segments,
    "password: ..." and "code 123456", and any other long mixed token (a
    40-character hex job id is kept: it names a posting, it opens nothing)."""
    s = _URL.sub(_url, line)
    s = _WORD_SECRET.sub(lambda m: f"{m.group(1)}{m.group(2)}[redacted]", s)
    s = _BEARER.sub(lambda m: f"{m.group(1)}{m.group(2)}[redacted]", s)
    s = _CODE.sub(lambda m: f"{m.group(1)}{m.group(2)}[redacted]", s)
    s = _STREET.sub("[address]", s)
    s = _ZIP.sub(lambda m: m.group(0).split()[0] + " [zip]", s)
    return _LONG.sub(lambda m: m.group(0) if _JOB_ID.match(m.group(0)) else "[redacted]", s)


class _Tee:
    """Passes writes through to the real stream and saves each finished line."""

    def __init__(self, real, fh, label: str = ""):
        self.real, self.fh, self.label, self._buf = real, fh, label, ""

    def write(self, text):
        try:
            n = self.real.write(text)
        except UnicodeEncodeError:
            enc = getattr(self.real, "encoding", None) or "ascii"
            n = self.real.write(text.encode(enc, "replace").decode(enc))
        except Exception:  # noqa: BLE001 - a closed console must not stop a run
            n = len(text)
        self._buf += text
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            self._save(line)
        return n

    def _save(self, line: str) -> None:
        if not line.strip():
            return
        try:
            self.fh.write(f"[{time.strftime('%H:%M:%S')}]{self.label} {redact(line.rstrip())}\n")
            self.fh.flush()
        except Exception:  # noqa: BLE001 - a full disk must not stop a run either
            pass

    def flush(self):
        try:
            self.real.flush()
        except Exception:  # noqa: BLE001
            pass

    def finish(self) -> None:
        if self._buf.strip():
            self._save(self._buf)
        self._buf = ""

    def __getattr__(self, name):          # encoding, isatty, fileno ...
        return getattr(self.real, name)


def prune(directory: Path | None = None, keep: int = KEEP) -> int:
    """Delete the oldest logs beyond `keep`. Returns how many went."""
    d = Path(directory or DIR)
    files = sorted(d.glob("apply_*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    gone = 0
    for p in files[keep:]:
        try:
            p.unlink()
            gone += 1
        except OSError:
            pass
    return gone


def latest(directory: Path | None = None, count: int = 10) -> list[Path]:
    d = Path(directory or DIR)
    if not d.exists():
        return []
    return sorted(d.glob("apply_*.log"), key=lambda p: p.stat().st_mtime, reverse=True)[:count]


@contextlib.contextmanager
def record(kind: str, command: str = "", directory: Path | None = None):
    """Save everything printed inside the block. Yields the log's path, or
    None if no log could be opened (the run then goes on without one)."""
    d = Path(directory or DIR)
    started = time.time()
    try:
        d.mkdir(parents=True, exist_ok=True)
        prune(d, KEEP - 1)
        path = d / f"apply_{kind}_{time.strftime('%Y-%m-%d_%H%M%S')}.log"
        n = 1
        while path.exists():                       # two runs in the same second
            n += 1
            path = d / f"apply_{kind}_{time.strftime('%Y-%m-%d_%H%M%S')}_{n}.log"
        os.environ["JF_BATCH_LOG"] = path.name              # logs/apply_metrics.jsonl names the batch it came from
        fh = open(path, "w", encoding="utf-8")
    except OSError:
        yield None
        return
    out, err = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = _Tee(out, fh), _Tee(err, fh, " !")
    fh.write(f"# {time.strftime('%Y-%m-%d %H:%M:%S')}  {kind}  {redact(command)}\n")
    fh.flush()
    status = "finished"
    try:
        yield path
    except BaseException as e:  # noqa: BLE001 - recorded, then raised again
        status = f"stopped by {type(e).__name__}" if isinstance(e, (KeyboardInterrupt, SystemExit)) else \
            f"crashed: {type(e).__name__}"
        if not isinstance(e, (KeyboardInterrupt, SystemExit)):
            for line in traceback.format_exc().splitlines():
                sys.stderr._save(line)
        raise
    finally:
        sys.stdout.finish()
        sys.stderr.finish()
        sys.stdout, sys.stderr = out, err
        try:
            fh.write(f"# {status} after {time.time() - started:.0f}s\n")
            fh.close()
        except Exception:  # noqa: BLE001
            pass


def show(lines: int = 60, directory: Path | None = None, out=print) -> int:
    """Print the newest log's last lines and the list of recent logs."""
    logs = latest(directory)
    if not logs:
        out("no bot run has been logged yet (logs are written to " + str(Path(directory or DIR)) + ")")
        return 0
    out("recent logs:")
    for p in logs:
        out(f"  {time.strftime('%Y-%m-%d %H:%M', time.localtime(p.stat().st_mtime))}  {p.stat().st_size // 1024 + 1:>4} KB  {p.name}")
    out(f"\n{logs[0].name}, last {lines} lines:")
    for line in logs[0].read_text(encoding="utf-8", errors="replace").splitlines()[-lines:]:
        out("  " + line)
    return 0
