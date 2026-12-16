"""A posting's own identity on its hiring system, read from an address, so one role reached through two listings (a
company board and an aggregator, or two titles) is one application."""
from __future__ import annotations

import re
from urllib.parse import urlparse

_UUID = r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"
_GH_ID = re.compile(r"[?&](?:gh_jid|token)=(\d{6,})")
_GH_PATH = re.compile(r"/jobs/(\d{6,})(?:[/?#]|$)")
_ASHBY = re.compile(r"^/[^/]+/" + _UUID, re.I)
# Workday's requisition ends the posting's own path segment: "..._R0119107", "..._594989", "..._JR-12345", with "-1"
# when one requisition is listed in a second place.
_WD = re.compile(r"/job/.*?_((?:[A-Za-z]{1,6}[-_]?)?\d{3,}(?:-\d{1,6})?)(?=/|$)")


def posting_id(url: str | None) -> str | None:
    """"greenhouse:8128744", "ashby:<uuid>", "lever:<uuid>", "workday:<tenant>:<requisition>",
    "oracle:<host>:<id>", "smartrecruiters:<id>", "workable:<shortcode>"; None when the address names no posting."""
    if not url:
        return None
    try:
        p = urlparse(url)
    except ValueError:
        return None
    host, path = (p.hostname or "").lower(), p.path or ""
    query = "?" + p.query if p.query else ""
    if "gh_jid=" in query:
        m = re.search(r"[?&]gh_jid=(\d{6,})", query)
        if m:
            return f"greenhouse:{m[1]}"
    if host.endswith("greenhouse.io"):
        m = _GH_PATH.search(path) or _GH_ID.search(query)
        return f"greenhouse:{m[1]}" if m else None
    if host.endswith("ashbyhq.com"):
        m = _ASHBY.search(path)
        return f"ashby:{m[1].lower()}" if m else None
    if host.endswith("lever.co"):
        m = re.search(_UUID, path, re.I)
        return f"lever:{m[1].lower()}" if m else None
    if host.endswith((".myworkdayjobs.com", ".myworkdaysite.com")):
        m = _WD.search(path)
        if not m:
            return None
        req = re.sub(r"(?<=\d)-\d{1,2}$", "", m[1])
        tenant = host.split(".")[0]
        if host.endswith(".myworkdaysite.com"):
            parts = [x for x in path.split("/") if x]
            tenant = parts[1] if len(parts) > 1 and parts[0].lower() == "recruiting" else parts[0]
        return f"workday:{tenant.lower()}:{req.upper()}"
    if host.endswith(".oraclecloud.com"):
        m = re.search(r"/job/(\d+)", path)
        return f"oracle:{host}:{m[1]}" if m else None
    if host.endswith("smartrecruiters.com"):
        m = re.search(r"/(\d{12,})(?:-|/|$)", path)
        return f"smartrecruiters:{m[1]}" if m else None
    if host == "apply.workable.com":
        # /j/B5B71C8A22 and /bask-health-1/j/B5B71C8A22/ are one posting
        m = re.search(r"/j/([0-9A-Za-z]{8,12})(?:[/?#]|$)", path)
        return f"workable:{m[1].upper()}" if m else None
    return None
