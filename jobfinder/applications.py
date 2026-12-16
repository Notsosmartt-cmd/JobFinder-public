"""Every application, from two records: what the bot did (apply_queue,
fill_runs) and what the employers' emails say (email_events).

The mail scanner already sorts job mail into applied / assessment / rejected / interview / offer and attaches each
email to a posting (or to a placeholder row for an employer JobFinder does not watch)."""
from __future__ import annotations

import time
from functools import lru_cache

# Mail that only exists after an application went in.
AFTER_APPLYING = ("applied", "assessment", "rejected", "interview", "offer", "followup")


def _has(store, table: str) -> bool:
    return bool(store.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone())


def unmark_unbacked(store) -> int:
    """Put back postings that only an email's link had marked applied, once no email sits on them any more.

    sync_from_mail and relink_from_mail mark a posting applied and date it by the email; a re-file that moves that
    email to the posting it really answers left the mark behind, so the bot never applied there and the Applied list
    showed an application that was never made. Only a mark dated exactly by an email is put back, and never one with
    an email on it, a bot attempt, a note, a referral or a place in the bot's queue. It goes back to new, or to
    closed when the site has dropped the posting. Returns how many."""
    if not _has(store, "email_events"):
        return 0
    guards = ["COALESCE(j.notes,'')=''", "COALESCE(j.referral,0)=0",
              "NOT EXISTS (SELECT 1 FROM email_events e WHERE e.matched_job_id=j.id)",
              "EXISTS (SELECT 1 FROM email_events e WHERE e.received_at=j.applied_at)"]
    if _has(store, "fill_runs"):
        guards.append("NOT EXISTS (SELECT 1 FROM fill_runs f WHERE f.job_id=j.id "
                      "AND f.outcome IN ('submitted','already_applied','unconfirmed'))")
    if _has(store, "apply_queue"):
        guards.append("NOT EXISTS (SELECT 1 FROM apply_queue q WHERE q.job_id=j.id)")
    rows = store.db.execute("SELECT j.id FROM jobs j WHERE j.status='applied' AND j.source <> 'mail' AND "
                            "j.applied_at IS NOT NULL AND " + " AND ".join(guards)).fetchall()
    for r in rows:
        store.db.execute("UPDATE jobs SET status = CASE WHEN gone_at IS NOT NULL THEN 'closed' ELSE 'new' END, "
                         "applied_at = NULL WHERE id=? AND status='applied'", (r[0],))
    store.db.commit()
    return len(rows)


def sync_from_mail(store, *, commit=True) -> int:
    """Mark postings applied that an employer's email shows were applied to. Returns how many rows changed."""
    if not _has(store, "email_events"):
        return 0
    from . import submission_mail
    result = submission_mail.reconcile(store)
    marks = ",".join("?" * len(AFTER_APPLYING))
    found: dict[str, int] = {}
    for r in store.db.execute(
            f"SELECT e.matched_job_id AS id, e.received_at AS at, e.title_guess, j.title FROM email_events e "
            f"JOIN jobs j ON j.id = e.matched_job_id WHERE e.kind IN ({marks}) AND NOT EXISTS "
            "(SELECT 1 FROM submission_mail_detached d WHERE d.mail_id=e.id)", AFTER_APPLYING):
        # Only when the email names THIS job: most mail names the company only, and the matcher then picks some
        # posting of that company. The same test the mail matcher uses to attach an email to a posting, so an email on
        # a posting means an application to it.
        if title_fits(r["title_guess"], r["title"]):
            found[r["id"]] = min(found.get(r["id"], r["at"] or 0) or (r["at"] or 0), r["at"] or 0)
    rows = [{"id": k, "at": v} for k, v in found.items()]
    n = 0
    for r in rows:
        cur = store.db.execute(
            "UPDATE jobs SET status='applied', applied_at=MIN(COALESCE(applied_at, ?), ?) "
            "WHERE id=? AND COALESCE(status, 'new') IN ('new', 'queued', 'closed')",
            (r["at"] or int(time.time()), r["at"] or int(time.time()), r["id"]))
        n += cur.rowcount
    if commit:
        store.db.commit()
        from .mail import prune_orphan_placeholders
        prune_orphan_placeholders(store)         # the reconcile above may have moved a placeholder's last email
    return n + result["confirmed"]


import re as _re

