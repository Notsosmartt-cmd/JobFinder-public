"""Re-probe every endpoint in sources.yaml and report drift.

The failure mode this exists for is silent: a company migrates Greenhouse to
Ashby, its slug 404s, and you simply stop seeing that employer's requisitions
for however long it takes to notice. A board that previously returned postings
and now returns zero is an alarm, not a quiet day.

    python scripts/verify_sources.py            # probe everything
    python scripts/verify_sources.py --against jobs.db   # compare to last poll

Exit code 1 if anything regressed, so it can be wired to a scheduled task.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from jobfinder import config                                    # noqa: E402
from jobfinder.collectors.ats import PLATFORMS                  # noqa: E402
from jobfinder.collectors.extra import (AMAZON, EIGHTFOLD, ORACLE,  # noqa: E402
                                        RIPPLING, WORKABLE)
from jobfinder.store import Store                               # noqa: E402

TIMEOUT = httpx.Timeout(25.0, connect=10.0)
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) jobfinder/0.1"


async def _probe(client, company: dict) -> tuple[str, str, int, str]:
    """Returns (name, source_key, count, error)."""
    p = company.get("platform")
    name = company["name"]
    try:
        if p in PLATFORMS:
            url = PLATFORMS[p][0].format(slug=company["slug"])
            r = await client.get(url)
            r.raise_for_status()
            data = r.json()
            n = len(data if isinstance(data, list) else data.get("jobs", []))
            return name, f"{p}:{company['slug']}", n, ""
        if p == "workday":
            url = (f"https://{company['tenant']}.{company['wd']}.myworkdayjobs.com"
                   f"/wday/cxs/{company['tenant']}/{company['site']}/jobs")
            r = await client.post(url, json={"appliedFacets": {}, "limit": 1,
                                             "offset": 0, "searchText": ""})
            r.raise_for_status()
            return name, f"workday:{company['tenant']}", int(r.json().get("total") or 0), ""
        if p == "workable":
            r = await client.get(WORKABLE.format(slug=company["slug"]))
            r.raise_for_status()
            return name, f"workable:{company['slug']}", len(r.json().get("jobs", [])), ""
        if p == "rippling":
            r = await client.get(RIPPLING.format(slug=company["slug"]))
            r.raise_for_status()
            return name, f"rippling:{company['slug']}", len(r.json() or []), ""
        if p == "eightfold":
            r = await client.get(EIGHTFOLD.format(host=company["host"],
                                                  domain=company["domain"], start=0))
            r.raise_for_status()
            return name, f"eightfold:{company['domain']}", int(r.json().get("count") or 0), ""
        if p == "oracle_cloud":
            r = await client.get(ORACLE.format(host=company["host"],
                                               site=company["site"], offset=0))
            r.raise_for_status()
            items = (r.json() or {}).get("items") or []
            reqs = items[0].get("requisitionList", []) if items else []
            return name, f"oracle:{company['host']}", len(reqs), ""
        if p == "custom" and name.startswith("Amazon"):
            r = await client.get(AMAZON.format(q="software+engineer"))
            r.raise_for_status()
            return name, "amazon:jobs", int(r.json().get("hits") or 0), ""
    except Exception as exc:  # noqa: BLE001
        return name, f"{p}:{company.get('slug', company.get('tenant', '?'))}", 0, \
            f"{type(exc).__name__}: {exc}"
    return name, f"{p}:?", -1, "no probe for this platform"


async def _run(companies):
    headers = {"User-Agent": UA, "Accept": "application/json",
               "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=TIMEOUT, headers=headers,
                                 follow_redirects=True) as client:
        sem = asyncio.Semaphore(6)

        async def guarded(c):
            async with sem:
                return await _probe(client, c)

        return await asyncio.gather(*[guarded(c) for c in companies])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--against", help="compare counts to this jobs.db")
    args = ap.parse_args()

    companies = config.companies()
    print(f"Probing {len(companies)} sources...\n")
    results = asyncio.run(_run(companies))

    prior = {}
    if args.against and Path(args.against).exists():
        store = Store(args.against)
        for row in store.db.execute(
                "SELECT source, COUNT(*) n FROM jobs GROUP BY source"):
            prior[row["source"]] = row["n"]

    dead, empty, ok = [], [], []
    for name, key, count, err in sorted(results):
        if err:
            dead.append((name, key, err))
        elif count == 0:
            empty.append((name, key))
        else:
            ok.append((name, key, count))

    for name, key, count in ok:
        was = prior.get(key)
        flag = ""
        if was and count < was * 0.5:
            flag = f"   <-- was {was}, halved"
        print(f"  ok    {name[:26]:28s} {count:6d}{flag}")
    for name, key in empty:
        print(f"  EMPTY {name[:26]:28s}      0   <-- board answered but is empty")
    for name, key, err in dead:
        print(f"  DEAD  {name[:26]:28s}          {err[:60]}")

    print(f"\n{len(ok)} ok, {len(empty)} empty, {len(dead)} unreachable")
    if empty or dead:
        print("\nAn empty or unreachable board is usually an ATS migration, not a")
        print("hiring freeze. Google '<company> careers' and update sources.yaml.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
