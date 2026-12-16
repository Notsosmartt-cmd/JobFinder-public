"""Optional Yahoo Mail scanner - turns application-status emails into a record."""
from __future__ import annotations

import email
import hashlib
import html as _html
import imaplib
import json
import os
import queue
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from functools import lru_cache
from email.header import decode_header
from email.message import EmailMessage
from email.utils import formataddr, parsedate_to_datetime, parseaddr
from pathlib import Path

from .normalize import Job, norm_company, norm_title

# How many emails the LLM fallback classifies at once, via independent
# concurrent requests to LM Studio - not one prompt holding several emails.
# Sized to LM Studio's own `--parallel` slot count.
#
# An email classification prompt is a fraction of a vision call's size - see
# llm_classify's PROMPT_TOKEN_ESTIMATE below - so unlike the clipper's vision
# workers (default 2, capped by a 32768-token KV cache shared across slots),
# 4 concurrent email requests fit comfortably inside even a modest loaded
# context. 4 also matches LM Studio's own historical default `--parallel`
# slot count, which is the actual ceiling on true concurrency: requests
# beyond however many slots the server is running queue rather than overlap,
# whatever this number says.
DEFAULT_LLM_WORKERS = int(os.environ.get("JOBFINDER_MAIL_LLM_WORKERS", "4"))
# A run of this many failed AI calls in a row means the server, not the
# emails, is the problem - stop and say so instead of grinding through
# thousands of timeouts in silence.
MAX_CONSECUTIVE_FAILURES = int(os.environ.get("JOBFINDER_MAIL_LLM_MAX_FAILS", "20"))

IMAP_HOST = os.environ.get("JOBFINDER_YAHOO_IMAP_HOST", "imap.mail.yahoo.com")
IMAP_PORT = int(os.environ.get("JOBFINDER_YAHOO_IMAP_PORT", "993"))
LOCAL_CREDS = Path(__file__).resolve().parent.parent / "mail.local.yaml"

BACKFILL_DAYS = 90
# Not yet wired to any cache invalidation - email_events classifies a
# message once at archive time and never re-classifies it, so bumping this
# has no functional effect today. Kept as a record of when MAIL_PROMPT last
# changed, and as a hook if a "reclassify" pass is ever added.
MAIL_PROMPT_VERSION = 5

KIND_APPLIED, KIND_REJECTED, KIND_INTERVIEW, KIND_OFFER, KIND_UNKNOWN = (
    "applied", "rejected", "interview", "offer", "unknown")
KIND_ASSESSMENT = "assessment"
KIND_FOLLOWUP = "followup"
KINDS = (KIND_APPLIED, KIND_REJECTED, KIND_INTERVIEW, KIND_OFFER, KIND_ASSESSMENT,
         KIND_FOLLOWUP, KIND_UNKNOWN)


def credentials() -> tuple[str, str] | None:
    """(address, app_password), or None if neither is configured."""
    addr = os.environ.get("JOBFINDER_YAHOO_EMAIL")
    pw = os.environ.get("JOBFINDER_YAHOO_APP_PASSWORD")
    if addr and pw:
        return addr, pw
    if LOCAL_CREDS.exists():
        import yaml
        data = yaml.safe_load(LOCAL_CREDS.read_text(encoding="utf-8")) or {}
        addr = addr or data.get("email")
        pw = pw or data.get("app_password")
    return (addr, pw) if addr and pw else None


# ---------------------------------------------------------------------------
# Yahoo drafts
# ---------------------------------------------------------------------------

DRAFT_KEY_HEADER = "X-JobFinder-Draft-Key"
_DRAFT_MAILBOX_QUOTED = re.compile(r'\s+"((?:[^"\\\\]|\\\\.)*)"\s*$')
_DRAFT_MAILBOX_ATOM = re.compile(r"\s+([^\s]+)\s*$")
_EMAIL_ADDRESS = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


def _draft_mailbox_name(list_item: bytes | str) -> str:
    """Extract one mailbox name from an IMAP LIST response."""
    text = list_item.decode("utf-8", errors="replace") \
        if isinstance(list_item, bytes) else list_item
    quoted = _DRAFT_MAILBOX_QUOTED.search(text)
    if quoted:
        return re.sub(r"\\\\(.)", r"\1", quoted.group(1))
    atom = _DRAFT_MAILBOX_ATOM.search(text)
    return atom.group(1) if atom else ""


def discover_drafts_mailbox(conn) -> str:
    """Return Yahoo's existing Drafts mailbox without creating a folder."""
    typ, rows = conn.list()
    if typ != "OK":
        raise RuntimeError(f"IMAP LIST failed while locating Drafts: {typ}")

    fallback = ""
    for row in rows or []:
        if not row:
            continue
        text = row.decode("utf-8", errors="replace") \
            if isinstance(row, bytes) else str(row)
        name = _draft_mailbox_name(row)
        if re.search(r"(?:^|[\s(])\\\\Drafts(?:[\s)])", text, re.I):
            return name
        if name.casefold() in {"draft", "drafts"}:
            fallback = name
    if fallback:
        return fallback
    raise RuntimeError("Yahoo did not expose an existing Drafts mailbox; no draft was created.")


def _imap_quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _draft_uids(conn, mailbox: str, draft_key: str, subject: str,
                recipient: str, sender: str, message_id: str) -> list[int]:
    typ, _ = conn.select(mailbox, readonly=True)
    if typ != "OK":
        raise RuntimeError(f"Could not open Yahoo Drafts for verification: {typ}")
    searched_all = False
    try:
        typ, data = conn.search(None, f"SUBJECT {_imap_quote(subject)}")
    except imaplib.IMAP4.error:
        # Some IMAP servers reject a subject search for non-ASCII or unusual
        # punctuation. In that case inspect only the private draft-key header
        # of each draft, never any recipient body content.
        try:
            typ, data = conn.search(None, "ALL")
            searched_all = True
        except imaplib.IMAP4.error as exc:
            raise RuntimeError("Could not check existing Yahoo drafts.") from exc
    if typ != "OK":
        raise RuntimeError(f"Could not check existing Yahoo drafts: {typ}")
    candidates = [int(uid) for uid in (data[0].split() if data and data[0] else [])]
    # Yahoo can accept APPEND before updating its subject-search index. The
    # Drafts folder itself is authoritative, so a zero-result subject search
    # gets one safe ALL fallback before we report a missing draft.
    if not candidates and not searched_all:
        try:
            typ, data = conn.search(None, "ALL")
        except imaplib.IMAP4.error as exc:
            raise RuntimeError("Could not check existing Yahoo drafts.") from exc
        if typ != "OK":
            raise RuntimeError(f"Could not check existing Yahoo drafts: {typ}")
        candidates = [int(uid) for uid in (data[0].split() if data and data[0] else [])]
    found = []
    for candidate in candidates:
        try:
            ftyp, rows = conn.fetch(
                str(candidate),
                "(BODY.PEEK[HEADER.FIELDS (TO SUBJECT FROM MESSAGE-ID X-JobFinder-Draft-Key)])")
        except imaplib.IMAP4.error as exc:
            raise RuntimeError("Could not verify an existing Yahoo draft.") from exc
        if ftyp != "OK":
            raise RuntimeError(f"Could not verify an existing Yahoo draft: {ftyp}")
        # imaplib returns (metadata, requested-header-bytes). The metadata
        # starts with a sequence number, so including it would make a
        # line-anchored header check fail.
        header_bytes = b"".join(
            row[1] for row in rows or []
            if isinstance(row, tuple) and len(row) > 1 and isinstance(row[1], bytes)
        )
        headers = email.message_from_bytes(header_bytes)
        header_text = header_bytes.decode("utf-8", errors="replace")
        has_key = re.search(
            rf"(?im)^{re.escape(DRAFT_KEY_HEADER)}:\s*{re.escape(draft_key)}\s*$",
            header_text,
        )
        same_message_id = headers.get("Message-ID", "").strip() == message_id
        same_visible_identity = (
            headers.get("Subject", "") == subject
            and parseaddr(headers.get("To", ""))[1].casefold() == recipient.casefold()
            and parseaddr(headers.get("From", ""))[1].casefold() == sender.casefold()
        )
        # Yahoo can strip unrecognised X-headers when storing a draft. A
        # deterministic Message-ID is preferred; exact visible identity is a
        # conservative final fallback that prevents duplicate creation.
        if has_key or same_message_id or same_visible_identity:
            found.append(candidate)
    return found


def _validate_draft_input(to_addr: str, subject: str, body: str, from_name: str) -> str:
    parsed = parseaddr(to_addr)[1]
    if parsed != to_addr or not _EMAIL_ADDRESS.fullmatch(parsed):
        raise ValueError("A single valid recipient email address is required.")
    if not subject.strip():
        raise ValueError("A draft subject is required.")
    if not body.strip():
        raise ValueError("A draft body is required.")
    if not from_name.strip():
        raise ValueError("A sender name is required.")
    return parsed


def create_draft(to_addr: str, subject: str, body: str, *, from_name: str = "",
                 draft_key: str | None = None) -> dict:
    """Append one reviewable Yahoo draft and verify it is visible through IMAP.

    This function deliberately creates only one message, never imports SMTP,
    never sends mail, and never overwrites a user-authored draft. Its stable
    private header makes a repeated command idempotent for the same content.
    """
    recipient = _validate_draft_input(to_addr, subject, body, from_name)
    creds = credentials()
    if not creds:
        raise RuntimeError("No Yahoo credentials configured - see mail.local.yaml.example.")
    addr, pw = creds
    stable_key = draft_key or hashlib.sha256(
        "\0".join((recipient, subject, body, from_name)).encode("utf-8")
    ).hexdigest()[:32]
    if not re.fullmatch(r"[A-Za-z0-9._:-]{8,128}", stable_key):
        raise ValueError("Draft key contains unsupported characters.")

    message_id = f"<{stable_key}@jobfinder.local>"
    message = EmailMessage()
    message["To"] = recipient
    message["From"] = formataddr((from_name.strip(), addr))
    message["Subject"] = subject.strip()
    message["Message-ID"] = message_id
    message[DRAFT_KEY_HEADER] = stable_key
    message.set_content(body.strip() + "\n")

    conn = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT)
    try:
        conn.login(addr, pw)
        drafts = discover_drafts_mailbox(conn)
        existing = _draft_uids(conn, drafts, stable_key, subject, recipient, addr, message_id)
        if existing:
            return {"created": False, "verified": True, "mailbox": drafts,
                    "uids": existing, "draft_key": stable_key}

        typ, _ = conn.append(drafts, r"\Draft", None, message.as_bytes())
        if typ != "OK":
            raise RuntimeError(f"Yahoo rejected draft creation: {typ}")
        verified = _draft_uids(conn, drafts, stable_key, subject, recipient, addr, message_id)
        if not verified:
            raise RuntimeError("Yahoo accepted the draft but it could not be verified; no batch was attempted.")
        return {"created": True, "verified": True, "mailbox": drafts,
                "uids": verified, "draft_key": stable_key}
    finally:
        _close_conn(conn)


# ---------------------------------------------------------------------------
# sender/subject/body classification (the deterministic layer)
# ---------------------------------------------------------------------------

# ATS platforms send from these domains almost exclusively. A hit here means
# "this is definitely an automated application-status email," which the body
# regexes then classify further - it does not by itself decide the kind.
ATS_SENDER_DOMAINS = re.compile(
    r"@(greenhouse\.io|us\.greenhouse-mail\.io|lever\.co|hire\.lever\.co|"
    r"myworkday\.com|myworkdayjobs\.com|ashbyhq\.com|smartrecruiters\.com|"
    r"icims\.com|workable\.com|breezy\.hr|jobvite\.com|taleo\.net|"
    r"successfactors\.com|oraclecloud\.com|eightfold\.ai|rippling\.com|"
    r"gem\.com|ripplematch\.com|indeedemail\.com|linkedin\.com)\b", re.I)

# Order matters: rejection phrasing sometimes contains the word "opportunity",
# so a rejection pattern that is specific enough must be checked before a
# looser "still in progress" one could misfire on it.
REJECTED = re.compile(
    r"\b(after (careful|further|thoughtful|much) (review|consideration|"
    r"thought)|"
    r"decided to move (forward|ahead) with (other|another|different) "
    r"candidates?|(will|are) not (be )?(moving|proceeding|going) forward|"
    r"(will|are|would) not (be )?advancing|"
    r"(won['’]t|cannot|can['’]t) (be )?(moving|proceeding|advancing|"
    r"going|move|proceed|advance|go) forward with (your|this) (application|candidacy)|"
    r"decided to proceed with (other|another|different) candidates?|"
    r"unable to (move|proceed|go) forward with (your|the) (application|candidacy)|"
    r"decided not to (move|proceed|go) forward|(not to|to not) (move|proceed|go) forward|"
    r"requires additional knowledge, skills,? and/or experience that (was|were) missing from your|"
    r"decided not to (move|proceed|go) (forward )?with your (candidacy|application)|"
    r"identified other candidates|(would|will|may) not be the best fit|decided to close (the|this) (role|position)|"
    r"not (been )?selected|unable to offer you (a|the) position|"
    r"did not select (it|you|your (application|candidacy))|"
    r"(due to|because) (of )?(you )?not meeting the (\w+ )?requirements|"
    r"not a match at this time|pursue other candidates|"
    r"position has been filled|filled the position|we regret to inform|"
    r"will not be proceeding|no longer (being )?(considered|under "
    r"consideration)|chosen (to move forward with )?(another|other) "
    r"candidates?|other candidates whose|"
    # A staffing firm's post-screening rejection ("Results of your CAI
    # screening questionnaire") used exactly this phrasing and none of the
    # above - diagnosed live, was falling through to APPLIED on "thank you
    # for your interest ... your application".
    r"do(es)? not meet the (criteria|requirements|qualifications) (we|"
    r"they) (need|require)|not (be )?(moving|proceeding) forward with "
    r"your (application|candidacy)|"
    r"(move|moving) (forward|ahead) with (other|another|different) (candidates?|applicants?)|"
    r"(move|moving) forward with (candidates|applicants) whose|"
    r"(role|position|job|opening|requisition|vacancy) (you applied for )?has (already )?been (filled|cancell?ed)|"
    r"(position|role|job|opening|requisition|vacancy) (you applied for )?has been closed|"
    r"(have|has|we've) cancell?ed the (position|role|requisition|opening)|will not be filled|"
    r"(will not|won't) be filling (this|the) (role|position)|no longer recruiting for|"
    r"no longer (moving|proceeding) forward with (your|this) (application|candidacy|opportunity)|"
    r"not to progress (with )?(your|this) (application|candidacy)|(will not|won't) be progressing (you|your)|"
    r"progress with (other|another|different) candidates|decided not to (proceed|continue)( further)?|"
    r"(aren't|are not|won't be|will not be|were not|weren't) able to (move|proceed|go) forward|"
    r"(application|candidacy) (was|has been|is) (not |un)successful|regret to inform you|"
    r"(haven't|have not|hasn't|has not|did not|didn't|does not|doesn't) (met|meet) (the |our )?(basic |minimum )?"
    r"(requirements|qualifications)|(not|unable to) (able to )?consider you|"
    r"will not be considering (additional|other|further) candidates|"
    r"did not (feel|think|believe) (that )?there (was|is) (a )?sufficient match|has closed or temporarily put|"
    r"(decided|chosen|chose|elected|determined|opted) to (proceed|pursue|move forward|move ahead|go forward|continue)"
    r"( with)? (other|another|different|candidates?|applicants?)|"
    r"other (candidates|applicants) (that|who|whose) (more closely|better|are a better)|"
    r"there (are|were) other (candidates|applicants)|"
    r"(unable|not able) to offer you (a|an|the) (role|position|job|opportunity)|"
    r"withdraw you from consideration|withdrawn (you )?from consideration|"
    r"(we've|we have|has|have) closed your application|"
    r"(will not|won't) be able to (process|progress|advance|take) your (application|candidacy) (any )?further|"
    r"unable to (process|progress|advance) your (application|candidacy) (any )?further)\b",
    re.I)

# "Offer" has to be an offer OF EMPLOYMENT.
OFFER = re.compile(
    r"\b(offer of employment|employment offer|job offer|offer letter|"
    r"pleased to (extend|offer) (you )?(a|an|the|this) (position|role|"
    r"offer|job|full[- ]time|internship)|"
    r"extend (you )?(a|an|the) (formal )?offer (of employment|for the)|"
    r"(excited|delighted|happy) to offer you (the|a|an) (position|role|"
    r"internship)|would like to (extend|offer) you (the|a|an) (position|"
    r"role|offer)|formal offer (of employment|letter)|"
    r"accept (the|this|your) (job )?offer)\b", re.I)

# Interviews are about SCHEDULING.
INTERVIEW = re.compile(
    r"\b(schedule (a|an|your|the) (\w+ )?(interview|call|chat|conversation|"
    r"screen)|(invite|inviting|invited) you (to|for) (a |an )?(\w+ )?(interview|"
    r"screen)|interview (invitation|request|has been scheduled|is scheduled|"
    r"confirmation|with (our|the) team)|(your|the) (\w+ )?interview (is|has "
    r"been|was) (scheduled|confirmed|set|booked)|(like|love) to (set up|"
    r"schedule) (a )?(time|call) to (talk|chat|speak|discuss)|(your )?"
    r"availability for (a|an|the) ([\w-]+ )?(interview|call|conversation|chat)|"
    r"book (a|your) (interview|time|slot)|next steps? in (the|your) "
    r"interview|(share|send|provide) (me |us )?(with )?your (interview )?availability|are you available "
    r"(for|to) (a |an )?([\w-]+ )?(interview|call|chat|conversation|meet)|(we('| wou)ld|i('| wou)ld) (like|love) to "
    r"(interview you|speak with you|talk with you)|(pick|select|choose) (a )?time (slot )?(for|to) "
    r"([\w-]+ )?(interview|call|chat|meet\w*|speak|talk)|"
    r"invitation: ([\w-]+ ){0,3}interview with|you have an upcoming ([\w-]+ )?interview with|"
    r"your ([\w-]+ )?interview with [^.!?@]{1,90}? (is|has been) (scheduled|confirmed|rescheduled|booked))\b", re.I)

# An interview called off or moved.
INTERVIEW_CANCELLED = re.compile(
    r"\b(cancell?ed( event)?:[^\n]{0,80}\b(interview|phone screen)|interview cancell?ation|interview (has been|was|is) "
    r"cancell?ed|(your|our|the) ([\w-]+ )?(interview|phone screen)( with [^.!?@\n]{1,90}?)? (has been|was|is) cancell?ed|"
    r"(we|i) (need|have) to cancel (your|our) ([\w-]+ )?(interview|phone screen|call)|"
    r"(we|i)('ve| have) (had to cancel|cancell?ed) (your|our|the) ([\w-]+ )?(interview|phone screen|call))\b", re.I)
INTERVIEW_MOVED = re.compile(
    r"\b(((we|i) (need|have) to|need to) (move|reschedule) (your|our) ([\w-]+ )?(interview|phone screen|call)|"
    r"(we|i)('ve| have) (had to (move|reschedule)|moved|rescheduled) (your|our|the) ([\w-]+ )?(interview|phone screen|call)|"
    r"(your|our|the) ([\w-]+ )?(interview|phone screen) (has been|was) moved)\b", re.I)


