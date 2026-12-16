"""A recorder of its own per batch worker."""
from __future__ import annotations

import os
import queue
import threading
import time
from pathlib import Path

_LOCAL_YAML = Path(__file__).resolve().parents[2] / "answers.local.yaml"


def enabled() -> bool:
    """Off unless `snapshots.recorder: true` (or JF_RECORDER=1)."""
    env = os.environ.get("JF_RECORDER")
    if env in ("0", "1"):
        return env == "1"
    try:
        import yaml
        snap = (yaml.safe_load(_LOCAL_YAML.read_text(encoding="utf-8")) or {}).get("snapshots") or {}
        return snap.get("recorder") is True
    except Exception:  # noqa: BLE001
        return False


def target_id(page) -> str | None:
    """The CDP target id of a tab (read on the thread that owns the page object)."""
    try:
        cdp = page.context.new_cdp_session(page)
        try:
            return cdp.send("Target.getTargetInfo")["targetInfo"]["targetId"]
        finally:
            cdp.detach()
    except Exception:  # noqa: BLE001
        return None


class Recorder:
    """One worker's recorder. attach(target, cap) starts listening on that tab for the recording `cap`; detach(cap)
    stops (and is waited for, so the recording is complete when the worker finishes it); stop() ends the thread."""

    def __init__(self, port: int, log=None):
        self.port, self.log = port, log
        self.ok = False
        self.error = ""
        self._q: queue.Queue = queue.Queue()
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._caps: dict = {}                      # Capture -> the recorder's page object for its tab
        self._ids: dict = {}                       # recorder page -> target id (cache)
        self._thread = threading.Thread(target=self._run, name=f"recorder-{port}", daemon=True)

    # -- the worker's side ------------------------------------------------------------------------------------------

    def start(self, timeout: float = 20.0) -> bool:
        self._thread.start()
        self._ready.wait(timeout)
        return self.ok

    def _call(self, kind: str, *args, timeout: float = 10.0):
        if not self.ok or not self._thread.is_alive():
            return None
        box: dict = {}
        done = threading.Event()
        self._q.put((kind, args, box, done))
        if not done.wait(timeout):
            return None
        return box.get("result")

    def attach(self, target: str, cap) -> bool:
        return bool(target) and bool(self._call("attach", target, cap, timeout=10.0))

    def detach(self, cap) -> None:
        self._call("detach", cap, timeout=10.0)

    def stop(self, timeout: float = 120.0) -> None:
        """Let attached recordings finish (each is detached by its own finish), then end the thread."""
        self._stop.set()
        self._thread.join(timeout)

    # -- the recorder's thread --------------------------------------------------------------------------------------

    def _run(self) -> None:
        pw = browser = None
        try:
            from playwright.sync_api import sync_playwright
            from .browser import endpoint, guard_dead_driver, keep_driver_reading
            keep_driver_reading()
            guard_dead_driver()                    # a call after its driver ended raises, never spins
            pw = sync_playwright().start()
            browser = pw.chromium.connect_over_cdp(endpoint(self.port))
            self.browser = browser
            self.ok = True
        except Exception as e:  # noqa: BLE001
            self.error = f"{type(e).__name__}: {str(e)[:120]}"
            self.ok = False
        finally:
            self._ready.set()
        if not self.ok:
            if pw is not None:
                try:
                    pw.stop()
                except Exception:  # noqa: BLE001
                    pass
            return
        try:
            while not (self._stop.is_set() and not self._caps and self._q.empty()):
                try:
                    cmd = self._q.get_nowait()
                except queue.Empty:
                    cmd = None
                if cmd is not None:
                    self._handle(*cmd)
                # Always: a connection made over CDP holds every new tab until it lets it start, so a recorder that
                # stopped delivering events between postings left the worker's next tab blank.
                self._pump()
        except Exception as e:  # noqa: BLE001 - a recorder error never reaches the worker
            self.error = f"{type(e).__name__}: {str(e)[:120]}"
        finally:
            for cap in list(self._caps):
                try:
                    cap.detach()
                except Exception:  # noqa: BLE001
                    pass
            self._caps.clear()
            try:
                browser.close()                     # disconnects this connection only; the tabs stay in Chrome
            except Exception:  # noqa: BLE001
                pass
            try:
                pw.stop()
            except Exception:  # noqa: BLE001
                pass

    def _pump(self) -> None:
        """Let Playwright deliver this connection's events: the recording's handlers, and the start of every new tab
        (which this connection must release). Any open page serves; with none, a short sleep."""
        pages = list(self._caps.values())
        try:
            pages += [pg for ctx in self.browser.contexts for pg in ctx.pages]
        except Exception:  # noqa: BLE001
            pass
        for pg in pages:
            try:
                if not pg.is_closed():
                    pg.wait_for_timeout(40)
                    return
            except Exception:  # noqa: BLE001
                continue
        time.sleep(0.04)

    def _find(self, target: str):
        for _ in range(30):                          # a new tab can take a moment to show in this connection
            for ctx in self.browser.contexts:
                for pg in ctx.pages:
                    tid = self._ids.get(pg)
                    if tid is None:
                        tid = target_id(pg)
                        if tid:
                            self._ids[pg] = tid
                    if tid == target:
                        return pg
            time.sleep(0.1)
        return None

    def _handle(self, kind: str, args: tuple, box: dict, done: threading.Event) -> None:
        try:
            if kind == "attach":
                target, cap = args
                pg = self._find(target)
                if pg is None:
                    box["result"] = False
                else:
                    cap._attach(pg)
                    self._caps[cap] = pg
                    box["result"] = True
            elif kind == "detach":
                (cap,) = args
                try:
                    # the last responses already finished are delivered before the listeners go
                    pg = self._caps.get(cap)
                    if pg is not None and not pg.is_closed():
                        pg.wait_for_timeout(150)
                except Exception:  # noqa: BLE001
                    pass
                try:
                    cap.detach()
                finally:
                    self._caps.pop(cap, None)
                box["result"] = True
        except Exception as e:  # noqa: BLE001
            box["result"] = False
            box["error"] = f"{type(e).__name__}: {str(e)[:120]}"
        finally:
            done.set()


def start_for(port: int | None, log=None) -> "Recorder | None":
    """A started recorder for this worker's Chrome, or None (switched off, no port, or it could not connect)."""
    if not port or not enabled():
        return None
    rec = Recorder(port, log)
    if rec.start():
        return rec
    if log:
        log(f"   recorder not started ({rec.error or 'no connection'}); recording inline")
    return None