# A job title named in an application email ("...for our Threat Researcher opening", "your application for the Network
# Engineer (#2402465) position"). A bracketed part that belongs to the title ("(2027 Grads)", "(Summer 2027)",
# "(NYC)"), never a requisition number ("(#2402465)", "(ID: 3137751)", "", "(R000157913)"). Cut at the bracket, P&G's
# "Data & AI Engineering (2027 Grads)" read "Data & AI Engineering", which fits its Internship posting as well, and
# the application went on the Internship.
_REQ_START = r"\s*(?:#|id\b|req|job\b|jr|r\d|\d{4,}\)|20\d\d-\d)"
_KEPT_BRACKET = r"(?:\s*\((?!" + _REQ_START + r")[^()\n]{1,30}\))?"
_REQ_BRACKET = _re.compile(r"\s*\((?=" + _REQ_START + r")[^()\n]*\)", _re.I)
_A_SENTENCE = _re.compile(r"\b(does|did|not|will|would|have|has|had|is|are|was|were|been|you|your|our|we|thank|thanks|"
                          r"taking|applying|apply|received|reviewing|currently|interest)\b", _re.I)
_TITLE_RX = [
    r"\bRe: (?P<t>[^\n]{3,120}?)\s+20\d\d-\d{4,6}\b",
    r"for (?:our|the) (?P<t>[^.!?\n]{3,90}?) (?:opening|position|role|job|posting|requisition)\b",
    # Up to 160 letters: Amazon's "application for the Software Development Engineer, Amazon Dedicated Cloud, Early
    # Career - 2026, Amazon Dedicated Cloud (ADC) (ID: 10529546) position" was cut at its first comma.
    r"(?:application|applying|interest)(?: process)? (?:for|to|in) (?:the |our )?(?P<t>[^.!?\n]{3,160}?) "
    r"(?:opening|position|role|job)\b",
    # A recruiter's "I received your application for the Software Engineer Intern - Telematics and would love to
    # schedule time": the title runs to the "and", dashes and all. The pattern below stops at the first " - " (a
    # "<title> - <company>" subject) and read this one as "Software Engineer Intern". Only a person's own "I
    # received": an automatic receipt's "we received your application for X, and we are delighted" moved Lever
    # receipts onto postings never applied to.
    r"\bI(?:'ve| have)? (?:received|reviewed|seen) your application for (?:the |our )?(?P<t>[^.!?\n(]{3,120}?)"
    r" and (?:would|will|we|I)\b",
    # "your application to the position Data & AI Engineering (2027 Grads) !", "our application process for ...".
    r"(?:application|applying)(?: process)? (?:for|to) (?:the )?(?P<t>[^.!?\n(]{3,90}?" + _KEPT_BRACKET + r")"
    r"(?: at | with | - |, |\s*\(|\s*!|$)",
]
_ROLE_WORD = _re.compile(r"engineer|developer|analyst|intern|scientist|researcher|technician|administrator|architect"
                         r"|specialist|associate|programmer|consultant|manager|co-?op|apprentice|designer|tester", _re.I)


def email_title(subject: str, snippet: str, guess: str | None = None) -> str | None:
    """The job title an application email names, or None. Only phrases that
    look like a job title count (a role word, at most 12 words)."""
    text = f"{subject}\n{snippet}"
    found = [list(_re.finditer(rx, text, _re.I)) for rx in _TITLE_RX]
    # Each pattern's first phrase first, as before; then its later ones ("Thank you for Applying to Amazon!" names no
    # title, the body's "application for Software Development Engineer - ..." does).
    later = [m.group("t") for ms in found for m in ms[1:]]
    for cand in [guess] + [ms[0].group("t") for ms in found if ms] + later:
        # "...for the role of GDI Information Security Analyst Intern", "your job Software Engineering application"
        cand = _re.sub(r"^\s*following (?:job )?(?:posting|position|role)\s*:\s*", "", cand or "", flags=_re.I)
        t = _re.sub(r"^(?:(?:the|a|an)\s+)?(?:role|position|job|posting|opening)(?:\s+of)?(?:\s*:\s*|\s+)", "",
                    (cand or "").strip(" -:\"',"), flags=_re.I).strip(" -:\"',")
        t = _REQ_BRACKET.sub("", t).strip(" -:\"',")
        words = [w for w in t.split() if _re.search(r"\w", w)]
        if t and _ROLE_WORD.search(t) and len(words) <= 16 and not _re.match(r"(the|a|an|this|our)\b", t, _re.I) \
                and not _A_SENTENCE.search(t) and _telling_words(t):
            return t
    return None