def interview_change(body: str) -> str | None:
    """"cancelled" or "moved" when the text says so of an interview, else None. "If you need to reschedule your
    interview" is every invite's small print, and a call that is moved has to be a call about a job."""
    for what, pattern in (("cancelled", INTERVIEW_CANCELLED), ("moved", INTERVIEW_MOVED)):
        for m in pattern.finditer(body):
            lead = body[max(0, m.start() - 180):m.start()]
            if CONDITIONAL_LEAD.search(lead) or re.search(r"\b(if|should|in case)\b[^.!?]{0,40}$", lead, re.I):
                continue
            if re.search(r"interview|phone screen", m.group(0), re.I) or APPLICATION_CONTEXT.search(body) \
                    or re.search(r"\binterview", body, re.I):
                return what
    return None


# Applied-receipt boilerplate describes the interview it MIGHT lead to:
# "if your skills match we will be in touch to schedule an introductory
# call" (Ripple), "you may be invited to a video interview" (Chartway). An
# INTERVIEW match with one of these within the 90 characters before it is
# a promise, not an appointment.
CONDITIONAL_LEAD = re.compile(
    r"\b(if (we|you|your|there|it|selected|shortlisted|chosen|invited)|should (we|you|your)|will be in touch|"
    r"we('| wi)ll (contact|reach out|be in touch|follow up|get in touch)|"
    r"may (be )?(invited|contacted|asked|reach out|include|involve)|might|"
    r"will be contacted|(candidates|applicants) (who are )?(most )?(qualified|selected|shortlisted)|"
    r"in the event|once (we|your)|the next step (may|could|would))\b"
    r"[^.!?]{0,160}$", re.I)


# "Do you or will you require sponsorship upon offer of employment?" is a form question, not an offer.
_CONDITIONAL_OFFER = re.compile(r"\b(upon|prior to|before|if|in the event of|conditional on|contingent on)\b"
                                r"[^.!?]{0,60}$", re.I)


def _offer_made(body: str) -> bool:
    return any(not _CONDITIONAL_OFFER.search(body[max(0, m.start() - 80):m.start()]) for m in OFFER.finditer(body))


def _interview_scheduled(body: str) -> bool:
    """True when INTERVIEW matches somewhere that is not conditional."""
    for m in INTERVIEW.finditer(body):
        if not CONDITIONAL_LEAD.search(body[max(0, m.start() - 180):m.start()]):
            return True
    return False


#
# Mail from an assessment platform is about an assessment whatever it says.
# Yello and HireVue also send event and live-interview mail, so they are
# judged by their words below instead.
ASSESSMENT_SENDERS = re.compile(
    r"@([\w-]+\.)*(hackerrank(forwork)?\.com|codesignal\.com|codility\.com|hackerearth\.com|"
    r"modernhire\.com|criteriacorp\.com|sparkhire\.com|shl\.com|pymetrics\.(ai|com)|"
    r"harver\.com|testgorilla\.com|mettl\.com|glider\.ai|vervoe\.com|imocha\.io|"
    r"karat\.(io|com)|coderbyte\.com|qualified\.io|willo\.video|vidcruiter\.com|"
    r"myinterview\.com)$", re.I)
# A recorded, on-your-own video ("the video they ask me to record") is a task
# with a deadline, not an interview with a person.
ONE_WAY_VIDEO = re.compile(
    r"\b((one-way|on-demand|pre-?recorded|asynchronous|async) video|"
    r"record(ing)? (your |a |the )?(video )?(responses?|answers?)|"
    r"hirevue (assessment|evaluation|on-demand|process)|"
    r"(complete|take|finish)\w* (the |your |a |our )?(hirevue|spark hire|video interview)|"
    r"virtual job tryout|game[- ]based assessment|game challenges)\b", re.I)
ASSESSMENT_REQUEST = re.compile(
    # "take on creative challenges" is not "take a challenge": the verb is not followed by "on".
    r"\b((complet|tak|finish|submit|start|begin|record|access|participat)\w*\s+(?!on\b)"
    r"(in\s+)?(the |your |our |an? |this |these |both |two |required |following )?"
    r"([\w&/-]+\s+){0,4}?(assessments?|challenges?|tests?|questionnaires?|exercises?|"
    r"video interviews?|prescreen\w*)|"
    r"(online|technical|coding|pre-?interview|pre-?employment|prescreen|skills?|cognitive|"
    r"aptitude|personality|behaviou?ral|screening|digital|video|game-based) "
    r"(assessments?|challenges?|tests?|evaluations?|exercises?|questionnaires?)|"
    r"coding (challenges?|tests?|exercises?|questions)|technical challenges?|"
    r"take-?home (assignment|exercise|project|challenge|test))\b", re.I)
# An assessment invitation is always about the recipient's own application. A
# car dealer's "take a test drive" is not, and neither is a newsletter.
APPLICATION_CONTEXT = re.compile(
    r"\b((your|the) (job )?(application|candidacy)|(you('ve| have)? )applied|applied (for|to)|"
    r"applying|application process|"
    r"(hiring|recruit\w*|selection) (process|team)|next (step|stage)|"
    r"for the .{3,90}? (role|position|program(me)?|opportunity)|position at|"
    r"selected to|considered for|candidate home|candidate portal|applicant portal)\b", re.I)
# Applied-receipt boilerplate describes the assessment it MIGHT lead to:
# Chartway's "the next steps may include an assessment and/or a video
# interview". The same conditional guard as for interviews.
_CONDITIONAL_NEAR = re.compile(
    r"\b(if (you are|you're|we|selected|you (advance|move|progress|proceed|pass|qualify))|may (be )?"
    r"(include|invited|asked|involve)|might|could|in the event|should you|you('|’)?ll be (invited|asked|sent)|"
    r"(?:candidates|applicants|those) who (?:move|advance|progress|are (?:selected|shortlisted))|"
    r"upon(?: successful)?|"
    r"you will be (invited|asked|sent)|if your (profile|application|skills|experience|qualifications|background)|"
    r"you(?:'ll|\u2019ll| will| may) (?:also |then |later )?receive (?:[\w-]+ ){0,3}invitations? to)"
    r"\b[^.!?]{0,90}$", re.I)
_PROCESS_OVERVIEW = re.compile(
    r"\b(process (unfolds|includes|consists|involves|is as follows|typically|looks like|"
    r"has (two|three|four|five|six|\d) )|glimpse at|overview of (our|the)|what to expect|"
    r"(stages|steps) (of|in) (our|the) (interview|hiring|recruiting|selection) process|"
    r"steps in the (\w+ )?process (include|are)|following (the )?application review)"
    r"[\s\S]{0,300}$", re.I)
# Application paperwork that calls itself an assessment or questionnaire but tests nothing: HII's "complete the WOTC
# questionnaire ... Your responses are not considered in your employment", and the voluntary self-identification
# forms.
PAPERWORK = re.compile(
    r"\b(work opportunity tax credit|WOTC|tax credit (screening|questionnaire|eligibility)|"
    r"voluntary self[- ]identification|self[- ]identification (form|questionnaire)|"
    r"I-9 (form|verification)|e-?verify)\b", re.I)


_ABOUT_A_TEST = re.compile(
    r"\b(assessments?|tests?|challenges?|invit\w*|complet\w*|interviews?|submission)\b", re.I)


def _from_platform(from_addr: str, body: str) -> bool:
    return bool(ASSESSMENT_SENDERS.search((from_addr or "").strip())
                and _ABOUT_A_TEST.search(body))


def _strong_assessment(from_addr: str, body: str) -> bool:
    """Sure enough to outrank an interview match: a platform's own mail or a
    recorded video. A live interview that also mentions a "technical
    assessment" stays an interview."""
    if _from_platform(from_addr, body):
        return True
    return any(not _CONDITIONAL_NEAR.search(body[max(0, m.start() - 100):m.start()])
               for m in ONE_WAY_VIDEO.finditer(body))


def _assessment_requested(body: str) -> bool:
    if not APPLICATION_CONTEXT.search(body):
        return False
    for m in ASSESSMENT_REQUEST.finditer(body):
        if re.search(r"\b(practice|sample)\b", body[max(0, m.start() - 12):m.end()], re.I):
            continue                    # "access to our practice assessment" is preparation, not the test
        if not _CONDITIONAL_NEAR.search(body[max(0, m.start() - 100):m.start()]) \
                and not _PROCESS_OVERVIEW.search(body[max(0, m.start() - 400):m.start()]):
            return True
    return False


APPLIED = re.compile(
    r"\b(thank you for (applying|your interest|your application|taking the "
    r"time to apply)|application (has been )?(received|submitted)|"
    r"we('| ha)ve received your (job |online |recent )?application|"
    r"we received your (job )?(application|information) for|"
    r"thank(s| you) (so much |again )for (applying|your interest)|thanks (so much )?for applying|taking the time to "
    r"apply|just received your (resume|application)|application has been successfully received|thank you for "
    r"submitting your (resume|application)|received your information regarding the following position|"
    r"successfully submitted|"
    r"your (recent )?application (for|to|was|has)|"
    r"thanks? you for your (recent )?application|resume will be reviewed|currently reviewing (all )?applications|"
    r"application for [^\n]{3,120}? received|and applying to (our|the)|when you applied (to|for)|"
    r"confirm(ing|ation)? (that we('| ha)ve )?receiv\w* your application|"
    r"your (candidate )?profile (has been|was) (created|submitted)|"
    # A screening/assessment invitation is a step INSIDE the application,
    # not an interview - it asks the applicant to go answer more questions.
    r"invited (you )?to (complete|participate in) (our|the|a) (screening|"
    r"assessment)|screening (process|assessment|questionnaire)|"
    r"complete (an|the|our) (online )?assessment|"
    # Tax-credit and self-ID paperwork follows an application (see PAPERWORK).
    r"work opportunity tax credit|WOTC|"
    r"next step (in|of) (our|the) (hiring|application) process)\b",
    re.I)

# Never a job application, no matter what else the text says. Checked before anything else so APPLIED/OFFER/INTERVIEW
# can stay broad enough to catch terse ATS templates.
NON_JOB_CONTEXT = re.compile(
    r"\b(community service hours?|court-appointed|court appointed|"
    r"volunteer hours?|jury duty|jury summons|"
    r"\bREU\b|research experiences? for undergraduates|NSF[- ]REU|NSF ETAP|"
    r"\bIRES\b|undergraduate research (program|experience)|summer research "
    r"program|research program application|scholarship|scholar program|"
    r"exit interview|student research (zoom )?meeting|research students?|"
    r"(university|student|on-campus|campus) housing|housing (offer|"
    r"assignment|portal|contract|application)|"
    r"workshop|webinar|seminar|symposium|office hours|guest lecture|"
    r"document to review and sign|review (and|&) sign|docusign|"
    r"e-?signature|sent you a document|"
    r"you have \d+ new invitations?|invitations? to connect|invited you to "
    r"connect|waiting for your response|"
    r"(limited[- ]time|special|exclusive|promotional|introductory) offer|"
    r"offer (get away|expires|ends)|\d+% off|free trial|"
    # P&G's "Thanks for applying - more to explore": a daily brand-club marketing blast that follows an application.
    r"brand fan clubs?|completely optional and separate from your (job )?application|"
    # Final audit of the AI's verdicts: a one-time code for an application portal is not an application; a program
    # that "admits" is a program, not an employer.
    r"(verification|security|access|one[- ]time|confirmation) (code|"
    r"passcode)|passcode|verify your (candidate )?(account|email)|"
    r"offered admission|admission decision|admitted to (the|our) "
    r"program)\b", re.I)

# Senders whose mail is never an application-status email, whatever the text says. LinkedIn's
# notification/message/job-alert digests are the big one: they quote other people's posts and messages, so the body
# regularly contains "technical interview", "offer letter", "thank you for applying" about someone else entirely.
NON_JOB_SENDERS = re.compile(
    r"^(notifications-noreply|messages-noreply|jobalerts-noreply|"
    r"updates-noreply|invitations|news-noreply)@linkedin\.com$|"
    # ZipRecruiter's daily digests list other people's listings - a "Skills Challenge" job ad read as an assessment
    # invite.
    r"^alerts@ziprecruiter\.com$|"
    # Housing offices answer "applications" too.
    r"^(summer|guest)?housing@|"
    r"@(cc\.yahoo\.com|mail\.audible\.com|amazon\.com|starred\.com|"
    r"invites\.starred\.com|nsf\.gov|hsf\.net|daad\.de|"
    r"[\w.-]*telusinternational\.(ai|com))$", re.I)

# Being ASKED to apply is not having applied. Diagnosed live: the AI labelled "We would like to invite you to apply
# towards our open position" (TELUS), "Job Opportunity: Mortgage Loan Processor" (InMail), "your submission is
# pending" reminders and scholarship deadline nags as "applied". Checked before the kind regexes; settles both
# classifiers.
SOLICITATION = re.compile(
    r"\b(invite you to( to)? apply|we('| a)re (currently )?hiring|your skills "
    r"(are )?needed|job opportunity:|apply (now|today) (for|to)|deadline to "
    r"(submit|apply|complete)|reminder[^.]{0,60}(submit|complete) your|"
    r"(application|submission) (is )?pending submission|application "
    r"initiated|(don'?t|do not) miss this opportunity|has not been "
    r"submitted|continue to apply for|we saved a draft of your|"
    r"almost there[!,.]? (finish|complete|continue)|(finish|complete|continue|resume) your (job )?application "
    r"(now|today|before))(?!\w)", re.I)

# A site's reminder about an application left unfinished, by its SUBJECT (the body of a real receipt can say "to
# complete your application, take the assessment").
UNFINISHED_SUBJECT = re.compile(
    r"\b(complete|finish|continue|resume) your (job )?application\b|\bapplication (is )?(incomplete|almost finished)"
    r"|\byou('|’)?ve started (your|a|an) (job )?application|\bdon('|’)?t forget to (complete|finish)\b"
    r"|\bapplication for .{3,120} is pending\b|\balmost there\b|\bincomplete application\b", re.I)

# Words of an exclusion rule that also turn up in the footer of a real employer email ("Recruiter Office Hours",
# "We're Hiring!", "free trial", "please verify your email").
_FOOTER_PRONE = re.compile(
    r"office hours|workshop|webinar|seminar|symposium|guest lecture|free trial|% off|verify your "
    r"(candidate )?(account|email)|we('| a|’)?re (currently )?hiring|apply (now|today)|job opportunity|"
    r"(verification|security|access|one[- ]time) code", re.I)
_ABOUT_MY_APPLICATION = re.compile(
    r"\bthank(s| you) for (applying|your (job )?application|your interest)\b|\byour\b.{0,80}\bapplication\b|"
    r"\bapplication (to|for|at|with|received|update|status)\b|\binterview\b|\boffer letter\b", re.I)
_SAYS_STATUS = re.compile(
    r"\bthank(s| you) for (applying|your (job )?application|submitting)\b|received your (\w+ )?application|"
    r"application (has been |was )?(received|submitted)|\band your application for\b", re.I)
# Workable's receipts end with a copy of everything the applicant typed ("sponsorship upon offer of employment", a
# research line from the resume): none of it is the employer speaking.
_ECHOED_FORM = re.compile(r"here('|’)s a copy of your application data.*", re.I | re.S)


def _own_words(subject: str, snippet: str) -> str:
    """The subject and the employer's text, without an echoed copy of the application, curly apostrophes read as
    straight ones."""
    return _ECHOED_FORM.sub(" ", f"{subject}\n{snippet}").replace("’", "'")[:4000]


_TEST_INVITE_SUBJECT = re.compile(
    r"\b(?:assessments?|tests?|challenges?) (?:invitation|invite)\b|"
    r"\binvitation to (?:complete|take)\b.{0,60}\b(?:assessments?|tests?|challenges?)\b", re.I)


def _guard_hit(pattern: re.Pattern, subject: str, body: str) -> bool:
    """Whether an exclusion rule applies."""
    about = bool(_ABOUT_MY_APPLICATION.search(subject or "")
                 and (_SAYS_STATUS.search(body) or is_rejection(body) or _interview_scheduled(body)))
    about = about or bool(_TEST_INVITE_SUBJECT.search(subject or "") and _assessment_requested(body))
    in_subject = bool(pattern.search(subject or ""))
    return any(not (about and not in_subject and _FOOTER_PRONE.search(m.group(0))) for m in pattern.finditer(body))


ACTION_TO_PROCEED = re.compile(
    r"a task awaits you|\bwe need you to (?:answer|complete|fill out) (?:some |a few )?(?:additional|more|further|"
    r"follow-?up) questions\b|\bcomplete any pending tasks\b|"
    # Workable's recruiter chat and Workday's other task notice: all three were filed unknown.
    r"\bto (?:finish|continue|complete) (?:reviewing|processing) your application,? we have "
    r"(?:a few |a couple of |some )?(?:short |quick )?(?:follow-?up |additional |more )?questions\b|"
    r"\byou(?:'ve| have) got a task to complete in workday\b", re.I)
# Work at a Startup carries a founder's or recruiter's own message; its co-founder matching (no-reply@ycombinator.com)
# is not a job.
_PERSON_SENDERS = re.compile(r"^workatastartup@ycombinator\.com$", re.I)
_PERSON_SUBJECT = re.compile(r"\bsent you a message\b", re.I)
ASKS_YOU = re.compile(
    r"\b((share|send|provide|confirm) (me |us )?(with )?your (availability|transcripts?|references)|"
    r"let (me|us) know your availability|are you still (interested|available)|what times? (work|are you (free|"
    r"available))|(complete|submit|authorize) (a |the |your )?(background check|reference check)|"
    # Good news with no interview or assessment word of its own.
    r"(invit(e|ing|ed) you|(like|pleased|excited|happy|delighted) to (move|advance|progress) you) (to |on to |"
    r"forward to )?(proceed |advance |move forward )?(to |in(to)? )?(the )?next (stage|step|round|phase)|"
    r"you('ve| have)? (been )?(advanced|selected|shortlisted|moved forward) (to|for) (the )?(next|final) "
    r"(stage|step|round|phase))\b", re.I)


# An application closed because something was left undone.
CLOSING_UNLESS = re.compile(r"assume that you no longer wish to progress|we will close your application", re.I)


def _closed_for_inaction(text: str) -> bool:
    return any(not _CONDITIONAL.search(text[max(0, m.start() - 60):m.start()]) for m in CLOSING_UNLESS.finditer(text))


_NOT_A_PERSONS_ADDRESS = re.compile(
    r"reply|career|recruit|talent|notif|hiring|assess|workday|system|support|jobs?$|team|admin|mail|info|news|update|"
    r"candidate|service|campus|univer|early|hello|contact|inbox|^hr$", re.I)


def person_named(from_addr: str | None) -> str:
    """The person an address belongs to, when it is plainly one ("jane.doe@example.com" is Jane Doe), else ""."""
    addr = (from_addr or "").strip().lower()
    local, _, domain = addr.partition("@")
    if not domain or ASSESSMENT_SENDERS.search(addr):
        return ""
    parts = local.split("+", 1)[0].split(".")
    if not 2 <= len(parts) <= 3 or not all(x.isalpha() and 1 < len(x) < 20 for x in parts):
        return ""
    if any(_NOT_A_PERSONS_ADDRESS.search(x) for x in parts):
        return ""
    return " ".join(x.capitalize() for x in parts)


def _is_persons_message(from_addr: str, subject: str) -> bool:
    return bool(_PERSON_SENDERS.search((from_addr or "").strip()) and _PERSON_SUBJECT.search(subject or ""))


_PERSONS_WORDS = re.compile(r"sent you the following message:\s*(.*?)(?=\s*(?:Reply to [^\n(]{1,40}\(|Past messages\b)|\Z)",
                            re.S)
# How a founder says no.
_PERSON_NO = re.compile(
    r"\bit(?:'s| is) a no\b|\b(?:doesn't|does not|didn't) (?:\w+ )?line up\b|\bnot (?:quite )?(?:a|the) (?:right |good )?fit\b|"
    r"\bwish(?:ing)? you (?:all )?(?:the )?(?:best|luck|success)(?: of luck)? (?:in|with|on) (?:your|the) (?:\w+ )?"
    r"(?:search|future|endeavou?rs|career)|\b(?:going to|decided to|will) pass\b", re.I)
