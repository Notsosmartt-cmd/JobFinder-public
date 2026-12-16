"""Replay a recorded posting offline and score it against the live run."""
from __future__ import annotations

import contextlib
import difflib
import json
import os
import re
import shutil
import socket
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

from . import snapstore

VOLATILE_PARAM = re.compile(r"^(?:_|t|ts|time|timestamp|cb|cachebust(?:er)?|nocache|nonce|rand(?:om)?|rnd|"
                            r"_dc|_t|__t|cache|uuid|requestid|reqid|correlationid|traceid|clientrequestid)$", re.I)
VOLATILE_VALUE = re.compile(r"^\d{10,13}$|^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
VOLATILE_KEY = re.compile(r"csrf|xsrf|token|nonce|timestamp|^ts$|^t$|^_$|requestid|correlationid|traceid|"
                          r"clientrequestid|sessionid|^time$|^now$", re.I)
LOCAL_TOOLING = re.compile(r"^https?://(?:127\.0\.0\.1|localhost):\d+/json(?:/|$)")
CHROME_OWN = re.compile(r"^https://(?:play\.google\.com/log|update\.googleapis\.com|clients\d?\.google\.com|"
                        r"optimizationguide-pa\.googleapis\.com|safebrowsing\.googleapis\.com)")
STATIC_TYPES = {"script", "stylesheet", "font", "image", "media", "manifest", "texttrack", "other"}
NOISE = None          # filled from capture.NOISE on first use (capture imports Playwright-free modules only)


def _noise():
    global NOISE
    if NOISE is None:
        from .filler import capture
        NOISE = capture.NOISE
    return NOISE


def norm_url(url: str) -> str:
    """The address with cache-busters, nonces, timestamps and UUID-valued parameters left out, parameters sorted."""
    p = urlparse(url)
    q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
         if not VOLATILE_PARAM.match(k) and not VOLATILE_VALUE.match(v)]
    return urlunparse((p.scheme, p.netloc.lower(), p.path, "", urlencode(sorted(q)), ""))


def path_key(url: str) -> str:
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc.lower()}{p.path}"


def origin(url: str) -> str:
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc.lower()}"


def norm_body(body: bytes | None, ctype: str = "") -> str:
    """A key for a request body with tokens, timestamps and request ids left out."""
    if not body:
        return ""
    ct = (ctype or "").lower()
    try:
        if "json" in ct or body[:1] in (b"{", b"["):
            obj = json.loads(body.decode("utf-8"))

            def walk(o):
                if isinstance(o, dict):
                    return {k: walk(v) for k, v in sorted(o.items()) if not VOLATILE_KEY.search(str(k))}
                if isinstance(o, list):
                    return [walk(v) for v in o]
                if isinstance(o, str) and VOLATILE_VALUE.match(o):
                    return ""
                return o
            return snapstore.digest(json.dumps(walk(obj), sort_keys=True).encode())
        if "x-www-form-urlencoded" in ct:
            pairs = sorted((k, v) for k, v in parse_qsl(body.decode("utf-8"), keep_blank_values=True)
                           if not VOLATILE_KEY.search(k))
            return snapstore.digest(urlencode(pairs).encode())
    except Exception:  # noqa: BLE001
        pass
    return snapstore.digest(body)


