"""Record a posting as it is applied to, so it can be replayed offline."""
from __future__ import annotations

import json
import os
import re
import threading
import time
from urllib.parse import parse_qsl, quote, quote_plus, urlencode, urlparse

from .. import snapstore

SECRET_WINDOW = 90.0              # seconds after a password or code is typed in which no request body is kept
MAX_BODY = 15 * 1024 * 1024       # bytes: a larger response keeps its address only
MAX_IMAGE = 2 * 1024 * 1024
MAX_TEXT = 40000                  # characters of a page's text kept beside its HTML

NOISE = re.compile(
    r"google-analytics\.com|googletagmanager\.com|doubleclick\.net|googlesyndication\.com|googleadservices\.com|"
    r"connect\.facebook\.net|facebook\.com/tr|hotjar\.(?:com|io)|segment\.(?:io|com)|mixpanel\.com|amplitude\.com|"
    r"fullstory\.com|clarity\.ms|bat\.bing\.com|px\.ads\.linkedin\.com|snap\.licdn\.com|nr-data\.net|newrelic\.com|"
    r"browser-intake-[\w-]+\.datadoghq\.com|sentry\.io|bugsnag\.com|optimizely\.com|quantserve\.com|"
    r"scorecardresearch\.com|adsrvr\.org|taboola\.com|outbrain\.com|analytics\.tiktok\.com|ct\.pinterest\.com|"
    r"analytics\.twitter\.com|t\.co/i/|recaptcha|hcaptcha\.com|perimeterx|px-cdn\.net|px-cloud\.net|"
    r"challenges\.cloudflare\.com|kasada|demdex\.net|omtrdc\.net|adobedtm\.com|everesttech\.net|6sc\.co|"
    r"bounceexchange|qualified\.com|drift\.com|intercom(?:cdn)?\.(?:io|com)|zdassets\.com|"
    r"play\.google\.com/log|optimizationguide-pa\.googleapis\.com|safebrowsing\.googleapis\.com", re.I)

# Headers worth keeping on a response for replay; everything else (cookies, tokens, server noise) is dropped.
KEEP_RESPONSE_HEADERS = {"content-type", "location", "cache-control", "access-control-allow-origin",
                         "access-control-allow-credentials", "access-control-allow-headers",
                         "access-control-allow-methods", "access-control-expose-headers", "content-disposition",
                         "x-frame-options", "content-security-policy", "vary", "etag", "last-modified"}
KEEP_REQUEST_HEADERS = {"content-type", "accept", "x-requested-with", "referer", "origin"}
SECRET_KEY = re.compile(r"pass(?:word|wd|code)?$|^pwd$|password|^otp|one.?time|verification.?code|^mfa|^pin$|"
                        r"secret|^code$|security.?code|access.?token|refresh.?token|id.?token|^token$|csrf|xsrf",
                        re.I)

_LOCAL = threading.local()


def enabled(profile: dict | None = None) -> bool:
    if os.environ.get("JF_CAPTURE", "1") == "0":
        return False
    snap = (profile or {}).get("snapshots") or {}
    return snap.get("capture") is not False


def current() -> "Capture | None":
    return getattr(_LOCAL, "cap", None)


def secret(value: str | None) -> None:
    """A password or code about to be typed in this thread: blanked out of everything this posting's snapshot keeps."""
    cap = current()
    if cap is not None and value:
        cap.add_secret(str(value))


def mark_submit() -> None:
    cap = current()
    if cap is not None:
        cap.submit_seq = cap.seq
        cap.event("submit")


def page_state(page, n: int, plan: list[dict], label: str = "page", extra: dict | None = None) -> None:
    cap = current()
    if cap is not None:
        try:
            cap.page_state(page, n, plan, label, extra)
        except Exception as e:  # noqa: BLE001 - a snapshot never stops a run
            cap.notes.append(f"page_state {n}: {type(e).__name__}: {str(e)[:120]}")


def event(kind: str, detail: str = "") -> None:
    """A step of the application on the recording's timeline: a guide press, Next, Submit, a refusal, a repair pass."""
    cap = current()
    if cap is not None:
        try:
            cap.event(kind, detail)
        except Exception:  # noqa: BLE001
            pass


def then(what: str) -> None:
    """What happened after the last page record: moved on, the same page came back, Submit refused."""
    cap = current()
    if cap is not None and cap.pages and not cap.pages[-1].get("then"):
        cap.pages[-1]["then"] = what