# Something to answer or do. A message that only thanks, or points elsewhere, asks nothing.
_PERSON_ASKS = re.compile(
    r"\?|\b(?:availab\w+|schedul\w+|calendly|cal\.com|(?:hop|jump) on|(?:quick |intro )?(?:call|chat)\b|meet(?:ing)?\b|"
    r"interview\w*|send (?:me|us|over|a|your)|share (?:your|a|some)|reply (?:with|to|back)|let (?:me|us) know|"
    r"reach out|are you\b|(?:would|can|could) you\b|please\b|next steps?|(?:hear(?:ing)?) from you)", re.I)


def _wants_you(from_addr: str, subject: str, body: str) -> bool:
    if _is_persons_message(from_addr, subject):
        said = re.sub(r"https?://\S+", " ", body.split("\n", 1)[-1])      # a link's "?" is not a question
        return bool(_PERSON_ASKS.search(said))
    if not (APPLICATION_CONTEXT.search(body) or _ABOUT_MY_APPLICATION.search(subject or "")):
        return False
    return any(not CONDITIONAL_LEAD.search(body[max(0, m.start() - 100):m.start()]) for m in ASKS_YOU.finditer(body))


# Kept as an alias for the older name so nothing that imported it breaks.
NON_APPLICATION_CONTEXT = NON_JOB_CONTEXT


def is_non_job(from_addr: str, subject: str, snippet: str) -> bool:
    """The guards above, as one question. Settles an email for BOTH
    classifiers: the rules return unknown for it, the AI is never asked
    about it, and an AI verdict on it is discarded - because "University
    Housing Offer" will read as an offer to any model, and the point of the
    guard is that it is not one."""
    body = _own_words(subject, snippet)
    if NON_JOB_SENDERS.search((from_addr or "").strip()):
        return True
    if ACTION_TO_PROCEED.search(body):
        return False
    if _guard_hit(NON_JOB_CONTEXT, subject, body):
        return True
    if UNFINISHED_SUBJECT.search(subject or "") and not (
            ASSESSMENT_SENDERS.search((from_addr or "").strip()) or ASSESSMENT_REQUEST.search(body)):
        return True
    return _guard_hit(SOLICITATION, subject, body) and not (
        ASSESSMENT_SENDERS.search((from_addr or "").strip())
        or ONE_WAY_VIDEO.search(body) or ASSESSMENT_REQUEST.search(body))

# "{Company} Careers", "{Company} Talent Acquisition", "no-reply@{company}..."
# are the shapes an ATS "From" header actually takes. Pulled apart to guess
# the company when the subject line does not name it plainly.
FROM_NAME = re.compile(
    r"^(.*?)\s+(careers?|talent( acquisition)?|recruiting|hiring team|"
    r"hr|people team)\b", re.I)

# "Your application for {title} at {company}" / "for the {title} position"
# Diagnosed live: "Thank You for Applying at AMD" matched "for {title} at
# {company}" with title_guess="Applying" - a real word, not a job title.
# "Applying"/"your interest"/"your application" are the connector phrases
# that follow "for" in ATS boilerplate, not titles, so they are excluded
# from the title capture rather than trusted to never appear there.
SUBJECT_TITLE_AT_COMPANY = re.compile(
    r"\b(?i:for(?: the)?)\s+(?!(?i:applying\b|your (?:interest|application)\b))"
    r"(.+?)\s+(?:position\s+)?at\s+([A-Z][\w&.,' -]{1,60})\b")
SUBJECT_APPLICATION_TO = re.compile(
    r"\b(?i:application (?:for|to)|apply(?:ing)? (?:to|at|with))\s+(?:(?i:the)\s+)?"
    r"((?:\d+:\d+|\d+[A-Za-z]|[A-Z])[\w&.,' -]{0,60}?)(?:\s*\([^)]{1,20}\))?[!.]?\s*$")

# More subject shapes, tried only when the two above find nothing.
_CO = r"(?P<co>(?:\d+:\d+|\d+[A-Za-z][\w&']*|[a-z]?[A-Z][\w&']*)(?:\s[A-Z][\w&']*){0,3}?)"
_CO_TAIL = (r"(?P<co>(?:\d+:\d+|\d+[A-Za-z][\w&'-]*|[a-z]?[A-Z][\w&'-]*)"
            r"(?:\s(?:(?:of|and|for|the|de|&)\s)?[A-Z][\w&'-]*){0,4})")
_SENT_TO = re.compile(r"\b(?i:your application was sent to) (?P<co>.{2,80}?)\s*!?\s*$")
_SUBJECT_SHAPES = [
    re.compile(r"\bYour HackerRank " + _CO + r"\s+[-–—]\s"),
    # "Reminder: JPMorganChase - NAMR Software Engineer Program - ..."
    re.compile(r"^(?:Reminder|Re|Fwd?):\s*" + _CO + r"\s+[-–—]\s"),
    re.compile(r"^" + _CO + r"\s+(?:Careers?|Recruiting|Talent Acquisition)\b"),
    re.compile(r"^" + _CO + r"\s*[|:]\s"),
    re.compile(r"\b(?i:for) (?i:your) " + _CO + r" (?i:application)\b"),
    re.compile(r"^" + _CO + r" invites you\b"),
    # CodeSignal's invite: "ZipRecruiter invited you to take ZipRecruiter Assessment (...) on CodeSignal".
    re.compile(r"^" + _CO + r" invited you to take\b"),
    re.compile(r"\bAssessment completed: " + _CO
               + r" (?:Coding |Technical |Online |Pre-Interview )?Assessment\b"),
    re.compile(r"\b(?:with|at) " + _CO + r"(?:\s+(?:Today|Now|Soon))?[!.]?\s*$"),
    re.compile(r"\b(?i:next steps?) (?i:for) " + _CO_TAIL + r"(?:,? (?i:inc|llc|ltd|corp)\.?)?[!.]?\s*$"),
    re.compile(r"[-–—]\s+" + _CO
               + r" (?:Online |Coding |Technical |Pre-Interview |Video )?Assessment\b"),
    re.compile(r"\b(?:Update|News|Message|Note|Decision|Results?) from " + _CO + r"[!.]?\s*$"),
    # Coderbyte's "Your assessment is being reviewed by Wolverine".
    re.compile(r"\b(?:reviewed|received|evaluated) by " + _CO + r"[!.]?\s*$"),
    re.compile(r"\b(?i:interest(?:ed)? in) " + _CO_TAIL + r"(?=\s*(?:[,:!.|]|\s[-–—]\s|$))"),
    re.compile(r"\b(?i:applying|application) (?i:to|at|with) " + _CO_TAIL + r"\s*(?:[-–—|:]\s|!)"),
    re.compile(r"^(?i:your) " + _CO + r" (?i:application)\b"),
    re.compile(r"\b(?i:on your) " + _CO + r" (?i:application)\b"),
    re.compile(r"^" + _CO + r" (?i:employment )?(?i:application)\b"),
    re.compile(r"\b(?i:application|status|message|update|reply) from (?:the )?" + _CO_TAIL
               + r"(?=\s*(?:[(:!.|]|\s[-–—]\s|$))"),
    _SENT_TO,
    #   "Bowman - Thanks for your application"
    re.compile(r"^" + _CO + r"\s+[-–—]\s+(?i:thanks?\b|thank you\b)"),
]
_ROLE_AT = re.compile(r"\b(?:role|position|internship|opportunity) at " + _CO_TAIL)
_BODY_SHAPES = [
    re.compile(r"\bon behalf of (?:the )?" + _CO
               + r" (?:Talent|Recruiting|Campus|Hiring|Early Careers?)\b"),
    re.compile(r"\binterest in joining " + _CO_TAIL),
    re.compile(r"\binterest in " + _CO + r" and (?:for )?completing\b"),
    re.compile(r"\bposition at " + _CO_TAIL),
    re.compile(r"\b" + _CO + r" (?:uses|partners with) (?:assessments by|HackerRank|CodeSignal|"
               r"Criteria|HireVue|Codility)\b"),
    re.compile(r"\b(?:assessment|challenge|test|questionnaire) for " + _CO
               + r"(?=[,.;!]|\s+(?:where|at|on|in|and)\b)"),
    re.compile(r"\b(?:joining (?:us|the team) at|applying with|applying to join|opportunities with|"
               r"(?:a )?(?:position|career) (?:with|at)) (?:the )?" + _CO_TAIL),
    re.compile(r"\b[Tt]hank you for your interest in (?:the )?" + _CO_TAIL + r"(?=\s*(?:[,.!]|and\b|$))"),
]
# A role or a programme read where a name should be. A name never ends in "your": Criteria's reminder "Keep Your
# Application Moving" made a card for an employer called "Keep Your".
_NOT_A_NAME_END = re.compile(r"\b(engineering|development|programs?|programmes?|positions?|roles?|opportunit(y|ies)|"
                             r"your|my|our|their)$", re.I)
# A capitalized word at the start of a subject is as often a label as a name.
_NOT_A_COMPANY = re.compile(
    r"^(reminder|action|re|fwd?|update|important|urgent|next|subject|invitation|congrat\w*|"
    r"thank\w*|hello|hi|dear|welcome|your|my|our|the|a|an|applications?|interviews?|"
    r"assessments?|status|complet\w*|pre|online|coding|technical|video|show|one|step|"
    r"here|new|please|you|we|this|test|confirmation|employment|keep|continue|finish|"
    # "C++ Software Engineer (Early Career) - Updated Technical Assessment via Coderbyte" is a re-sent link, not a
    # company.
    r"updated|revised|rescheduled|resent|corrected|replacement|second|final)\b", re.I)


# A job title read where a company should be: "Your Network Administrator III Application".
_JOB_WORD = re.compile(r"\b(engineers?|developers?|analysts?|interns?|internships?|administrators?|scientists?|"
                       r"technicians?|architects?|programmers?|specialists?|co-?ops?|apprentices?|full[- ]time|part[- ]time)\b", re.I)


_TEST_NAME_END = re.compile(r"\s*\b(?:(?:online|coding|technical|cognitive|aptitude|personality|behavioral|"
                            r"behavioural|skills?|pre-?employment|pre-?interview|video)\s+)*"
                            r"(?:assessments?|tests?|questionnaires?|challenges?|evaluations?|surveys?)\s*$", re.I)


def _not_a_test_name(title: str | None) -> str | None:
    """A title with the test's name taken off its end, or None when nothing of a job title is left."""
    if not title or not _TEST_NAME_END.search(title):
        return title
    from .applications import _ROLE_WORD
    left = _TEST_NAME_END.sub("", title).strip(" -:,")
    return left if left and _ROLE_WORD.search(left) else None


_ENDS_IN_A_NAME = re.compile(r",\s*(?P<who>[A-Z][a-z]{1,20})$")


def _without_greeted_name(company: str | None, body: str | None) -> str | None:
    m = _ENDS_IN_A_NAME.search(company or "")
    if not m or not re.search(r"(?:^|\b(?:hi|hello|hey|dear|greetings),?\s+)" + m.group("who") + r"\s*[,!.:]",
                              body or "", re.I | re.M):
        return company
    return company[:m.start()].strip() or None


def _first_company(patterns, text: str) -> str | None:
    for pat in patterns:
        m = pat.search(text or "")
        if m and (pat is _SENT_TO or (
                not _NOT_A_COMPANY.match(m.group("co")) and not _JOB_WORD.search(m.group("co"))
                and not _NOT_A_NAME_END.search(m.group("co").strip()))):
            return m.group("co").strip()
    return None


def subject_company(subject: str) -> str | None:
    return _first_company(_SUBJECT_SHAPES, subject)


def body_company(snippet: str) -> str | None:
    return _first_company(_BODY_SHAPES, (snippet or "")[:2000])


@dataclass
class ParsedMail:
    message_id: str
    uid: int
    mailbox: str
    from_addr: str
    from_name: str
    subject: str
    received_at: int | None
    snippet: str          # plain-text body, truncated - stored, not the raw MIME
    # The untruncated plain text, line breaks intact - kept only for LinkedIn
    # job-alert senders, whose cards are parsed into postings (see
    # collectors/linkedin_alerts.py). Never stored.
    alert_text: str = ""
    # The whole plain text (paragraph breaks kept) and the email's links, as
    # [{"text", "url"}] best first. Stored only for job mail (not "unknown"),
    # so the dashboard can expand an email and open its "Start Test" button.
    body: str = ""
    links: list | None = None


# A rejection phrase inside a condition is not a rejection: "If you are not selected for this position, kindly keep an
# eye on our jobs page" and "If you choose not to move forward with your application, you may delete the draft".
_CONDITIONAL = re.compile(r"\b(?:if|should|in case|whether|unless)\b[^.!?]{0,200}$", re.I)
_STATUS_KEY = re.compile(r"\b(?:overview of the application statuses|what (?:do|does) (?:these|that|the) "
                         r"(?:statuses )?mean)\b.{0,900}", re.I | re.S)


def _linkedin_rejection(from_addr: str | None, snippet: str | None) -> bool:
    """LinkedIn's "Your update from <employer>" says nothing in words; its links name the template
    (email_jobs_application_rejected)."""
    return (from_addr or "").lower().endswith("@linkedin.com") and "jobs_application_rejected" in (snippet or "")


# Who an interview invite is with and for which job, so an invite, its update, the confirmation and the reminder are
# one card on the To do list and not four under the recruiter's address.
_INTERVIEW_WITH = re.compile(r"\b(?i:interview with)\s+([A-Z][\w&.,' -]{2,80}?)"
                             r"(?:\s+@|\s+(?i:is|has been|was)\s+(?i:confirmed|scheduled|rescheduled|booked|cancell?ed)|"
                             r"[!.]?\s*$)")
_INTERVIEW_TITLE = re.compile(r"(?i:position title:)\s*(.{6,90}?)\s+(?i:agenda)\b|"
                              r"(?i:speak about the)\s+(.{6,90}?)\s+(?i:position)\b")


def is_rejection(text: str) -> bool:
    text = _STATUS_KEY.sub(" ", text)
    return any(not _CONDITIONAL.search(text[max(0, m.start() - 220):m.start()]) for m in REJECTED.finditer(text))


def refiled_as_rejection(from_addr: str | None, subject: str | None, snippet: str | None,
                         received_at: int | None = None) -> bool:
    """Whether the current rules file a stored email as a rejection. A rejection worded in a way no rule knew was
    stored as a receipt, and nothing that reads the stored kind (a To do card, a pipeline count) can see it until
    the email is filed again. Reads only the email's own words; never raises."""
    if not REJECTED.search(_own_words(subject or "", snippet or "")):
        return False                                   # nearly every email: no regex pass beyond this one
    try:
        msg = ParsedMail(message_id="", uid=0, mailbox="INBOX", from_addr=from_addr or "", from_name="",
                         subject=subject or "", received_at=received_at, snippet=snippet or "")
        return rule_classify(msg)["kind"] == KIND_REJECTED
    except Exception:  # noqa: BLE001
        return False


def rule_classify(msg: ParsedMail) -> dict:
    """Sender domain + subject/body regexes. Never raises; worst case is
    kind=unknown with no company/title guess, which the caller then either
    leaves for the LLM or surfaces unmatched."""
    if msg.subject and msg.subject != " ".join(msg.subject.split()):     # archived before subjects were unfolded
        msg = replace(msg, subject=" ".join(msg.subject.split()))
    body = _own_words(msg.subject, msg.snippet)

    # Checked first and unconditionally - see NON_JOB_CONTEXT and
    # NON_JOB_SENDERS for the real emails each line of them comes from.
    if is_non_job(msg.from_addr, msg.subject, msg.snippet):
        return {"kind": KIND_UNKNOWN, "company_guess": None, "title_guess": None,
                "confidence": 0.0, "classifier": "rule"}

    is_ats = bool(ATS_SENDER_DOMAINS.search(msg.from_addr))
    person = _is_persons_message(msg.from_addr, msg.subject)
    if person and (said := _PERSONS_WORDS.search(msg.snippet or "")):
        body = _own_words(msg.subject, said.group(1))

    # A rejection outranks everything ("Based on your assessment results, we
    # are unable to move forward" is a rejection, not an assessment). A
    # platform's own mail or a recorded video outranks an interview; a body
    # that merely asks for an assessment does not, so a live interview that
    # mentions one stays an interview.
    if is_rejection(body) or _closed_for_inaction(body) or (person and _PERSON_NO.search(body)) \
            or _linkedin_rejection(msg.from_addr, msg.snippet):
        kind = KIND_REJECTED
    elif _offer_made(body):
        kind = KIND_OFFER
    elif _strong_assessment(msg.from_addr, body) and not PAPERWORK.search(body):
        kind = KIND_ASSESSMENT
    elif _interview_scheduled(body) or interview_change(body):
        kind = KIND_INTERVIEW
    elif _assessment_requested(body) and not PAPERWORK.search(body):
        kind = KIND_ASSESSMENT
    elif ACTION_TO_PROCEED.search(body) or _wants_you(msg.from_addr, msg.subject, body):
        kind = KIND_FOLLOWUP
    elif APPLIED.search(body) or person:          # a person's answer that asks nothing is on the application's record
        kind = KIND_APPLIED
    else:
        kind = KIND_UNKNOWN

    company = title = None
    m = SUBJECT_TITLE_AT_COMPANY.search(msg.subject)
    if m:
        title, company = m.group(1).strip(), m.group(2).strip()
        title = _not_a_test_name(title)
    else:
        m = SUBJECT_APPLICATION_TO.search(msg.subject)
        if m:
            name = m.group(1).strip()
            # "applying to Software Engineering Intern" names a job.
            if _JOB_WORD.search(name):
                name = clean_company_guess(re.split(r"\s+for\s+", name)[0])[0]
            if name and not _JOB_WORD.search(name):
                company = name
    if kind == KIND_INTERVIEW:
        if not company and (m := _INTERVIEW_WITH.search(msg.subject)) and not _JOB_WORD.search(m.group(1)):
            company = m.group(1).strip()
        if not title and (m := _INTERVIEW_TITLE.search(msg.snippet or "")):
            title = (m.group(1) or m.group(2)).strip()
    if not company:
        m = FROM_NAME.match(msg.from_name or "")
        if m:
            company = m.group(1).strip()
    if not company and kind != KIND_UNKNOWN and " - " in msg.subject \
            and msg.from_addr.lower().endswith(("@inbound.workablemail.com", "@candidates.workablemail.com")):
        # Workable's messages from an employer are headed "<job title> - <employer>".
        company = msg.subject.rsplit(" - ", 1)[1].strip()
    if not company and _PERSON_SENDERS.search((msg.from_addr or "").strip()):
        m = re.search(r"\bfrom (.{2,60}?) sent you a message", msg.subject)
        company = m.group(1).strip() if m else None
    if not company and kind != KIND_UNKNOWN:
        company = subject_company(msg.subject) or _first_company([_ROLE_AT], msg.snippet[:2000])
    if not company and kind != KIND_UNKNOWN:
        company = body_company(msg.snippet)
    company = _without_greeted_name(company, msg.snippet)
    if not title and kind != KIND_UNKNOWN:
        # The posting an email answers is only known from its title: without one, a company with dozens of postings
        # matched whichever came first.
        from .applications import email_title
        title = email_title(msg.subject, msg.snippet)
        if title and company:
            title = re.sub(r"^" + re.escape(company) + r"\s*[-–—|:,]\s*", "", title, flags=re.I) or None

    # A confident kind from a known ATS domain, with a company guess, is worth
    # more than the same kind guessed from body text at an unknown sender.
    confidence = 0.0
    if kind != KIND_UNKNOWN:
        confidence = 0.9 if is_ats else 0.6
        if company:
            confidence = min(1.0, confidence + 0.05)

    return {"kind": kind, "company_guess": company, "title_guess": title,
            "confidence": round(confidence, 2), "classifier": "rule"}


