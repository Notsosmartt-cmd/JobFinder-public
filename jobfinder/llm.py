"""Optional LM Studio classifier.

What talking to LM Studio takes:

  * never send `response_format: {type: json_object}` - LM Studio's llama.cpp
    backend rejects it with HTTP 400 for several non-Qwen models and the
    rejection silently disables the caller;
  * `chat_template_kwargs.enable_thinking: false` is the real lever for
    suppressing reasoning tokens, and it is model-dependent - Qwen obeys it,
    Gemma ignores it;
  * Qwen sometimes stashes the answer in `reasoning_content` rather than
    `content`, so both need reading;
  * local models emit JSON with markdown fences, trailing commas and
    unterminated strings, so parsing has to be lenient.

WHAT THIS IS ALLOWED TO DECIDE
------------------------------
Titles and levels. Nothing else.

It classifies a posting's level and which resume family it belongs to - the
weakest deterministic layer in the system, a pile of regexes patched five times
after reading bad output. It is NEVER consulted about whether a claim may go on
a resume. `factbase.yaml` remains the only gate for that, because a model asked
"can he claim Kubernetes?" will eventually say yes, and that failure is silent
and lands on a resume.

Verdicts are cached per (job, model, prompt version), so the model runs once per
new posting and re-scoring stays deterministic and instant.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import time
import urllib.error
import urllib.request

from . import settings

# 127.0.0.1, not "localhost": on Windows a request to localhost tries IPv6 (::1) first, where LM Studio does not
# listen, and waits about 2 s before falling back. Every model call and embedding paid it: 2.05 s against 0.015 s for
# one short embedding, and the router replay spent 97% of its time there.
DEFAULT_URL = os.environ.get("JOBFINDER_LLM_URL", "http://127.0.0.1:1234")

# Bump when the prompt or schema changes - cached verdicts from an older
# prompt are then ignored rather than silently mixed with new ones.
PROMPT_VERSION = 4

# The default model for everything: classifying postings and mail, and the application bot's drafts, list choices and
# cover-letter phrase. Ternary-Bonsai-2 keeps 98% of full precision and scores 74.9 on BFCL v3; the 1-bit Bonsai-27B,
# the default until then, drops from 82.9 to 61.3 on agent work and is the fallback when Bonsai 2 is not there.
PREFERRED = ["ternary-bonsai-2-27b", "prism-ml/bonsai-27b", "qwen/qwen3.5-9b"]
WRITER_PREFERRED = PREFERRED            # the application bot's writer is the same default

LEVELS = ("intern", "new_grad", "entry", "mid", "senior",
          "not_engineering", "unknown")
VARIANTS = ("SWE", "SEC", "AII", "SRE")

# What the deterministic scorer would call each level. Mirrors score.title_match so an LLM verdict and a regex verdict
# are on the same scale. "entry" is deliberately below an explicit intern/new-grad posting, and "unknown" falls back
# to whatever the regexes said.
LEVEL_WEIGHT = {
    "intern": 1.0, "new_grad": 1.0, "entry": 0.85,
    "mid": 0.35, "senior": 0.05, "not_engineering": 0.02,
    "unknown": None,        # None means "keep the deterministic weight"
}

PROMPT = """You classify job postings for a computer-science student graduating in {graduation}.

Return ONLY a JSON object, no prose:
{"level": one of ["intern","new_grad","entry","mid","senior","not_engineering","unknown"],
 "variant": one of ["SWE","SEC","AII","SRE"],
 "us_role": true or false,
 "confidence": 0.0 to 1.0}

level - MOST postings do not state a level. If the title and text do not say,
answer "unknown". Do not guess "entry" because a title sounds junior; a plain
"Security Engineer" with no stated level is "unknown", not "entry".
  intern           - explicitly an internship or co-op
  new_grad         - explicitly for new/recent graduates, or a named early-career
                     program (Technology Development Program, Explore, analyst program)
  entry            - explicitly junior: "Engineer I", "Junior", "0-2 years",
                     "Associate Engineer", "early career"
  mid              - "Engineer II", "3-5 years"
  senior           - senior/staff/principal/lead/manager or above
  not_engineering  - sales, marketing, recruiting, finance, legal, facilities,
                     support, product management/ownership, technicians, or any
                     role that is not writing or operating software
  unknown          - the level is genuinely not stated

variant - which resume this posting wants:
  SEC - security, appsec, detection, threat, cryptography, blockchain security
  AII - ML, AI, GPU, inference, model serving, quantization, performance, HPC
  SRE - infrastructure, reliability, cloud, networking, data centre, platform, devops
  SWE - general software engineering, backend, frontend, full stack

us_role - true if the position is in the United States (or US-remote).

