"""New mail without being asked: the dashboard holds one read-only inbox connection in IMAP IDLE.

The server announces new mail on that connection; the ordinary scan (`mailscan`, rules only) then runs as its own
process. IDLE watches one folder, so between two IDLEs the server is asked whether the spam folder has had mail, and
a yes is scanned for like new mail. The scan also runs every EVERY seconds, which covers an IDLE that fails. It never
runs beside a bot run, a scan or a dashboard command: mail that arrives meanwhile is read afterwards, except what
cannot wait. During a bot run `mailscan --urgent` runs every URGENT_EVERY seconds and files interviews, assessments,
offers and requests only (mail.scan_urgent). The IDLE connection stays closed for the length of the run, which leaves
the mailbox to the bot's sign-in code reads.

The connection only ever opens the inbox read-only (EXAMINE) and fetches nothing: reading is the scan's job.
Turn it off with the environment variable JF_MAIL_WATCH=0. What it does is logged in logs/mailwatch.log.
imaplib has no IDLE command before Python 3.14, so the two lines of it are written here.
"""
from __future__ import annotations

import imaplib
import os
import re
import select
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from . import availability
from . import mail as M

REISSUE = 4 * 60        # IDLE is ended and sent again often: Yahoo logged a quiet one out after 5 minutes
EVERY = 30 * 60         # a scan this often whatever IDLE says
SETTLE = 20             # seconds after an announcement, so a burst of mail is one scan
FIRST_DELAY = 120       # after the server starts
TICK = 15               # how often a quiet wait looks at the clock
BACKOFF = (30, 60, 120, 300, 900)
STEADY = 5 * 60         # a connection that lasted this long was not a failure to connect: wait the shortest time again
SCAN_TIMEOUT = 15 * 60
URGENT_EVERY = 10 * 60  # during a bot run, how often to look for mail that cannot wait for the run to end
URGENT_TIMEOUT = 5 * 60
NEW_MAIL = re.compile(rb"^\* (\d+) EXISTS", re.I)


def enabled() -> bool:
    return os.environ.get("JF_MAIL_WATCH", "1").strip().lower() not in ("0", "off", "false", "no")


class Lost(Exception):
    """The connection ended or the server did not answer as IDLE should."""


class Inbox:
    """One IMAP connection, the inbox opened read-only, used only to wait for new mail."""

    def __init__(self, creds, factory=None, timeout: float = 60):
        factory = factory or (lambda: imaplib.IMAP4_SSL(M.IMAP_HOST, M.IMAP_PORT, timeout=timeout))
        self.conn = factory()
        try:
            self.conn.login(*creds)
            typ, _ = self.conn.select("INBOX", readonly=True)
            if typ != "OK":
                raise Lost(f"could not open the inbox: {typ}")
            _code, data = self.conn.response("UIDNEXT")      # the number the next email will get
            self.uidnext = data[0] if data else None
        except BaseException:
            self.close()
            raise
        self._tags = 0
        self._buf = b""

    def spam_uidnext(self) -> bytes | None:
        """The number the spam folder's next email will get, or None when it cannot be told. Asked without opening
        the folder."""
        try:
            box = M.spam_folder_of(self.conn)
            if not box:
                return None
            typ, data = self.conn.status(box, "(UIDNEXT)")
            found = re.search(rb"UIDNEXT (\d+)", data[0]) if typ == "OK" and data and data[0] else None
            return found.group(1) if found else None
        except Exception:  # noqa: BLE001 - the timed scan reads the folder anyway; a dead connection fails the IDLE
            return None

    def can_idle(self) -> bool:
        _typ, data = self.conn.capability()          # asked after signing in: a server may list more then
        return b"IDLE" in b" ".join(d for d in data or [] if d).upper().split()

    def _line(self, wait: float) -> bytes | None:
        """The next line from the server, or None when none arrived within `wait` seconds. Read from the socket
        itself: imaplib's file object cannot be used after a timeout, and it may hold nothing of ours, because
        every command before this one was read to its end."""
        sock = self.conn.sock
        until = time.monotonic() + wait
        while b"\r\n" not in self._buf:
            pending = getattr(sock, "pending", None)       # bytes TLS already decrypted, which select cannot see
            if not (pending and pending()):
                left = until - time.monotonic()
                if left <= 0 or not select.select([sock], [], [], left)[0]:
                    return None
            chunk = sock.recv(4096)
            if not chunk:
                raise Lost("the server closed the connection")
            self._buf += chunk
        line, self._buf = self._buf.split(b"\r\n", 1)
        return line

    def idle(self, seconds: float, on_new, stop: threading.Event | None = None, tick: float = TICK,
             between=None, reply_wait: float = 30) -> None:
        """One IDLE of up to `seconds`: on_new() for each announcement of more mail, between() every `tick`; a
        true answer from between() ends it early."""
        self._tags += 1
        tag = f"JFW{self._tags}".encode()
        self.conn.sock.sendall(tag + b" IDLE\r\n")
        while True:
            line = self._line(reply_wait)
            if line is None:
                raise Lost("no answer to IDLE")
            if line.startswith(b"+"):
                break
            if line.startswith(tag):
                raise Lost(f"IDLE refused: {line[:100]!r}")
            if NEW_MAIL.match(line):
                on_new()
        until = time.monotonic() + seconds
        while time.monotonic() < until and not (stop and stop.is_set()):
            line = self._line(min(tick, max(0.0, until - time.monotonic())))
            if line is not None:
                if NEW_MAIL.match(line):
                    on_new()
                elif line.upper().startswith(b"* BYE"):
                    raise Lost(f"the server said goodbye: {line[:100]!r}")
            if between and between():
                break
        self.conn.sock.sendall(b"DONE\r\n")
        while True:
            line = self._line(reply_wait)
            if line is None:
                raise Lost("no answer to DONE")
            if line.startswith(tag):
                if not line[len(tag):].strip().upper().startswith(b"OK"):
                    raise Lost(f"IDLE ended badly: {line[:100]!r}")
                return
            if NEW_MAIL.match(line):
                on_new()

    def close(self) -> None:
        try:
            self.conn.shutdown()          # no LOGOUT: after a broken IDLE it would hang
        except Exception:  # noqa: BLE001
            pass