# ---------------------------------------------------------------------------
# local-LLM classification (the ambiguous tail only)
# ---------------------------------------------------------------------------

MAIL_PROMPT = """You read one email that may be about a job application.

Return ONLY a JSON object, no prose:
{"kind": one of ["applied","rejected","interview","offer","assessment","followup","unrelated"],
 "company": company name or "",
 "title": job title or "",
 "confidence": 0.0 to 1.0}

kind - what this email is telling the recipient:
  applied    - confirms an application was received or submitted
  rejected   - declines the candidate / says the role is filled / no longer considered
  interview  - invites or schedules an interview, phone screen, or call with a person
  offer      - extends a job offer
  assessment - asks the recipient to complete an online assessment, coding
               challenge (HackerRank, CodeSignal, Codility), aptitude or
               personality test, screening questionnaire, or a one-way video
               interview they record themselves (HireVue, Modern Hire, Spark
               Hire, Yello) - or reminds them, or confirms one was completed
  followup   - an employer or recruiter is waiting on the recipient about an
               application and none of the above fits: finish a task in
               the candidate account, send availability or
               documents, answer a person's message that asks something. A
               message that only thanks, declines or points elsewhere asks
               nothing and is not followup
  unrelated  - not about a specific job application at all (newsletter,
               unrelated notification, a job it merely mentions in passing)

A "job alert" or "recommended jobs" digest is unrelated, NOT applied - it is
LinkedIn/Indeed/a job board recommending open roles that match a saved
search, not a status update on anything the recipient actually did. Its
subject often reads exactly like a real application confirmation ("{Title}
at {Company}"), which is the trap: judge this from the BODY, not the subject
shape. Look for phrasing like "your job alert for", "jobs you may be
interested in", or "based on your profile" - these mean unrelated even when
confidence in the title/company match is high.

These are all "unrelated", however the words read - each one was misfiled
by a model before this list existed:
  - an NSF REU or any research/academic program: acceptances, exit
    interviews, lab meetings, Zoom links from professors. Not jobs.
  - university housing offers, workshops, webinars, seminars, class events
  - a document sent for e-signature (DocuSign, PracticePanther, "review
    and sign") - even if the recipient's name is on it
  - LinkedIn notifications: connection invitations, "X is waiting for your
    response", digests quoting OTHER PEOPLE's posts ("got my offer letter!")
  - retail/marketing promotions ("don't let this offer get away", % off)
  - Yahoo/Google account and security notices
  - scholarships, NSF/ETAP program submissions, research program decisions
  - being INVITED or REMINDED to apply ("we invite you to apply", "Job
    Opportunity: ...", "your submission is pending", "deadline to submit").
    "applied" means the recipient already applied and this confirms it.

"offer" means an offer OF EMPLOYMENT from an employer, nothing else.
"interview" means one with a person is being scheduled or requested. A
screening questionnaire, online assessment or recorded video is
"assessment", not "interview". "Next steps" boilerplate ("if we move forward
with your application we will contact you", "the next steps may include an
assessment") is still "applied". "Thank you for your interest" alone is
"applied" only when the email is from an employer about a role the recipient
applied to; a rejection that starts the same way is "rejected", including
one that cites assessment results.

If genuinely ambiguous between two, pick the one the email is actually
asking the recipient to do next (e.g. schedule a call outranks a status update).

FROM: {from_addr}
SUBJECT: {subject}
BODY (truncated):
{body}"""


# Rough size of one llm_classify() call: the template itself (~150 tokens)
# plus subject/from (~20-40 tokens) plus up to 1500 characters of body
# (~375 tokens at ~4 chars/token) plus the 220-token reply cap - call it
# ~700-900 tokens total per request. That is what "how many emails at once"
# is actually bounded by: not this number (LM Studio queues past its own
# slot count regardless), but by that count times whatever context each
# concurrent slot gets from the model's loaded context window.
PROMPT_TOKEN_ESTIMATE = 900


def llm_classify(msg: ParsedMail, model: str, url: str | None = None) -> dict | None:
    from . import llm as llm_mod
    from . import untrusted
    # The email is untrusted text: anything aimed at AI is removed and the
    # rest is fenced with a rule not to obey it (see untrusted.py).
    body, _ = untrusted.guarded(msg.snippet or "", "email", "email", limit=1500)
    prompt = (MAIL_PROMPT.replace("{from_addr}", untrusted.normalize(msg.from_addr or "")[0][:200])
                         .replace("{subject}", untrusted.normalize(msg.subject or "")[0][:300])
                         .replace("{body}", body))
    reply = llm_mod.chat(prompt, model, url or llm_mod.DEFAULT_URL)
    data = llm_mod.loads_lenient(reply or "")
    if not isinstance(data, dict):
        return None
    kind = str(data.get("kind", "")).strip().lower()
    if kind == "unrelated" or is_non_job(msg.from_addr, msg.subject, msg.snippet):
        kind = KIND_UNKNOWN
    if kind not in KINDS:
        return None
    try:
        conf = max(0.0, min(1.0, float(data.get("confidence", 0.5))))
    except (TypeError, ValueError):
        conf = 0.5
    return {"kind": kind,
            "company_guess": str(data.get("company") or "").strip() or None,
            "title_guess": str(data.get("title") or "").strip() or None,
            "confidence": conf, "classifier": "llm", "model": model}


def classify_concurrent(messages: list[ParsedMail], model: str,
                        url: str | None = None,
                        max_workers: int = DEFAULT_LLM_WORKERS,
                        status=None, on_result=None) -> dict[int, dict]:
    """llm_classify() over several emails at once via independent concurrent
    HTTP requests - not one prompt holding several emails' text. Each request
    is small enough (~900 tokens, see PROMPT_TOKEN_ESTIMATE) that batching
    several into a single prompt would trade a solved problem (one JSON
    object back) for the fragile one llm.loads_lenient() exists to patch
    around (getting a local model to emit N well-formed JSON objects in one
    reply - the failure mode grows with N, not just with prompt size).

    A ThreadPoolExecutor
    sized to (at most) LM Studio's own concurrent-slot count, dispatching one
    independent inference call per worker. Returns {uid: verdict}; a uid
    missing from the result means llm_classify returned None for it (timeout,
    malformed reply, or LM Studio unreachable) and the caller should keep
    that message's rule-based verdict.

    `on_result(msg, verdict)`, if given, fires as each call finishes - in
    COMPLETION order, not submission order, via as_completed() rather than
    map(). This is what lets a caller (see reclassify_unknown) write and
    commit each result to the database the moment it lands, instead of
    waiting for the whole batch: diagnosed live, a 500-email batch at real
    per-call latency ran for many minutes with the database completely
    unchanged, because the previous version collected every result before
    the caller could act on any of them - a kill anywhere in that window
    lost the entire batch's progress.
    """
    if not messages:
        return {}
    workers = max(1, min(max_workers, len(messages)))
    if status:
        status(f"  dispatching {len(messages)} email(s) to {model} "
              f"across {workers} concurrent worker(s)...")
    out: dict[int, dict] = {}
    done = failed = streak = 0
    pool = ThreadPoolExecutor(max_workers=workers)
    try:
        futures = {pool.submit(llm_classify, m, model, url): m for m in messages}
        for future in as_completed(futures):
            msg = futures[future]
            try:
                verdict = future.result()
            except Exception:  # noqa: BLE001 - one bad call must not sink the batch
                verdict = None
            done += 1
            if verdict:
                streak = 0
                out[msg.uid] = verdict
                if on_result:
                    # An exception here must surface NOW, not after every
                    # queued call has run: cancel the queue and re-raise.
                    on_result(msg, verdict)
            else:
                failed += 1
                streak += 1
            if status and (done % 25 == 0 or done == len(messages)):
                status(f"  AI: {done}/{len(messages)} done"
                       + (f", {failed} failed" if failed else ""))
            if streak >= MAX_CONSECUTIVE_FAILURES:
                if status:
                    status(f"Stopping: {streak} AI calls in a row returned "
                           f"nothing. LM Studio is probably unreachable, has "
                           f"no model loaded, or is refusing this prompt - "
                           f"check it and run the scan again; nothing is lost.")
                break
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return out


# ---------------------------------------------------------------------------
# fuzzy matching against jobs.db
# ---------------------------------------------------------------------------

MATCH_THRESHOLD = 0.75

# A posting the tool first saw this long after an email arrived cannot be
# what the email is about: a two-year-old interview invite must not attach to a new requisition just because
# the company finally matches. Generous, because the trackers can lag a
# board by weeks.
MATCH_SLACK = 30 * 86400
PLACEHOLDER_SOURCE = "mail"

# Employers that recruit under more than one name. Every name in a group
# matches every other. Kept to names seen in real mail or real boards; a
# two-letter ticker is too ambiguous to be worth the false matches.
COMPANY_ALIASES = [
    {"hii", "huntington ingalls", "huntington ingalls industries",
     "newport news shipbuilding", "nns", "ingalls shipbuilding",
     "mission technologies", "hii mission technologies",
     "mission technologies a division of hii"},
    {"lumen", "lumen technologies", "centurylink"},
    {"gdit", "general dynamics information technology"},
    {"gdms", "general dynamics mission systems"},
    {"bah", "booz allen", "booz allen hamilton"},
    {"jhu apl", "jhuapl", "johns hopkins applied physics laboratory",
     "johns hopkins university applied physics laboratory"},
    {"aws", "amazon", "amazon web services"},
    {"jpmc", "jpmorgan", "jpmorgan chase", "jp morgan", "jp morgan chase",
     "jpmorganchase"},
    {"p g", "procter gamble", "procter and gamble"},
    {"pwc", "pricewaterhousecoopers", "pricewaterhouse coopers"},
    {"pmg", "pmg worldwide", "pmg worldwide llc"},      # Greenhouse says PMG, Criteria says PMG Worldwide, LLC
    {"ctc", "chicago trading", "chicago trading company"},
    {"rtx", "raytheon", "raytheon technologies"},
    {"l3harris", "l3harris technologies", "l3 harris"},
    {"caci", "caci international"},
    {"leidos", "leidos holdings"},
    {"northrop", "northrop grumman"},
    {"lockheed", "lockheed martin"},
]
_ALIAS_GROUP = {name: group for group in COMPANY_ALIASES for name in group}


def company_candidates(cn: str) -> list[str]:
    """The normalized guess plus every alias it belongs to, guess first."""
    if not cn:
        return []
    group = _ALIAS_GROUP.get(cn)
    if not group:
        return [cn]
    return [cn] + sorted(group - {cn})


_LEGAL_ENDINGS = frozenset("inc llc l ltd limited corp corporation co company plc gmbh ag sa nv bv llp lp".split())
_KEPT_WORDS = frozenset(("labs", "group", "technologies", "technology", "holdings"))
NAME_NONE, NAME_WEAK, NAME_STRONG = 0, 1, 2


@lru_cache(maxsize=100_000)
def _name_words(name: str) -> tuple:
    w = re.sub(r"[^a-z0-9]+", " ", (name or "").lower()).split()
    if len(w) > 1 and w[0] == "the":
        w = w[1:]
    while len(w) > 1 and w[-1] in _LEGAL_ENDINGS:
        w.pop()
    return tuple(w)


def name_strength(guess: str | None, company: str | None, sender: str | None, url: str | None) -> int:
    """strong: the same words (spaced or joined), a known alias, the sender address names the employer, or the Workday
    account is the posting's. weak: one name's words begin the other's, they differ only by Labs / Group /
    Technologies / Holdings, or the sender address is the name's first word. A piece of a word is nothing."""
    from .rank import employer
    raw = employer(company)
    s = _name_words(raw)
    if not s:
        return NAME_NONE
    m = _WORKDAY_SENDER.match((sender or "").strip())
    if m and (url or "").lower().startswith(f"https://{m.group(1).lower()}.wd"):
        return NAME_STRONG
    cleaned = clean_company_guess(guess)[0] if guess else None
    g = _name_words(cleaned or "")
    if g:
        if g == s or "".join(g) == "".join(s):
            return NAME_STRONG
        group = _ALIAS_GROUP.get(norm_company(cleaned))
        if group and norm_company(raw) in group:
            return NAME_STRONG
    hints = sender_company_hints(sender)
    if any(h == "".join(s) for h in hints):
        return NAME_STRONG
    if g and (s[:len(g)] == g or g[:len(s)] == s
              or [x for x in g if x not in _KEPT_WORDS] == [x for x in s if x not in _KEPT_WORDS]):
        return NAME_WEAK
    if any(h == s[0] and len(h) >= 4 for h in hints):
        return NAME_WEAK
    return NAME_NONE


def sender_backs(sender: str | None, company: str | None) -> bool:
    """The employer's first word is in the sender's address."""
    from .rank import employer
    s = _name_words(employer(company))
    local, _, domain = (sender or "").lower().partition("@")
    return bool(s) and len(s[0]) >= 4 and (s[0] in re.sub(r"[^a-z0-9]", "", domain) or s[0] in local)


# --- posting IDs: the requisition number an email quotes -----------------------------------------------------------
_POSTING_ID = re.compile(r"(?<![A-Za-z0-9])((?:JR|REQ|R)[-_]?\d{4,}(?:-\d+)?|\d{6,}|"
                         r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?![A-Za-z0-9])", re.I)


def posting_ids(text: str) -> set[str]:
    return {re.sub(r"^(jr|req|r)[-_]?", "", t.lower()) for t in _POSTING_ID.findall(text or "")}


def _application_ids(store) -> tuple[dict, dict]:
    """({posting id: application ids}, {application id: row}) for the applications on record, rebuilt when the
    database changes. An id more than three applications share tells nothing."""
    stamp = (store.db.execute("PRAGMA data_version").fetchone()[0], store.db.total_changes)
    kept = getattr(store, "_posting_id_index", None)
    if kept and kept[0] == stamp:
        return kept[1], kept[2]
    index: dict[str, set] = {}
    apps = {}
    for r in store.db.execute("SELECT id, company, url, title FROM jobs WHERE status='applied' AND source <> ?",
                              (PLACEHOLDER_SOURCE,)):
        apps[r["id"]] = dict(r)
        for tok in posting_ids(re.sub(r"[_/?=&]", " ", f"{r['url'] or ''} {r['title'] or ''}")):
            index.setdefault(tok, set()).add(r["id"])
    index = {k: v for k, v in index.items() if len(v) <= 3}
    try:
        store._posting_id_index = (stamp, index, apps)
    except AttributeError:
        pass
    return index, apps


def match_by_id(store, text: str, sender: str | None) -> str | None:
    """The one application whose posting ID the email holds, at an employer the sender or the words name."""
    found = posting_ids(text)
    if not found:
        return None
    index, apps = _application_ids(store)
    hits = {j for tok in found for j in index.get(tok, ())}
    subject = (text or "").split("\n", 1)[0]
    hits = {j for j in hits if employer_named(apps[j], sender, None, subject, text)}
    return hits.pop() if len(hits) == 1 else None


def employer_in_text(store, subject: str, body: str, sender: str | None) -> str | None:
    """The one employer applied to that the email mentions, when nothing else named it."""
    from .rank import employer
    names = {}
    for r in store.db.execute("SELECT DISTINCT company FROM jobs WHERE status='applied' AND source <> ?",
                              (PLACEHOLDER_SOURCE,)):
        n = norm_company(employer(r[0]))
        if len(n) >= 3:
            names.setdefault(n, r[0])
    domain = (sender or "").lower().rsplit("@", 1)[-1].replace(".", " ")
    found = []
    for part, any_length in ((subject, True), (domain, True), ((body or "")[:1500], False)):
        words = norm_company(part).split()
        i = 0
        while i < len(words):
            for size in range(min(6, len(words) - i), 0, -1):
                run = " ".join(words[i:i + size])
                if run in names and (any_length or size > 1):
                    found.append(run)
                    i += size - 1
                    break
            i += 1
    found = list(dict.fromkeys(found))
    found = [n for n in found if not any(o != n and o.startswith(n + " ") for o in found)]
    return names[found[0]] if len(found) == 1 else None


# The company guess that comes out of a subject line or a model is not yet a
# company name. Diagnosed live from the archive:
#   "Lumen Video"                          - the product, not the employer
#   "Controls Tester at Apex Systems"      - a LinkedIn subject, title first
#   "Acuity- Please Review for Next Steps" - a subject with the sentence still on
#   "Newport News Shipbuilding, a division of HII"
_GUESS_TITLE_AT = re.compile(
    r"^(?P<title>.{3,80}?)\s+(?:at|@)\s+(?P<company>[A-Za-z][\w&.,' -]{1,60})$")
_GUESS_DIVISION = re.compile(
    r",?\s+(?:a|an)\s+(?:division|subsidiary|part|member|unit|business)\s+of\s+.*$"
    r"|,?\s+an?\s+[\w. ]+\s+company$", re.I)
# A dash with space on either side, or a colon/bar/parenthesis, starts the
# tail of a subject line. "RF-SMART" keeps its dash.
# A colon between digits is part of a name ("11:11 Systems"), not the start of a tail.
_GUESS_TAIL = re.compile(r"\s+[-\u2013\u2014|]\s*.*$|-\s+.*$|\s*(?:[|(]|(?<!\d):|:(?!\d)).*$")
_GUESS_NOISE = re.compile(
    r"\s+(application\s+update|internship\s+program|video|interviews?|interviewing|careers?|talent(\s+acquisition)?|"
    r"recruiting|recruitment|hiring(\s+team)?|hr|team|jobs?|notifications?|"
    r"assessment|application|campus)\.?$", re.I)


def clean_company_guess(guess: str | None) -> tuple[str | None, str | None]:
    """(company, title_hint). The title hint is set only when the guess was
    really "<title> at <company>"."""
    if not guess or re.search(r"\[[^\]]*\]", guess):
        return None, None                      # a template left unfilled ("[Insert Company Name]") is not a name
    g = " ".join(re.sub(r"[™®©]", "", guess).split()).strip(" .,;:!")
    title = None
    m = _GUESS_TITLE_AT.match(g)
    if m:
        title, g = m.group("title").strip(), m.group("company").strip()
    g = _GUESS_DIVISION.sub("", g)
    g = _GUESS_TAIL.sub("", g).strip()
    for _ in range(3):
        stripped = _GUESS_NOISE.sub("", g).strip()
        if stripped == g or not stripped:
            break
        g = stripped
    g = g.strip(" .,;:!-")
    return (g or None), title


# Hiring vendors send the mail; the employer is somewhere else in it. Their
# domain never names the company, but the local part sometimes does
# ("hii@yello.co").
VENDOR_LABELS = re.compile(
    r"^(greenhouse|greenhouse-mail|lever|hire|ashbyhq|smartrecruiters|icims|"
    r"talent|workable|workablemail|candidates|breezy|jobvite|taleo|"
    r"successfactors|oraclecloud|eightfold|rippling|gem|ripplematch|indeed|"
    r"indeedemail|match|linkedin|myworkday|myworkdayjobs|yello|hirevue|recsolu|"
    r"clearcompany|dayforce|ziprecruiter|paycomonline|paylocity|avature|"
    r"candidatecare|applicantemails|send|jobalerts|bamboohr|ultipro|ukg|adp|"
    r"phenom|phenompeople|talentbrew|jobs2web|glassdoor|handshake|"
    # Assessment platforms: a HackerRank invite is never about a HackerRank job.
    r"hackerrank|hackerrankforwork|codesignal|codility|hackerearth|modernhire|"
    r"criteriacorp|sparkhire|shl|pymetrics|harver|testgorilla|mettl|glider|vervoe|"
    r"imocha|karat|coderbyte|qualified|willo|vidcruiter|myinterview|"
    # Pinpoint ATS.
    r"pinpoint|pinpointhq|joinhandshake|simplify|clinchtalent|gmail|yahoo|outlook|hotmail|icloud|"
    r"mail|email|notifications?|careers?|jobs?|www|us|eu|uk|com|net|org|co|io|"
    r"ai|edu|gov|cloud|workflow|people|notify)$", re.I)