def flat_fields(body: bytes | None, ctype: str = "") -> dict[str, str]:
    """A submission's fields as name -> value (JSON flattened with dotted names, form and multipart bodies by name;
    a file part by its file name), for comparing what the bot sends with what went to the employer."""
    out: dict[str, str] = {}
    if not body:
        return out
    ct = (ctype or "").lower()
    try:
        if "json" in ct or body[:1] in (b"{", b"["):
            def walk(o, pre=""):
                if isinstance(o, dict):
                    for k, v in o.items():
                        walk(v, f"{pre}.{k}" if pre else str(k))
                elif isinstance(o, list):
                    for i, v in enumerate(o):
                        walk(v, f"{pre}[{i}]")
                else:
                    out[pre] = "" if o is None else str(o)
            walk(json.loads(body.decode("utf-8")))
            return out
        if "x-www-form-urlencoded" in ct:
            for k, v in parse_qsl(body.decode("utf-8"), keep_blank_values=True):
                out[k] = v if k not in out else f"{out[k]}|{v}"
            return out
        if "multipart" in ct:
            for part in re.split(rb"\r?\n--[^\r\n]*\r?\n", b"\n" + body):
                m = re.search(rb'name="([^"]*)"(?:; filename="([^"]*)")?', part)
                if not m:
                    continue
                name = m.group(1).decode("utf-8", "replace")
                if m.group(2) is not None:
                    out[name] = "[file " + m.group(2).decode("utf-8", "replace") + "]"
                else:
                    val = re.split(rb"\r?\n\r?\n", part, maxsplit=1)
                    out[name] = val[1].strip().decode("utf-8", "replace")[:500] if len(val) > 1 else ""
            return out
    except Exception:  # noqa: BLE001
        pass
    out["(body)"] = snapstore.digest(body)[:16]
    return out


def compare_fields(live: dict[str, str], replayed: dict[str, str]) -> list[dict]:
    diffs = []
    for k in sorted(set(live) | set(replayed)):
        if VOLATILE_KEY.search(k.rsplit(".", 1)[-1]):
            continue
        a, b = live.get(k), replayed.get(k)
        if a == "[secret]" or b == "[secret]":
            continue
        if a != b:
            diffs.append({"field": k, "live": a, "replay": b})
    return diffs


# ---------------------------------------------------------------------------------------------------------------------
# serving a recording
# ---------------------------------------------------------------------------------------------------------------------

_DROP_HEADERS = {"content-length", "content-encoding", "transfer-encoding", "content-security-policy",
                 "content-security-policy-report-only"}


def _serve_headers(hit: dict) -> dict:
    """A recorded response's headers as Chrome will take them back. Repeated headers arrive joined by line breaks
    (Google's careers page sends three security policies), and Chrome silently refused that value: the page never
    loaded. A security policy is not needed offline."""
    return {k: ", ".join(x.strip() for x in str(v).splitlines() if x.strip())
            for k, v in (hit.get("rh") or {}).items() if k not in _DROP_HEADERS}


