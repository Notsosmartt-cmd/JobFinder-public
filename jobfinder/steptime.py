"""Seconds per kind of step inside one application, for the bot's log."""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager

_T = threading.local()

KINDS = ("plan", "fill", "submit")


def _state() -> dict:
    if not hasattr(_T, "s"):
        _T.s = {"page": {}, "all": {}, "t0": time.time(), "app0": time.time()}
    return _T.s


def start() -> None:
    """A new application on this thread: forget the last one."""
    _T.s = {"page": {}, "all": {}, "t0": time.time(), "app0": time.time()}


def add(kind: str, seconds: float) -> None:
    try:
        st = _state()
        for tally in (st["page"], st["all"]):
            n, s = tally.get(kind, (0, 0.0))
            tally[kind] = (n + 1, s + seconds)
    except Exception:  # noqa: BLE001 - timing never stops a run
        pass


@contextmanager
def clock(kind: str):
    t = time.time()
    try:
        yield
    finally:
        add(kind, time.time() - t)


@contextmanager
def model():
    """Around one request to a local model."""
    with clock("model"):
        yield


def _fmt(tally: dict, total: float, label: str) -> str:
    def part(kind: str, name: str) -> str:
        n, s = tally.get(kind, (0, 0.0))
        return f"{name} {s:.0f}s" if s >= 0.5 else ""

    n_model, s_model = tally.get("model", (0, 0.0))
    plan = part("plan", "reading and planning")
    if plan and n_model:
        plan += f" (model: {n_model} call{'s' if n_model != 1 else ''}, {s_model:.0f}s)"
    elif n_model:
        plan = f"model {n_model} call{'s' if n_model != 1 else ''}, {s_model:.0f}s"
    named = sum(tally.get(k, (0, 0.0))[1] for k in ("plan", "fill", "submit"))
    rest = max(0.0, total - named)
    parts = [p for p in (plan, part("fill", "filling"), part("submit", "Submit and confirmation")) if p]
    parts.append(f"everything else {rest:.0f}s (sign-in, uploads, Next, waits)")
    return f"   time: {label} {total:.0f}s: " + ", ".join(parts)


def page_line(number: int) -> str:
    """The split for the page just planned and filled; starts the next page's clock."""
    try:
        st = _state()
        now = time.time()
        line = _fmt(st["page"], now - st["t0"], f"page {number}")
        st["page"] = {}
        st["t0"] = now
        return line
    except Exception:  # noqa: BLE001
        return ""


def tail_line(label: str = "last step") -> str:
    """The time since the last page line (Submit and what follows), then reset."""
    try:
        st = _state()
        now = time.time()
        line = _fmt(st["page"], now - st["t0"], label)
        st["page"] = {}
        st["t0"] = now
        return line
    except Exception:  # noqa: BLE001
        return ""


def snapshot() -> dict:
    """The whole application's tally as {kind: [calls, seconds]} (for logs/apply_metrics.jsonl)."""
    try:
        st = _state()
        out = {k: [n, round(s, 1)] for k, (n, s) in st["all"].items()}
        out["total"] = [1, round(time.time() - st["app0"], 1)]
        return out
    except Exception:  # noqa: BLE001
        return {}


def summary() -> str:
    try:
        st = _state()
        return _fmt(st["all"], time.time() - st["app0"], "whole application")
    except Exception:  # noqa: BLE001
        return ""