GENERIC_LOCALS = {
    "no-reply", "noreply", "donotreply", "do-not-reply", "do_not_reply",
    "jobs-noreply", "careers", "career", "jobs", "job", "recruiting",
    "recruitment", "recruiter", "recruit", "talent", "talentacquisition", "hr",
    "info", "interviews", "interview", "notifications", "notification", "notify",
    "mail", "hello", "team", "support", "admin", "apply", "applications",
    "application", "candidates", "candidate", "hiring", "people", "alerts",
    "alert", "news", "newsletter", "marketing", "offers", "user", "system",
    "autoreply", "auto-reply", "workflow", "messages", "message", "contact",
    "campus", "university", "college", "students", "student", "interns", "intern", "internship", "internships",
    "earlycareers", "earlycareer", "earlytalent", "newgrad", "newgrads", "graduate", "graduates", "earlyincareers",
    "earlyintalent", "earlyprograms", "earlyprogram", "earlycareerprograms", "universityrelations",
}
_LOCAL_NOISE = re.compile(
    r"[_.-]?(careers?|noreply|no-reply|donotreply|recruiting|talent|jobs|hr|"
    r"autoreply|notifications?|team)$", re.I)


def sender_company_hints(from_addr: str | None) -> list[str]:
    """Company names a sender address suggests, most specific first.

    "hii@yello.co" -> ["hii"]; "AMD_Careers_noreply@amd.com" -> ["amd"];
    "no-reply@us.greenhouse-mail.io" -> []. Only ever used when the guess
    from the text found nothing, and only for an exact company match.
    """
    addr = (from_addr or "").lower().strip()
    if "@" not in addr:
        return []
    local, domain = addr.rsplit("@", 1)
    if domain.startswith("inbound."):
        return []                      # a reply address made per message ("a1b2c3+d4e5@inbound.workablemail.com")
    hints: list[str] = []
    local = local.split("+", 1)[0]
    for _ in range(3):
        local = _LOCAL_NOISE.sub("", local)
    if (len(local) >= 3 and local not in GENERIC_LOCALS
            and re.fullmatch(r"[a-z0-9]+", local)):
        hints.append(local)
    for label in domain.split(".")[:-1]:
        if len(label) >= 3 and not VENDOR_LABELS.match(label) \
                and re.fullmatch(r"[a-z0-9-]+", label) and label not in hints:
            hints.append(label.replace("-", ""))
    return hints


# Words that do not tell one employer from another.
_GENERIC_NAME_WORDS = frozenset(
    "ai digital group global technology technologies systems solutions services aerospace national international "
    "financial bank health energy labs laboratory university engineering software security research capital trading "
    "data management consulting industries".split())


def employer_named(job: dict, from_addr: str | None, from_name: str | None, subject: str | None,
                   text: str | None) -> bool:
    """Whether an email is from, or names, this posting's employer: the Workday tenant its link points at; the
    employer's name or an alias in the sender's name, subject or body (also without trailing words such as
    "Capital"); the one word left of that name in the sender's name or subject; or the sender address."""
    from .rank import employer
    raw = employer(job.get("company"))
    sender = (from_addr or "").lower().strip()
    m = _WORKDAY_SENDER.match(sender)
    if m and (job.get("url") or "").lower().startswith(f"https://{m.group(1).lower()}.wd"):
        return True
    names: set[str] = set()
    short: set[str] = set()                   # one word left of a longer name: too common to trust in a body
    for part in [raw, re.sub(r"\([^)]*\)", " ", raw)] + re.findall(r"\(([^)]+)\)", raw):
        n = re.sub(r"^the ", "", norm_company(part))
        if len(n.replace(" ", "")) < 2:
            continue
        names.update(company_candidates(n))
        core = n.split()
        while len(core) > 1 and core[-1] in _GENERIC_NAME_WORDS:
            core.pop()
        if len(core) >= 2:
            names.add(" ".join(core))
        elif core != n.split() and len(core[0]) >= 4:
            short.add(core[0])
    head = f" {norm_company(' '.join(x for x in (from_name, subject) if x))} "
    hay = head + f"{norm_company(text or '')} "
    if any(f" {n} " in hay for n in names) or any(f" {w} " in head for w in short):
        return True
    for h in sender_company_hints(sender):
        for n in names:
            if h == n.replace(" ", "") or (len(h) >= 5 and h in n.split() and h not in _GENERIC_NAME_WORDS):
                return True
    return False


APPLIED_BONUS = 0.35
APPLIED_WINDOW = 60 * 86400
# An acknowledgement follows its Submit within minutes. The bot records the application after waiting up to two minutes
# for the page or the email, so the email can be a little older than applied_at.
ACK_BEFORE, ACK_AFTER = 300, 600
# What _best_match returns for an email that answers one of several applications with nothing to say which.
_WHICH_ONE_UNKNOWN = ("", 0.0)


def bot_submitted(store, job_id: str, applied_at: int | None) -> bool:
    """Whether the bot pressed Submit for this application, so that its applied_at is the Submit's own time
    (fill_runs.at)."""
    if not applied_at:
        return False
    try:
        return bool(store.db.execute("SELECT 1 FROM fill_runs WHERE job_id=? AND outcome='submitted' "
                                     "AND ABS(at - ?) <= 60 LIMIT 1", (job_id, applied_at)).fetchone())
    except Exception:  # noqa: BLE001 - a database the bot never ran on has no fill_runs
        return False


def _which_application(apps: list[dict], text: str, kind: str | None, received_at: int,
                       store=None) -> str | None:
    """Of several applications at one employer, the one an untitled email answers, or None when nothing tells.

    The email's words decide first: exactly one of the titles written in it (the longer of two nested ones). Failing
    that, for an acknowledgement or a task the application set ("A Task Awaits You"), the one application sent just
    before it arrived. Of several sent minutes apart, the one the bot itself submitted, and of several it submitted,
    the one a clear minute nearer the email. A rejection or an assessment that names no role can answer any of them
    and is never guessed."""
    from .applications import _plain_title
    hay = f" {_plain_title(text)} "
    titled = [(a, _plain_title(a["title"])) for a in apps]
    titled = [(a, t) for a, t in titled if len(t.split()) >= 2 and f" {t} " in hay]
    named = [a for a, t in titled if not any(t != u and f" {t} " in f" {u} " for _, u in titled)]
    if len(named) == 1:
        return named[0]["id"]
    if kind not in (KIND_APPLIED, KIND_FOLLOWUP):
        return None
    recent = sorted((a for a in (named or apps) if a["source"] != PLACEHOLDER_SOURCE
                     and -ACK_BEFORE <= received_at - a["applied_at"] <= ACK_AFTER),
                    key=lambda a: abs(received_at - a["applied_at"]))
    if len(recent) == 1:
        return recent[0]["id"]
    if not recent or store is None:
        return None
    sent = [a for a in recent if bot_submitted(store, a["id"], a["applied_at"])]
    if len(sent) == 1:
        return sent[0]["id"]
    if len(sent) == len(recent) and abs(received_at - sent[1]["applied_at"]) \
            - abs(received_at - sent[0]["applied_at"]) >= 60:
        return sent[0]["id"]
    return None


