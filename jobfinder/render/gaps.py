"""gaps.md - what the postings ask for that the fact base cannot support.

The resume system can tell you how to present what you have. It structurally
cannot tell you what you are missing, because section 3 forbids writing down
anything unproven. This report answers the question from the other side:
across every posting that scored well enough to be worth applying to, which
terms keep appearing that we have to skip?

After a month that is a study plan, not a resume edit.
"""
from __future__ import annotations

import json
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

from ..score import best_tier

KIND_LABEL = {
    "ask_owner": "Ask the owner",
    "forbidden": "Ruled out by section 3",
    "not_in_factbase": "Not in the fact base",
}


def render(store, out_path: str | Path = "gaps.md", min_score: float = 0.45,
           now: int | None = None) -> str:
    now = now or int(time.time())
    rows = store.query("status != 'closed' AND score >= ? AND gaps IS NOT NULL",
                       (min_score,), order="score DESC", limit=100000)

    counts: Counter = Counter()
    kinds: dict[str, str] = {}
    notes: dict[str, str] = {}
    by_variant: dict[str, Counter] = defaultdict(Counter)
    by_tier: dict[str, Counter] = defaultdict(Counter)
    examples: dict[str, list] = defaultdict(list)
    scored_rows = 0

    for r in rows:
        try:
            items = json.loads(r["gaps"] or "[]")
        except ValueError:
            continue
        scored_rows += 1
        for g in items:
            term = g["term"]
            counts[term] += 1
            kinds[term] = g.get("kind", "not_in_factbase")
            if g.get("note"):
                notes[term] = g["note"]
            by_variant[term][r["variant"] or "?"] += 1
            by_tier[term][best_tier(r["tier"])] += 1
            if len(examples[term]) < 3:
                examples[term].append(f"{r['company']} - {r['title'][:52]}")

    today = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    L = [f"# Gap report - {today}", "",
         f"Across {scored_rows} open postings scoring >= {min_score}, tagged against "
         f"`factbase.yaml`.", "",
         "These are terms the postings asked for that the fact base does not support. "
         "None of them may go on a resume (RESUME_TUNING_GUIDE section 3). The point "
         "of counting them is to see which one, actually learned, would unlock the "
         "most requisitions.", ""]

    if not scored_rows:
        L += ["_No tagged postings yet. Run `python -m jobfinder poll` first._", ""]
        text = "\n".join(L)
        Path(out_path).write_text(text, encoding="utf-8")
        return text

    ask = [t for t in counts if kinds[t] == "ask_owner"]
    if ask:
        L += ["## Answer these and the fact base grows", "",
              "Cheapest wins on the list: these are not gaps in skill, only gaps in "
              "what has been confirmed.", ""]
        for t in sorted(ask, key=lambda x: -counts[x]):
            L.append(f"- **{t}** - {counts[t]} postings. {notes.get(t,'')}")
        L.append("")

    L += ["## Most-requested, ranked", "",
          "| Term | Postings | Kind | Mostly wants | Top tier |",
          "|---|---:|---|---|---|"]
    for term, n in counts.most_common(30):
        if kinds[term] == "ask_owner":
            continue
        variant = by_variant[term].most_common(1)[0][0]
        tier = by_tier[term].most_common(1)[0][0]
        L.append(f"| {term} | {n} | {KIND_LABEL[kinds[term]]} | {variant} | {tier} |")
    L.append("")

    top = [t for t, _ in counts.most_common(6) if kinds[t] != "ask_owner"][:5]
    if top:
        L += ["## Where the top five show up", ""]
        for t in top:
            L.append(f"**{t}** ({counts[t]} postings, {KIND_LABEL[kinds[t]].lower()})")
            if notes.get(t):
                L.append(f"  - note: {notes[t]}")
            for ex in examples[t]:
                L.append(f"  - {ex}")
            L.append("")

    L += ["---", "",
          "A term appears here only if it is in `factbase.yaml` under `tracked`, "
          "`forbidden`, or `confirm`. Something asked for constantly but absent from "
          "all three is invisible to this report - add it to `tracked` and it will "
          "start counting.", ""]

    text = "\n".join(L)
    Path(out_path).write_text(text, encoding="utf-8")
    return text