def want(job: dict, mode: str, store_path: str | None, network: bool = True, persist: bool = True,
         mhtml: bool = True) -> None:
    """Ask for this thread's next posting to be recorded; `begin` starts it when the posting's tab opens."""
    _LOCAL.want = {"job": job, "mode": mode, "store_path": store_path, "network": network, "persist": persist,
                   "mhtml": mhtml}


def wanted() -> bool:
    return getattr(_LOCAL, "want", None) is not None


def unwant() -> None:
    _LOCAL.want = None


def begin(page, url: str) -> None:
    """Called by run._apply as soon as the posting's tab exists. Does nothing unless a recording was asked for."""
    w = getattr(_LOCAL, "want", None)
    if w is None or current() is not None:
        return
    start(page, w["job"], url, w["mode"], w["store_path"], network=w["network"], persist=w["persist"],
          mhtml=w.get("mhtml", True))


def last_manifest() -> dict | None:
    """The manifest of this thread's last finished recording (a replay reads its own steps here)."""
    return getattr(_LOCAL, "last", None)


def use_recorder(rec) -> None:
    """This thread's (a batch worker's) recorder; None for inline."""
    _LOCAL.recorder = rec


def start(page, job: dict, url: str, mode: str, store_path: str | None, network: bool = True,
          persist: bool = True, mhtml: bool = True) -> "Capture | None":
    """Begin recording this thread's posting. `network=False` records the bot's steps only (a replay's own run). With
    a recorder for this thread, the network is listened to on the recorder's own connection; if it cannot find the
    tab, inline as before, with a note."""
    rec = getattr(_LOCAL, "recorder", None) if network else None
    try:
        cap = Capture(page, job, url, mode, store_path, network=network, persist=persist, mhtml=mhtml,
                      attach=rec is None)
    except Exception:  # noqa: BLE001
        return None
    if rec is not None:
        try:
            from . import recorder as _recorder
            if rec.attach(_recorder.target_id(page), cap):
                cap.recorder = rec
            else:
                cap.notes.append("recorded inline: the recorder could not find the tab")
                cap._attach(page)
        except Exception as e:  # noqa: BLE001 - a recorder error never reaches the worker
            cap.notes.append(f"recorded inline: {type(e).__name__}")
            cap._attach(page)
    _LOCAL.cap = cap
    return cap


def finish(res: dict | None, log=None) -> str | None:
    """End this thread's recording. Queues the snapshot for the store (or returns the manifest's id with
    persist=False, the manifest itself in `.manifest`). Never raises."""
    cap = current()
    _LOCAL.cap = None
    if cap is None:
        return None
    try:
        sid = cap.finish(res or {}, log)
        _LOCAL.last = cap.manifest
        return sid
    except Exception as e:  # noqa: BLE001
        if log:
            log(f"   snapshot not saved: {type(e).__name__}: {str(e)[:120]}")
        return None


def drop() -> None:
    """Forget this thread's recording without saving it."""
    cap = current()
    _LOCAL.cap = None
    if cap is not None:
        cap.stop_listening()


# ---------------------------------------------------------------------------------------------------------------------

def _host(url: str) -> str:
    return (urlparse(url or "").hostname or "").lower()


def _identity(url: str) -> bool:
    try:
        from . import owner_session, signin
        host = _host(url)
        if signin.OWNER_SIGNIN.search(host):
            return True
        return any(owner_session.on_identity(url, s) for s in owner_session.SITES)
    except Exception:  # noqa: BLE001
        return False


def secret_forms(value: str) -> list[bytes]:
    """The ways a typed secret can appear in what a page sends or shows."""
    forms = {value, quote(value, safe=""), quote_plus(value), json.dumps(value)[1:-1]}
    return [f.encode("utf-8") for f in forms if f]


def redact(data: bytes, secrets: list[bytes]) -> bytes:
    for s in secrets:
        if s and s in data:
            data = data.replace(s, b"[secret]")
    return data


def scrub_headers(headers: dict, keep: set[str]) -> dict:
    return {k.lower(): v for k, v in (headers or {}).items()
            if k.lower() in keep and not re.search(r"cookie|auth|token|session", k, re.I)}


