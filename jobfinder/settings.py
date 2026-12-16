"""Who the search is for: graduation date, home area, school, file names.

Defaults live in settings.example.yaml. Copy it to settings.local.yaml (git-ignored) and edit that; a key missing there
falls back to the example. Answers to application questions are separate (answers.local.yaml).
"""
from __future__ import annotations

import functools
import os
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "settings.example.yaml"
LOCAL = ROOT / "settings.local.yaml"


def _read(path: Path) -> dict:
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except OSError:
        return {}


@functools.lru_cache(maxsize=1)
def load() -> dict:
    """The example with the local file's values over it, section by section. JOBFINDER_SETTINGS names another local file
    (the tests point it at one that does not exist)."""
    data = _read(EXAMPLE)
    for section, values in _read(Path(os.environ.get("JOBFINDER_SETTINGS") or LOCAL)).items():
        if isinstance(values, dict) and isinstance(data.get(section), dict):
            data[section] = {**data[section], **values}
        else:
            data[section] = values
    return data


def get(key: str, default=None):
    """settings.get("local_area.name"); the default when the key is missing or null."""
    node = load()
    for part in key.split("."):
        node = node.get(part) if isinstance(node, dict) else None
    return default if node is None else node


def graduation() -> tuple[int, int]:
    """(year, month) of the graduation the scorer aims at."""
    year, month = str(get("target.graduation", "2027-05")).split("-")[:2]
    return int(year), int(month)


def graduation_text() -> str:
    """"May 2027"."""
    import calendar
    year, month = graduation()
    return f"{calendar.month_name[month]} {year}"


# Personal files and the examples they start from (`python -m jobfinder init`).
PERSONAL = {
    "settings.local.yaml": "settings.example.yaml",
    "answers.local.yaml": "answers.example.yaml",
    "factbase.yaml": "factbase.example.yaml",
    "essays/bank.yaml": "essays/bank.example.yaml",
    "cover_letters/presets.yaml": "cover_letters/presets.example.yaml",
}


def data_file(name: str) -> Path:
    """Your own file when it exists, else the example it starts from."""
    own = ROOT / name
    return own if own.is_file() else ROOT / PERSONAL[name]


def init(root: Path | None = None) -> list[str]:
    """Copy each example to the personal file it stands for; a file that exists is never touched."""
    root = Path(root or ROOT)
    made = []
    for own, example in PERSONAL.items():
        if not (root / own).exists():
            (root / own).write_bytes((root / example).read_bytes())
            made.append(own)
    return made