class Watcher:
    """Decides when to scan. Everything that touches the outside is passed in, so tests replace it."""

    def __init__(self, db_path: str, root: Path, slot=None, scan=None, connect=None, clock=time.monotonic,
                 urgent=None):
        """slot() claims the right to run a command: it returns release(line), or None while another one runs."""
        self.db_path, self.root, self.clock = db_path, Path(root), clock
        self.slot = slot or (lambda: lambda line: None)
        self._scan = scan or self._run_scan
        self._urgent = urgent or self._run_urgent
        self.last_urgent = clock() - URGENT_EVERY + FIRST_DELAY
        self._connect = connect or Inbox
        self.stop = threading.Event()
        self.new_since: float | None = None
        self.last_scan = clock() - EVERY + FIRST_DELAY
        self._waiting_noted = False
        self._connected_before = False
        self._uidnext = None
        self._spam_uidnext = None

    def look_in_spam(self, inbox) -> None:
        ask = getattr(inbox, "spam_uidnext", None)
        now = ask() if ask else None
        if now is None:
            return
        if self._spam_uidnext is not None and now != self._spam_uidnext:
            self.announced("new mail in the spam folder")
        self._spam_uidnext = now

    def note(self, message: str) -> None:
        try:
            (self.root / "logs").mkdir(exist_ok=True)
            with open(self.root / "logs" / "mailwatch.log", "a", encoding="utf-8") as f:
                f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}\n")
        except OSError:
            pass

    def announced(self, why: str = "new mail announced") -> None:
        if self.new_since is None:
            self.new_since = self.clock()
            self.note(why)

    def held_back(self) -> str:
        """Why a scan must not start now, or ""."""
        if availability.run_active(self.root):
            return "a bot run is going"
        return self.database_busy()

    def database_busy(self) -> str:
        path = Path(self.db_path)
        path = path if path.is_absolute() else self.root / path
        try:       # opened read-only: looking must never write, least of all during someone else's scan
            con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
            try:
                con.row_factory = sqlite3.Row
                con.execute("SELECT 1 FROM runs LIMIT 1")
                if availability.poll_running(SimpleNamespace(db=con)):
                    return "a job scan is going"
            finally:
                con.close()
        except sqlite3.Error as exc:       # a database that cannot be read is a reason to wait
            return f"the database did not open: {type(exc).__name__}"
        return ""

    def due(self) -> bool:
        now = self.clock()
        return (self.new_since is not None and now - self.new_since >= SETTLE) or now - self.last_scan >= EVERY

    def step(self) -> bool:
        """Scan if one is due and nothing is in the way. True when a scan ran."""
        if availability.run_active(self.root):
            self.urgent_step()
            return False
        if not self.due():
            return False
        why = self.held_back()
        release = None if why else self.slot()
        if release is None:
            if not self._waiting_noted:
                self.note(f"waiting to scan: {why or 'a dashboard command is running'}")
                self._waiting_noted = True
            return False
        self._waiting_noted = False
        announced, self.new_since = self.new_since, None
        self.last_scan = self.clock()
        result = "stopped"
        try:
            result = self._scan()
        except Exception as exc:  # noqa: BLE001 - the next one tries again
            result = f"failed: {type(exc).__name__}: {str(exc)[:160]}"
        finally:
            release(result)
            self.note(f"scan ({'new mail' if announced is not None else 'timed'}): {result}")
        return True

    def urgent_step(self) -> bool:
        """During a bot run: look for mail that cannot wait, when it is time. It takes no dashboard slot, because a run
        started from the dashboard holds that for hours."""
        now = self.clock()
        if now - self.last_urgent < URGENT_EVERY or self.database_busy():
            return False
        self.last_urgent = now
        try:
            result = self._urgent()
        except Exception as exc:  # noqa: BLE001 - the next one tries again
            result = f"failed: {type(exc).__name__}: {str(exc)[:160]}"
        self.note(f"scan (during a bot run): {result}")
        return True

    def _run_urgent(self) -> str:
        return self._run_scan("--urgent", timeout=URGENT_TIMEOUT)

    def _run_scan(self, *flags: str, timeout: float = SCAN_TIMEOUT) -> str:
        r = subprocess.run([sys.executable, "-m", "jobfinder", "--db", self.db_path, "mailscan", *flags], cwd=str(self.root),
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
        lines = [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()]
        first = next((ln for ln in lines if ln.startswith("Scanned ")), lines[-1] if lines else "")
        return first[:200] if r.returncode == 0 else f"exit {r.returncode}: {(lines or [r.stderr or ''])[-1][:200]}"

    def _between(self) -> bool:
        """Between two looks at an open IDLE: scan if one is due. True ends the IDLE: a bot run has started."""
        self.step()
        return availability.run_active(self.root)

    def _wait(self, seconds: float) -> None:
        """Let time pass with no connection, still doing the timed scans."""
        until = self.clock() + seconds
        while not self.stop.is_set() and self.clock() < until:
            self.step()
            self.stop.wait(max(0.0, min(TICK, until - self.clock())))

    def run(self) -> None:
        failures = 0
        while not self.stop.is_set():
            if availability.run_active(self.root):       # the bot reads sign-in codes: leave it the mailbox
                self._wait(TICK)
                continue
            creds = M.credentials()
            if not creds:
                self.stop.wait(EVERY)             # no mailbox set up: look again later
                continue
            inbox, since = None, None
            try:
                inbox = self._connect(creds)
                since = self.clock()
                if not inbox.can_idle():
                    self.note(f"the server has no IDLE; scanning every {EVERY // 60} minutes")
                    inbox.close()
                    inbox = None
                    self._wait(float("inf"))
                    break
                self.note("connected, waiting for new mail")
                # Nothing announces what arrived while there was no connection: the next email's number tells.
                if self._connected_before and (inbox.uidnext is None or inbox.uidnext != self._uidnext):
                    self.announced("mail may have arrived while there was no connection")
                self._connected_before, self._uidnext = True, inbox.uidnext
                while not self.stop.is_set() and not availability.run_active(self.root):
                    self.step()
                    self.look_in_spam(inbox)
                    inbox.idle(REISSUE, self.announced, stop=self.stop, between=self._between)
            except Exception as exc:  # noqa: BLE001 - reconnect, ever more slowly; the timed scan goes on
                if since is not None and self.clock() - since >= STEADY:
                    failures = 0
                pause = BACKOFF[min(failures, len(BACKOFF) - 1)]
                failures += 1
                self.note(f"connection lost ({type(exc).__name__}: {str(exc)[:120]}); again in {pause}s")
                if inbox:
                    inbox.close()
                    inbox = None
                self._wait(pause)
            finally:
                if inbox:
                    inbox.close()


def start(db_path: str, root: Path, slot=None) -> Watcher | None:
    """The dashboard's watcher thread, or None when it is switched off."""
    if not enabled():
        return None
    watcher = Watcher(db_path, root, slot=slot)
    threading.Thread(target=watcher.run, name="jobfinder-mailwatch", daemon=True).start()
    return watcher