def scrub_post(body: bytes, content_type: str) -> bytes:
    """Values under keys named like a password, code or token are blanked (form, JSON and multipart bodies)."""
    ct = (content_type or "").lower()
    try:
        if "json" in ct or body[:1] in (b"{", b"["):
            obj = json.loads(body.decode("utf-8"))

            def walk(o):
                if isinstance(o, dict):
                    return {k: ("[secret]" if SECRET_KEY.search(str(k)) and not isinstance(v, (dict, list)) else walk(v))
                            for k, v in o.items()}
                if isinstance(o, list):
                    return [walk(v) for v in o]
                return o
            return json.dumps(walk(obj), separators=(",", ":")).encode("utf-8")
        if "x-www-form-urlencoded" in ct:
            pairs = parse_qsl(body.decode("utf-8"), keep_blank_values=True)
            return urlencode([(k, "[secret]" if SECRET_KEY.search(k) else v) for k, v in pairs]).encode("utf-8")
        if "multipart" in ct:
            return re.sub(rb'(name="[^"]*(?:pass|otp|token|secret|code)[^"]*"\r?\n(?:[^\r\n]*\r?\n)*?\r?\n)[^\r\n]*',
                          rb"\1[secret]", body, flags=re.I)
    except Exception:  # noqa: BLE001 - a body that does not parse is kept as it is (still redacted of secrets)
        pass
    return body


_DEEP_HTML_JS = """() => { const roots = []; const walk = r => { for (const e of r.querySelectorAll('*')) if (e.shadowRoot) {
    roots.push(e.shadowRoot); walk(e.shadowRoot); } }; walk(document);
  for (const box of document.querySelectorAll('input[type=password]')) box.setAttribute('value', '');
  if (roots.length && document.documentElement.getHTML)
    return '<!doctype html>' + document.documentElement.getHTML({shadowRoots: roots});
  return '<!doctype html>' + document.documentElement.outerHTML; }"""

_ENV_JS = """() => ({ua: navigator.userAgent, w: innerWidth, h: innerHeight, dpr: devicePixelRatio,
  tz: Intl.DateTimeFormat().resolvedOptions().timeZone, lang: navigator.language,
  langs: navigator.languages, platform: navigator.platform})"""