@lru_cache(maxsize=500_000)
def title_fits(named: str | None, posting: str | None, loose: bool = True) -> bool:
    """True when the title an email names is this posting's title: the two read
    alike once requisition numbers are set aside, or one holds the other and
    covers most of it ("Software Engineer 1" in "Software Engineer 1 (Java,
    Linux, Spring)"). An email that names no title fits no posting."""
    from difflib import SequenceMatcher
    a, b = _plain_title(named), _plain_title(posting)
    if not a or not b:
        return False
    # "2027 Summer Intern, BS/MS, Software Engineer" is not the "MS, PhD" posting.
    da, db = set(_DEGREE.findall(a)), set(_DEGREE.findall(b))
    if da and db and da != db:
        return False
    if a == b:
        return True
    # Alike, but a two-word title has to be exact: "Software Engineering" is not Oracle's "Software Engineer Intern".
    # real_quick_ratio and quick_ratio are upper bounds of ratio: the same answer, sooner.
    if loose and (alike := _alike_words(a, b)):
        ra, rb = alike
        if min(len(ra.split()), len(rb.split())) >= 3 and (m := SequenceMatcher(None, ra, rb)).real_quick_ratio() >= 0.85 \
                and m.quick_ratio() >= 0.85 and m.ratio() >= 0.85:
            return True
    # Held inside the other: three words at least, so a bare "Software Engineer" does not pick one of a company's many
    # software postings.
    short, long_ = sorted((a, b), key=len)
    if len(short.split()) >= 3 and f" {short} " in f" {long_} " and len(short) >= 0.5 * len(long_):
        return True
    return _same_words(a, b)


_SEASON = frozenset(("summer", "fall", "autumn", "winter", "spring"))


def _alike_words(a: str, b: str) -> tuple[str, str] | None:
    """The two titles for "reads alike", or None when a real word on one side has nothing like it on the other.

    A season or year only one side gives is set aside (two that both give must agree). Every other word of four
    letters or more needs a counterpart: the same word, one beginning the other ("engineer", "engineering"), or a
    near spelling ("Intergration")."""
    wa, wb = a.split(), b.split()
    for pick in (lambda w: w in _SEASON, lambda w: bool(_re.fullmatch(r"20\d\d", w))):
        sa, sb = {w for w in wa if pick(w)}, {w for w in wb if pick(w)}
        if sa and sb and sa != sb:
            return None
        if not (sa and sb):
            wa, wb = [w for w in wa if not pick(w)], [w for w in wb if not pick(w)]
    for one, other in ((wa, wb), (wb, wa)):
        if any(len(w) >= 4 and not any(_like_word(w, v) for v in other) for w in one):
            return None
    return " ".join(wa), " ".join(wb)


def _like_word(w: str, v: str) -> bool:
    """The same word, one beginning the other ("engineer", "engineering"), or a near spelling ("Intergration")."""
    from difflib import SequenceMatcher
    return w == v or (min(len(w), len(v)) >= 4 and (w.startswith(v) or v.startswith(w))) \
        or SequenceMatcher(None, w, v).ratio() >= 0.85


# Words every kind of posting has: two titles sharing only these say nothing about being the same job.
_GENERIC_TITLE_WORDS = frozenset(
    "engineer engineering intern internship new grad graduate early career level entry junior senior associate "
    "program programme co op coop full time part the and for with year month months".split()) | _SEASON


def _telling_words(title: str | None) -> list[str]:
    """The words of a title that tell one job from another: three letters or more, no digit (years, requisition
    numbers), not a word every posting has."""
    # Plurals too: P&G's "Site Digital IT Manager (2027 Grads)" and "Data & AI Engineering - 2027 Grads" shared "grads".
    # Two letters count when they are not a small word: HII's "2027 IT SUMMER INTERNSHIP - IT INTERN" is told by "IT".
    return [w for w in _plain_title(title).split()
            if (len(w) >= 3 or (len(w) == 2 and w not in _SMALL_WORDS)) and w not in _GENERIC_TITLE_WORDS
            and w.removesuffix("s") not in _GENERIC_TITLE_WORDS and not _re.search(r"\d", w)]