@lru_cache(maxsize=100_000)
def _name_ratio(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio()


def _employer_clause(name: str, exact: bool) -> tuple[str, list]:
    """SQL choosing the stored employers a name can mean: the name, spaced or joined, one that begins with its whole
    words, or one its leading words spell. By index; never a piece of a word."""
    forms = [name] + ([name[4:]] if name.startswith("the ") and len(name) > 6 else [])
    if not name.startswith("the "):
        forms.append("the " + name)
    parts, args = [], []
    for form in forms:
        parts.append("compact = ?")
        args.append(form.replace(" ", ""))
        if len(form) >= 3:
            parts.append("(norm >= ? AND norm < ?)")
            args += [form + " ", form + "!"]
        words = form.split()
        runs = [form] + ([] if exact else [" ".join(words[:i]) for i in range(1, len(words))])
        parts.append(f"norm IN ({','.join('?' * len(runs))})")
        args += runs
    return "company_norm IN (SELECT norm FROM employers WHERE " + " OR ".join(parts) + ")", args


_GENERAL_APPLICATION = re.compile(r"general application|used to fill multiple", re.I)
_TERM_DATE = re.compile(r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.? \d{1,2}, 20\d\d", re.I)


def umbrella_teams(description: str | None) -> list[str]:
    """The roles a general application lists ("This is a general application used to fill multiple internship openings
    ... - Software Engineering Intern - Telematics"), [] for a posting that is not one."""
    text = description or ""
    if not _GENERAL_APPLICATION.search(text):
        return []
    teams = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("- ") and 2 <= len(line.split()) <= 14:
            teams.append(line[2:].strip())
    return teams


def _term_dates_shared(text: str, description: str | None) -> float:
    """A little extra for the umbrella application whose term dates the email states: the same general application is
    posted once per term (Summer, January - August, May/June - December), each applied to, and a recruiter writes
    "May 17, 2027 - August 13, 2027"."""
    wanted = {d.lower() for d in _TERM_DATE.findall(text or "")}
    held = (description or "").lower()
    return 0.03 * min(2, sum(1 for d in wanted if d in held))


def _best_match(store, names: list[str], tn: str, cutoff: int | None,
                exact: bool, received_at: int | None = None, text: str = "",
                kind: str | None = None, guess: str | None = None, sender: str | None = None,
                trusted: bool = False, found: bool = False) -> tuple[str | None, float]:
    """The posting an email answers. A posting it can attach to is one of: the application this email answers (applied
    to within APPLIED_WINDOW before it), an earlier email's placeholder for the company, or a posting whose title
    the email names (applications.title_fits)."""
    from .applications import _plain_title, title_fits, title_shares_word
    from .rank import employer
    if kind == KIND_UNKNOWN and not tn:
        # Mail that is not about an application and names no role answers no application, however near one it came.
        return None, 0.0
    best: dict[int, tuple] = {NAME_STRONG: (None, 0.0), NAME_WEAK: (None, 0.0)}
    answerable: dict[str, dict] = {}     # applications an email naming no title could be about
    scores: dict[str, float] = {}
    outright: dict[str, bool] = {}       # postings whose title the email names outright, not only alike
    just_sent: dict[int, set] = {}       # applications sent within minutes of this receipt, by name strength
    hay = None
    for name in names:
        if not name:
            continue
        # The names first (the small employers table), then only those employers' rows by index.
        clause, args = _employer_clause(name, exact)
        sql = ("SELECT id, company, company_norm, title_norm, title, status, applied_at, source, url FROM jobs "
               "WHERE " + clause)
        if cutoff is not None:
            # A posting applied to by then is not a later posting, whenever the tool first saw it: relink_from_mail
            # gives an email the posting it names within a year and dates the application by the email, and a full
            # re-file then put Expel's and Bitdeer's receipts back on placeholders.
            sql += " AND (MIN(COALESCE(posted_at, first_seen), first_seen) <= ? OR (status = 'applied' AND applied_at <= ?))"
            args += [cutoff, cutoff]
        if not tn:
            # An email naming no title can only attach to an application or a placeholder.
            sql += " AND (status = 'applied' OR source = ?)"
            args.append(PLACEHOLDER_SOURCE)
        # A real posting outranks an earlier email's placeholder on a tie; rowid keeps ties in the order rows were added.
        sql += " ORDER BY CASE WHEN source=? THEN 1 ELSE 0 END, rowid"
        args.append(PLACEHOLDER_SOURCE)
        for r in store.db.execute(sql, args).fetchall():
            if r["source"] == PLACEHOLDER_SOURCE and r["title"] != PLACEHOLDER_TITLE and r["title"] \
                    and _not_a_test_name(r["title"]) is None:
                continue        # a placeholder named after a test ("VUHL Cognitive Assessment"), never an application
            rn = r["company_norm"] or ""
            if exact:
                # A sender hint is a bare token: it must BE the company
                # ("capitalone" ~ "capital one") or its first word ("anduril"
                # ~ "anduril industries"), never a substring.
                first = rn.split(" ", 1)[0]
                if not (rn.replace(" ", "") == name
                        or (len(name) >= 4 and first == name)):
                    continue
                c_ratio = 1.0
            else:
                c_ratio = _name_ratio(name, rn)
            fits = title_fits(tn, r["title"] or r["title_norm"])
            in_window = (r["status"] == "applied" and r["applied_at"] and received_at is not None
                         and r["applied_at"] - 86400 <= received_at <= r["applied_at"] + APPLIED_WINDOW)
            umbrella = None        # the description of a general application that lists the team the email names
            if tn and in_window and not fits and kind != KIND_APPLIED and r["source"] != PLACEHOLDER_SOURCE:
                # Not for a receipt: it names the posting itself, and its Submit-time rules below decide between
                # sister postings of one general application.
                held = store.db.execute("SELECT description FROM jobs WHERE id=?", (r["id"],)).fetchone()
                if held and any(title_fits(tn, team) for team in umbrella_teams(held[0])):
                    fits, umbrella = True, held[0]
            if not (fits or in_window or r["source"] == PLACEHOLDER_SOURCE):
                continue            # cannot count, so its title is not compared
            t_ratio = (SequenceMatcher(None, tn, r["title_norm"]).ratio()
                       if tn and r["title_norm"] else 0.5)
            score = 0.65 * c_ratio + 0.35 * t_ratio
            if umbrella is not None:
                t_ratio = 1.0
                score = 0.65 * c_ratio + 0.35 * t_ratio + _term_dates_shared(text, umbrella)
            # A title read short that begins the application's names it as well as a full one.
            led = len(tn.split()) >= 2 and f"{r['title_norm'] or ''} ".startswith(f"{tn} ")
            just = (kind == KIND_APPLIED and r["applied_at"] and received_at is not None
                    and -ACK_BEFORE <= received_at - r["applied_at"] <= ACK_AFTER
                    and bot_submitted(store, r["id"], r["applied_at"]))
            if in_window and (not tn or fits or led):
                score += APPLIED_BONUS                   # the application this email answers
            elif in_window and t_ratio >= 0.4 and (just or title_shares_word(tn, r["title"] or r["title_norm"])):
                # An application at the company whose title reads only somewhat like the email's: still a candidate,
                # but without the bonus, so a posting the email does name wins.
                pass
            elif r["source"] == PLACEHOLDER_SOURCE:
                # One placeholder per (company, title): an email naming a role joins that role's, one naming
                # none joins the company's untitled one.
                if not (title_fits(tn, r["title"] or "") or (not tn and r["title"] == PLACEHOLDER_TITLE)):
                    continue
            elif not fits:
                continue                                 # a posting the email does not name
            strength = NAME_STRONG if trusted else name_strength(guess, r["company"], sender, r["url"])
            if found and strength:
                strength = NAME_WEAK
            if not strength:
                continue
            sent = (kind == KIND_APPLIED and r["applied_at"] and received_at is not None
                    and -ACK_BEFORE <= received_at - r["applied_at"] <= ACK_AFTER)
            if strength == NAME_WEAK:
                if hay is None:
                    hay = f" {_plain_title(text)} "
                title = _plain_title(r["title"])
                if not (fits or sent or sender_backs(sender, r["company"])
                        or (len(title.split()) >= 2 and f" {title} " in hay)):
                    continue                             # a weak name with nothing to back it
            # The company's untitled placeholder is where unplaceable mail goes, not an application to choose.
            if not tn and in_window and not (r["source"] == PLACEHOLDER_SOURCE and r["title"] == PLACEHOLDER_TITLE):
                answerable[r["id"]] = dict(r, strength=strength)
            scores[r["id"]] = score
            # Named outright: the title read from the email fits it strictly, or the posting's whole title is written
            # in the email (a title read short, "Agentic AI Engineering", still names its posting when the email
            # spells it out).
            if hay is None:
                hay = f" {_plain_title(text)} "
            whole = _plain_title(r["title"])
            outright[r["id"]] = bool(fits and title_fits(tn, r["title"] or r["title_norm"], loose=False)) \
                or (len(whole.split()) >= 2 and f" {whole} " in hay)
            if sent and tn and r["status"] == "applied" and r["source"] != PLACEHOLDER_SOURCE \
                    and bot_submitted(store, r["id"], r["applied_at"]):
                just_sent.setdefault(strength, set()).add(r["id"])
            if score > best[strength][1]:
                best[strength] = (r["id"], score)
        if exact and any(b[0] for b in best.values()):
            break
    tier = NAME_STRONG if best[NAME_STRONG][1] >= MATCH_THRESHOLD else NAME_WEAK
    best_id, best_score = best[tier]
    if best_score < MATCH_THRESHOLD:
        return None, 0.0
    # A receipt that came within minutes of one Submit the bot pressed answers that Submit, unless it names another
    # posting's title outright (a title that only reads alike is not enough).
    sent_now = just_sent.get(tier, set())
    if len(sent_now) == 1 and best_id not in sent_now and not outright.get(best_id):
        (only,) = sent_now
        if scores[only] >= MATCH_THRESHOLD:
            best_id, best_score = only, scores[only]
    if best_id in answerable:
        who = norm_company(employer(answerable[best_id]["company"]))
        apps = [a for a in answerable.values()
                if a["strength"] == tier and norm_company(employer(a["company"])) == who]
        if len(apps) > 1:
            best_id = _which_application(apps, text, kind, received_at, store)
            if not best_id:
                return _WHICH_ONE_UNKNOWN
    return best_id, round(min(best_score, 1.0), 2)


def match_job(store, company_guess: str | None, title_guess: str | None,
              received_at: int | None = None, sender: str | None = None,
              text: str = "", kind: str | None = None, found: bool = False):
    """(job_id, confidence) for the best candidate, or (None, 0.0)."""
    if kind and kind != KIND_UNKNOWN:
        jid = match_by_id(store, text, sender)
        if jid:
            return jid, 1.0
    company, title_hint = clean_company_guess(company_guess)
    tn = norm_title(title_guess or title_hint or "")
    cutoff = None if received_at is None else received_at + MATCH_SLACK
    more = {"received_at": received_at, "text": text, "kind": kind, "guess": company, "sender": sender,
            "found": found}
    best = (None, 0.0)
    if company:
        best = _best_match(store, company_candidates(norm_company(company)), tn, cutoff, exact=False, **more)
    if best[0] is None and sender:
        tenant_names = [norm_company(c) for c in workday_companies(store, sender)]
        if tenant_names:
            best = _best_match(store, tenant_names, tn, cutoff, exact=False, trusted=True, **more)
    if best[0] is None and sender:
        hints = sender_company_hints(sender)
        if hints:
            best = _best_match(store, hints, tn, cutoff, exact=True, **more)
    return best if best[0] else (None, 0.0)


# Workday sends every employer's mail from <tenant>@myworkday.com, and the tenant is the one in that employer's
# posting links (https://<tenant>.wd5.myworkdayjobs.com/...): usbank is U.S.
_WORKDAY_SENDER = re.compile(r"^([a-z0-9][a-z0-9_-]{1,40})@myworkday\.com$", re.I)


def workday_companies(store, sender: str | None) -> list[str]:
    """The company names on the postings of the Workday tenant that sent this
    email, most postings first; [] for any other sender."""
    m = _WORKDAY_SENDER.match((sender or "").strip())
    if not m:
        return []
    tenant = m.group(1).lower()
    # A range on idx_url (case folded, as LIKE read it): "https://<tenant>.wd..." up to the next prefix.
    rows = store.db.execute(
        "SELECT company, COUNT(*) AS n FROM jobs WHERE url COLLATE NOCASE >= ? AND url COLLATE NOCASE < ? "
        "AND source <> ? GROUP BY company ORDER BY n DESC LIMIT 3",
        (f"https://{tenant}.wd", f"https://{tenant}.we", PLACEHOLDER_SOURCE)).fetchall()
    return [r[0] for r in rows if r[0]]


def sender_company(store, sender: str | None) -> str | None:
    """The employer a sender address names, for a placeholder when the words named none: the Workday tenant's company,
    else a tracked company whose name is exactly a sender hint."""
    names = workday_companies(store, sender)
    if names:
        return re.sub(r"\s*\([^)]*\)\s*$", "", names[0]) or names[0]
    for hint in sender_company_hints(sender):
        if len(hint) < 3:
            continue
        row = store.db.execute(
            "SELECT company FROM jobs WHERE company_norm IN (SELECT norm FROM employers WHERE compact = ?) "
            "AND source <> ? ORDER BY rowid LIMIT 1", (hint, PLACEHOLDER_SOURCE)).fetchone()
        if row:
            return row[0]
        if len(hint) >= 5:
            names = store.db.execute(
                "SELECT company_norm, company, MIN(rowid) FROM jobs WHERE company_norm IN (SELECT norm FROM "
                "employers WHERE (' ' || norm || ' ') LIKE ?) AND source <> ? GROUP BY company_norm LIMIT 2",
                (f"% {hint} %", PLACEHOLDER_SOURCE)).fetchall()
            if len(names) == 1:
                return names[0][1]
    return None


# ---------------------------------------------------------------------------
# company known, posting unknown: a placeholder row, never an unmatched pile
# ---------------------------------------------------------------------------

PLACEHOLDER_TITLE = "Application (from email)"
MATCH_PLACEHOLDER = "placeholder"


def ensure_placeholder(store, company: str, title: str | None,
                       received_at: int | None) -> str:
    """The jobs row an email attaches to when its company is known but no tracked posting exists - an application made
    before the tool existed, or at an employer it does not watch."""
    job = Job(company=company, title=title or PLACEHOLDER_TITLE, url="",
              source=PLACEHOLDER_SOURCE, platform=PLACEHOLDER_SOURCE)
    jid = job.key
    ts = int(received_at or time.time())
    row = store.db.execute("SELECT id FROM jobs WHERE id=?", (jid,)).fetchone()
    if row is None:
        store.db.execute(
            """INSERT INTO jobs (id,company,company_norm,title,title_norm,location,
               remote,us,url,authority,source,sources,platform,description,
               posted_at,first_seen,last_seen,tier,variant,fingerprint,backlog,
               status,applied_at,score)
               VALUES (?,?,?,?,?,NULL,0,NULL,'',0,?,?,?,'',NULL,?,?,NULL,NULL,
                       NULL,1,'applied',?,0)""",
            (jid, company, job.company_norm, job.title, job.title_norm,
             PLACEHOLDER_SOURCE, json.dumps([PLACEHOLDER_SOURCE]),
             PLACEHOLDER_SOURCE, ts, ts, ts))
    else:
        store.db.execute(
            """UPDATE jobs SET first_seen=MIN(first_seen, ?),
               last_seen=MAX(last_seen, ?),
               applied_at=MIN(COALESCE(applied_at, ?), ?) WHERE id=?""",
            (ts, ts, ts, ts, jid))
    return jid


def recent_receipt_job(store, received_at, sender, text):
    """Recover a receipt only for a unique, already submitted employer + full title."""
    import sqlite3
    if not received_at or not text:
        return None
    try:
        rows = store.db.execute(
            "SELECT job_id, company, title, url FROM apply_queue WHERE state='submitted' "
            "AND updated_at BETWEEN ? AND ?", (received_at - 180, received_at + 180)).fetchall()
    except sqlite3.OperationalError:
        return None  # No bot queue on mail-only installations
    matched = set()
    body = " ".join(text.casefold().split())
    for row in rows:
        title = " ".join((row["title"] or "").casefold().split())
        if len(title) < 8 or not re.search(r"(?<!\w)" + re.escape(title) + r"(?!\w)", body):
            continue
        if employer_named(dict(row), sender, "", "", text):
            matched.add(row["job_id"])
    return next(iter(matched)) if len(matched) == 1 else None


def resolve_match(store, company_guess: str | None, title_guess: str | None,
                  kind: str, received_at: int | None = None,
                  sender: str | None = None, text: str = ""):
    """(job_id, confidence, match_status, company, title) - the one place
    every archive/reapply/reclassify pass decides what an email attaches to.

    A real posting wins ('auto'). Failing that, job mail (any kind but
    unknown) with a readable company gets a placeholder row ('placeholder').
    Only mail with no company at all, or mail that is not about a job, stays
    unmatched ('none').
    """
    company, title_hint = clean_company_guess(company_guess)
    title = title_guess or title_hint
    from . import config
    if config.is_banned(company):
        return None, 0.0, "none", company, title      # no row for a banned company
    # The sender-address fallback costs a table scan per hint. Mail that is
    # not about a job (kind unknown, ~95% of an inbox) never earns a
    # placeholder and rarely names an employer, so only the text guess is
    # tried for it - measured: this alone was most of a ten-minute reapply.
    def status_of(job_id):
        src = store.db.execute("SELECT source FROM jobs WHERE id=?", (job_id,)).fetchone()
        return MATCH_PLACEHOLDER if src and src["source"] == PLACEHOLDER_SOURCE else "auto"

    job_id, conf = match_job(store, company, title, received_at=received_at,
                             sender=sender if kind != KIND_UNKNOWN else None, text=text, kind=kind)
    if kind == KIND_APPLIED and (not job_id or status_of(job_id) == MATCH_PLACEHOLDER):
        recent = recent_receipt_job(store, received_at, sender, text)
        if recent:
            return recent, 0.98, "auto", company, title
    if job_id:
        return job_id, conf, status_of(job_id), company, title
    if kind != KIND_UNKNOWN and not company and sender:
        company = sender_company(store, sender)
    if kind != KIND_UNKNOWN and not company:
        # Last: an employer applied to that the words mention. A link only with something to back it, never a
        # placeholder.
        subject, _, body = (text or "").partition("\n")
        mentioned = employer_in_text(store, subject, body, sender)
        if mentioned and not config.is_banned(mentioned):
            job_id, conf = match_job(store, mentioned, title, received_at=received_at, sender=sender, text=text,
                                     kind=kind, found=True)
            if job_id:
                # A placeholder is a placeholder however its name was found (a LinkedIn receipt for DNI was 'auto').
                return job_id, conf, status_of(job_id), mentioned, title
    if kind != KIND_UNKNOWN and company:
        return (ensure_placeholder(store, company, title, received_at), 1.0,
                MATCH_PLACEHOLDER, company, title)
    return None, 0.0, "none", company, title


# ---------------------------------------------------------------------------
# IMAP fetch
# ---------------------------------------------------------------------------

def _decode(value: str | None) -> str:
    if not value:
        return ""
    parts = decode_header(value)
    out = []
    for text, enc in parts:
        if isinstance(text, bytes):
            out.append(text.decode(enc or "utf-8", errors="replace"))
        else:
            out.append(text)
    return "".join(out)


_HTML_JUNK = re.compile(r"<(style|script|head)\b.*?</\1\s*>", re.I | re.S)
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)
_HTML_TAG = re.compile(r"<[^>]+>")
# Markup at the very start of a body, whatever the MIME type claims.
_LOOKS_LIKE_HTML = re.compile(r"^\s*(<!--|<!doctype|<(html|table|p|div|span|font|body|head)\b)", re.I)


def _html_to_text(html: str) -> str:
    """Strip an HTML email down to its visible words."""
    html = _HTML_COMMENT.sub(" ", _HTML_JUNK.sub(" ", html))
    return _html.unescape(_HTML_TAG.sub(" ", html))


# A text/plain part that is the sender's unrendered template. Diagnosed live: HackerRank's JPMorganChase invitation
# carried a plain part of raw ERB ("<% is_all_params_exists = ... %>") and the real invitation only in its HTML part,
# so the stored snippet said nothing about an assessment.
_UNRENDERED = re.compile(r"<%|&lt;%|I18n\.t\(|\{\{\s*[\w.]+\s*\}\}")


def _plain_text(msg) -> str:
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" \
                    and "attachment" not in str(part.get("Content-Disposition", "")):
                try:
                    text = part.get_payload(decode=True).decode(
                        part.get_content_charset() or "utf-8", errors="replace")
                    if text.strip() and not _UNRENDERED.search(text[:3000]):
                        # A text/plain part that is really HTML gets stripped like HTML.
                        return (_html_to_text(text) if _LOOKS_LIKE_HTML.search(text)
                                else _html.unescape(text))
                except Exception:  # noqa: BLE001
                    continue
        for part in msg.walk():
            if part.get_content_type() == "text/html":
                try:
                    return _html_to_text(part.get_payload(decode=True).decode(
                        part.get_content_charset() or "utf-8", errors="replace"))
                except Exception:  # noqa: BLE001
                    continue
        return ""
    try:
        raw = msg.get_payload(decode=True)
        text = raw.decode(msg.get_content_charset() or "utf-8", errors="replace") \
            if raw else str(msg.get_payload())
    except Exception:  # noqa: BLE001
        text = str(msg.get_payload())
    if msg.get_content_type() == "text/html" or _LOOKS_LIKE_HTML.search(text):
        return _html_to_text(text)
    return _html.unescape(text)


def _parse_rfc822(uid: int, mailbox: str, raw: bytes) -> ParsedMail:
    m = email.message_from_bytes(raw)
    received_at = None
    try:
        dt = parsedate_to_datetime(m.get("Date"))
        if dt is not None:
            received_at = int(dt.timestamp())
    except (TypeError, ValueError):
        pass
    from_header = _decode(m.get("From", ""))
    addr_match = re.search(r"[\w.+-]+@[\w.-]+", from_header)
    from_addr = addr_match.group(0) if addr_match else from_header
    plain = _plain_text(m)
    body = re.sub(r"\s+", " ", plain).strip()
    from .collectors import linkedin_alerts
    return ParsedMail(
        message_id=(m.get("Message-ID") or f"<no-id-{uid}>").strip(),
        uid=uid, mailbox=mailbox,
        from_addr=from_addr,
        from_name=from_header.split("<")[0].strip(' "'),
        subject=" ".join(_decode(m.get("Subject", "")).split()),
        received_at=received_at,
        snippet=body[:2000],
        alert_text=plain if linkedin_alerts.is_alert_sender(from_addr) else "",
        body=_readable(plain)[:20000],
        links=email_links(m),
    )


def _readable(text: str) -> str:
    """Plain text for reading: runs of spaces collapsed, paragraph breaks kept."""
    text = re.sub(r"[ \t ]+", " ", text or "")
    return re.sub(r"\s*\n\s*(\n\s*)+", "\n\n", text).strip()


_A_TAG = re.compile(r"<a\b[^>]*?\bhref\s*=\s*(?:\"(?P<u1>[^\"]*)\"|'(?P<u2>[^']*)'|(?P<u3>[^\s>]+))"
                    r"[^>]*>(?P<text>.*?)</a\s*>", re.I | re.S)
# Help, practice and prep links rank last: Goldman's "sample test", CTC's
# "brief prep guide", Lumen's "go here for resources", CodeSignal's help center.
_LINK_HELP = re.compile(
    r"\b(sample|practice|prep(aration)?|guide|faq|help|support|resources?|tips|learn more|"
    r"example|best practices|tutorial|video below)\b", re.I)
_LINK_HELP_URL = re.compile(r"://(support|help|candidatesupport|faq)\.|/(help|faq|support)\b", re.I)
_BARE_URL = re.compile(r"https?://[^\s<>\"')\]]+", re.I)
_LINK_JUNK = re.compile(
    r"unsubscribe|opt[-_ ]?out|preferences|privacy|terms|legal|cookie|facebook\.|twitter\.|"
    r"x\.com/|instagram\.|youtube\.|tiktok\.|glassdoor\.|linkedin\.com/(company|school|in/)|"
    r"\.(png|jpe?g|gif|svg|css)(\?|$)|/accommodation|accommodation@|equal[-_ ]opportunity|"
    r"apple\.com/app|play\.google\.com", re.I)
_LINK_WANTED_TEXT = re.compile(
    r"\b(start|begin|take|launch|complete|continue|access|open|get started|"
    r"assessment|test|challenge|interview|questionnaire|tryout|candidate home|"
    r"(candidate|applicant|application) (portal|home|center|centre)|"
    r"view (your )?application|click here|here|log ?in|sign ?in|my application)\b", re.I)
_LINK_WANTED_URL = re.compile(
    r"hackerrank|codesignal|codility|hackerearth|hirevue|modernhire|criteriacorp|sparkhire|"
    r"shl\.|pymetrics|harver|yello|testgorilla|karat|myworkday|workday|tal\.net|"
    r"oraclecloud|icims|greenhouse|lever\.co|ashbyhq|smartrecruiters|successfactors|"
    r"assess|test|invite|candidate|portal|apply|application|career", re.I)


def email_links(msg) -> list:
    """[{"text", "url"}] - the email's real links, the likely task link first."""
    found: list[tuple[str, str]] = []
    for part in (msg.walk() if msg.is_multipart() else [msg]):
        ctype = part.get_content_type()
        if ctype not in ("text/html", "text/plain") \
                or "attachment" in str(part.get("Content-Disposition", "")):
            continue
        try:
            raw = part.get_payload(decode=True)
            text = raw.decode(part.get_content_charset() or "utf-8", errors="replace") if raw else ""
        except Exception:  # noqa: BLE001
            continue
        if ctype == "text/html":
            for m in _A_TAG.finditer(text):
                label = " ".join(_html.unescape(_HTML_TAG.sub(" ", m.group("text"))).split())
                url = m.group("u1") or m.group("u2") or m.group("u3") or ""
                found.append((label, _html.unescape(url).strip()))
        else:
            for m in _BARE_URL.finditer(text):
                found.append(("", m.group(0).rstrip(".,;")))
    seen, scored = set(), []
    for i, (label, url) in enumerate(found):
        if not url.lower().startswith(("http://", "https://")) or url in seen \
                or _LINK_JUNK.search(url) or _LINK_JUNK.search(label) \
                or re.search(r"[\w.+-]+@[\w-]+\.", label):     # an email address
            continue
        if "@" in url.split("/")[2]:
            continue
        seen.add(url)
        # A label that is itself an address ("https://ondemandassessment.com",
        # CTC's testing link behind a tracking redirect) is judged as one.
        shown = f"{url} {label}" if _BARE_URL.match(label) else url
        score = (3 if _LINK_WANTED_TEXT.search(label) else 0) \
            + (2 if _LINK_WANTED_URL.search(shown) else 0) \
            - (5 if _LINK_HELP.search(label) or _LINK_HELP_URL.search(url) else 0)
        scored.append((-score, i, {"text": label[:80], "url": url}))
    return [link for _s, _i, link in sorted(scored, key=lambda x: x[:2])][:8]


# How many UIDs go in one "UID FETCH a,b,c,... (RFC822)" command, and how many such commands run at once over separate
# connections.
FETCH_BATCH_SIZE = int(os.environ.get("JOBFINDER_MAIL_FETCH_BATCH", "200"))
DEFAULT_FETCH_WORKERS = int(os.environ.get("JOBFINDER_MAIL_FETCH_WORKERS", "4"))

# imaplib's response to a multi-UID FETCH interleaves one (header, body)
# tuple per message with a bare b')' closing each - this pulls the UID back
# out of the header line ("12345 (UID 67919 RFC822 {18576}") since a batched
# response otherwise has no per-message UID of its own to key off of.
_FETCH_UID_RE = re.compile(rb"UID (\d+)")


def _open_conn(addr: str, pw: str, mailbox: str):
    conn = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT)
    conn.login(addr, pw)
    conn.select(mailbox, readonly=True)
    return conn


def _close_conn(conn) -> None:
    for step in (conn.close, conn.logout):
        try:
            step()
        except Exception:  # noqa: BLE001
            pass


class _ConnPool:

    def __init__(self, addr: str, pw: str, mailbox: str, size: int):
        self.addr, self.pw, self.mailbox = addr, pw, mailbox
        self.q: queue.Queue = queue.Queue()
        for _ in range(size):
            self.q.put(None)          # lazily opened on first checkout

    def checkout(self):
        conn = self.q.get()
        return conn or _open_conn(self.addr, self.pw, self.mailbox)

    def checkin(self, conn, broken: bool = False) -> None:
        if broken and conn is not None:
            _close_conn(conn)
            conn = None
        self.q.put(conn)

    def close(self) -> None:
        while not self.q.empty():
            conn = self.q.get_nowait()
            if conn is not None:
                _close_conn(conn)


# One batch is retried this many times, sleeping FETCH_BACKOFF[n] seconds before attempt n+1.
FETCH_RETRIES = 3
FETCH_BACKOFF = (2, 6, 15)


def _fetch_chunk(pool: _ConnPool, uids: list[int]) -> list[tuple[int, bytes]] | None:
    uidset = ",".join(str(u) for u in uids)
    for attempt in range(FETCH_RETRIES + 1):
        conn = None
        try:
            conn = pool.checkout()
            typ, msg_data = conn.uid("FETCH", uidset, "(UID RFC822)")
            if typ != "OK":
                raise RuntimeError(f"FETCH returned {typ}")
            out = []
            for part in msg_data or []:
                if not isinstance(part, tuple):
                    continue
                m = _FETCH_UID_RE.search(part[0])
                if m and part[1]:
                    out.append((int(m.group(1)), part[1]))
            pool.checkin(conn)
            return out
        except Exception:  # noqa: BLE001 - retried, then reported as None
            pool.checkin(conn, broken=True)
            if attempt < FETCH_RETRIES:
                time.sleep(FETCH_BACKOFF[attempt])
    return None


def search_uids(mailbox: str = "INBOX", since_days: int | None = None,
                min_uid: int = 0, status=None) -> list[int]:
    """Every matching UID, ascending. One connection, one SEARCH."""
    creds = credentials()
    if not creds:
        raise RuntimeError(
            "No Yahoo credentials configured. Set JOBFINDER_YAHOO_EMAIL and "
            "JOBFINDER_YAHOO_APP_PASSWORD (an app password from Yahoo Account "
            "Security), or create mail.local.yaml with `email:`/`app_password:`.")
    addr, pw = creds
    if status:
        status(f"Connecting to {IMAP_HOST}...")
    conn = _open_conn(addr, pw, mailbox)
    try:
        criteria = "ALL"
        if since_days:
            since = time.strftime("%d-%b-%Y",
                                   time.gmtime(time.time() - since_days * 86400))
            criteria = f"(SINCE {since})"
        if status:
            status(f"Connected. Searching {mailbox}"
                   + (f" since {since_days} day(s) ago" if since_days else "") + "...")
        typ, data = conn.uid("SEARCH", None, criteria)
        if typ != "OK":
            raise RuntimeError(f"IMAP SEARCH failed: {typ}")
        uids = [int(u) for u in data[0].split()] if data and data[0] else []
    finally:
        _close_conn(conn)
    # Ascending and explicit, not just assumed: scan()'s incremental
    # checkpoint advances to "the last message in this batch", which is
    # only a safe watermark if messages are processed in increasing UID
    # order. IMAP SEARCH responses are ascending in practice but that is
    # not guaranteed by RFC 3501 for every server, so this does not rely
    # on it.
    return sorted(u for u in uids if u > min_uid)