POSTING
company: {company}
title: {title}
location: {location}
{jd}"""


def loads_lenient(text: str):
    """Best-effort parse of a JSON object out of an LLM reply, or None.

    Local models produce markdown fences, trailing commas
    and - most often - a string value whose closing quote is missing before the
    next key. Repairs run only after strict parsing fails, so valid JSON is
    never mangled.
    """
    if not text:
        return None
    s, e = text.find("{"), text.rfind("}")
    if not (0 <= s < e):
        return None
    blob = text[s:e + 1]
    try:
        return json.loads(blob)
    except ValueError:
        pass
    repaired = re.sub(r",(\s*[}\]])", r"\1", blob)
    lines = repaired.split("\n")
    for i, ln in enumerate(lines):
        if re.match(r'\s*"[^"]+"\s*:\s*"[^"]*$', ln) and not ln.rstrip().endswith('"'):
            nxt = next((x.strip() for x in lines[i + 1:] if x.strip()), "")
            if nxt[:1] in ('"', "}", "]"):
                lines[i] = ln.rstrip() + ('"' if nxt[:1] in "}]" else '",')
    repaired = re.sub(r",(\s*[}\]])", r"\1", "\n".join(lines))
    try:
        return json.loads(repaired)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# transport
# ---------------------------------------------------------------------------

def _get(url: str, timeout: float = 8.0):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except Exception:  # noqa: BLE001 - absence of LM Studio is a normal state
        return None


def available_models(url: str = DEFAULT_URL, timeout: float = 8.0) -> list[str]:
    """Model ids LM Studio is serving. Empty list if it is not running."""
    data = _get(f"{url.rstrip('/')}/v1/models", timeout)
    if not data:
        return []
    ids = [m.get("id", "") for m in (data.get("data") or [])]
    # Embedding models cannot chat; offering them in a dropdown is a trap.
    return [i for i in ids if i and "embed" not in i.lower()]


def pick_model(url: str = DEFAULT_URL, prefer: list[str] | None = None) -> str | None:
    have = available_models(url)
    if not have:
        return None
    for want in (prefer or PREFERRED):
        for got in have:
            if got == want or got.startswith(want):
                return got
    return have[0]


def pick_writer(url: str = DEFAULT_URL) -> str | None:
    """The model the application bot writes and chooses with (WRITER_PREFERRED, then anything loaded)."""
    return pick_model(url, WRITER_PREFERRED)


# The chat model and the decision model, loaded side by side for a batch. With LM Studio's "unload the previous model
# when another loads on demand" setting, models loaded on demand took turns: the first real run loaded each 186 times,
# about 28 minutes in all. Models loaded with `lms load` (no TTL) are not unloaded that way. Measured with both
# loaded: a choice 6 s, a decision 2 s even while an essay is written, two essays at once 1.7x the throughput.
KEEP_LOADED = {WRITER_PREFERRED[0]: ["-c", "32768", "--parallel", "4", "--gpu", "max"],
               "laya": ["--parallel", "4"],
               "text-embedding-nomic-embed-text-v1.5@q8_0": []}


def lms_path() -> str | None:
    import shutil
    found = shutil.which("lms")
    if found:
        return found
    p = Path(os.path.expanduser("~")) / ".cache" / "lm-studio" / "bin" / ("lms.exe" if os.name == "nt" else "lms")
    return str(p) if p.exists() else None


def loaded_models() -> dict[str, str]:
    """{identifier: TTL column} of the models LM Studio holds in memory now ("" = no TTL)."""
    import subprocess
    exe = lms_path()
    if not exe:
        return {}
    try:
        out = subprocess.run([exe, "ps"], capture_output=True, text=True, timeout=30).stdout
    except Exception:  # noqa: BLE001
        return {}
    rows = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[0] != "IDENTIFIER" and ("GB" in line or "MB" in line):
            ttl = line.split("Local")[-1].strip() if "Local" in line else ""
            rows[parts[0]] = ttl
    return rows


def reload(model: str, args: list[str] | None = None) -> bool:
    """Unload and load one model again (a server that lost its graphics device keeps failing until it is). False when
    lms is missing, the tests run (JF_NO_LMS), or the load fails."""
    import subprocess
    if os.environ.get("JF_NO_LMS") == "1":
        return False
    exe = lms_path()
    if not exe:
        return False
    try:
        subprocess.run([exe, "unload", model], capture_output=True, text=True, timeout=60)
        r = subprocess.run([exe, "load", model, *(args or []), "-y"], capture_output=True, text=True, timeout=300)
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def start_server(url: str = DEFAULT_URL, log=print) -> bool:
    """Start LM Studio's server when it does not answer. Only a server on this machine, bound to this machine alone.
    True when the server answers."""
    import subprocess
    import tempfile
    from urllib.parse import urlsplit
    if os.environ.get("JF_NO_LMS") == "1":
        return False
    ask = f"{url.rstrip('/')}/v1/models"
    if _get(ask, 4.0) is not None:
        return True
    at = urlsplit(url)
    exe = lms_path()
    if not exe or at.hostname not in ("127.0.0.1", "localhost"):
        return False
    log("LM Studio's server does not answer: starting it.")
    said = ""
    try:
        # Output goes to a file, not a pipe: a service `lms` leaves running would hold a pipe open past the timeout.
        with tempfile.TemporaryFile() as out:
            try:
                subprocess.run([exe, "server", "start", "--port", str(at.port or 1234), "--bind", "127.0.0.1"],
                               stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, timeout=120)
            finally:
                out.seek(0)
                said = out.read().decode("utf-8", "replace").strip()
    except Exception as e:  # noqa: BLE001 - the server may be up all the same; it is asked below
        said = said or type(e).__name__
    for attempt in range(15):
        if _get(ask, 4.0) is not None:
            log("LM Studio's server is running.")
            return True
        if attempt < 14:
            time.sleep(1)
    log(f"LM Studio's server did not start: {said[-160:] or 'it still does not answer'}")
    return False


def keep_loaded(models: dict | None = None, log=print) -> list[str]:
    """Load each model with `lms load` (no TTL) unless it is already held without one. Returns the
    models now held. A model loaded on demand (with a TTL) is loaded again explicitly. The server is
    started first when it is off: models in memory answer nothing without it."""
    import subprocess
    if os.environ.get("JF_NO_LMS") == "1":
        return []
    exe = lms_path()
    models = models or KEEP_LOADED
    if not exe:
        log("lms was not found: the models will be loaded on demand and may swap.")
        return []
    start_server(log=log)
    have = loaded_models()
    kept = []
    # Another chat model held next to the writer makes both crawl: with the 1-bit Bonsai loaded on demand beside
    # Ternary-Bonsai-2, a list choice took 115 s instead of 25. It is unloaded; it loads again on demand.
    for other in set(PREFERRED + WRITER_PREFERRED) - set(models):
        if other in have:
            try:
                subprocess.run([exe, "unload", other], capture_output=True, text=True, timeout=60)
                log(f"Unloaded {other}: it shares the graphics card with the writing model.")
            except Exception:  # noqa: BLE001
                pass
    for model, args in models.items():
        if model in have and not have[model]:
            kept.append(model)
            continue
        try:
            if model in have:
                subprocess.run([exe, "unload", model], capture_output=True, text=True, timeout=60)
            r = subprocess.run([exe, "load", model, *args, "-y"], capture_output=True, text=True, timeout=300)
            if r.returncode == 0:
                kept.append(model)
            else:
                log(f"Could not load {model}: {(r.stderr or r.stdout).strip()[:160]}")
        except Exception as e:  # noqa: BLE001
            log(f"Could not load {model}: {type(e).__name__}")
    return kept


def available(url: str = DEFAULT_URL) -> bool:
    return bool(available_models(url, timeout=4.0))


def set_context_length(model: str, context_length: int,
                       url: str = DEFAULT_URL, timeout: float = 30.0) -> bool:
    """Best-effort: ask LM Studio to (re)load `model` with a given context
    window. False on any failure - a caller must treat this the same way it
    treats every other "LM Studio might not cooperate" outcome and continue
    with whatever context the model is already running under."""
    payload = json.dumps({"model": model,
                          "context_length": context_length}).encode()
    try:
        req = urllib.request.Request(
            f"{url.rstrip('/')}/api/v1/models/load",
            data=payload, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except Exception:  # noqa: BLE001 - see module docstring: never raise
        return False


def chat(prompt: str, model: str, url: str = DEFAULT_URL, timeout: float = 60.0,
         temperature: float = 0.0, max_tokens: int = 220) -> str | None:
    """POST to /v1/chat/completions, return cleaned assistant text or None.

    None on any failure, so every caller degrades to the deterministic path
    rather than raising in the middle of a poll.
    """
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
        "temperature": temperature,
        "max_tokens": max_tokens,
        # The real lever for suppressing reasoning tokens. Qwen obeys it;
        # Gemma ignores it, which costs tokens but stays correct.
        "chat_template_kwargs": {"enable_thinking": False},
        # response_format deliberately omitted - see the module docstring.
    }
    try:
        req = urllib.request.Request(
            f"{url.rstrip('/')}/v1/chat/completions",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"})
        from . import steptime
        with steptime.model(), urllib.request.urlopen(req, timeout=timeout) as resp:
            result = json.loads(resp.read().decode())
    except Exception:  # noqa: BLE001
        return None
    try:
        msg = result["choices"][0]["message"]
    except (KeyError, IndexError, TypeError):
        return None
    content = msg.get("content") or str(msg.get("reasoning_content") or "")
    return re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip() or None


# ---------------------------------------------------------------------------
# classification
# ---------------------------------------------------------------------------

def build_prompt(company: str, title: str, location: str, description: str) -> str:
    """The posting is untrusted text: untrusted.guarded() removes anything
    aimed at AI and fences the rest between markers with a rule not to obey
    it. The guard adds no classification instructions, so cached verdicts
    under the same PROMPT_VERSION stay comparable."""
    from . import untrusted
    jd = (description or "").strip()
    if jd:
        block, _ = untrusted.guarded(jd, "posting", "page", limit=1200)
        jd = f"requirements excerpt:\n{block}"
    else:
        jd = "(no job description available)"
    clean = lambda s: untrusted.normalize(s or "")[0][:200]  # noqa: E731
    return (PROMPT.replace("{graduation}", settings.graduation_text())
            .replace("{company}", clean(company))
                  .replace("{title}", clean(title))
                  .replace("{location}", clean(location) or "not stated")
                  .replace("{jd}", jd))


def classify(company: str, title: str, location: str, description: str,
             model: str, url: str = DEFAULT_URL) -> dict | None:
    """One posting -> {level, variant, us_role, confidence}, or None."""
    reply = chat(build_prompt(company, title, location, description), model, url)
    data = loads_lenient(reply or "")
    if not isinstance(data, dict):
        return None

    level = str(data.get("level", "")).strip().lower()
    variant = str(data.get("variant", "")).strip().upper()
    if level not in LEVELS or variant not in VARIANTS:
        return None            # a malformed verdict is worse than no verdict
    try:
        conf = max(0.0, min(1.0, float(data.get("confidence", 0.5))))
    except (TypeError, ValueError):
        conf = 0.5
    return {"level": level, "variant": variant,
            "us_role": bool(data.get("us_role", True)),
            "confidence": conf, "model": model, "v": PROMPT_VERSION}


# ---------------------------------------------------------------------------
# batch pass over the store
# ---------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS llm_verdicts (
  job_id     TEXT NOT NULL,
  model      TEXT NOT NULL,
  version    INTEGER NOT NULL,
  level      TEXT,
  variant    TEXT,
  us_role    INTEGER,
  confidence REAL,
  created_at INTEGER,
  PRIMARY KEY (job_id, model, version)
);
"""