_SMALL_WORDS = frozenset("of to in at an or on by as is be we us my no so do go up if".split())


@lru_cache(maxsize=200_000)
def title_shares_word(a: str | None, b: str | None) -> bool:
    """False only when both titles have words that tell jobs apart and share none of them. An application whose title
    only reads somewhat like an email's is a candidate for it only so (mail._best_match): P&G's "IT Engineering
    (Software, Platform, & Network)" went on its "Data & AI Engineering Internship", which shares only
    "Engineering"."""
    wa, wb = _telling_words(a), _telling_words(b)
    return not (wa and wb) or any(_like_word(w, v) for w in wa for v in wb)


def _same_words(a: str, b: str) -> bool:
    """The same words in another order, a season or year one side does not give set aside: Workday's "Intern - Software
    Engineer - Summer 2027" is the tracker's "Software Engineer Intern". Two seasons or years that both sides give
    must agree, so a Fall 2026 email never fits the Summer 2027 posting."""
    wa, wb = a.split(), b.split()
    for pick in (lambda w: w in _SEASON, lambda w: bool(_re.fullmatch(r"20\d\d", w))):
        sa, sb = {w for w in wa if pick(w)}, {w for w in wb if pick(w)}
        if sa and sb and sa != sb:
            return False
    core_a = {w for w in wa if w not in _SEASON and not _re.fullmatch(r"20\d\d", w)}
    core_b = {w for w in wb if w not in _SEASON and not _re.fullmatch(r"20\d\d", w)}
    return len(core_a) >= 3 and core_a == core_b


# Subject lines shorten titles ("SWE Intern") and pad them ("2025 summer internship opportunity").
_ABBREV = {"swe": "software engineer", "sde": "software development engineer", "sre": "site reliability engineer",
           "ml": "machine learning", "ai": "artificial intelligence", "jr": "junior", "sr": "senior",
           "eng": "engineer", "dev": "developer", "intl": "international"}
_FILLER = {"opportunity", "opportunities", "position", "role", "job", "opening", "posting", "requisition"}
_DEGREE = _re.compile(r"\b(bs|ba|ms|phd|mba|masters|bachelors)\b")


@lru_cache(maxsize=200_000)
def _plain_title(title: str | None) -> str:
    words = [_ABBREV.get(w, w) for w in _bare(title or "").split() if w not in _FILLER]
    return " ".join(words)


def _bare(title: str) -> str:
    """A title without requisition numbers and bracketed notes, for matching."""
    from .normalize import norm_title
    t = _re.sub(r"\(\s*#?[A-Z]*-?\d[\w-]*\s*\)|\b(req|job id)\b[^,)]*|#\s*\d+|\bR\d{4,}\b", " ", title or "", flags=_re.I)
    return norm_title(t)


RELINK_SLACK = 365 * 86400
_YEAR = _re.compile(r"\b20[2-3]\d\b")


