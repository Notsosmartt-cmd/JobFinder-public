"""The bot's Chrome: a separate profile with remote debugging, driven by
Playwright over the DevTools Protocol.

Chrome (136 and later) refuses remote debugging on the everyday profile, so the bot uses its own profile folder."""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import urllib.request
from importlib.util import find_spec
from pathlib import Path
from urllib.parse import urlsplit

PORT = int(os.environ.get("JOBFINDER_CHROME_PORT", "9333"))
PROFILE = Path(os.environ.get("JOBFINDER_CHROME_PROFILE",
                              Path(os.environ.get("LOCALAPPDATA", Path.home())) / "JobFinder" / "chrome-profile"))
CHROME_PATHS = [
    Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Google/Chrome/Application/chrome.exe",
    Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Google/Chrome/Application/chrome.exe",
    Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
]
CONNECT_TIMEOUT_MS = 40_000      # a healthy Chrome is attached in a second or two, one with fifty tabs in a few
SILENT_SECONDS = 10.0            # a tab that cannot run `1` in this long, asked twice, is stuck
# Each posting in a window of its own, opened behind; JF_WINDOW_PER_POSTING=0 turns it off. The bot's windows may be
# covered, never minimized: a minimized window is slowed like a background tab.
WINDOW_PER_POSTING = os.environ.get("JF_WINDOW_PER_POSTING", "1") != "0"
# Which worker's connection holds each tab (Chrome target id -> the Session's id): workers are threads of one process,
# and no two may ever drive the same tab.
_OWNERS: dict[str, int] = {}
_OWNERS_LOCK = threading.Lock()


# Playwright's driver must go on answering Chrome while its worker's thread is away (an idle worker, a wait for mail,
# a lock, the model): a driver stuck writing to that thread left every new tab of the bot's Chrome unloaded, for all
# four workers. driver_pipe.js says how; JF_DRIVER_PIPE=0 turns it off.
DRIVER_PIPE = Path(__file__).with_name("driver_pipe.js")
DRIVER_LOG = Path(__file__).resolve().parents[2] / "logs" / "driver_exits.log"


def keep_driver_reading() -> None:
    """Have every Playwright driver started from now on load driver_pipe.js (the file acts in a driver only)."""
    if os.environ.get("JF_DRIVER_PIPE") == "0":
        return
    hook = f'--require "{DRIVER_PIPE.as_posix()}"'
    have = os.environ.get("NODE_OPTIONS", "")
    if hook not in have:
        os.environ["NODE_OPTIONS"] = f"{have} {hook}".strip()
    os.environ.setdefault("JF_DRIVER_LOG", str(DRIVER_LOG))       # why a driver ended, when it was not asked to


# What every Playwright call says once its driver has ended.
DRIVER_ENDED = "Connection closed while reading from the driver"


def guard_dead_driver() -> None:
    """Make a call on a connection whose driver has ended raise, never spin. A sync call waits by handing control to
    the connection's dispatcher fiber until its answer is in. Once the driver has gone the fiber ends a moment
    later, and handing control to an ended fiber comes straight back: the call loops forever on one core."""
    try:
        import greenlet
        from playwright._impl import _greenlets
        from playwright._impl._errors import Error
    except Exception:  # noqa: BLE001 - another Playwright layout: nothing to guard
        return
    cls = _greenlets.MainGreenlet
    if getattr(cls, "_jf_guarded", False):
        return
    plain = greenlet.greenlet.switch

    def switch(self, *args, **kwargs):
        if self.dead:
            raise Error(f"{DRIVER_ENDED} (its driver has ended)")
        return plain(self, *args, **kwargs)
    cls.switch = switch
    cls._jf_guarded = True


def driver_ended(pw) -> bool:
    """Whether a Playwright connection's driver has gone (its process ended or its output closed). Asked without a call,
    which could not be answered. False when it cannot be told."""
    try:
        conn = pw._impl_obj._connection
    except AttributeError:
        return False
    try:
        if conn._dispatcher_fiber.dead:
            return True
        return conn._transport.on_error_future.done()
    except Exception:  # noqa: BLE001
        return False


def _drop_dead(pw) -> None:
    """Let go of a connection whose driver has ended. Playwright's own stop() cannot run: it hands control to the ended
    fiber. The driver process is ended if it lingers, and this thread's event loop is closed and unset, so the next
    connection made on this thread starts a loop of its own instead of taking the dead one's."""
    import asyncio
    conn = pw._impl_obj._connection
    proc = getattr(conn._transport, "_proc", None)
    try:
        if proc is not None and proc.returncode is None:
            proc.kill()
    except Exception:  # noqa: BLE001
        pass
    import warnings
    loop = conn._loop
    try:
        if asyncio._get_running_loop() is loop:
            asyncio._set_running_loop(None)
    except Exception:  # noqa: BLE001
        pass
    try:
        # The calls made after the driver ended are still pending: cancelled and given at most 2 s to finish, so that
        # closing the loop does not print a warning for each into the batch's output.
        tasks = [t for t in asyncio.all_tasks(loop) if not t.done()]
        for task in tasks:
            task.cancel()
        if tasks and not loop.is_closed() and not loop.is_running():
            loop.run_until_complete(asyncio.wait(tasks, timeout=2))
    except Exception:  # noqa: BLE001
        pass
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            loop.close()
    except Exception:  # noqa: BLE001
        pass