def fetch_by_uids(pool: _ConnPool, uids: list[int], mailbox: str,
                  fetch_workers: int = DEFAULT_FETCH_WORKERS,
                  batch_size: int = FETCH_BATCH_SIZE,
                  status=None) -> tuple[list[ParsedMail], int | None]:
    """Fetch these UIDs in batches across the pool.

    Returns (messages ascending, stop_before). stop_before is None when
    every batch succeeded; otherwise it is the lowest UID of the first batch
    that failed even after retries, and the returned messages are cut off
    there - so a caller advancing a checkpoint through them can never step
    past a message it did not actually get. The rest is simply left for the
    next run, which starts from the checkpoint and finds it again.
    """
    if not uids:
        return [], None
    chunks = [uids[i:i + batch_size] for i in range(0, len(uids), batch_size)]
    workers = max(1, min(fetch_workers, len(chunks)))
    results: list = [None] * len(chunks)
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = {ex.submit(_fetch_chunk, pool, c): i for i, c in enumerate(chunks)}
        for fut in as_completed(futures):
            i = futures[fut]
            results[i] = fut.result()
            if results[i] is not None:
                done += len(results[i])
            if status:
                status(f"  fetched {done}/{len(uids)}"
                       + ("" if results[i] is not None else
                          f"  (a batch of {len(chunks[i])} failed after "
                          f"{FETCH_RETRIES} retries - will be retried next run)"))
    stop_before = None
    fetched: list[tuple[int, bytes]] = []
    for i, r in enumerate(results):
        if r is None:
            stop_before = chunks[i][0]
            break
        fetched.extend(r)
    out = []
    for uid, raw in fetched:
        try:
            out.append(_parse_rfc822(uid, mailbox, raw))
        except Exception:  # noqa: BLE001 - one bad message must not sink the scan
            pass
    # Batches complete out of order across concurrent connections; restore
    # the ascending-UID guarantee the checkpoint relies on.
    out.sort(key=lambda m: m.uid)
    return out, stop_before


def fetch(mailbox: str = "INBOX", since_days: int | None = None,
         min_uid: int = 0, limit: int | None = None, status=None,
         fetch_workers: int = DEFAULT_FETCH_WORKERS,
         batch_size: int = FETCH_BATCH_SIZE) -> list[ParsedMail]:
    """Search, then fetch everything that matched. Read-only.

    Convenience wrapper over search_uids + fetch_by_uids for callers that want one list back; scan() pages instead
    (see there) so a 17,000-message mailbox is never held in memory at once. `limit`, if given, keeps only the
    NEWEST that many - there is no cap by default any more."""
    uids = search_uids(mailbox, since_days, min_uid, status)
    if limit:
        uids = uids[-limit:]
    if status:
        status(f"{len(uids)} message(s) match. Fetching in batches of "
               f"{batch_size} across {fetch_workers} connection(s)...")
    if not uids:
        return []
    addr, pw = credentials()
    pool = _ConnPool(addr, pw, mailbox, fetch_workers)
    try:
        out, _ = fetch_by_uids(pool, uids, mailbox, fetch_workers, batch_size, status)
    finally:
        pool.close()
    return out


# ---------------------------------------------------------------------------
# store integration
# ---------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS mail_checkpoint (
  mailbox         TEXT PRIMARY KEY,
  last_uid        INTEGER NOT NULL DEFAULT 0,
  last_scanned_at INTEGER
);