class Router:
    def __init__(self, manifest: dict, start_at: int | None = None):
        self.m = manifest
        # A signed-in recording replays from its first form page: an address answered before and after sign-in starts
        # at its first answer from `start_at` on, or the form page draws the sign-in page again.
        self.start_at = start_at
        self.entries = [r for r in manifest.get("requests") or [] if r.get("status") is not None and not r.get("noise")]
        self.exact: dict[tuple, list] = {}
        self.norm: dict[tuple, list] = {}
        self.path: dict[tuple, list] = {}
        self.docs: dict[str, list] = {}
        self.cursor: dict[tuple, int] = {}
        self.blob_cache: dict[str, bytes | None] = {}
        self.served = {"exact": 0, "normal": 0, "path": 0, "document": 0, "approximate": 0, "noise": 0,
                       "missing": 0, "no_body": 0}
        self.missing: list[str] = []
        self.outgoing: list[dict] = []          # requests with a body sent after Submit was pressed in the replay
        for r in self.entries:
            post = self._blob(r["post"]) if r.get("post") else None
            ct = (r.get("qh") or {}).get("content-type", "")
            self.exact.setdefault((r["method"], r["url"], snapstore.digest(post) if post else ""), []).append(r)
            self.norm.setdefault((r["method"], norm_url(r["url"]), norm_body(post, ct)), []).append(r)
            self.path.setdefault((r["method"], path_key(r["url"])), []).append(r)
            if r.get("type") == "document" and r.get("body") and 200 <= r["status"] < 300:
                self.docs.setdefault(origin(r["url"]), []).append(r)

    def _blob(self, h: str | None) -> bytes | None:
        if not h:
            return None
        if h not in self.blob_cache:
            self.blob_cache[h] = snapstore.get_blob(h)
        return self.blob_cache[h]

    def _take(self, key: tuple, table: dict) -> dict | None:
        rows = table.get(key)
        if not rows:
            return None
        i = self.cursor.get((id(table), key))
        if i is None:
            i = next((k for k, r in enumerate(rows) if (r.get("seq") or 0) >= self.start_at), 0)                 if self.start_at is not None else 0
        self.cursor[(id(table), key)] = i + 1
        return rows[min(i, len(rows) - 1)]

    def find(self, method: str, url: str, post: bytes | None, ctype: str, rtype: str) -> tuple[dict | None, str]:
        hit = self._take((method, url, snapstore.digest(post) if post else ""), self.exact)
        if hit:
            return hit, "exact"
        hit = self._take((method, norm_url(url), norm_body(post, ctype)), self.norm)
        if hit:
            return hit, "normal"
        if method == "GET" and (rtype in STATIC_TYPES or not post):
            hit = self._take((method, path_key(url)), self.path)
            if hit and (rtype in STATIC_TYPES or hit.get("type") == rtype):
                return hit, "path"
        if rtype == "document" and method == "GET":
            docs = self.docs.get(origin(url))
            if docs:
                best = max(docs, key=lambda r: difflib.SequenceMatcher(None, r["url"], url).ratio())
                return best, "document"
        if method == "GET" and rtype in STATIC_TYPES | {"fetch", "xhr"}:
            # A module loader that names its modules in the path (Google's boq bundles: ".../m=a,b/exm=c,d") asks for
            # a list that depends on what is already loaded. The closest recorded address of the same host and kind
            # is served, marked approximate, rather than a page left without its script.
            host = urlparse(url).netloc.lower()
            near = [r for r in self.entries if r["method"] == "GET" and r.get("type") == rtype and r.get("body")
                    and urlparse(r["url"]).netloc.lower() == host]
            if near:
                best = max(near, key=lambda r: difflib.SequenceMatcher(None, r["url"], url).ratio())
                if difflib.SequenceMatcher(None, best["url"], url).ratio() >= 0.75:
                    return best, "approximate"
        rows = self.path.get((method, path_key(url)))
        if rows and post is not None:
            def close(r):
                other = self._blob(r.get("post")) or b""
                return difflib.SequenceMatcher(None, other[:4000], post[:4000]).ratio()
            return max(rows, key=close), "approximate"
        return None, "missing"

    def handle(self, route, request) -> None:
        try:
            url = request.url
            if LOCAL_TOOLING.match(url):
                route.continue_()               # the bot's own checks of its Chrome (DevTools), never the posting's
                return
            if _noise().search(url) or CHROME_OWN.search(url):
                self.served["noise"] += 1
                route.fulfill(status=204, body=b"")
                return
            if request.method == "OPTIONS":
                route.fulfill(status=204, headers={"access-control-allow-origin": request.headers.get("origin") or "*",
                                                   "access-control-allow-credentials": "true",
                                                   "access-control-allow-headers": "*",
                                                   "access-control-allow-methods": "GET,POST,PUT,PATCH,DELETE,OPTIONS"})
                return
            post = request.post_data_buffer
            ctype = (request.headers or {}).get("content-type", "")
            self._note_outgoing(request, post, ctype)
            hit, how = self.find(request.method, url, post, ctype, request.resource_type)
            if hit is None:
                self.served["missing"] += 1
                if len(self.missing) < 200:
                    self.missing.append(f"{request.method} {url[:200]}")
                route.abort("failed")
                return
            self.served[how] += 1
            headers = _serve_headers(hit)
            hops = 0
            while 300 <= hit["status"] < 400 and headers.get("location") and hops < 8:
                # Chrome does not follow a redirect handed back by an intercepted request. A page load is sent on
                # to the recorded target by the page itself (its address, and so its relative links, stay right);
                # a script's request gets the recorded end of the chain, as fetch would have followed it.
                target = urljoin(hit["url"], headers["location"])
                if request.resource_type == "document":
                    page = ('<!doctype html><meta http-equiv="refresh" content="0;url=%s">'
                            '<script>location.replace(%s)</script>' % (target.replace('"', "%22"), json.dumps(target)))
                    route.fulfill(status=200, headers={"content-type": "text/html; charset=utf-8"}, body=page.encode())
                    return
                nxt, _ = self.find("GET", target, None, "", request.resource_type)
                if nxt is None:
                    break
                hit, hops = nxt, hops + 1
                headers = _serve_headers(hit)
            body = self._blob(hit.get("body"))
            if body is None:
                self.served["no_body"] += 1
                body = b""
            route.fulfill(status=hit["status"], headers=headers, body=body)
        except Exception:  # noqa: BLE001 - a route that cannot be answered is aborted, never left hanging
            with contextlib.suppress(Exception):
                route.abort("failed")

    def _note_outgoing(self, request, post: bytes | None, ctype: str) -> None:
        from .filler import capture
        cap = capture.current()
        if post and cap is not None and cap.submit_seq is not None:
            self.outgoing.append({"method": request.method, "url": request.url, "ctype": ctype,
                                  "fields": flat_fields(capture.scrub_post(post, ctype), ctype)})