def relink_from_mail(store) -> dict:
    """Attach application emails filed under a company-only placeholder to the
    tracked posting they name, when exactly one of that company's postings
    has that title. The posting is marked applied (dated by the email), and a
    placeholder left with no email is removed. Emails whose job JobFinder
    never tracked keep their placeholder, which now shows the title."""
    from difflib import SequenceMatcher

    from .normalize import norm_company
    out = {"linked": 0, "titled": 0, "removed": 0}
    if not _has(store, "email_events"):
        return out
    marks = ",".join("?" * len(AFTER_APPLYING))
    rows = store.db.execute(
        f"SELECT e.id, e.subject, e.snippet, e.title_guess, e.received_at, e.kind, j.id AS pid, j.company "
        f"FROM email_events e JOIN jobs j ON j.id = e.matched_job_id "
        f"WHERE e.match_status = 'placeholder' AND e.kind IN ({marks})", AFTER_APPLYING).fetchall()
    touched = set()
    for r in rows:
        title = email_title(r["subject"] or "", r["snippet"] or "", r["title_guess"])
        if not title:
            continue
        if not r["title_guess"]:
            store.db.execute("UPDATE email_events SET title_guess=? WHERE id=?", (title, r["id"]))
            out["titled"] += 1
        co = norm_company(r["company"] or "")
        if not co:
            continue
        # "GreyNoise Intelligence" in the mail, "GreyNoise" on the board. Not another year's posting, nor one first
        # seen over a year after the email: titles are compared without their years, so a 2024 rejection fitted the
        # 2027 posting of the same internship.
        by = None if r["received_at"] is None else r["received_at"] + RELINK_SLACK
        years = set(_YEAR.findall(title))
        cands = store.db.execute(
            "SELECT id, title FROM jobs WHERE source <> 'mail' AND company_norm IN (SELECT norm FROM employers WHERE "
            "norm = ? OR (length(norm) >= 5 AND (? LIKE norm || ' %' OR norm LIKE ? || ' %'))) AND "
            "(? IS NULL OR MIN(COALESCE(posted_at, first_seen), first_seen) <= ?)", (co, co, co, by, by)).fetchall()
        scored = sorted(((SequenceMatcher(None, _bare(title), _bare(c["title"])).ratio(), c["id"]) for c in cands
                         if not (years and (theirs := set(_YEAR.findall(c["title"] or ""))) and not years & theirs)),
                        reverse=True)
        if not scored or scored[0][0] < 0.9 or (len(scored) > 1 and scored[1][0] >= 0.9):
            continue                                   # no posting, or several that fit: leave it on the placeholder
        jid = scored[0][1]
        store.db.execute("UPDATE email_events SET matched_job_id=?, match_status='auto', title_guess=? WHERE id=?",
                         (jid, title, r["id"]))
        store.db.execute("UPDATE jobs SET status='applied', applied_at=MIN(COALESCE(applied_at, ?), ?) "
                         "WHERE id=? AND COALESCE(status, 'new') IN ('new', 'queued', 'closed', 'applied')",
                         (r["received_at"], r["received_at"], jid))
        touched.add(r["pid"])
        out["linked"] += 1
    for pid in touched:                                # placeholders no email points at any more
        left = store.db.execute("SELECT COUNT(*) FROM email_events WHERE matched_job_id=?", (pid,)).fetchone()[0]
        if not left:
            cur = store.db.execute("DELETE FROM jobs WHERE id=? AND source='mail' AND COALESCE(notes,'')='' "
                                   "AND COALESCE(referral,0)=0", (pid,))
            out["removed"] += cur.rowcount
    store.db.commit()
    out["linked"] += relink_rejections(store)
    return out


def rejection_matches(store) -> list[tuple[str, str, str | None]]:
    """(email id, posting id, placeholder id or None) for each rejection that is on no real posting and names exactly
    one of the applications at its employer.

    The title matcher wants two titles nearly equal, and a rejection words the role its own way ("Blizzard 2027
    Summer Internships - Data Platform Engineering" for "Data Platform Engineering Intern - Data Platform
    Engineering"), so it landed beside the application, which went on reading as open. An application is named when
    the words that tell its title apart, two or more, stand close together in the email and the role the email was
    read as naming has no such word the title lacks. Two applications that pass, or none, and the email stays where
    it is."""
    import re

    from . import rank, submission_mail
    from .followups import _role_words
    from .normalize import norm_company
    if not _has(store, "email_events"):
        return []

    def plain(text):
        text = re.sub(r"\b(full|front|back)[\s-]+(stack|end)\b", r"\1\2", (text or "").lower())
        return re.findall(r"[a-z0-9]+", text)

    def employer(name):
        return norm_company(rank.employer(name or ""))

    def telling(title, company):
        return {w for w in _role_words(" ".join(plain(title))) if len(w) > 1} - set(plain(company))

    apps: dict[str, list] = {}
    for j in store.db.execute("SELECT id, company, title, location, applied_at FROM jobs WHERE source <> 'mail' AND "
                              "status = 'applied' ORDER BY applied_at"):
        key = employer(j["company"])
        if key:
            apps.setdefault(key, []).append(j)
    detachable = store.db.execute("SELECT 1 FROM sqlite_master WHERE name = 'submission_mail_detached'").fetchone()
    out = []
    wording: dict[str, set] = {}
    for e in store.db.execute(
            "SELECT e.id, e.subject, e.body, e.snippet, e.received_at, e.company_guess, e.title_guess, e.matched_job_id, "
            "j.company AS held_by FROM email_events e LEFT JOIN jobs j ON j.id = e.matched_job_id "
            "WHERE e.kind = 'rejected' AND COALESCE(e.match_status, '') <> 'manual' AND "
            "(e.matched_job_id IS NULL OR j.source = 'mail')").fetchall():
        company = e["held_by"] or e["company_guess"]
        there = apps.get(employer(company))
        if not there or (detachable and submission_mail.is_detached(store.db, e["id"])):
            continue
        said = plain(f"{e['subject']}\n{(e['body'] or e['snippet'] or '')[:2500]}")
        fits = {}
        for j in there:
            if j["applied_at"] and e["received_at"] and j["applied_at"] > e["received_at"] + 86400:
                continue
            words = telling(j["title"], j["company"])
            if len(words) < 2:
                continue
            guessed = telling(e["title_guess"], j["company"])
            if guessed and not guessed <= words:
                continue
            span = len(words) + 8
            if any(words <= set(said[i:i + span]) for i in range(max(1, len(said) - span + 1))):
                fits.setdefault(rank.req_key(j["company"], j["title"], j["location"]), j)
        if len(fits) == 1:
            job = next(iter(fits.values()))["id"]
            wording.setdefault(job, set()).add(" ".join(said))
            out.append((e["id"], job, e["matched_job_id"]))
    # Two differently worded rejections for one application are two roles.
    return [m for m in out if len(wording[m[1]]) == 1]


