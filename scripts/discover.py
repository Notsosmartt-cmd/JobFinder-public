"""Find a company's public job API from nothing but its name."""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

TIMEOUT = httpx.Timeout(12.0, connect=6.0)
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) jobfinder-discover/0.1"

WD_HOSTS = ["wd1", "wd5", "wd3", "wd12", "wd103", "wd2"]
WD_SITES = ["External", "Careers", "EXT", "Search", "External_Career_Site",
            "ExternalCareerSite", "Professional", "careers", "external",
            "{t}", "{t}_careers", "{t}Careers", "{t}_External", "Global"]


def slugs(name: str) -> list[str]:
    """Plausible ATS slugs for a company name, most likely first."""
    low = re.sub(r"[^a-z0-9 ]", "", name.lower())
    words = low.split()
    joined = "".join(words)
    out = [joined, "-".join(words), words[0] if words else joined]
    if len(words) > 1:
        out.append("".join(w[0] for w in words))          # initialism
        out.append(words[0] + words[-1])
    for suffix in ("inc", "corp", "llc", "technologies", "group"):
        if joined.endswith(suffix):
            out.append(joined[: -len(suffix)])
    seen, uniq = set(), []
    for s in out:
        if s and len(s) > 1 and s not in seen:
            seen.add(s)
            uniq.append(s)
    return uniq


async def _try(client, url, method="GET", body=None):
    try:
        r = (await client.post(url, json=body) if method == "POST"
             else await client.get(url))
        if r.status_code != 200:
            return None
        return r.json()
    except Exception:  # noqa: BLE001 - a miss is the normal case here
        return None


async def probe_boards(client, sem, name, slug):
    """The GET-only platforms, where the slug is the whole answer."""
    async with sem:
        d = await _try(client, f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
        if d and d.get("jobs"):
            return dict(name=name, platform="greenhouse", slug=slug,
                        count=len(d["jobs"]))

        d = await _try(client, f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
        if d and d.get("jobs"):
            return dict(name=name, platform="ashby", slug=slug, count=len(d["jobs"]))

        d = await _try(client, f"https://api.lever.co/v0/postings/{slug}?mode=json")
        if isinstance(d, list) and d:
            return dict(name=name, platform="lever", slug=slug, count=len(d))

        d = await _try(client,
                       f"https://apply.workable.com/api/v1/widget/accounts/{slug}")
        if d and d.get("name"):
            full = await _try(
                client,
                f"https://apply.workable.com/api/v1/widget/accounts/{slug}?details=true")
            n = len((full or {}).get("jobs") or [])
            if n:
                return dict(name=name, platform="workable", slug=slug, count=n)

        d = await _try(client,
                       f"https://api.smartrecruiters.com/v1/companies/{slug}/postings")
        if d and d.get("totalFound"):
            return dict(name=name, platform="smartrecruiters", slug=slug,
                        count=d["totalFound"])

        d = await _try(client,
                       f"https://api.rippling.com/platform/api/ats/v1/board/{slug}/jobs")
        if isinstance(d, list) and d:
            return dict(name=name, platform="rippling", slug=slug, count=len(d))
    return None


async def probe_workday(client, sem, name, tenant):
    """Workday needs tenant AND site id, so this is the expensive path."""
    for host in WD_HOSTS:
        for site_tpl in WD_SITES:
            site = site_tpl.replace("{t}", tenant)
            url = (f"https://{tenant}.{host}.myworkdayjobs.com"
                   f"/wday/cxs/{tenant}/{site}/jobs")
            async with sem:
                d = await _try(client, url, "POST",
                               {"appliedFacets": {}, "limit": 1, "offset": 0,
                                "searchText": ""})
            if d and int(d.get("total") or 0) > 0:
                return dict(name=name, platform="workday", tenant=tenant,
                            wd=host, site=site, count=int(d["total"]))
    return None


async def discover(names: list[str], workday: bool = True) -> list[dict]:
    sem = asyncio.Semaphore(12)
    found: dict[str, dict] = {}
    headers = {"User-Agent": UA, "Accept": "application/json",
               "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=TIMEOUT, headers=headers,
                                 follow_redirects=True) as client:
        tasks = [probe_boards(client, sem, n, s) for n in names for s in slugs(n)]
        for res in await asyncio.gather(*tasks):
            if res and res["name"] not in found:
                found[res["name"]] = res

        if workday:
            todo = [n for n in names if n not in found]
            wd_tasks = [probe_workday(client, sem, n, t)
                        for n in todo for t in slugs(n)[:3]]
            for res in await asyncio.gather(*wd_tasks):
                if res and res["name"] not in found:
                    found[res["name"]] = res
    return [found[n] for n in names if n in found]


def as_yaml(rows: list[dict]) -> str:
    out = []
    for r in rows:
        if r["platform"] == "workday":
            out.append(
                f'  - {{name: {r["name"]}, platform: workday, '
                f'tenant: {r["tenant"]}, wd: {r["wd"]}, site: {r["site"]}, '
                f'tiers: [], variant: SWE, status: verified}}   # {r["count"]} reqs')
        else:
            out.append(
                f'  - {{name: {r["name"]}, slug: {r["slug"]}, '
                f'platform: {r["platform"]}, tiers: [], variant: SWE, '
                f'status: verified}}   # {r["count"]} reqs')
    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("names", nargs="*")
    ap.add_argument("--file", help="one company name per line")
    ap.add_argument("--yaml", action="store_true", help="emit sources.yaml rows")
    ap.add_argument("--no-workday", action="store_true")
    ap.add_argument("--json", help="write raw findings here")
    args = ap.parse_args()

    names = list(args.names)
    if args.file:
        names += [l.strip() for l in Path(args.file).read_text(
            encoding="utf-8").splitlines() if l.strip() and not l.startswith("#")]
    if not names:
        ap.error("give company names or --file")

    rows = asyncio.run(discover(names, workday=not args.no_workday))
    missing = [n for n in names if n not in {r["name"] for r in rows}]

    if args.yaml:
        print(as_yaml(rows))
    else:
        for r in rows:
            where = (f'{r["tenant"]}.{r["wd"]}/{r["site"]}'
                     if r["platform"] == "workday" else r["slug"])
            print(f'  {r["count"]:6d}  {r["platform"]:16s} {r["name"][:26]:28s} {where}')
    print(f"\n{len(rows)}/{len(names)} found."
          f" Not found: {', '.join(missing) if missing else 'none'}", file=sys.stderr)
    if args.json:
        Path(args.json).write_text(json.dumps(rows, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