def _clock_js(started_ms: int, seed: int) -> str:
    return """(() => {
  const off = %d - Date.now(); const RD = Date;
  class D extends RD { constructor(...a) { if (a.length === 0) super(RD.now() + off); else super(...a); }
    static now() { return RD.now() + off; } }
  D.parse = RD.parse; D.UTC = RD.UTC; window.Date = D;
  // A service worker's own requests pass by the replay's routing and wait for a network that is not there.
  try { if (navigator.serviceWorker) {
    navigator.serviceWorker.register = () => Promise.reject(new Error("no service workers in a replay"));
    navigator.serviceWorker.getRegistrations().then(rs => rs.forEach(r => r.unregister())).catch(() => {}); } } catch (e) {}
  let s = %d >>> 0;
  Math.random = function () { s = (s + 0x6D2B79F5) | 0; let t = Math.imul(s ^ (s >>> 15), 1 | s);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t; return ((t ^ (t >>> 14)) >>> 0) / 4294967296; };
})();""" % (started_ms, seed)


class _ReplaySession:
    """What run.apply needs of a browser.Session, with each new tab set up like the recorded one."""

    def __init__(self, session, env: dict):
        self._s, self.env = session, env or {}
        self.context, self.browser, self.port = session.context, session.browser, session.port

    def new_page(self):
        page = self.context.new_page()
        env = self.env
        with contextlib.suppress(Exception):
            if env.get("w") and env.get("h"):
                page.set_viewport_size({"width": int(env["w"]), "height": int(env["h"])})
        with contextlib.suppress(Exception):
            cdp = self.context.new_cdp_session(page)
            if env.get("tz"):
                cdp.send("Emulation.setTimezoneOverride", {"timezoneId": env["tz"]})
            if env.get("ua"):
                cdp.send("Network.setUserAgentOverride", {"userAgent": env["ua"], "acceptLanguage": env.get("lang") or "en-US",
                                                          "platform": env.get("platform") or ""})
            if env.get("lang"):
                with contextlib.suppress(Exception):
                    cdp.send("Emulation.setLocaleOverride", {"locale": env["lang"]})
        return page


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ---------------------------------------------------------------------------------------------------------------------
# scoring
# ---------------------------------------------------------------------------------------------------------------------

def _form_pages(m: dict) -> list[dict]:
    return [p for p in m.get("pages") or [] if p.get("label", "page") == "page"]


