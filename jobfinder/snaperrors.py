"""The errors and results a version-2 snapshot keeps: per field, what was planned, what it held, what the form marked
and said, and the list counts, so a failure is read from the recording instead of by hand from its HTML."""
from __future__ import annotations

import re
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def errors_of(m: dict) -> list[dict]:
    """Each thing that went wrong in one recording: {page, kind, label, planned, held, shows, message, control, rows,
    read, shot}. Kinds: lost (an answer that did not hold), marked (a field the form marks), list (a list whose
    options were not read or whose pick shows no selection), says (the form's own message), stuck (the final trace)."""
    from . import snapstore
    out: list[dict] = []

    def shot_of(pg: dict) -> str | None:
        h = pg.get("shot")
        return str(snapstore.blob_path(h)) if h else None
    pages = list(m.get("pages") or [])
    for pg in pages:
        where = f"{pg.get('label')} {pg.get('n')}"
        planned = {s.get("label"): s for s in pg.get("steps") or []}
        for r in pg.get("readback") or []:
            if r.get("held") is False:
                st = planned.get(r.get("label")) or {}
                out.append({"page": where, "kind": "lost", "label": r.get("label"), "planned": st.get("value"),
                            "shows": r.get("shows"), "shot": shot_of(pg)})
        for r in pg.get("marked") or []:
            pl = r.get("planned") or {}
            out.append({"page": where, "kind": "marked", "label": r.get("label") or pl.get("question"),
                        "planned": pl.get("value"), "shows": r.get("holds"), "message": r.get("message"),
                        "why": r.get("why"), "control": _control(r.get("control")), "shot": shot_of(pg)})
        for li in pg.get("lists") or []:
            # a list whose answer did not hold (a typed search box reads no options by design; that alone is fine)
            if li.get("held") is False:
                out.append({"page": where, "kind": "list", "label": li.get("label"), "read": li.get("read"),
                            "rows": li.get("rows"), "selected": li.get("selected"), "shot": shot_of(pg)})
        for msg in pg.get("form_says") or []:
            out.append({"page": where, "kind": "says", "message": msg, "shot": shot_of(pg)})
    for r in m.get("stuck") or []:
        pl = r.get("planned") or {}
        out.append({"page": "final", "kind": "stuck", "label": r.get("label") or pl.get("question"),
                    "planned": pl.get("value"), "shows": r.get("holds"), "message": r.get("message"), "why": r.get("why"),
                    "control": _control(r.get("control"))})
    return out


def _control(c) -> str:
    c = c or {}
    return (c.get("tag", "") + (f"[{c['type']}]" if c.get("type") else "") + (f" role={c['role']}" if c.get("role") else "")
            + (" in " + ">".join(reversed(c["hosts"])) if c.get("hosts") else ""))


def show_lines(m: dict) -> list[str]:
    errs = errors_of(m)
    lines = [f"{len(errs)} error(s) recorded" + ("" if m.get("version", 1) >= 2 else
                                                 " (a version-1 recording keeps the plan only)")]
    if m.get("code"):
        lines.append(f"  ledger: {m['code']}")
    if m.get("held"):
        h = m["held"]
        lines.append(f"  held at Submit: {h.get('held')} of {h.get('checked')}")
    for e in errs:
        bits = [f"[{e['kind']}] {e['page']}"]
        if e.get("label"):
            bits.append(str(e["label"])[:90])
        if e.get("planned") is not None:
            bits.append(f"planned {e['planned']!r}"[:80])
        if e.get("shows") not in (None, ""):
            bits.append(f"shows {e['shows']!r}"[:80])
        if e.get("rows") is not None:
            bits.append(f"options read {e.get('read')}, rows on the page {e.get('rows')}, selected {e.get('selected')}")
        if e.get("control"):
            bits.append(e["control"])
        if e.get("message"):
            bits.append(f"says {str(e['message'])[:120]!r}")
        lines.append("  " + " | ".join(bits))
        if e.get("shot"):
            lines.append(f"      screenshot: {e['shot']}")
    for ev in m.get("events") or []:
        lines.append(f"  event {ev.get('t'):>7}s #{ev.get('seq')}: {ev.get('kind')} {ev.get('detail') or ''}".rstrip())
    return lines


def shape(e: dict) -> str:
    """Errors of the same shape: same kind, same control, same message once numbers and quoted names are taken out."""
    msg = re.sub(r"\d+", "#", str(e.get("message") or e.get("why") or ""))
    msg = re.sub(r"['\"“”‘’].*?['\"“”‘’]", "'…'", msg)[:80]
    ctl = re.sub(r"\[.*?\]|\bin .*$", "", str(e.get("control") or ""))[:40]
    return f"{e['kind']} | {ctl} | {msg}".strip()


def across(db_path: str, since: float | None = None, limit: int = 400) -> list[dict]:
    from . import snapstore
    rows = snapstore.find(db_path, since=since, kind="full", limit=limit)
    groups: dict[str, dict] = {}
    for r in rows:
        try:
            m = snapstore.read_manifest(r["id"])
        except Exception:  # noqa: BLE001
            continue
        if (m.get("version") or 1) < 2:
            continue
        for e in errors_of(m):
            if e["kind"] == "says" and not re.search(r"required|missing|invalid|error|please|must", str(e.get("message")), re.I):
                continue
            g = groups.setdefault(shape(e), {"shape": shape(e), "count": 0, "snapshots": [], "example": e})
            g["count"] += 1
            if r["id"] not in g["snapshots"]:
                g["snapshots"].append(r["id"])
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("fix_ledger", ROOT / "scripts" / "fix_ledger.py")
        fl = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fl)
        entries = fl.load()
        for g in groups.values():
            ex = g["example"]
            text = " ".join(str(x) for x in (ex.get("message"), ex.get("label"), ex.get("why")) if x)
            g["ledger"] = [e["id"] for e in fl.find(text, entries)[:3]] if text else []
    except Exception:  # noqa: BLE001
        pass
    return sorted(groups.values(), key=lambda g: -g["count"])


def across_lines(groups: list[dict]) -> list[str]:
    lines = [f"{len(groups)} shape(s) of error"]
    for g in groups:
        ex = g["example"]
        lines.append(f"- {g['count']}x  {g['shape']}  (ledger: {', '.join(g.get('ledger') or []) or 'none'})")
        lines.append(f"    e.g. {str(ex.get('label') or '')[:80]}  in {', '.join(g['snapshots'][:3])}")
    return lines


def since_arg(text: str | None) -> float | None:
    if not text:
        return None
    return time.mktime(time.strptime(text, "%Y-%m-%d %H:%M" if " " in text else "%Y-%m-%d"))