def ensure_schema(store) -> None:
    store.db.executescript(SCHEMA)
    store.db.commit()


def verdicts_for(store, model: str, fallback: bool = True) -> dict:
    """Each posting's verdict from `model`."""
    ensure_schema(store)
    out = {}
    if fallback:
        for r in store.db.execute("SELECT * FROM llm_verdicts WHERE model<>? AND version=? ORDER BY created_at",
                                  (model, PROMPT_VERSION)):
            out[r["job_id"]] = {"level": r["level"], "variant": r["variant"], "us_role": bool(r["us_role"]),
                                "confidence": r["confidence"]}
    rows = store.db.execute(
        "SELECT * FROM llm_verdicts WHERE model=? AND version=?",
        (model, PROMPT_VERSION)).fetchall()
    out.update({r["job_id"]: {"level": r["level"], "variant": r["variant"],
                              "us_role": bool(r["us_role"]),
                              "confidence": r["confidence"]} for r in rows})
    return out


def classify_batch(store, model: str, url: str = DEFAULT_URL,
                   min_score: float = 0.25, cap: int = 300,
                   progress=None) -> dict:
    """Classify postings that scored well enough to matter and lack a verdict.

    Running a 27B model over 25,000 rows would take hours to re-derive what the
    regexes already get right on obvious noise, so this only visits rows the
    deterministic pass already rated plausible.
    """
    ensure_schema(store)
    rows = store.db.execute(
        """SELECT j.* FROM jobs j
           LEFT JOIN llm_verdicts v
             ON v.job_id = j.id AND v.model = ? AND v.version = ?
           WHERE j.status != 'closed' AND j.score >= ? AND v.job_id IS NULL
           ORDER BY j.score DESC LIMIT ?""",
        (model, PROMPT_VERSION, min_score, cap)).fetchall()

    done = failed = 0
    t0 = time.time()
    for i, r in enumerate(rows, 1):
        verdict = classify(r["company"], r["title"], r["location"],
                           r["description"], model, url)
        if not verdict:
            failed += 1
            continue
        store.db.execute(
            """INSERT OR REPLACE INTO llm_verdicts
               (job_id,model,version,level,variant,us_role,confidence,created_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (r["id"], model, PROMPT_VERSION, verdict["level"], verdict["variant"],
             int(verdict["us_role"]), verdict["confidence"], int(time.time())))
        done += 1
        if done % 10 == 0:
            store.db.commit()
        if progress and i % 10 == 0:
            progress(i, len(rows))
    store.db.commit()
    return {"model": model, "considered": len(rows), "classified": done,
            "failed": failed, "seconds": round(time.time() - t0, 1)}
