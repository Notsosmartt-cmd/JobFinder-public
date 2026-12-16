"""One JSON line per posting a batch finishes, in logs/apply_metrics.jsonl. The batch log says what happened in words;
this file says it in fields, so that how many postings of each kind of site were submitted, what the failures were,
and where the time went can be counted without parsing prose."""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

from .. import steptime

ROOT = Path(__file__).resolve().parents[2]
FILE = ROOT / "logs" / "apply_metrics.jsonl"
_LOCK = threading.Lock()


def memory_sample():
    try:
        import psutil
        info = psutil.Process().memory_info()
        return {"worker_rss_mib": round(info.rss / 2**20),
                "worker_peak_mib": round(getattr(info, "peak_wset", info.rss) / 2**20),
                "system_memory_pct": psutil.virtual_memory().percent}
    except Exception:
        return {}


def row(job: dict, res: dict, secs: float, platform: str, batch: str = "", attempts: int = 1) -> dict:
    """The record for one finished posting."""
    born = job.get("posted_at") or job.get("first_seen")
    steps = steptime.snapshot()
    return {
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "batch": batch, "job_id": job.get("id"), "prior_state": job.get("prior_state"),
        **memory_sample(),
        "company": job.get("company"), "title": job.get("title"), "platform": platform,
        "outcome": res.get("outcome"), "seconds": round(secs, 1),
        "reason": str(res.get("reason") or "")[:200],
        "resume": job.get("_resume"),
        "resume_rev": job.get("_resume_rev"),
        "family": _family(job),
        "age_days": round((time.time() - born) / 86400, 1) if born else None,
        "score": job.get("score"),
        "steps": steps,
        "code": _code(res, job),
        "held": job.get("_held"),
    }


def _code(res: dict, job: dict):
    try:
        from .. import ledgercode
        why = str(res.get("reason") or job.get("_reason") or "")
        return ledgercode.code_for(why, job.get("company") or "") if why and res.get("outcome") != "submitted" else None
    except Exception:  # noqa: BLE001
        return None


def _family(job: dict):
    try:
        from .. import score
        return score.role_family(job.get("title") or "")
    except Exception:  # noqa: BLE001
        return None


def record(job: dict, res: dict, secs: float, platform: str, batch: str = "") -> None:
    """Append the record; a metrics failure never touches a run. The tests set JF_NO_METRICS."""
    if os.environ.get("JF_NO_METRICS") == "1":
        return
    try:
        line = json.dumps(row(job, res, secs, platform, batch), ensure_ascii=False)
        FILE.parent.mkdir(parents=True, exist_ok=True)
        with _LOCK, open(FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


def discovery_summary(store, days=30):
    """A fixed discovery cohort, including jobs never selected by the bot."""
    cutoff = int(time.time()) - days * 86400
    discovered, applied, bot = store.db.execute(
        "SELECT COUNT(*), COUNT(CASE WHEN j.applied_at IS NOT NULL OR j.status='applied' "
        "OR q.state='submitted' THEN 1 END), COUNT(CASE WHEN q.state='submitted' THEN 1 END) "
        "FROM jobs j LEFT JOIN apply_queue q ON j.id=q.job_id WHERE j.us=1 AND j.first_seen>=?",
        (cutoff,)).fetchone()
    return (f"US postings discovered in {days} days: {discovered}, applied {applied} "
            f"({applied/max(discovered,1):.2%}), bot submitted {bot}")