def target_id(context, page) -> str | None:
    """Chrome's own id for a page's tab, or None when it cannot be asked."""
    try:
        s = context.new_cdp_session(page)
        try:
            return s.send("Target.getTargetInfo")["targetInfo"]["targetId"]
        finally:
            s.detach()
    except Exception:  # noqa: BLE001
        return None


def chrome_exe() -> Path:
    for p in CHROME_PATHS:
        if p.exists():
            return p
    raise FileNotFoundError("Google Chrome not found; set JOBFINDER_CHROME to its chrome.exe")


def endpoint(port: int = PORT) -> str:
    return f"http://127.0.0.1:{port}"


def running(port: int = PORT) -> bool:
    try:
        with urllib.request.urlopen(endpoint(port) + "/json/version", timeout=2) as r:
            return "webSocketDebuggerUrl" in json.loads(r.read().decode())
    except Exception:  # noqa: BLE001
        return False


def launch(port: int = PORT, profile: Path = PROFILE, url: str | None = None, headless: bool = False,
           wait: float = 15.0) -> None:
    """Start the bot's Chrome if it is not already listening on `port`."""
    if running(port):
        return
    profile.mkdir(parents=True, exist_ok=True)
    exe = Path(os.environ.get("JOBFINDER_CHROME", "")) if os.environ.get("JOBFINDER_CHROME") else chrome_exe()
    args = [str(exe), f"--remote-debugging-port={port}", "--remote-debugging-address=127.0.0.1",
            f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check"]
    if headless:
        args.append("--headless=new")
    if url:
        args.append(url)
    subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    end = time.time() + wait
    while time.time() < end:
        if running(port):
            return
        time.sleep(0.3)
    raise RuntimeError(f"Chrome did not open its debugging port {port}")


def close_tab(port: int, target: str) -> bool:
    """Close a tab over the DevTools port, which works when the tab's own page does not."""
    try:
        with urllib.request.urlopen(f"{endpoint(port)}/json/close/{target}", timeout=10) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def page_answers(port: int, target: str, timeout: float | None = None) -> bool:
    """Whether the tab's page still runs a one-line script, asked over its own DevTools socket (not Playwright, whose
    connection the stuck call holds). Wolverine: six silent minutes were the bot's own long wait loop on a live
    page, and closing the tab cut real work; only a page that does not answer is closed."""
    timeout = timeout or SILENT_SECONDS
    try:
        import websocket
        ws = websocket.create_connection(f"ws://127.0.0.1:{port}/devtools/page/{target}", timeout=timeout)
    except Exception:  # noqa: BLE001 - cannot reach the page at all
        return False
    try:
        ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate", "params": {"expression": "1", "returnByValue": True}}))
        end = time.time() + timeout
        while time.time() < end:
            if json.loads(ws.recv()).get("id") == 1:
                return True
        return False
    except Exception:  # noqa: BLE001 - a timeout: the page does not answer
        return False
    finally:
        try:
            ws.close()
        except Exception:  # noqa: BLE001
            pass


def close_silent_tabs(port: int = PORT, wait: float | None = None, say=print) -> int:
    """Close every tab whose page answers nothing, and say how many. Playwright attaches to all of Chrome's tabs and
    waits for each, so one frozen tab keeps a whole run from starting. A tab is asked twice, so a page that is only
    busy is kept. The log names the site only: an address can carry a one-time link."""
    wait = wait or SILENT_SECONDS
    if find_spec("websocket") is None:                  # nothing can be asked, so nothing is closed
        return 0
    try:
        with urllib.request.urlopen(endpoint(port) + "/json/list", timeout=10) as r:
            pages = [t for t in json.loads(r.read().decode()) if t.get("type") == "page"]
    except Exception:  # noqa: BLE001
        return 0
    silent = [t for t in pages if not page_answers(port, t["id"], wait)]
    silent = [t for t in silent if not page_answers(port, t["id"], wait)]
    if silent and len(silent) == len(pages):            # closing the last tab would end Chrome
        try:
            new = urllib.request.Request(endpoint(port) + "/json/new?about:blank", method="PUT")
            urllib.request.urlopen(new, timeout=10).close()
        except Exception:  # noqa: BLE001
            pass
    closed = 0
    for t in silent:
        if close_tab(port, t["id"]):
            closed += 1
            where = urlsplit(t.get("url") or "")
            say(f"Chrome: closed a tab that answered nothing for {2 * wait:.0f} s ({where.scheme}://{where.netloc})")
    return closed


def end_chrome(port: int = PORT) -> bool:
    """End the bot's Chrome that listens on `port` (its main process only; Chrome ends its children)."""
    import psutil
    flag = f"--remote-debugging-port={port}"
    for proc in psutil.process_iter(["name", "cmdline"]):
        try:
            cmd = proc.info.get("cmdline") or []
            if flag in cmd and not any(c.startswith("--type=") for c in cmd):
                proc.kill()
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


class Session:
    """A Playwright connection to the bot's Chrome. Use as a context manager."""

    def __init__(self, port: int = PORT, headless: bool = False, profile: Path = PROFILE, may_restart: bool = True):
        self.port, self.headless, self.profile = port, headless, profile
        self.may_restart = may_restart      # False when other connections are at work in this Chrome
        self._pw = self.browser = self.context = None

    def __enter__(self) -> "Session":
        from playwright.sync_api import sync_playwright
        launch(self.port, profile=self.profile, headless=self.headless)
        keep_driver_reading()
        guard_dead_driver()
        self._pw = sync_playwright().start()
        try:
            self.browser = self._attach()
        except Exception:
            self.__exit__()
            raise
        self.context = self.browser.contexts[0] if self.browser.contexts else self.browser.new_context()
        return self

    def _connect(self):
        return self._pw.chromium.connect_over_cdp(endpoint(self.port), timeout=CONNECT_TIMEOUT_MS)

    def _attach(self):
        try:
            return self._connect()
        except Exception as e:  # noqa: BLE001
            first = e
        print(f"Chrome did not take the connection ({type(first).__name__}); looking for a stuck tab")
        if close_silent_tabs(self.port):
            try:
                return self._connect()
            except Exception:  # noqa: BLE001 - restarted below
                pass
        if not (self.may_restart and end_chrome(self.port)):
            raise first
        print("Chrome was ended and is started again")
        end = time.time() + 15
        while running(self.port) and time.time() < end:
            time.sleep(0.3)
        launch(self.port, profile=self.profile, headless=self.headless)
        return self._connect()

    def new_page(self, window: bool | None = None):
        if not (WINDOW_PER_POSTING if window is None else window):
            return self._claimed(self.context.new_page())
        # The window is found by the id Chrome gave it, never as "the next page that appears": every worker's
        # connection sees every new tab, and four workers opening windows in the same second took each other's.
        try:
            before = set(self.context.pages)
            cdp = self.browser.new_browser_cdp_session()
            try:
                target = cdp.send("Target.createTarget",
                                  {"url": "about:blank", "newWindow": True, "background": True})["targetId"]
            finally:
                try:
                    cdp.detach()
                except Exception:  # noqa: BLE001
                    pass
        except Exception:  # noqa: BLE001 - an older Chrome, or one that refuses windows: a tab as before
            return self._claimed(self.context.new_page())
        checked = set(before)
        end = time.monotonic() + 15
        while time.monotonic() < end:
            for p in list(self.context.pages):
                if p in checked:
                    continue
                checked.add(p)
                if target_id(self.context, p) == target:
                    return self._claimed(p)
            try:
                self.context.wait_for_event("page", timeout=max(100, int((end - time.monotonic()) * 1000)))
            except Exception:  # noqa: BLE001 - no new page in time: looked for once more, then given up
                pass
        close_tab(self.port, target)                  # never found: the window is not left behind
        return self._claimed(self.context.new_page())

    def _claimed(self, page):
        """The page, registered as this worker's. A page another worker of this process holds is never handed out."""
        tid = target_id(self.context, page)
        if tid is None:
            return page
        with _OWNERS_LOCK:
            holder = _OWNERS.get(tid)
            if holder is not None and holder != id(self):
                raise RuntimeError("the new page belongs to another worker")
            _OWNERS[tid] = id(self)

        def release(*_):
            with _OWNERS_LOCK:
                if _OWNERS.get(tid) == id(self):
                    _OWNERS.pop(tid, None)
        try:
            page.on("close", release)
        except Exception:  # noqa: BLE001
            pass
        return page

    def driver_ended(self) -> bool:
        """This connection's Playwright driver has gone: every call on it fails, and the connection must be made again
        (run.healthy). Chrome itself may be fine."""
        return self._pw is not None and driver_ended(self._pw)

    def shutdown(self) -> None:
        """Close the whole Chrome."""
        try:
            self.browser.new_browser_cdp_session().send("Browser.close")
        except Exception:  # noqa: BLE001
            pass

    def __exit__(self, *exc) -> None:
        # Leave Chrome open; just disconnect.
        try:
            if self.driver_ended():
                _drop_dead(self._pw)
            else:
                self._pw.stop()
        except Exception:  # noqa: BLE001
            pass