def relink_rejections(store) -> int:
    """Move each rejection rejection_matches() can place onto its application. Returns how many moved."""
    found = rejection_matches(store)
    for event, job, _held in found:
        store.db.execute("UPDATE email_events SET matched_job_id = ?, match_status = 'auto' WHERE id = ?", (job, event))
    for held in {h for _e, _j, h in found if h}:
        if not store.db.execute("SELECT 1 FROM email_events WHERE matched_job_id = ? LIMIT 1", (held,)).fetchone():
            store.db.execute("DELETE FROM jobs WHERE id = ? AND source = 'mail' AND COALESCE(notes, '') = '' "
                             "AND COALESCE(referral, 0) = 0", (held,))
    if found:
        store.db.commit()
    return len(found)


def placeholder_titles(store) -> dict[str, list[str]]:
    """For email-only applications: the job titles their emails name."""
    out: dict[str, list[str]] = {}
    if not _has(store, "email_events"):
        return out
    for r in store.db.execute("SELECT e.matched_job_id AS id, e.title_guess FROM email_events e JOIN jobs j "
                              "ON j.id = e.matched_job_id WHERE j.source = 'mail' AND e.title_guess IS NOT NULL "
                              "ORDER BY e.received_at"):
        if r["title_guess"] not in out.setdefault(r["id"], []):
            out[r["id"]].append(r["title_guess"])
    return out


def mail_by_job(store) -> dict[str, dict]:
    """Per posting: the newest email of each kind, {job_id: {kind: received_at}}."""
    out: dict[str, dict] = {}
    if not _has(store, "email_events"):
        return out
    marks = ",".join("?" * len(AFTER_APPLYING))
    for r in store.db.execute(
            f"SELECT matched_job_id AS id, kind, MAX(received_at) AS at FROM email_events "
            f"WHERE kind IN ({marks}) AND matched_job_id IS NOT NULL GROUP BY matched_job_id, kind", AFTER_APPLYING):
        out.setdefault(r["id"], {})[r["kind"]] = r["at"]
    return out