class Capture:
    def __init__(self, page, job: dict, url: str, mode: str, store_path: str | None, network: bool = True,
                 persist: bool = True, mhtml: bool = True, attach: bool = True):
        self.mhtml = mhtml
        self.page = page
        self.job = {"id": job.get("id"), "company": job.get("company"), "title": job.get("title"), "url": url,
                    "location": job.get("location"), "description": (job.get("description") or "")[:60000],
                    "posted_at": job.get("posted_at"),
                    # the role family picks the pay band (pay.band_for) and the resume page: a replay of Toshiba's
                    # posting without it asked $43 an hour where the run had asked $59.50
                    "variant": job.get("variant"), "score": job.get("score")}
        self.mode, self.store_path, self.network, self.persist = mode, store_path, network, persist
        self.started = time.time()
        self.id = snapstore.new_id(job.get("company"), self.started)
        self.requests: list[dict] = []
        self.pages: list[dict] = []
        self.blobs: dict[str, bytes] = {}
        self.secrets: list[bytes] = []
        self.secret_until = 0.0
        self.secret_from = 0.0              # when the current secret window opened (requests are judged by send time)
        self.recorder = None                # filler/recorder.py when the network is listened to off the worker
        self.submit_seq: int | None = None
        self.signin_seq: int | None = None   # where the last password or code was registered (replay starts after it)
        self.seq = 0
        self.notes: list[str] = []
        self.missing_bodies = 0
        self.spent = 0.0                  # seconds this recording added to the application (handlers, page copies)
        self.spent_net = 0.0
        self.spent_pages = 0.0
        self.env: dict = {}
        self.manifest: dict | None = None
        self._pages = []
        self._lock = threading.Lock()
        self._depth = threading.local()
        self.spent_parts = {"html": 0.0, "mhtml": 0.0, "shot": 0.0, "text": 0.0}
        self.events: list[dict] = []
        try:
            self.env = page.evaluate(_ENV_JS) or {}
            self.env["browser"] = page.context.browser.version if page.context.browser else None
        except Exception:  # noqa: BLE001
            pass
        if attach:
            self._attach(page)

    # -- network ------------------------------------------------------------------------------------------------------

    def _attach(self, page) -> None:
        if not self.network or page in self._pages:
            return
        self._pages.append(page)
        # "requestfinished", not "response": a body asked for when its response starts is waited for until it has all
        # arrived, and a streaming or held-open response then blocked the bot. At requestfinished the body is already
        # in Chrome.
        page.on("requestfinished", self._on_finished)
        page.on("requestfailed", self._on_failed)
        page.on("popup", self._attach)

    def detach(self) -> None:
        for p in self._pages:
            for ev, fn in (("requestfinished", self._on_finished), ("requestfailed", self._on_failed),
                           ("popup", self._attach)):
                try:
                    p.remove_listener(ev, fn)
                except Exception:  # noqa: BLE001
                    pass
        self._pages = []

    def stop_listening(self) -> None:
        """Remove the network listeners: on the recorder's thread when it holds them (its page objects are its own)."""
        if self.recorder is not None:
            try:
                self.recorder.detach(self)
            except Exception:  # noqa: BLE001
                pass
        else:
            self.detach()

    def add_secret(self, value: str) -> None:
        with self._lock:
            if time.time() > self.secret_until:
                self.secret_from = time.time()
            for f in secret_forms(value):
                if f not in self.secrets:
                    self.secrets.append(f)
            self.secret_until = time.time() + SECRET_WINDOW
            self.signin_seq = self.seq

    def _keep(self, data: bytes) -> str:
        data = redact(data, self.secrets)
        h = snapstore.digest(data)
        if h not in self.blobs and not snapstore.has_blob(h):
            self.blobs[h] = data
        return h

    def _entry(self, req, frame_url: str | None) -> dict:
        with self._lock:
            seq = self.seq
            self.seq += 1
        return {"seq": seq, "t": round(time.time() - self.started, 3), "method": req.method,
                "url": redact(req.url.encode("utf-8"), self.secrets).decode("utf-8", "replace"),
                "type": req.resource_type, "frame": frame_url, "nav": bool(req.is_navigation_request())}

    def _enter(self) -> bool:
        depth = getattr(self._depth, "n", 0)
        self._depth.n = depth + 1
        return depth == 0

    def _leave(self) -> None:
        self._depth.n = max(0, getattr(self._depth, "n", 1) - 1)

    def _on_finished(self, req) -> None:
        outer = self._enter()
        t0 = time.perf_counter()
        try:
            resp = req.response()
            if resp is not None:
                self._response(resp)
        except Exception as ex:  # noqa: BLE001
            self.notes.append(f"finished: {type(ex).__name__}: {str(ex)[:120]}")
        finally:
            self._leave()
            if outer:
                d = time.perf_counter() - t0
                self.spent += d
                self.spent_net += d

    def _response(self, resp) -> None:
        try:
            req = resp.request
            if _identity(req.url) or req.url.startswith(("data:", "blob:", "chrome-extension:")):
                return
            try:
                frame_url = req.frame.url
            except Exception:  # noqa: BLE001
                frame_url = None
            e = self._entry(req, frame_url)
            e["status"] = resp.status
            e["rh"] = scrub_headers(resp.headers, KEEP_RESPONSE_HEADERS)
            e["qh"] = scrub_headers(req.headers, KEEP_REQUEST_HEADERS)
            noise = bool(NOISE.search(req.url))
            e["noise"] = noise or None
            post = None
            try:
                post = req.post_data_buffer
            except Exception:  # noqa: BLE001
                post = None
            if post:
                # Judged by when the request was sent, not when it is handled (a recorder may handle it later).
                try:
                    sent = float((req.timing or {}).get("startTime") or 0) / 1000.0
                except Exception:  # noqa: BLE001
                    sent = 0.0
                in_window = sent > 0 and self.secret_from - 1 <= sent <= self.secret_until
                if time.time() < self.secret_until or in_window:
                    e["post_dropped"] = "sent while a password or code was being typed"
                else:
                    e["post"] = self._keep(scrub_post(post, e["qh"].get("content-type", "")))
            if noise or 300 <= resp.status < 400 or resp.status in (204, 304):
                self.requests.append(e)
                return
            size = int((resp.headers or {}).get("content-length") or 0)
            ctype = (resp.headers or {}).get("content-type", "")
            if size > MAX_BODY or ctype.startswith("video/") or (ctype.startswith("image/") and size > MAX_IMAGE):
                e["skipped"] = f"{size} bytes, {ctype}"
                self.requests.append(e)
                return
            try:
                body = resp.body()
            except Exception as ex:  # noqa: BLE001 - redirects, cached or evicted bodies
                e["no_body"] = type(ex).__name__
                self.missing_bodies += 1
                self.requests.append(e)
                return
            if len(body) > MAX_BODY:
                e["skipped"] = f"{len(body)} bytes"
            else:
                e["body"] = self._keep(body)
                e["size"] = len(body)
            self.requests.append(e)
        except Exception as ex:  # noqa: BLE001 - capture never stops a run
            self.notes.append(f"response: {type(ex).__name__}: {str(ex)[:120]}")

    def _on_failed(self, req) -> None:
        try:
            if _identity(req.url) or req.url.startswith(("data:", "blob:")):
                return
            e = self._entry(req, None)
            e["failed"] = (req.failure or "")[:120] if isinstance(req.failure, str) else str(req.failure)[:120]
            self.requests.append(e)
        except Exception:  # noqa: BLE001
            pass

    def event(self, kind: str, detail: str = "") -> None:
        detail = redact(str(detail or "").encode("utf-8"), self.secrets).decode("utf-8", "replace")[:200]
        self.events.append({"t": round(time.time() - self.started, 3), "seq": self.seq, "kind": kind,
                            **({"detail": detail} if detail else {})})

    def mask(self, text) -> str:
        """Form text passes through the secret list before it is kept."""
        return redact(str(text or "").encode("utf-8"), self.secrets).decode("utf-8", "replace")

    # -- pages --------------------------------------------------------------------------------------------------------

    def _steps(self, plan: list[dict]) -> list[dict]:
        from . import run as _run
        out = []
        for p in plan or []:
            q, r, f = p.get("q") or {}, p.get("res") or {}, p.get("field") or {}
            label = " ".join((q.get("label") or "").split())[:300]
            cat = r.get("category")
            value = r.get("value")
            if r.get("action") == "upload":
                value = "[file]"
            elif cat in _run.PRIVATE_CATEGORIES or _run.PRIVATE_LABEL.search(label):
                value = "[private]" if value not in (None, "", []) else value
            elif isinstance(value, (list, tuple)):
                value = [str(v)[:200] for v in value]
            elif value is not None:
                value = str(value)[:2000]
            out.append({"label": label, "kind": q.get("kind") or f.get("kind"), "required": bool(q.get("required")),
                        "options": [str(o)[:120] for o in (q.get("options") or [])[:80]], "action": r.get("action"),
                        "value": value, "category": cat,
                        "source": ("decided" if r.get("decided") else "model" if r.get("model_text") else
                                   "remembered" if r.get("remembered") else "known" if r.get("known_id") else
                                   r.get("method") or "bank"),
                        "verified": r.get("verified")})
        return out

    def _dom(self, page) -> dict:
        out: dict = {"url": None}
        try:
            out["url"] = redact(page.url.encode("utf-8"), self.secrets).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            pass
        if not self.persist:
            return out
        took: dict = {}
        out["took"] = took                # seconds per part of this copy
        tick = time.perf_counter()

        def lap(part: str) -> None:
            nonlocal tick
            now = time.perf_counter()
            took[part] = round(now - tick, 3)
            self.spent_parts[part] = self.spent_parts.get(part, 0.0) + (now - tick)
            tick = now
        try:
            html = page.evaluate(_DEEP_HTML_JS)
            if html:
                out["html"] = self._keep(html.encode("utf-8"))
        except Exception as e:  # noqa: BLE001
            self.notes.append(f"html: {type(e).__name__}")
        lap("html")
        try:
            if not self.mhtml:
                raise LookupError("MHTML copies are switched off (snapshots.mhtml)")
            cdp = page.context.new_cdp_session(page)
            try:
                data = cdp.send("Page.captureSnapshot", {"format": "mhtml"}).get("data")
            finally:
                cdp.detach()
            if data:
                out["mhtml"] = self._keep(data.encode("utf-8"))
        except LookupError:
            pass
        except Exception as e:  # noqa: BLE001
            self.notes.append(f"mhtml: {type(e).__name__}")
        lap("mhtml")
        try:
            out["shot"] = self._keep(page.screenshot(type="jpeg", quality=60, timeout=8000))
        except Exception as e:  # noqa: BLE001
            self.notes.append(f"screenshot: {type(e).__name__}")
        lap("shot")
        try:
            text = page.inner_text("body", timeout=5000)[:MAX_TEXT]
            out["text"] = self._keep(text.encode("utf-8"))
        except Exception:  # noqa: BLE001
            pass
        lap("text")
        return out

    def page_state(self, page, n: int, plan: list[dict], label: str = "page", extra: dict | None = None) -> None:
        outer = self._enter()
        t0 = time.perf_counter()
        try:
            self._page_state(page, n, plan, label, extra)
        finally:
            self._leave()
            if outer:
                d = time.perf_counter() - t0
                self.spent += d
                self.spent_pages += d

    def _page_state(self, page, n: int, plan: list[dict], label: str = "page", extra: dict | None = None) -> None:
        st = {"n": n, "label": label, "at": round(time.time() - self.started, 3), "seq": self.seq,
              "steps": self._steps(plan)}
        if extra:
            st.update(extra)
        st.update(self._dom(page))
        self.pages.append(st)

    # -- end ----------------------------------------------------------------------------------------------------------

    def _final_redaction(self, manifest: dict) -> None:
        """A secret registered after a body was kept: blank it there too and point the manifest at the new blob."""
        if not self.secrets:
            return
        moved = {}
        for h, data in list(self.blobs.items()):
            clean = redact(data, self.secrets)
            if clean != data:
                del self.blobs[h]
                nh = snapstore.digest(clean)
                self.blobs[nh] = clean
                moved[h] = nh
        if not moved:
            return
        for r in manifest["requests"]:
            for k in ("body", "post"):
                if r.get(k) in moved:
                    r[k] = moved[r[k]]
        for pg in [*manifest["pages"], manifest.get("final") or {}]:
            for k in ("html", "mhtml", "shot", "text"):
                if pg.get(k) in moved:
                    pg[k] = moved[pg[k]]

    def finish(self, res: dict, log=None) -> str | None:
        final = None
        page = res.get("page") or self.page
        try:
            if page is not None and not page.is_closed():
                final = {"label": "final", "at": round(time.time() - self.started, 3), "seq": self.seq}
                final.update(self._dom(page))
        except Exception:  # noqa: BLE001
            final = None
        self.stop_listening()
        from . import run as _run
        stuck = [_run._mask_row(r, self.mask) for r in (res.get("_stuck_done") or [])]
        if final is not None and stuck:
            final["marked"] = stuck
        code = None
        if res.get("outcome") not in ("submitted", "walked"):
            try:
                from .. import ledgercode
                code = ledgercode.code_for(str(res.get("reason") or ""), self.job.get("company") or "")
            except Exception:  # noqa: BLE001
                code = None
        manifest = {
            "version": 2, "id": self.id, "kind": "full" if self.network else "steps", "mode": self.mode,
            "job": {**self.job, "platform": _run.platform_of(self.job.get("url") or "")},
            "outcome": res.get("outcome"), "reason": str(res.get("reason") or "")[:500],
            "started_at": self.started, "ended_at": time.time(), "env": self.env,
            "signed_in": bool(self.secrets), "submit_seq": self.submit_seq, "signin_seq": self.signin_seq,
            "requests": self.requests, "pages": self.pages, "final": final, "notes": self.notes[:40],
            # version 2: what happened, not only what was planned
            "code": code, "held": res.get("_held"), "stuck": stuck, "slow": res.get("_slow") or [],
            "events": self.events, "recorder": self.recorder is not None,
            "stats": {"requests": len(self.requests), "bodies": sum(1 for r in self.requests if r.get("body")),
                      "missing_bodies": self.missing_bodies, "new_blob_bytes": sum(len(b) for b in self.blobs.values()),
                      "capture_seconds": round(self.spent, 2), "capture_network_seconds": round(self.spent_net, 2),
                      "capture_page_seconds": round(self.spent_pages, 2),
                      "capture_part_seconds": {k: round(v, 2) for k, v in self.spent_parts.items()},
                      "seconds": round(time.time() - self.started, 1)},
        }
        self._final_redaction(manifest)
        self.manifest = manifest
        if not self.persist or not self.store_path:
            return self.id
        snapstore.submit(self.store_path, manifest, self.blobs)
        if log:
            log(f"   snapshot: {self.id} ({len(self.requests)} responses, {len(self.pages)} pages"
                + (", Submit recorded" if self.submit_seq is not None else "") + ")")
        return self.id
