"""SQLite persistence.

first_seen is the load-bearing field: source-reported dates are unreliable in
different ways per platform (Workday says "Posted 30+ Days Ago", evergreen reqs
reset their dates to look fresh), so freshness is measured from when WE first
saw a posting. Consequence: the first run makes everything look new, which is
what the seed flag exists to suppress.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from pathlib import Path

from .normalize import Job

# URL authority (normalize.URL_AUTHORITY) at or above which a source is a
# company's own board or careers system, so the link it carries now is the
# req's current link.
SAME_BOARD_AUTHORITY = 90
# At or above this a source lists openings the company itself posts (a board,
# a careers page, a page watch, the YC directory). Below it - GitHub lists (40),
# feeds, LinkedIn alerts, JobSpy - a source can keep carrying a dead link, so
# it cannot reopen a posting the job site said was gone.
VOUCH_AUTHORITY = 60
# A board's description replaces the stored one only when it is a real JD, not
# a teaser (Phenom and Jibe lists send a line or two; Workday's list sends none
# and enrich.py fetches the full text per req).
BOARD_JD_MIN = 200

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  id            TEXT PRIMARY KEY,
  company       TEXT NOT NULL,
  company_norm  TEXT NOT NULL,
  title         TEXT NOT NULL,
  title_norm    TEXT NOT NULL,
  location      TEXT,
  remote        INTEGER DEFAULT 0,
  us            INTEGER,
  url           TEXT NOT NULL,
  authority     INTEGER DEFAULT 0,
  source        TEXT NOT NULL,
  sources       TEXT,
  platform      TEXT,
  description   TEXT,
  posted_at     INTEGER,
  first_seen    INTEGER NOT NULL,
  last_seen     INTEGER NOT NULL,
  tier          TEXT,
  variant       TEXT,
  score         REAL DEFAULT 0,
  knockouts     TEXT,
  mirror_terms  TEXT,
  gaps          TEXT,
  status        TEXT DEFAULT 'new',
  applied_at    INTEGER,
  referral      INTEGER,
  notes         TEXT,
  fingerprint   TEXT,
  backlog       INTEGER DEFAULT 0,
  tag_sig       TEXT,
  score_base    REAL,
  score_sig     TEXT,
  verified_at   INTEGER
);
CREATE INDEX IF NOT EXISTS idx_fingerprint ON jobs(fingerprint);
CREATE INDEX IF NOT EXISTS idx_first_seen ON jobs(first_seen);
CREATE INDEX IF NOT EXISTS idx_status     ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_score      ON jobs(score);
-- adopt_registry_tiers asks for one company's open rows ~370 times a scan;
-- without this each ask read the whole table.
CREATE INDEX IF NOT EXISTS idx_company_norm ON jobs(company_norm);
-- The mail matcher asks for one employer's postings, or a Workday account's, for every job email. Searching the names
-- here and then reading by index replaced reads of the whole table, descriptions and all. Triggers keep the names for every writer; a name no row has any more stays
-- and matches nothing.
CREATE TABLE IF NOT EXISTS employers (norm TEXT PRIMARY KEY, compact TEXT NOT NULL) WITHOUT ROWID;
CREATE TRIGGER IF NOT EXISTS employers_insert AFTER INSERT ON jobs BEGIN
  INSERT OR IGNORE INTO employers VALUES (NEW.company_norm, REPLACE(NEW.company_norm, ' ', ''));
END;
CREATE TRIGGER IF NOT EXISTS employers_update AFTER UPDATE OF company_norm ON jobs BEGIN
  INSERT OR IGNORE INTO employers VALUES (NEW.company_norm, REPLACE(NEW.company_norm, ' ', ''));
END;
CREATE INDEX IF NOT EXISTS idx_employers_compact ON employers(compact);
CREATE INDEX IF NOT EXISTS idx_url ON jobs(url COLLATE NOCASE);

-- When each source was first harvested. Everything that arrived in a source's
-- very first harvest is that board's existing backlog, not news - adding a
-- company must not read as that company posting its whole board this morning.
CREATE TABLE IF NOT EXISTS sources_seen (
  source     TEXT PRIMARY KEY,
  first_seen INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT
);

-- One row per rendered brief. The .md file on disk is the permanent record and
-- is never rewritten; this stores WHICH postings were in it, so the UI can show
-- that same set as reviewable cards and remember decisions separately.
CREATE TABLE IF NOT EXISTS briefs (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at INTEGER NOT NULL,
  path       TEXT,
  day        TEXT,
  job_ids    TEXT NOT NULL,
  counts     TEXT
);
CREATE INDEX IF NOT EXISTS idx_briefs_day ON briefs(day);

CREATE TABLE IF NOT EXISTS runs (
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  started   INTEGER NOT NULL,
  finished  INTEGER,
  kind      TEXT,
  seen      INTEGER DEFAULT 0,
  new       INTEGER DEFAULT 0,
  closed    INTEGER DEFAULT 0,
  errors    TEXT
);
"""