SIGNIN_PATH = re.compile(r"/(log-?in|sign-?in|signon|authenticate)(/|$)", re.I)


def signin_seq(m: dict) -> int | None:
    if m.get("signin_seq") is not None:
        return m["signin_seq"]
    first = (_form_pages(m) or [{}])[0].get("seq")
    posts = [r.get("seq") or 0 for r in m.get("requests") or [] if r.get("method") == "POST"
             and SIGNIN_PATH.search(urlparse(r.get("url") or "").path) and (first is None or (r.get("seq") or 0) <= first)]
    return max(posts) if posts else None


GENERATED_LABEL = re.compile(r"^_?\d+$|^[a-f0-9]{8,}$|^:r[0-9a-z]+:$", re.I)


def _fields(page: dict) -> set[tuple]:
    """A page's (question, kind) pairs, leaving out labels a page makes up on each drawing (Google's "_934" became
    "_925" in the replay of the same page)."""
    return {(s.get("label"), s.get("kind")) for s in page.get("steps") or []
            if s.get("action") != "guide" and not GENERATED_LABEL.match(s.get("label") or "")}


def score(live: dict, replayed: dict) -> dict:
    """How closely the replay followed the live run: per page, the share of (question, kind) pairs both saw; the
    pages reached; answers that differ where both answered (private answers are not compared)."""
    lp, rp = _form_pages(live), _form_pages(replayed)
    per_page = []
    for i, pg in enumerate(lp):
        a = _fields(pg)
        b = _fields(rp[i]) if i < len(rp) else set()
        ratio = 1.0 if not a and not b else len(a & b) / max(1, len(a | b))
        per_page.append({"page": i + 1, "live_fields": len(a), "replay_fields": len(b), "match": round(ratio, 3),
                         "missing": sorted(x[0] for x in a - b)[:12], "new": sorted(x[0] for x in b - a)[:12]})
    answers = []
    for i, pg in enumerate(lp[: len(rp)]):
        live_vals = {s["label"]: s.get("value") for s in pg.get("steps") or []}
        for s in rp[i].get("steps") or []:
            lv = live_vals.get(s["label"])
            rv = s.get("value")
            if s["label"] in live_vals and lv != rv and "[private]" not in (str(lv), str(rv)) \
                    and s.get("action") not in ("upload", "guide"):
                answers.append({"page": i + 1, "label": s["label"][:160], "live": lv, "replay": rv})
    total = round(sum(p["match"] for p in per_page) / len(per_page), 3) if per_page else (1.0 if not rp else 0.0)
    out = {"score": total, "live_pages": len(lp), "replay_pages": len(rp), "reached_last": len(rp) >= len(lp),
           "pages": per_page, "answers_changed": answers}
    # Version 2: whether the replay ends with the same fields marked. A fix shows as a field the live run left marked
    # that the replay does not ("fixed"); a field marked only in the replay is "new_marked".
    if (live.get("version") or 1) >= 2 and (replayed.get("version") or 1) >= 2:
        key = lambda r: " ".join(str(r.get("label") or (r.get("planned") or {}).get("question") or "").lower().split())[:80]  # noqa: E731
        a = {key(r) for r in live.get("stuck") or []} - {""}
        b = {key(r) for r in replayed.get("stuck") or []} - {""}
        out.update(same_marked=a == b, fixed=sorted(a - b)[:20], new_marked=sorted(b - a)[:20])
    return out


# ---------------------------------------------------------------------------------------------------------------------
# running
# ---------------------------------------------------------------------------------------------------------------------