CREATE TABLE IF NOT EXISTS email_events (
  id                TEXT PRIMARY KEY,
  message_id        TEXT,
  uid               INTEGER,
  mailbox           TEXT,
  from_addr         TEXT,
  subject           TEXT,
  received_at       INTEGER,
  snippet           TEXT,
  kind              TEXT,
  classifier        TEXT,
  confidence        REAL,
  company_guess     TEXT,
  title_guess       TEXT,
  matched_job_id    TEXT,
  match_confidence  REAL,
  match_status      TEXT DEFAULT 'none',
  archived_at       INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_email_kind    ON email_events(kind);
CREATE INDEX IF NOT EXISTS idx_email_job     ON email_events(matched_job_id);
CREATE INDEX IF NOT EXISTS idx_email_recv    ON email_events(received_at);
"""


def ensure_schema(store) -> None:
    store.db.executescript(SCHEMA)
    cols = {r[1] for r in store.db.execute("PRAGMA table_info(email_events)")}
    for col in ("body", "links"):
        if col not in cols:
            store.db.execute(f"ALTER TABLE email_events ADD COLUMN {col} TEXT")
    if "notified_at" not in cols:
        store.db.execute("ALTER TABLE email_events ADD COLUMN notified_at INTEGER")
    for col, kind in (("second_score", "REAL"), ("reviewed_at", "INTEGER")):       # second_opinion.py
        if col not in cols:
            store.db.execute(f"ALTER TABLE email_events ADD COLUMN {col} {kind}")
    store.db.commit()


def store_content(store, msg: ParsedMail, kind: str) -> None:
    """Keep the full text and links of job mail; "unknown" mail keeps neither,
    so the archive does not grow by ten thousand newsletters."""
    if kind == KIND_UNKNOWN or (not msg.body and not msg.links):
        return
    store.db.execute("UPDATE email_events SET body=?, links=? WHERE id=?",
                     (msg.body or None, json.dumps(msg.links or []), _event_id(msg.message_id)))


def refresh_content(store, kinds=(KIND_ASSESSMENT,), status=None) -> int:
    ensure_schema(store)
    marks = ",".join("?" for _ in kinds)
    rows = store.db.execute(
        f"SELECT uid, mailbox, kind FROM email_events WHERE kind IN ({marks}) "
        "AND uid IS NOT NULL AND (links IS NULL OR body IS NULL)", tuple(kinds)).fetchall()
    if not rows:
        return 0
    creds = credentials()
    if not creds:
        raise RuntimeError("No Yahoo credentials configured - see mail.local.yaml.example.")
    by_box: dict[str, list[int]] = {}
    for r in rows:
        by_box.setdefault(r["mailbox"] or "INBOX", []).append(r["uid"])
    done = 0
    for box, uids in by_box.items():
        pool = _ConnPool(creds[0], creds[1], box, 1)
        try:
            msgs, _ = fetch_by_uids(pool, sorted(uids), box, 1, status=status)
        finally:
            pool.close()
        for msg in msgs:
            store_content(store, msg, KIND_ASSESSMENT)
            done += 1
    store.db.commit()
    return done


ACTION_KINDS = (KIND_ASSESSMENT, KIND_FOLLOWUP, KIND_INTERVIEW, KIND_OFFER)


def refresh_action_content(store, status=None) -> int:
    """Fetch the text and links of mail to act on that was filed after it was archived (a re-check turns "unknown"
    mail, stored without either, into a follow-up). Read-only; 0 without mailbox credentials."""
    ensure_schema(store)
    if not credentials():
        return 0
    n = refresh_content(store, kinds=ACTION_KINDS)
    if n and status:
        status(f"Fetched the text and links of {n} email(s) to act on.")
    return n


def _event_id(message_id: str) -> str:
    return hashlib.sha1(message_id.encode("utf-8")).hexdigest()


def archive(store, msg: ParsedMail, verdict: dict) -> bool:
    """Insert one classified+matched email. False if already archived.

    An already-archived message is not simply skipped: if this run parsed a
    different body or subject for it (the HTML stripper improved - see
    _html_to_text), the stored text is refreshed, and a row that only ever
    had a rule verdict takes this run's verdict too. That is what lets
    "Scan everything" repair rows archived by older code instead of
    freezing them forever. A row the AI already judged keeps that judgment
    unless this run's verdict is also the AI's; a manual link is never
    touched.
    """
    from . import config
    if config.mentions_banned(verdict.get("company_guess"), msg.subject, msg.from_addr):
        return False                        # a banned company's mail is not kept
    eid = _event_id(msg.message_id)
    exists = store.db.execute(
        "SELECT snippet, subject, classifier, match_status, kind FROM email_events "
        "WHERE id=?", (eid,)).fetchone()
    if exists:
        if exists["snippet"] == msg.snippet and exists["subject"] == msg.subject:
            store_content(store, msg, exists["kind"] or verdict["kind"])
            return False
        store.db.execute(
            "UPDATE email_events SET snippet=?, subject=? WHERE id=?",
            (msg.snippet, msg.subject, eid))
        if exists["classifier"] == "rule" or verdict["classifier"] == "llm":
            company, title = clean_company_guess(verdict.get("company_guess"))
            title = verdict.get("title_guess") or title
            sets = ["kind=?", "classifier=?", "confidence=?", "company_guess=?",
                    "title_guess=?"]
            args = [verdict["kind"], verdict["classifier"], verdict["confidence"],
                    company, title]
            from .submission_mail import is_detached
            if exists["match_status"] != "manual" and not is_detached(store.db, eid):
                job_id, match_conf, mstatus, _c, _t = resolve_match(
                    store, verdict.get("company_guess"), verdict.get("title_guess"),
                    verdict["kind"], msg.received_at, msg.from_addr,
                    text=f"{msg.subject}\n{msg.body or msg.snippet}")
                sets += ["matched_job_id=?", "match_confidence=?", "match_status=?"]
                args += [job_id, match_conf or None, mstatus]
            store.db.execute(
                f"UPDATE email_events SET {', '.join(sets)} WHERE id=?",
                (*args, eid))
        store_content(store, msg, verdict["kind"])
        return False
    job_id, match_conf, mstatus, company, title = resolve_match(
        store, verdict.get("company_guess"), verdict.get("title_guess"),
        verdict["kind"], msg.received_at, msg.from_addr, text=f"{msg.subject}\n{msg.body or msg.snippet}")
    store.db.execute(
        """INSERT INTO email_events
           (id,message_id,uid,mailbox,from_addr,subject,received_at,snippet,
            kind,classifier,confidence,company_guess,title_guess,
            matched_job_id,match_confidence,match_status,archived_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (eid, msg.message_id, msg.uid, msg.mailbox, msg.from_addr, msg.subject,
         msg.received_at, msg.snippet, verdict["kind"], verdict["classifier"],
         verdict["confidence"], company, title, job_id, match_conf or None,
         mstatus, int(time.time())))
    store_content(store, msg, verdict["kind"])
    return True


# How many backlog rows one reclassify pass will look at. Diagnosed live:
# turning the AI toggle on after a rules-only scan (or any earlier scan run
# without it) never gives the AI a look at what is already archived - a
# normal scan's AI fallback only ever sees messages FETCHED in that same
# run, and fetch() only returns mail newer than the checkpoint. 788 emails
# sat as kind=unknown/classifier=rule, permanently, until this existed.
# Bounded per call (like llm.classify_batch's own cap) so one invocation
# cannot block the "one task at a time" UI guard indefinitely; 0 removes
# the bound. An interrupted pass needs no separate resume state: an
# unprocessed row is simply still classifier='rule', so the next call's
# WHERE clause finds it again.
DEFAULT_RECLASSIFY_LIMIT = int(os.environ.get("JOBFINDER_MAIL_RECLASSIFY_LIMIT", "0"))


def reapply_rules(store, status=None, ids=None) -> dict:
    """Re-run rule_classify() against every archived row and correct anything
    that differs under the CURRENT rules - the maintenance counterpart to
    reclassify_unknown, for when the rules themselves were wrong rather than
    the AI never having had a look.

    "Anything that differs" is the kind, the company/title guess, AND the resulting job match."""
    def tell(msg):
        if status:
            status(msg)

    ensure_schema(store)
    sql = ("SELECT id, message_id, uid, mailbox, from_addr, subject, snippet, "
           "received_at, kind, classifier, confidence, company_guess, title_guess, "
           "matched_job_id, match_status, body FROM email_events")
    if ids is None:
        rows = store.db.execute(sql).fetchall()
    else:
        ids = list(ids)
        rows = store.db.execute(f"{sql} WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall() if ids else []
    changed = demoted = 0
    saved = time.time()
    for i, r in enumerate(rows, 1):
        # Commit by count and by time, whether or not this row changes: a transaction left open blocks every other
        # writer.
        if i % 200 == 0 or time.time() - saved >= 10:
            store.db.commit()
            saved = time.time()
            tell(f"  reapplied rules to {i}/{len(rows)} ({changed} changed)")
        msg = ParsedMail(message_id=r["message_id"], uid=r["uid"],
                         mailbox=r["mailbox"], from_addr=r["from_addr"] or "",
                         from_name=r["from_addr"] or "", subject=r["subject"] or "",
                         received_at=None, snippet=r["snippet"] or "")
        v = rule_classify(msg)
        non_job = is_non_job(msg.from_addr, msg.subject, msg.snippet)

        if r["classifier"] == "manual":
            continue
        if non_job:
            kind, classifier, conf = KIND_UNKNOWN, "rule", 0.0
            company = title = None
        elif r["classifier"] == "rule":
            kind, classifier, conf = v["kind"], "rule", v["confidence"]
            company, title = v.get("company_guess"), v.get("title_guess")
            # The archive keeps the From address but not its display name, so a guess the scan read from "NVIDIA
            # Careers" cannot be re-derived here; it is kept unless the current rules call it a label ("Updated",
            # "The").
            old = r["company_guess"]
            if not company and old and not _NOT_A_COMPANY.match(old) and not _JOB_WORD.search(old) \
                    and not _NOT_A_NAME_END.search(old.strip()):
                company = old
        elif v["kind"] == KIND_ASSESSMENT and (
                r["kind"] in (KIND_APPLIED, KIND_UNKNOWN)
                or (r["kind"] == KIND_INTERVIEW and _strong_assessment(
                    msg.from_addr, f"{msg.subject}\n{msg.snippet}"[:4000]))):
            # The assessment kind is newer and more specific than the AI's "applied" - CodeSignal's "Assessment
            # completed" was an AI "applied" - and a recorded video is not an interview with a person. Any other AI
            # verdict stands.
            kind, classifier, conf = KIND_ASSESSMENT, "rule", v["confidence"]
            company = v.get("company_guess") or r["company_guess"]
            title = v.get("title_guess") or r["title_guess"]
        else:
            kind, classifier, conf = r["kind"], "llm", r["confidence"]
            company, title = r["company_guess"], r["title_guess"]

        from .submission_mail import is_detached
        if is_detached(store.db, r["id"]):
            job_id, match_status_, match_conf = None, "none", None
        elif r["match_status"] == "manual":
            job_id, match_status_, match_conf = r["matched_job_id"], "manual", None
            company, title = clean_company_guess(company)[0], title
        else:
            job_id, match_conf, match_status_, company, title = resolve_match(
                store, company, title, kind, r["received_at"], r["from_addr"],
                text=f"{msg.subject}\n{r['body'] or msg.snippet}")

        if (kind, classifier, company, title, job_id, match_status_) == (
                r["kind"], r["classifier"], r["company_guess"], r["title_guess"],
                r["matched_job_id"], r["match_status"]):
            continue
        if non_job and r["kind"] != KIND_UNKNOWN:
            demoted += 1
        sets = ["kind=?", "classifier=?", "confidence=?", "company_guess=?",
                "title_guess=?"]
        args: list = [kind, classifier, conf, company, title]
        if match_status_ != "manual":
            sets += ["matched_job_id=?", "match_confidence=?", "match_status=?"]
            args += [job_id, match_conf or None, match_status_]
        store.db.execute(f"UPDATE email_events SET {', '.join(sets)} WHERE id=?",
                         (*args, r["id"]))
        changed += 1
    store.db.commit()
    pruned = prune_orphan_placeholders(store)
    # A posting an email had marked applied, left with no email once the email moved.
    from .applications import unmark_unbacked
    unmarked = unmark_unbacked(store) if changed else 0
    return {"considered": len(rows), "changed": changed, "demoted": demoted,
            "pruned_placeholders": pruned, "unmarked": unmarked}


def prune_orphan_placeholders(store) -> int:
    """Delete placeholder rows no email points to any more.

    A placeholder exists only to hold an email whose company has no tracked posting (ensure_placeholder)."""
    cur = store.db.execute(
        "DELETE FROM jobs WHERE source=? AND status='applied' "
        "AND COALESCE(notes,'')='' AND COALESCE(referral,0)=0 AND NOT EXISTS ("
        "SELECT 1 FROM email_events e WHERE e.matched_job_id = jobs.id)",
        (PLACEHOLDER_SOURCE,))
    store.db.commit()
    return cur.rowcount


def reclassify_unknown(store, model: str, url: str | None = None,
                       llm_workers: int = DEFAULT_LLM_WORKERS,
                       limit: int = DEFAULT_RECLASSIFY_LIMIT,
                       status=None) -> dict:
    """Give the AI fallback a look at everything already archived as
    kind=unknown/classifier='rule'. Updates matching rows in place - never
    re-archives, never duplicates, and re-matches against jobs.db in case a
    real company/title guess now exists where the rules had none.

    Written and committed as EACH email's classification completes, not
    once the whole batch is done - diagnosed live, a 500-email batch at
    real per-call latency ran for many minutes with the database completely
    unchanged under the previous (batch-then-archive) design, which meant a
    kill anywhere in that window lost the entire batch's progress rather
    than just what had not been reached yet. A row this call does not get
    to at all is simply still classifier='rule' - unprocessed, not lost -
    and the next call's WHERE clause finds it again.
    """
    def tell(msg):
        if status:
            status(msg)

    ensure_schema(store)
    q = ("SELECT id, message_id, uid, mailbox, from_addr, subject, snippet, body, "
        "received_at FROM email_events WHERE kind=? AND classifier='rule' "
        "ORDER BY received_at DESC")
    args: list = [KIND_UNKNOWN]
    if limit:
        q += " LIMIT ?"
        args.append(limit)
    rows = [r for r in store.db.execute(q, args).fetchall()
            if not is_non_job(r["from_addr"] or "", r["subject"] or "",
                              r["snippet"] or "")]
    if not rows:
        return {"considered": 0, "reclassified": 0, "promoted": 0}

    tell(f"{len(rows)} backlog email(s) archived as unknown, never seen by "
        f"AI - reclassifying with {model} (up to {llm_workers} at once)...")

    # A synthetic index, not the real IMAP uid, keys the concurrent dispatch:
    # these rows can in principle span mailboxes (only INBOX is scanned
    # today, but uid is only unique WITHIN a mailbox), and classify_concurrent
    # keys its result by msg.uid - reusing the real uid across mailboxes
    # could silently collide two different rows onto one result.
    id_by_index = {i: r["id"] for i, r in enumerate(rows)}
    row_by_index = {i: r for i, r in enumerate(rows)}
    msgs = [ParsedMail(message_id=r["message_id"], uid=i, mailbox=r["mailbox"],
                       from_addr=r["from_addr"] or "", from_name=r["from_addr"] or "",
                       subject=r["subject"] or "", received_at=None,
                       snippet=r["snippet"] or "")
           for i, r in enumerate(rows)]

    counts = {"reclassified": 0, "promoted": 0, "done": 0, "last_commit": time.time()}

    def on_result(msg, v):
        src = row_by_index[msg.uid]
        from .submission_mail import is_detached
        if is_detached(store.db, id_by_index[msg.uid]):
            company, title = v.get("company_guess"), v.get("title_guess")
            job_id, match_conf, mstatus = None, None, "none"
        else:
            job_id, match_conf, mstatus, company, title = resolve_match(
                store, v.get("company_guess"), v.get("title_guess"), v["kind"],
                src["received_at"], src["from_addr"],
                text=f"{src['subject'] or ''}\n{src['body'] or src['snippet'] or ''}")
        store.db.execute(
            """UPDATE email_events SET kind=?, classifier='llm', confidence=?,
               company_guess=?, title_guess=?, matched_job_id=?,
               match_confidence=?, match_status=? WHERE id=?""",
            (v["kind"], v["confidence"], company, title, job_id,
             match_conf or None, mstatus, id_by_index[msg.uid]))
        counts["reclassified"] += 1
        if v["kind"] != KIND_UNKNOWN:
            counts["promoted"] += 1
        counts["done"] += 1
        # Commit small and often: a write transaction held open for a
        # minute blocks the web server and any maintenance run (60s busy
        # timeout) - diagnosed live when a rules re-apply hit "database is
        # locked" against a pass committing every 25 results.
        if (counts["done"] % 10 == 0 or counts["done"] == len(rows)
                or time.time() - counts["last_commit"] >= 10):
            store.db.commit()
            counts["last_commit"] = time.time()
        if counts["done"] % 25 == 0 or counts["done"] == len(rows):
            tell(f"  reclassified {counts['done']}/{len(rows)}")

    classify_concurrent(msgs, model, url, max_workers=llm_workers,
                        status=status, on_result=on_result)
    store.db.commit()
    return {"considered": len(rows), "reclassified": counts["reclassified"],
            "promoted": counts["promoted"]}


# How many UIDs one page of a scan holds in memory at once.
PAGE_SIZE = int(os.environ.get("JOBFINDER_MAIL_PAGE", "1000"))
PAGE_PAUSE_SECONDS = float(os.environ.get("JOBFINDER_MAIL_PAGE_PAUSE", "0.5"))


def scan(store, mailbox: str = "INBOX", mode: str = "incremental",
        model: str | None = None, llm_url: str | None = None,
        llm_workers: int = DEFAULT_LLM_WORKERS, context_length: int | None = None,
        reclassify_limit: int = DEFAULT_RECLASSIFY_LIMIT,
        progress=None, status=None) -> dict:
    """mode: "incremental" (since last checkpoint; 90-day backfill on a first
    run), or "all" (the whole mailbox, ignoring the checkpoint - dedup by
    Message-ID still makes this safe to re-run, and rows archived by older
    parsing code are refreshed rather than skipped - see archive()).

    The mailbox is walked in pages of PAGE_SIZE UIDs, ascending. Every page
    is fetched over a reused connection pool, classified by the rules, and
    archived with the checkpoint advanced - all before the next page is
    touched. A batch that fails even after retries cuts the page off at its
    first UID and ends the run there; nothing above that point is
    checkpointed, so the next run picks it up.

    The AI never runs inside the page loop. Rules archive everything first
    (cheap, and the checkpoint is what makes a kill resumable), then, when
    `model` is set, reclassify_unknown gives the AI a look at every archived
    row the rules left unknown that it has not judged before - this run's
    and any earlier run's alike - writing each verdict as it lands.

    `status(message)`, if given, fires at each stage so a caller streaming
    this to a log has something to show throughout.
    """
    def tell(msg):
        if status:
            status(msg)

    ensure_schema(store)
    row = store.db.execute(
        "SELECT last_uid FROM mail_checkpoint WHERE mailbox=?", (mailbox,)).fetchone()
    checkpoint = row["last_uid"] if row else 0
    first_run = row is None

    def save_checkpoint(up_to_uid: int) -> None:
        new_checkpoint = max(checkpoint, up_to_uid)
        store.db.execute(
            "INSERT INTO mail_checkpoint(mailbox,last_uid,last_scanned_at) "
            "VALUES (?,?,?) ON CONFLICT(mailbox) DO UPDATE SET "
            "last_uid=excluded.last_uid, last_scanned_at=excluded.last_scanned_at",
            (mailbox, new_checkpoint, int(time.time())))
        store.db.commit()

    if mode == "all":
        uids = search_uids(mailbox, None, 0, status)
    elif first_run:
        uids = search_uids(mailbox, BACKFILL_DAYS, 0, status)
    else:
        uids = search_uids(mailbox, None, checkpoint, status)
    tell(f"{len(uids)} message(s) match"
        + (f" - walking them in pages of {PAGE_SIZE}." if uids else "."))
    tell(f"Rules classify every message first; {model} then reviews whatever "
        f"they leave unknown." if model else
        "Classifying with rules only - the AI toggle was off.")

    from .collectors import linkedin_alerts
    kind_counts = {k: 0 for k in KINDS}
    fetched = archived = refreshed = 0
    stopped_early = False
    alerts = _empty_alert_stats()
    if uids:
        addr, pw = credentials()
        pool = _ConnPool(addr, pw, mailbox, DEFAULT_FETCH_WORKERS)
        try:
            pages = [uids[i:i + PAGE_SIZE] for i in range(0, len(uids), PAGE_SIZE)]
            for pno, page in enumerate(pages, 1):
                if len(pages) > 1:
                    tell(f"Page {pno}/{len(pages)} (UIDs {page[0]}..{page[-1]})")
                messages, stop_before = fetch_by_uids(pool, page, mailbox,
                                                      status=status)
                fetched += len(messages)
                page_alerts = [(m.received_at, m.alert_text)
                               for m in messages if m.alert_text]
                for i, msg in enumerate(messages, 1):
                    verdict = rule_classify(msg)
                    if archive(store, msg, verdict):
                        archived += 1
                        kind_counts[verdict["kind"]] += 1
                    else:
                        refreshed += 1
                    if i % 25 == 0 or i == len(messages):
                        save_checkpoint(msg.uid)
                        if progress:
                            progress(i, len(messages))
                        tell(f"  archived {i}/{len(messages)}")
                if page_alerts:
                    _add_alert_stats(alerts, linkedin_alerts.ingest(store, page_alerts))
                if stop_before is not None:
                    tell(f"Stopping at UID {stop_before}: a batch could not be "
                        f"fetched after {FETCH_RETRIES} retries. Everything "
                        f"before it is saved; run the scan again to continue.")
                    stopped_early = True
                    break
                if pno < len(pages) and PAGE_PAUSE_SECONDS:
                    time.sleep(PAGE_PAUSE_SECONDS)
        finally:
            pool.close()
    else:
        # Nothing new - still record that a scan happened, so "last scanned"
        # in the UI reflects reality even on a quiet mailbox.
        save_checkpoint(checkpoint)

    # One time only: alert emails archived before the job-alert feed existed
    # only kept a 2,000-character snippet, so re-fetch the recent ones in
    # full (read-only, by UID) and read their cards too.
    if not store.get_meta(ALERT_BACKFILL_META) and not stopped_early:
        tell("Reading job cards from recent LinkedIn alert emails "
             "(one-time backfill)...")
        _add_alert_stats(alerts, backfill_alerts(store, mailbox=mailbox,
                                                 status=status))
        store.set_meta(ALERT_BACKFILL_META, int(time.time()))
    if alerts["cards"]:
        tell(f"LinkedIn alerts: {alerts['cards']} job card(s) in "
             f"{alerts['emails']} email(s) - {alerts['new']} new posting(s), "
             f"{alerts['skipped_aggregators']} repost aggregator card(s) skipped.")

    # Give the AI a look at whatever is archived as unknown and never reached
    # it - this run's rows and any earlier run's alike.
    reclassify_result = {"considered": 0, "reclassified": 0, "promoted": 0}
    if model:
        if context_length:
            tell(f"Requesting {model} load with context_length="
                f"{context_length} (best effort)...")
            from . import llm as llm_mod
            llm_mod.set_context_length(model, context_length, llm_url or llm_mod.DEFAULT_URL)
        reclassify_result = reclassify_unknown(
            store, model, llm_url, llm_workers=llm_workers,
            limit=reclassify_limit, status=status)

    matched = store.db.execute(
        "SELECT COUNT(*) c FROM email_events WHERE matched_job_id IS NOT NULL"
    ).fetchone()["c"]
    store.db.commit()
    return {"mailbox": mailbox, "mode": mode, "fetched": fetched,
            "archived": archived, "refreshed": refreshed,
            "kind_counts": kind_counts, "matched_total": matched,
            "first_run": first_run, "stopped_early": stopped_early,
            "reclassified": reclassify_result, "alerts": alerts}


_SPAM_NAMES = {"bulk", "bulk mail", "spam", "junk"}


def spam_folder_of(conn) -> str | None:
    """The spam folder of a signed-in connection's mailbox, as IMAP SELECT takes it, or None."""
    typ, rows = conn.list()
    if typ != "OK":
        raise RuntimeError(f"IMAP LIST failed: {typ}")
    for row in rows or []:
        if not row:
            continue
        text = row.decode("utf-8", errors="replace") if isinstance(row, bytes) else str(row)
        name = _draft_mailbox_name(row)
        if "\\junk" in text.lower() or name.casefold() in _SPAM_NAMES:
            return _imap_quote(name) if " " in name else name
    return None


def spam_folder() -> str | None:
    """The mailbox's spam folder, as IMAP SELECT takes it, or None."""
    creds = credentials()
    if not creds:
        return None
    conn = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT)
    try:
        conn.login(*creds)
        return spam_folder_of(conn)
    finally:
        _close_conn(conn)


def scan_with_spam(store, mailbox: str = "INBOX", **kw) -> dict:
    """scan(), and for the inbox the spam folder first (rules only; the inbox pass's model review covers both). The
    result's "spam" is that folder's scan, "spam_error" why it was not read."""
    spam, error = None, ""
    if mailbox == "INBOX":
        try:
            box = spam_folder()
            if box:
                spam = scan(store, mailbox=box, mode=kw.get("mode", "incremental"), status=kw.get("status"))
        except Exception as exc:  # noqa: BLE001 - the inbox is read whatever the spam folder does
            error = f"{type(exc).__name__}: {str(exc)[:120]}"
    res = scan(store, mailbox=mailbox, **kw)
    if mailbox == "INBOX" and hasattr(store, "db"):
        from .filler.run import settle_unconfirmed
        res["confirmed_applications"] = settle_unconfirmed(store)
    res["spam"], res["spam_error"] = spam, error
    return res


def scan_urgent(store, status=None) -> dict:
    """What cannot wait for a bot run to end: new assessment invites, interviews, offers and requests, filed and
    nothing else. A run lasts hours and no scan ran beside it."""
    ensure_schema(store)
    boxes = ["INBOX"]
    try:
        spam = spam_folder()
        if spam:
            boxes.append(spam)
    except Exception:  # noqa: BLE001 - the inbox is read whatever the spam folder does
        pass
    out = {"seen": 0, "filed": 0}
    for box in boxes:
        row = store.db.execute("SELECT last_uid FROM mail_checkpoint WHERE mailbox=?", (box,)).fetchone()
        if not row:
            continue                             # never scanned in full: that scan goes first
        key = f"mail_urgent_uid:{box}"
        since = max(row["last_uid"] or 0, int(store.get_meta(key) or 0))
        uids = search_uids(box, None, since, status)
        if not uids:
            continue
        addr, pw = credentials()
        pool = _ConnPool(addr, pw, box, 1)
        try:
            messages, _stop_before = fetch_by_uids(pool, uids[:PAGE_SIZE], box, status=status)
        finally:
            pool.close()
        top = since
        for msg in messages:
            verdict = rule_classify(msg)
            if verdict["kind"] in ACTION_KINDS:
                if archive(store, msg, verdict):
                    out["filed"] += 1
                store.db.commit()
            top = max(top, msg.uid)
        out["seen"] += len(messages)
        if top > since:
            store.set_meta(key, top)
    return out


# Mail that should not wait for the Mail tab to be opened. Assessments have their own notices (assessments.py).
NOTICE_TITLES = {KIND_INTERVIEW: "Interview", KIND_OFFER: "Job offer", KIND_FOLLOWUP: "To do"}
NOTICE_DAYS = 7


def send_notices(store, now: int | None = None, send=None) -> list[dict]:
    """One desktop notice for each interview, offer or follow-up email of the last NOTICE_DAYS not yet announced."""
    ensure_schema(store)
    now = now or int(time.time())
    if send is None:
        from . import notify
        send = notify.toast
    marks = ",".join("?" * len(NOTICE_TITLES))
    rows = store.db.execute(
        f"SELECT id, kind, mailbox, from_addr, subject, company_guess FROM email_events WHERE kind IN ({marks}) "
        "AND notified_at IS NULL AND received_at >= ? ORDER BY received_at",
        (*NOTICE_TITLES, now - NOTICE_DAYS * 86400)).fetchall()
    out = []
    for r in rows:
        where = "" if (r["mailbox"] or "INBOX") == "INBOX" else " (in your spam folder)"
        title = f"{NOTICE_TITLES[r['kind']]}: {r['company_guess'] or r['from_addr']}"
        body = f"{r['subject']}{where}"
        try:
            shown = bool(send(title, body))
        except Exception:  # noqa: BLE001 - a notice must never break a mail poll
            shown = False
        store.db.execute("UPDATE email_events SET notified_at=? WHERE id=?", (now, r["id"]))
        out.append({"id": r["id"], "title": title, "body": body, "shown": shown})
    if out:
        store.db.commit()
    return out


ALERT_BACKFILL_META = "linkedin_alerts_backfilled"


def _empty_alert_stats() -> dict:
    return {"emails": 0, "cards": 0, "new": 0, "refreshed": 0,
            "skipped_aggregators": 0, "too_old": 0}


def _add_alert_stats(into: dict, more: dict) -> None:
    for k in into:
        into[k] += int(more.get(k) or 0)


def backfill_alerts(store, days: int | None = None, mailbox: str = "INBOX",
                    status=None) -> dict:
    """Re-read archived LinkedIn alert emails from the last `days` days in
    full and ingest their job cards. Read-only: FETCH by UID, nothing is
    moved, flagged or deleted. Safe to repeat - postings dedupe on the
    LinkedIn job id."""
    from .collectors import linkedin_alerts
    days = int(days or linkedin_alerts.settings().get("max_age_days")
               or linkedin_alerts.DEFAULT_MAX_AGE_DAYS)
    ensure_schema(store)
    since = int(time.time()) - days * 86400
    rows = store.db.execute(
        "SELECT uid, from_addr FROM email_events WHERE mailbox=? AND "
        "received_at >= ? AND from_addr LIKE '%@linkedin.com'",
        (mailbox, since)).fetchall()
    uids = sorted({r["uid"] for r in rows
                   if r["uid"] and linkedin_alerts.is_alert_sender(r["from_addr"])})
    stats = _empty_alert_stats()
    if not uids:
        return stats
    creds = credentials()
    if not creds:
        return stats
    if status:
        status(f"  re-reading {len(uids)} alert email(s) from the last {days} days")
    emails = []
    pool = _ConnPool(creds[0], creds[1], mailbox, 1)
    try:
        for i in range(0, len(uids), FETCH_BATCH_SIZE):
            for uid, raw in _fetch_chunk(pool, uids[i:i + FETCH_BATCH_SIZE]) or []:
                msg = _parse_rfc822(uid, mailbox, raw)
                if msg.alert_text:
                    emails.append((msg.received_at, msg.alert_text))
    finally:
        pool.close()
    _add_alert_stats(stats, linkedin_alerts.ingest(store, emails))
    return stats


def unfinished_reminders(db, days: int = 30, now: float | None = None) -> list[dict]:
    """The sites' reminders to finish an application (UNFINISHED_SUBJECT), each tied to the posting the bot tried
    there, with a verdict. A reminder is matched to a posting the bot attempted at an employer its sender or subject
    names (by a distinctive word of the name) whose title words the subject carries; a subject that names no posting
    goes to that employer's latest attempt before it."""
    import time as _t
    from . import focus, score as _score
    since = (now or _t.time()) - days * 86400
    mails = [r for r in db.execute("SELECT received_at, from_addr, subject FROM email_events WHERE received_at >= ?",
                                   (int(since),)).fetchall() if UNFINISHED_SUBJECT.search(r[2] or "")]
    tried = db.execute("SELECT DISTINCT j.id, j.company, j.title, j.status FROM fill_runs f JOIN jobs j ON j.id = f.job_id"
                       ).fetchall()
    generic = {"the", "inc", "llc", "corp", "corporation", "company", "group", "global", "technology", "technologies",
               "systems", "solutions", "services", "aerospace", "careers", "national", "american", "united", "international",
               "financial", "bank", "health", "energy", "labs", "laboratory", "university"}

    def word(company: str) -> str:
        ws = [w for w in re.findall(r"[a-z0-9]{3,}", (company or "").lower()) if w not in generic]
        return ws[0] if ws else re.sub(r"[^a-z0-9]", "", (company or "").lower())

    def title_words(t: str) -> list[str]:
        return [w for w in re.findall(r"[a-z0-9+#]{3,}", (t or "").lower()) if w not in ("and", "the", "for", "with")]

    by_job: dict = {}
    for at, frm, subj in mails:
        text, low_from = (subj or "").lower(), re.sub(r"[^a-z0-9]", "", (frm or "").lower())
        named = [t for t in tried if word(t[1]) and len(word(t[1])) >= 3
                 and (word(t[1]) in low_from or re.search(r"(?<![a-z])" + re.escape(word(t[1])), text))]
        scored = []
        for t in named:
            tw = title_words(t[2])
            got = sum(1 for w in tw if re.search(r"(?<![a-z0-9])" + re.escape(w) + r"(?![a-z0-9])", text))
            if tw and (got >= 4 or got / len(tw) >= 0.6):
                scored.append((got, t))
        hit = [max(scored, key=lambda x: x[0])[1]] if scored else []
        names_a_posting = re.search(r"\b(for|the)\b .{0,8}\w+ \w+ \w+|\s[-–]\s\w+ \w+", subj or "", re.I)
        if not hit and named and not names_a_posting:
            prior = [(db.execute("SELECT MAX(at) FROM fill_runs WHERE job_id=? AND at <= ?", (t[0], at)).fetchone()[0] or 0, t)
                     for t in named]
            prior = [p for p in prior if p[0] and at - p[0] < 14 * 86400]
            hit = [max(prior)[1]] if prior else []
        for t in hit[:1]:
            by_job.setdefault(t, []).append(at)
    bar, skip = focus.bot_min_score(), focus.bot_skip_families()
    out = []
    for (jid, company, title, status), times in by_job.items():
        runs = db.execute("SELECT at, outcome FROM fill_runs WHERE job_id=? ORDER BY at", (jid,)).fetchall()
        q = db.execute("SELECT state, tries FROM apply_queue WHERE job_id=?", (jid,)).fetchone()
        j = db.execute("SELECT score, us, gone_at FROM jobs WHERE id=?", (jid,)).fetchone() or (0, 1, None)
        sent = [a for a, o in runs if o in ("submitted", "unconfirmed")]
        if not sent and q and q[0] == "submitted":
            sent = [runs[-1][0]] if runs else []
        first = min(times)
        if not sent:
            why = (f"marked {status}" if (status or "new") in ("applied", "closed") else
                   "closed by a check" if j[2] else "not a U.S. posting" if j[1] != 1 else
                   "its tries are used up" if q and q[0] == "failed" and (q[1] or 0) >= 3 else
                   f"its {_score.role_family(title or '')} role family is skipped" if _score.role_family(title or "") in skip
                   else f"its score {j[0] or 0:.2f} is under the bot's {bar}" if (j[0] or 0) < bar else "")
            verdict = f"not in the bot's pool ({why})" if why else "the bot will return"
        elif first < min(sent):
            failed = sum(1 for a, o in runs if a < min(sent) and o not in ("submitted", "unconfirmed"))
            verdict = f"drafts from earlier attempts ({failed} failed before the one that went in)"
        else:
            verdict = "check it: a reminder came only after an attempt the bot recorded as sent"
        out.append({"job_id": jid, "company": company, "title": title, "reminders": len(times), "first": first,
                    "verdict": verdict})
    return sorted(out, key=lambda r: (not r["verdict"].startswith("check"), r["company"] or ""))