# "Apply today" is news: postings first seen in the last 72 hours.
NEW_BOARD_GRACE = 7 * 86400

TODAY_WHERE = (
    "status='new' AND first_seen > ? AND score >= ? "
    "AND (COALESCE(backlog,0)=0 OR source IN "
    "(SELECT source FROM sources_seen WHERE first_seen > ?)) "
    "AND (knockouts IS NULL OR knockouts IN ('[]',''))"
)


def today_args(fresh_cut: int, threshold: float, now: int) -> tuple:
    """Parameters for TODAY_WHERE, in order."""
    return (fresh_cut, threshold, now - NEW_BOARD_GRACE)


class Store:
    def __init__(self, path: str | Path = "jobs.db"):
        self.path = str(path)
        # A long AI pass holds a write transaction open between its
        # periodic commits; the web server (and a CLI run started meanwhile)
        # must wait for it rather than raise "database is locked" after
        # sqlite's 5-second default.
        self.db = sqlite3.connect(self.path, timeout=60)
        self.db.row_factory = sqlite3.Row
        self._use_wal()
        self.db.executescript(SCHEMA)
        self._migrate()
        self.db.commit()

    def _use_wal(self) -> None:
        """Write-ahead logging: the dashboard reads on while a scan or a re-check writes. The mode is kept in the file,
        so this changes it once; while another connection is open it cannot be changed, and the next open tries again.
        A copy of the database must be made with SQLite's backup call (jobs.db alone misses what is in jobs.db-wal)."""
        if self.path == ":memory:" or self.db.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal":
            return
        self.db.execute("PRAGMA busy_timeout=2000")
        try:
            self.db.execute("PRAGMA journal_mode=WAL").fetchone()
        except sqlite3.OperationalError:
            pass
        self.db.execute("PRAGMA busy_timeout=60000")

    def _migrate(self) -> None:
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(jobs)")}
        if "backlog" not in cols:
            self.db.execute("ALTER TABLE jobs ADD COLUMN backlog INTEGER DEFAULT 0")
            self.db.execute(
                "CREATE INDEX IF NOT EXISTS idx_backlog ON jobs(backlog)")
            self.backfill_backlog()
        if "fingerprint" not in cols:
            self.db.execute("ALTER TABLE jobs ADD COLUMN fingerprint TEXT")
            self.db.execute(
                "CREATE INDEX IF NOT EXISTS idx_fingerprint ON jobs(fingerprint)")
            self.backfill_fingerprints()
        if "tag_sig" not in cols:
            # What the mirror/gaps tags were computed from (tag.tag_all). NULL
            # means "never tagged under a signature", so the first scan after
            # this column appears re-tags everything once.
            self.db.execute("ALTER TABLE jobs ADD COLUMN tag_sig TEXT")
        if "score_base" not in cols:
            # score.rescore_all's cache: the clock-free part of the score and
            # what it was computed from. NULL means "compute it on next pass".
            self.db.execute("ALTER TABLE jobs ADD COLUMN score_base REAL")
            self.db.execute("ALTER TABLE jobs ADD COLUMN score_sig TEXT")
        if "verified_at" not in cols:
            # stale.py: when the job site last confirmed this posting live,
            # though no scan had found it.
            self.db.execute("ALTER TABLE jobs ADD COLUMN verified_at INTEGER")
        if "gone_at" not in cols:
            # stale.py: when the job site said this posting was gone. A GitHub
            # list that keeps carrying the link does not reopen it; the
            # company's own board listing it again does (upsert).
            self.db.execute("ALTER TABLE jobs ADD COLUMN gone_at INTEGER")
        if "gone_checks" not in cols:
            self.db.execute("ALTER TABLE jobs ADD COLUMN gone_checks INTEGER DEFAULT 0")
            self.db.execute("ALTER TABLE jobs ADD COLUMN gone_first_at INTEGER")
            self.db.execute("ALTER TABLE jobs ADD COLUMN check_note TEXT")
        if not self.get_meta("gone_at_backfill_v1"):
            # Rows already closed were closed by a board that stopped listing them or by stale.py's site check or
            # 45-day window. Each says the posting is gone, so a list still carrying one must not reopen it either.
            # Keyed on its own marker: the column reached the real database before this.
            self.db.execute(
                "UPDATE jobs SET gone_at=CAST(strftime('%s','now') AS INTEGER) "
                "WHERE status='closed' AND gone_at IS NULL")
            self.set_meta("gone_at_backfill_v1", int(time.time()))
        if not self.get_meta("workday_places_v1"):
            self.backfill_workday_places()
        # v3: Adzuna's "Columbia, Howard County" and New York boroughs read as U.S. places now. v5: a U.S. place
        # another site gave a Workday req whose URL names a foreign country is unknown. (v4 was a first, too broad
        # draft of that rule that a running server picked up; v5 sets every row again, which puts back the 353 rows it
        # had cleared.)
        if not self.get_meta("us_reclassified_v5"):
            self.reclassify_us()
        if not self.db.execute("SELECT 1 FROM employers LIMIT 1").fetchone():
            # Rows stored before the employers table (the triggers add the rest).
            self.db.execute("INSERT OR IGNORE INTO employers SELECT DISTINCT company_norm, "
                            "REPLACE(company_norm, ' ', '') FROM jobs")

    def reclassify_us(self) -> int:
        """Set `us` again from today's classifier. A row keeps the value it was first stored with (an ingest cannot
        lift it), so rows stored before the classifier learned a place stayed wrong: 26 open rows in Milan, Madrid,
        Mumbai, Mexico City, Nairobi, Canada and Qatar were us=1, and the apply bot, which takes us=1 only, could
        have applied to them. Only a definite answer changes a row; an unknown one keeps the old value, except a
        U.S. row whose stated place and Workday URL disagree, which becomes unknown, so the bot does not take it."""
        from .normalize import listed_place_disagrees, posting_is_us
        rows = self.db.execute("SELECT id, location, url, us, remote, platform FROM jobs").fetchall()
        updates = []
        for r in rows:
            v = posting_is_us(r["location"], r["url"], bool(r["remote"]), r["platform"])
            if v is None:
                if r["us"] == 1 and listed_place_disagrees(r["location"], r["url"], r["platform"]):
                    updates.append((None, r["id"]))
                continue
            if int(v) != r["us"]:
                updates.append((int(v), r["id"]))
        self.db.executemany("UPDATE jobs SET us=? WHERE id=?", updates)
        self.set_meta("us_reclassified_v5", int(time.time()))
        self.db.commit()
        return len(updates)

    def backfill_workday_places(self) -> int:
        """Workday rows stored with no location: show the place the URL names and set `us` from it where it was
        unknown. New rows get this at insert (Job.stored_location, Job.us)."""
        from .normalize import is_us, place_or_url_place, workday_place
        rows = self.db.execute(
            "SELECT id, location, url, us, remote FROM jobs WHERE url LIKE '%myworkdayjobs.com%' "
            "AND (location IS NULL OR trim(location)='' OR location GLOB '[0-9]* [Ll]ocation*')"
        ).fetchall()
        updates = []
        for r in rows:
            blank = not (r["location"] or "").strip()
            loc = (workday_place(r["url"]) if blank else None) or r["location"]
            us = r["us"]
            if us is None:
                v = is_us(place_or_url_place(r["location"], r["url"]), bool(r["remote"]))
                us = None if v is None else int(v)
            if loc != r["location"] or us != r["us"]:
                updates.append((loc, us, r["id"]))
        self.db.executemany("UPDATE jobs SET location=?, us=? WHERE id=?", updates)
        self.set_meta("workday_places_v1", int(time.time()))
        self.db.commit()
        return len(updates)

    def backfill_fingerprints(self) -> int:
        from .normalize import url_fingerprint
        rows = self.db.execute(
            "SELECT id, url FROM jobs WHERE fingerprint IS NULL").fetchall()
        updates = [(url_fingerprint(r["url"]), r["id"]) for r in rows]
        self.db.executemany("UPDATE jobs SET fingerprint=? WHERE id=?",
                            [u for u in updates if u[0]])
        self.db.commit()
        return sum(1 for u in updates if u[0])

    def backfill_backlog(self) -> int:
        """Retro-mark the first harvest of every source added after seeding.

        A source whose earliest row postdates the global seed was added later,
        and everything within a few minutes of that earliest row came from its
        first harvest.
        """
        seeded = int(self.get_meta("seeded_at") or 0)
        if not seeded:
            return 0
        rows = self.db.execute(
            "SELECT source, MIN(first_seen) mn FROM jobs GROUP BY source").fetchall()
        n = 0
        for r in rows:
            if r["mn"] <= seeded + 3600:
                continue                     # part of the original seed run
            cur = self.db.execute(
                "UPDATE jobs SET backlog=1 WHERE source=? AND first_seen <= ?",
                (r["source"], r["mn"] + 900))
            n += cur.rowcount
            self.db.execute(
                "INSERT OR IGNORE INTO sources_seen(source,first_seen) VALUES(?,?)",
                (r["source"], r["mn"]))
        self.db.commit()
        return n

    def seen_sources(self) -> set:
        return {r["source"] for r in
                self.db.execute("SELECT source FROM sources_seen")}

    def new_board_sources(self, now: int) -> set:
        """Sources added within NEW_BOARD_GRACE. Their first harvest still
        shows in "Apply today", flagged so its age reads right: "2h old" is
        when we found the posting, not when the company posted it."""
        return {r["source"] for r in self.db.execute(
            "SELECT source FROM sources_seen WHERE first_seen > ?",
            (now - NEW_BOARD_GRACE,))}

    def remove_banned(self) -> dict:
        """Take every trace of the banned companies (sources.yaml `banned_companies`) out of the database: their postings,
        what hangs on them (queue rows, outreach, mail links) and the copies of their mail kept here. The mailbox itself
        is never touched. Returns what was removed."""
        from . import config
        banned = config.banned_names()
        out = {"jobs": 0, "queue": 0, "mail": 0, "outreach": 0, "assessments": 0}
        if not banned:
            return out
        ids = [r["id"] for r in self.db.execute("SELECT id, company_norm FROM jobs") if r["company_norm"] in banned]

        def has(table: str) -> bool:
            return bool(self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone())

        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]
            marks = ",".join("?" * len(chunk))
            for table, col, key in (("apply_queue", "job_id", "queue"), ("outreach_log", "job_id", "outreach"),
                                    ("job_outreach", "job_id", "outreach")):
                if has(table):
                    out[key] += self.db.execute(f"DELETE FROM {table} WHERE {col} IN ({marks})", chunk).rowcount
            if has("email_events"):
                self.db.execute(f"UPDATE email_events SET matched_job_id=NULL WHERE matched_job_id IN ({marks})", chunk)
            out["jobs"] += self.db.execute(f"DELETE FROM jobs WHERE id IN ({marks})", chunk).rowcount
        if has("email_events"):
            doomed = [r["id"] for r in self.db.execute(
                "SELECT id, from_addr, subject, company_guess FROM email_events")
                if config.mentions_banned(r["company_guess"], r["subject"], r["from_addr"])]
            for i in range(0, len(doomed), 400):
                chunk = doomed[i:i + 400]
                out["mail"] += self.db.execute(
                    f"DELETE FROM email_events WHERE id IN ({','.join('?' * len(chunk))})", chunk).rowcount
        if has("assessment_state"):
            from .normalize import norm_company
            keys = [r["key"] for r in self.db.execute("SELECT key FROM assessment_state")
                    if any(n in norm_company(r["key"].replace("::", " ").replace("|", " ")) for n in banned)]
            for k in keys:
                out["assessments"] += self.db.execute("DELETE FROM assessment_state WHERE key=?", (k,)).rowcount
        self.db.commit()
        return out

    def adopt_registry_tiers(self, companies) -> int:
        """Give every open row of a registered company that company's tiers.

        A tracker or feed row arrives before its company is in sources.yaml
        and gets the generalist default; registering the company later has
        to reach it, or Binance's SWE intern keeps scoring as tier C while
        Binance's own board scores as tier X. Union, never replace - tiers
        only ever widen, so a row can never lose a weight it already had.
        Returns the number of rows changed.
        """
        from .normalize import norm_company
        wanted: dict[str, set[str]] = {}
        for c in companies or []:
            tiers = {str(t).strip() for t in (c.get("tiers") or []) if str(t).strip()}
            if tiers and c.get("name"):
                for name in [c["name"], *(c.get("aliases") or [])]:
                    wanted.setdefault(norm_company(name), set()).update(tiers)
        n = 0
        for company_norm, tiers in wanted.items():
            rows = self.db.execute(
                "SELECT id, tier FROM jobs WHERE company_norm=? AND status!='closed'",
                (company_norm,)).fetchall()
            for r in rows:
                have = {t.strip() for t in (r["tier"] or "").split(",") if t.strip()}
                if tiers - have:
                    self.db.execute("UPDATE jobs SET tier=? WHERE id=?",
                                    (",".join(sorted(have | tiers)), r["id"]))
                    n += 1
        self.db.commit()
        return n

    def mark_sources_seen(self, sources, now: int) -> None:
        self.db.executemany(
            "INSERT OR IGNORE INTO sources_seen(source,first_seen) VALUES(?,?)",
            [(s, now) for s in sources])
        self.db.commit()

    # -- meta ---------------------------------------------------------------
    def get_meta(self, key: str, default=None):
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_meta(self, key: str, value) -> None:
        self.db.execute(
            "INSERT INTO meta(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )
        self.db.commit()

    @property
    def is_seeded(self) -> bool:
        return self.get_meta("seeded_at") is not None

    # -- writes -------------------------------------------------------------
    def upsert(self, jobs: list[Job], now: int | None = None) -> tuple[int, int]:
        """Insert or refresh. Returns (new, updated).

        On conflict we keep the earliest first_seen, bump last_seen, and adopt
        the incoming URL only if its source is more authoritative than the one
        already stored (ATS-direct beats an aggregator link).
        """
        now = now or int(time.time())
        from . import config
        banned = config.banned_names()
        if banned:                          # a banned company is never collected
            jobs = [j for j in jobs if j.company_norm not in banned]
        known = self.seen_sources()
        fresh_sources = {j.source for j in jobs} - known
        # Separate reqs one board lists under the same company, title and location.
        fps_by_key: dict[tuple[str, str], set] = {}
        for j in jobs:
            if j.authority >= SAME_BOARD_AUTHORITY and j.fingerprint:
                fps_by_key.setdefault((j.source, j.key), set()).add(j.fingerprint)
        shared = {k for k, fps in fps_by_key.items() if len(fps) > 1}
        new = updated = 0
        for j in jobs:
            fp = j.fingerprint
            # Once per job: for a Workday req with no location it parses the URL.
            us = j.us
            us = None if us is None else int(us)
            # A source's first harvest is its backlog, however new to us it is.
            backlog = 1 if j.source in fresh_sources else 0
            row_id, first_seen = j.key, now
            row = None
            if fp and (j.source, j.key) in shared:
                row = self.db.execute(
                    "SELECT id, authority, sources FROM jobs WHERE fingerprint=?", (fp,)
                ).fetchone()
                if row is None:
                    keyed = self.db.execute(
                        "SELECT id, authority, sources, fingerprint, first_seen FROM jobs WHERE id=?",
                        (j.key,)).fetchone()
                    if keyed is not None and keyed["fingerprint"] in (None, fp):
                        row = keyed
                    elif keyed is not None:
                        # A sibling req: its own row, as old as the row it was
                        # folded into, so it does not read as news.
                        row_id = hashlib.sha1(f"{j.key}|{fp}".encode("utf-8")).hexdigest()
                        first_seen = keyed["first_seen"] or now
            else:
                row = self.db.execute(
                    "SELECT id, authority, sources FROM jobs WHERE id=?", (j.key,)
                ).fetchone()
                if row is None and fp:
                    # Same requisition id in the apply URL means the same req, even
                    # when the company/title/location strings disagree.
                    row = self.db.execute(
                        "SELECT id, authority, sources FROM jobs WHERE fingerprint=?", (fp,)
                    ).fetchone()
            if row is None:
                self.db.execute(
                    """INSERT INTO jobs (id,company,company_norm,title,title_norm,location,
                       remote,us,url,authority,source,sources,platform,description,posted_at,
                       first_seen,last_seen,tier,variant,fingerprint,backlog,status)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'new')""",
                    (row_id, j.company, j.company_norm, j.title, j.title_norm, j.stored_location,
                     int(j.remote), us, j.url, j.authority,
                     j.source, json.dumps([j.source]), j.platform, j.description, j.posted_at,
                     first_seen, now, ",".join(j.tiers), j.variant, fp, backlog),
                )
                new += 1
            else:
                srcs = set(json.loads(row["sources"] or "[]"))
                better = 1 if j.authority > (row["authority"] or 0) else 0
                # A rename is real when the board that gave us this row now calls it something else; a merely
                # different spelling from another aggregator is not.
                retitle = 1 if (j.source in srcs or better) else 0
                # A board that re-posts a req gives it a new id and the old link dies: IMC's "Software Engineer, Early
                # Career" moved from job 4577504101 to 4796143101 and the row kept the dead link, because only a MORE
                # authoritative source could replace a URL. The company's own board carrying the row again may replace
                # it too. A list (authority 40) may not, or two lists linking differently would swap the link every
                # scan.
                relink = 1 if (better or (j.source in srcs and j.authority >= SAME_BOARD_AUTHORITY
                                          and j.authority >= (row["authority"] or 0))) else 0
                # A posting the job site said was gone stays closed while only
                # lists and alerts carry it; a source that lists real openings
                # (a board, a company page) reopens it.
                vouches = 1 if j.authority >= VOUCH_AUTHORITY else 0
                srcs.add(j.source)
                self.db.execute(
                    """UPDATE jobs SET last_seen=?, sources=?,
                       url=CASE WHEN ?=1 THEN ? ELSE url END,
                       authority=CASE WHEN ?=1 THEN ? ELSE authority END,
                       platform=CASE WHEN ?=1 THEN ? ELSE platform END,
                       title=CASE WHEN ?=1 THEN ? ELSE title END,
                       title_norm=CASE WHEN ?=1 THEN ? ELSE title_norm END,
                       location=CASE WHEN ?=1 AND ?<>'' THEN ? ELSE location END,
                       description=CASE WHEN ?=1 AND length(?) >= ? THEN ?
                                        WHEN length(?) > length(COALESCE(description,''))
                                        THEN ? ELSE description END,
                       posted_at=COALESCE(posted_at, ?),
                       fingerprint=CASE WHEN ?=1 THEN COALESCE(?, fingerprint)
                                        ELSE COALESCE(fingerprint, ?) END,
                       us=COALESCE(?, us),
                       status=CASE WHEN status='closed' AND (gone_at IS NULL OR ?=1)
                                   THEN 'new' ELSE status END,
                       gone_at=CASE WHEN ?=1 THEN NULL ELSE gone_at END,
                       gone_checks=CASE WHEN ?=1 THEN 0 ELSE gone_checks END,
                       gone_first_at=CASE WHEN ?=1 THEN NULL ELSE gone_first_at END,
                       check_note=CASE WHEN ?=1 THEN NULL ELSE check_note END
                       WHERE id=?""",
                    (now, json.dumps(sorted(srcs)), relink, j.url, better, j.authority,
                     better, j.platform,
                     retitle, j.title, retitle, j.title_norm,
                     retitle, j.location or "", j.location,
                     # The company's own board describes its req as it is now: its JD replaces a stored one, which may
                     # belong to a sibling req folded in before. Elsewhere the longer wins, since lists and alerts
                     # send cut-down text.
                     relink, j.description or "", BOARD_JD_MIN, j.description or "",
                     j.description or "", j.description or "",
                     # Target the stored row: on a fingerprint match its id is
                     # NOT j.key, because the two sources spelled the location
                     # (or company) differently.
                     j.posted_at, relink, fp, fp,
                     # A board or careers page listing it is the strongest word there is that it is open: its
                     # strikes (stale.py) go with the reopening.
                     us, vouches, vouches, vouches, vouches, vouches, row["id"]),
                )
                updated += 1
        if fresh_sources:
            self.mark_sources_seen(fresh_sources, now)
        self.db.commit()
        return new, updated

    def close_missing(self, source_prefix: str, run_start: int) -> int:
        """Mark reqs from a complete-board source as closed when they vanish.

        Only safe for sources that return their entire board in one call - all
        three Phase 1 ATS adapters do. Never call this for a keyword-filtered
        source, which would close everything outside the keyword.
        """
        return self.close_missing_many([source_prefix], run_start)

    def close_missing_many(self, source_prefixes, run_start: int) -> int:
        """close_missing() for many sources in one pass."""
        prefixes = tuple(p.lower() for p in source_prefixes if p)
        if not prefixes:
            return 0
        rows = self.db.execute(
            "SELECT id, sources FROM jobs WHERE status IN ('new','queued') AND last_seen < ?",
            (run_start,)).fetchall()
        ids = []
        for r in rows:
            try:
                srcs = json.loads(r["sources"] or "[]")
            except ValueError:
                continue
            if any(isinstance(s, str) and s.lower().startswith(prefixes) for s in srcs):
                ids.append((r["id"],))
        # The board is the authority on its own reqs: a list still carrying
        # the link must not reopen it (see upsert's `vouches`).
        cur = self.db.executemany(
            "UPDATE jobs SET status='closed', gone_at=? WHERE id=? AND status IN ('new','queued')",
            [(run_start, i) for (i,) in ids])
        self.db.commit()
        return cur.rowcount if ids else 0

    def set_scores(self, scored) -> None:
        """scored: iterable of (job_id, score, tier, variant, knockouts_json)."""
        self.db.executemany(
            "UPDATE jobs SET score=?, tier=?, variant=?, knockouts=? WHERE id=?",
            [(s, t, v, k, jid) for jid, s, t, v, k in scored],
        )
        self.db.commit()

    def record_brief(self, path: str, day: str, job_ids: list[str],
                     counts: dict) -> int:
        """Snapshot the postings a brief covered. Replaces the same day's
        snapshot so re-rendering does not create duplicates."""
        self.db.execute("DELETE FROM briefs WHERE day=?", (day,))
        cur = self.db.execute(
            "INSERT INTO briefs(created_at,path,day,job_ids,counts) "
            "VALUES(?,?,?,?,?)",
            (int(time.time()), str(path), day, json.dumps(job_ids),
             json.dumps(counts)))
        self.db.commit()
        return cur.lastrowid

    def briefs(self, limit: int = 30):
        return self.db.execute(
            "SELECT * FROM briefs ORDER BY created_at DESC LIMIT ?",
            (limit,)).fetchall()

    def start_run(self, kind: str) -> int:
        cur = self.db.execute(
            "INSERT INTO runs(started,kind) VALUES(?,?)", (int(time.time()), kind)
        )
        self.db.commit()
        return cur.lastrowid

    def finish_run(self, run_id, seen, new, closed, errors) -> None:
        self.db.execute(
            "UPDATE runs SET finished=?, seen=?, new=?, closed=?, errors=? WHERE id=?",
            (int(time.time()), seen, new, closed, json.dumps(errors), run_id),
        )
        self.db.commit()

    def last_run_before(self, run_id: int):
        row = self.db.execute(
            "SELECT started FROM runs WHERE id < ? AND finished IS NOT NULL "
            "ORDER BY id DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        return row["started"] if row else None

    # -- reads --------------------------------------------------------------
    def query(self, where: str = "1=1", params: tuple = (), order: str = "score DESC",
              limit: int = 500):
        return self.db.execute(
            f"SELECT * FROM jobs WHERE {where} ORDER BY {order} LIMIT ?", (*params, limit)
        ).fetchall()

    def all_open(self):
        return self.db.execute("SELECT * FROM jobs WHERE status != 'closed'").fetchall()

    def counts(self) -> dict:
        rows = self.db.execute("SELECT status, COUNT(*) n FROM jobs GROUP BY status").fetchall()
        return {r["status"]: r["n"] for r in rows}