def _recorded_answer_patches(live: dict):
    """--recorded-answers: the model's answers come from the live run's steps (by question), so a replay needs no model
    and runs in seconds."""
    from . import drafts
    by_label = {}
    for pg in live.get("pages") or []:
        for s in pg.get("steps") or []:
            if s.get("value") not in (None, "", "[private]") and s.get("action") in ("fill", "choose"):
                by_label[s["label"]] = (s["action"], s["value"], s.get("source"))

    def from_live(q, *a, **k):
        label = " ".join((q.get("label") or "").split())[:300]
        got = by_label.get(label)
        if not got:
            return None
        action, value, source = got
        return {"action": action, "value": value, "model_text": True, "decided": source == "decided",
                "why": "recorded answer (replay)"}
    return [(drafts, "choose", from_live), (drafts, "draft", from_live), (drafts, "decide", from_live)]


def run(snapshot_id: str, db_path: str = "jobs.db", submit: bool = False, headed: bool = False,
        recorded_answers: bool = False, log=print, budget: float | None = 900.0, keep_tmp: bool = False) -> dict:
    """Replay one snapshot. Returns the score, what was served, the outcome and, with submit, the field differences
    between what the bot sent at Submit and what the live run sent."""
    from .filler import browser, capture
    from .filler import queue as fqueue
    from .filler import run as frun
    from .filler import signin
    from .store import Store
    from . import answers, remembered

    live = snapstore.read_manifest(snapshot_id)
    if live.get("kind") != "full":
        raise ValueError(f"{snapshot_id} is a {live.get('kind')} snapshot (a page copy); only full recordings replay")
    router = Router(live, signin_seq(live) if live.get("signed_in") and _form_pages(live) else None)
    has_submit = live.get("submit_seq") is not None
    if submit and not has_submit:
        log("this recording has no Submit (a walk); replaying as a walk")
        submit = False
    tmp = Path(tempfile.mkdtemp(prefix="jf-replay-"))
    started = time.time()
    patches = []
    env_before = {k: os.environ.get(k) for k in ("JF_PRECHECK", "JF_NOTICES", "JF_NO_METRICS", "JF_CAPTURE")}
    walk_before = fqueue.WALK
    session = None
    res: dict = {}
    replayed: dict = {}
    try:
        os.environ.update(JF_PRECHECK="0", JF_NOTICES="0", JF_NO_METRICS="1", JF_CAPTURE="0")
        real: dict = {}                                # answers remembered and the bank's history, read only (opened
                                                       # in the replay's own thread: sqlite connections stay in theirs)
        mem_from, sorter_from, hist = remembered.Memory.from_store, answers.Sorter.from_store, frun.with_history

        def keep(obj, name, value):
            # A class keeps its own descriptor (a classmethod stays a classmethod when it is put back).
            orig = obj.__dict__[name] if isinstance(obj, type) and name in obj.__dict__ else getattr(obj, name)
            patches.append((obj, name, orig))
            setattr(obj, name, value)
        keep(remembered.Memory, "from_store", classmethod(lambda cls, st: mem_from(real["store"])))
        keep(answers.Sorter, "from_store", classmethod(lambda cls, st: sorter_from(real["store"])))
        keep(frun, "with_history", lambda st, profile: hist(real["store"], profile))
        keep(signin, "get_password", lambda ref, login: None)            # nothing is ever typed into a sign-in
        keep(signin, "new_password", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no accounts in a replay")))
        keep(frun, "confirmed_by_mail", lambda *a, **k: False)
        for name in ("wait_for_code", "wait_for_code_any", "wait_for_link"):
            keep(signin, name, lambda *a, **k: None)
        keep(signin, "_recent_messages", lambda *a, **k: [])
        from .filler import owner_session
        keep(owner_session, "connected", lambda *a, **k: True)
        if recorded_answers:
            for obj, name, fn in _recorded_answer_patches(live):
                keep(obj, name, fn)
        fqueue.WALK = not submit
        job = dict(live.get("job") or {})
        start_url = job.get("url")
        if live.get("signed_in") and _form_pages(live):
            start_url = _form_pages(live)[0].get("url") or start_url     # sign-in is not replayed
        job.update({"id": f"replay-{snapshot_id}", "url": start_url})
        box: dict = {}

        def drive() -> None:
            """In a thread of its own: Playwright's sync API runs one instance per thread, and the caller (a batch,
            a test) may already hold one. The recording of the replay's own steps is this thread's."""
            nonlocal session
            try:
                tstore = Store(str(tmp / "replay.db"))     # what the replay labels and records stays here
                real["store"] = Store(db_path)
                session = browser.Session(port=_free_port(), headless=not headed, profile=tmp / "chrome")
                session.__enter__()
                session.context.route("**/*", router.handle)
                session.context.add_init_script(_clock_js(int(live.get("started_at", time.time()) * 1000),
                                                          int(snapstore.digest(snapshot_id.encode())[:8], 16)))
                rs = _ReplaySession(session, live.get("env") or {})
                capture.want(job, "replay", None, network=False, persist=False)
                got: dict = {}
                try:
                    got = frun.apply(tstore, job, session=rs, log=log, batch=True, budget=budget)
                except Exception as e:  # noqa: BLE001
                    got = {"outcome": "failed", "reason": f"{type(e).__name__}: {str(e)[:200]}"}
                finally:
                    try:
                        frun._before_finish(got, job, log)    # the final stuck trace and read-back, as a run keeps them
                    except Exception:  # noqa: BLE001
                        pass
                    capture.finish(got)
                    capture.unwant()
                box["res"], box["replayed"] = got, capture.last_manifest() or {}
            except Exception as e:  # noqa: BLE001
                box["res"] = {"outcome": "failed", "reason": f"replay did not start: {type(e).__name__}: {e}"[:300]}
            finally:
                if session is not None:
                    with contextlib.suppress(Exception):
                        session.shutdown()
                    with contextlib.suppress(Exception):
                        session.__exit__(None, None, None)

        worker = threading.Thread(target=drive, name=f"replay-{snapshot_id}", daemon=True)
        worker.start()
        worker.join((budget or 900) + 120)
        res, replayed = box.get("res") or {"outcome": "failed", "reason": "the replay did not finish"}, \
            box.get("replayed") or {}
    finally:
        for obj, name, value in reversed(patches):
            setattr(obj, name, value)
        fqueue.WALK = walk_before
        for k, v in env_before.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        if not keep_tmp:
            shutil.rmtree(tmp, ignore_errors=True)

    result = score(live, replayed)
    expected = live.get("outcome")
    if live.get("mode") == "run" and expected == "submitted" and not submit:
        expected = "walked"
    result.update({"id": snapshot_id, "company": (live.get("job") or {}).get("company"),
                   "live_outcome": live.get("outcome"), "expected": expected, "outcome": res.get("outcome"),
                   "reason": str(res.get("reason") or "")[:300], "same_outcome": res.get("outcome") == expected,
                   "served": router.served, "missing": router.missing[:30], "seconds": round(time.time() - started, 1),
                   "submit": submit})
    if submit:
        live_sent = []
        for r in (live.get("requests") or [])[live["submit_seq"]:]:
            if r.get("post") and r.get("method") in ("POST", "PUT", "PATCH"):
                ct = (r.get("qh") or {}).get("content-type", "")
                live_sent.append({"url": r["url"], "fields": flat_fields(snapstore.get_blob(r["post"]), ct)})
        diffs = []
        for sent in live_sent:
            twin = next((o for o in router.outgoing if path_key(o["url"]) == path_key(sent["url"])), None)
            if twin is None:
                diffs.append({"request": path_key(sent["url"]), "missing": "the replay sent nothing here"})
                continue
            for d in compare_fields(sent["fields"], twin["fields"]):
                diffs.append({"request": path_key(sent["url"]), **d})
        result["submit_differences"] = diffs[:80]
    try:
        snapstore.record_replay(db_path, snapshot_id, result["score"], str(res.get("outcome")))
    except Exception:  # noqa: BLE001
        pass
    return result