def heard_from(store, cards: dict[str, list[str]]) -> dict[str, dict]:
    """For each posting card (its id -> the ids of all its listings), what the employer has written since the
    application: {"receipt_at", "rejected_at", "at", "what", "by", "times"}. `at`, `what`, `by` and `times` are
    about mail beyond the automatic receipt and a rejection: a test, a reminder, an interview, a request, an offer.
    A card with no mail at all is left out."""
    from . import assessments as A
    from . import mail as M
    if not cards or not _has(store, "email_events"):
        return {}
    card_of = {i: card for card, ids in cards.items() for i in ids}
    marks = ",".join("?" * len(card_of))
    out: dict[str, dict] = {}
    for r in store.db.execute(
            f"SELECT matched_job_id AS id, kind, received_at AS at, from_addr, subject, snippet FROM email_events "
            f"WHERE matched_job_id IN ({marks}) AND received_at IS NOT NULL AND kind IN "
            "('applied', 'rejected', 'assessment', 'interview', 'followup', 'offer') ORDER BY received_at", list(card_of)):
        d = out.setdefault(card_of[r["id"]], {"receipt_at": None, "rejected_at": None, "at": None, "what": "", "by": "",
                                              "times": 0})
        kind, who = r["kind"], M.person_named(r["from_addr"])
        if kind == "applied":
            d["receipt_at"] = d["receipt_at"] or r["at"]
            continue
        if kind == "rejected":
            d["rejected_at"] = r["at"]
            continue
        if kind == "assessment":
            phase = A.phase_of(r["subject"] or "", r["snippet"] or "")
            if phase == "completed":
                continue
            what = "test_reminder" if phase == "reminder" or (who and d["what"].startswith("test")) else "test"
        else:
            what = kind
        same = d["at"] is not None and r["at"] - d["at"] <= A.SAME_EMAIL_WITHIN
        if same:                        # copies of one email, and an invite's second half from the platform
            d["by"] = d["by"] or who
        else:
            d["times"] += 1
            d["what"], d["by"] = what, who
        d["at"] = r["at"]
    return out


def tracker(store, limit: int = 600, bot_only: bool = False, state: str | None = None, after: str = "") -> dict:
    from .filler import queue, run
    queue.ensure_schema(store)
    mail = mail_by_job(store)
    rows, seen = [], set()
    where, args = [], []
    if state:
        where.append("q.state = ?")
        args.append(state)
    at, _, last = (after or "").partition("|")
    if last and at.isdigit():
        where.append("(COALESCE(q.updated_at, 0) < ? OR (COALESCE(q.updated_at, 0) = ? AND q.job_id < ?))")
        args += [int(at), int(at), last]
    page = store.db.execute(
        "SELECT q.job_id, q.url, q.company, q.title, q.state, q.reason, q.tries, q.updated_at, "
        "j.status AS job_status, j.applied_at, j.location FROM apply_queue q LEFT JOIN jobs j ON j.id = q.job_id "
        + ("WHERE " + " AND ".join(where) + " " if where else "")
        + "ORDER BY COALESCE(q.updated_at, 0) DESC, q.job_id DESC LIMIT ?", (*args, limit + 1)).fetchall()
    more = None
    if len(page) > limit:
        page = page[:limit]
        more = f"{page[-1]['updated_at'] or 0}|{page[-1]['job_id']}"
    for r in page:
        seen.add(r["job_id"])
        rows.append({"job_id": r["job_id"], "company": r["company"], "title": r["title"], "url": r["url"],
                     "location": r["location"], "by": "bot", "state": r["state"], "reason": r["reason"] or "",
                     "at": r["updated_at"], "platform": run.platform_of(r["url"] or ""),
                     "mail": mail.get(r["job_id"], {})})
    queued = {r[0] for r in store.db.execute("SELECT job_id FROM apply_queue")}
    for r in ([] if bot_only else store.db.execute(
            "SELECT id, company, title, url, location, applied_at FROM jobs WHERE status='applied' "
            "ORDER BY applied_at DESC LIMIT ?", (limit,))):
        if r["id"] in seen or r["id"] in queued:
            continue
        rows.append({"job_id": r["id"], "company": r["company"], "title": r["title"], "url": r["url"],
                     "location": r["location"], "by": "you", "state": "submitted", "reason": "",
                     "at": r["applied_at"], "platform": run.platform_of(r["url"] or "") if r["url"] else "email",
                     "mail": mail.get(r["id"], {})})
    rows.sort(key=lambda x: -(x["at"] or 0))
    counts = {r[0]: r[1] for r in store.db.execute("SELECT state, COUNT(*) FROM apply_queue GROUP BY state")}
    confirmed = sum(1 for r in store.db.execute("SELECT job_id FROM apply_queue WHERE state='submitted'")
                    if "applied" in mail.get(r[0], {}))
    yours = 0 if bot_only else store.db.execute(
        "SELECT COUNT(*) FROM jobs WHERE status='applied' AND id NOT IN (SELECT job_id FROM apply_queue)").fetchone()[0]
    return {"rows": rows, "next": more, "total": sum(counts.values()) + yours, "bot_counts": counts,
            "bot_confirmed_by_mail": confirmed, "applied_total": counts.get("submitted", 0) + yours}
