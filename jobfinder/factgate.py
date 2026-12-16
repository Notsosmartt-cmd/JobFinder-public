"""The fact gate: a second reading of every answer, made just before Submit.

Why: the bank gives a question a topic by its words and sends the topic's fact. When the topic or the option is
wrong, a true fact is sent with a false meaning ("No - I would need sponsorship", "Former Employee", "I do not have
a current clearance, but have held one in the past"), and nothing compared what was about to be sent with the facts."""
from __future__ import annotations

import re

# ---------------------------------------------------------------------------------------------------------------------
# small readers

_QUOTES = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"', "–": "-", "—": "-", " ": " "})
_NEGATION = re.compile(r"\b(no|not|never|without|neither|nor|none|non)\b|n't", re.I)
_CLAUSE_SPLIT = re.compile(r"\s+-\s+|[,;:.()!?]")
_YES = re.compile(r"^\W*(yes|yeah|yep|true|y)\b", re.I)
_NO = re.compile(r"^\W*(no|false|n)\b(?![/.]\s*a\b)", re.I)          # "No", never "N/A" or "n.a."
_NOTHING = re.compile(r"^\W*(none|n/?a|n\.a\.?|not applicable|nil|-+)?\W*$", re.I)


def _text(value) -> str:
    """An answer as plain lower-case text: True / False are Yes / No, a list is its items joined."""
    if value is True:
        return "yes"
    if value is False:
        return "no"
    if isinstance(value, (list, tuple, set)):
        return " | ".join(_text(v) for v in value)
    s = str(value if value is not None else "").translate(_QUOTES)
    if s.startswith("[") and s.endswith("]"):                       # a stored list: "['a', 'b']"
        s = " | ".join(p.strip(" '\"") for p in s[1:-1].split("', '"))
    return " ".join(s.split()).lower()


def yes_no(value) -> bool | None:
    """True for a Yes-like answer, False for a No-like one, None when the answer is neither."""
    a = _text(value)
    if _YES.match(a):
        return True
    if _NO.match(a):
        return False
    return None


def _claims(answer: str, pattern: re.Pattern) -> bool:
    """Whether `answer` states what `pattern` says, in a clause of its own that carries no negation: "No - I would
    need sponsorship" states it, "No, I do not need sponsorship" does not."""
    for clause in _CLAUSE_SPLIT.split(answer):
        m = pattern.search(clause)
        if m and not _NEGATION.search(clause[:m.start()]) and not _NEGATION.search(m.group(0)):
            return True
    return False


def _fact(profile: dict, section: str, key: str):
    return ((profile or {}).get(section) or {}).get(key)


def _worked_there(profile: dict, company: str) -> bool:
    c = " ".join(str(company or "").lower().split())
    listed = _fact(profile, "history", "worked_at")
    if not c or not isinstance(listed, list):
        return True                 # no employer known, or no list on file: the employment checks say nothing
    for name in listed:
        n = " ".join(str(name).lower().split())
        if n and (n in c or c in n):
            return True
    return False


def _interned(profile: dict) -> bool:
    return any(re.search(r"\bintern", str((e or {}).get("title") or ""), re.I)
               for e in _fact(profile, "history", "employment") or [])


def _full_time_years(profile: dict) -> float | None:
    """Years of work that is not an internship, a co-op or a student role; None when the history is not on file."""
    jobs = _fact(profile, "history", "employment")
    if not isinstance(jobs, list):
        return None
    real = [e for e in jobs if not re.search(r"\bintern|co-?op\b|\bstudent\b|\bundergraduate\b|\bresearch assistant\b|"
                                             r"\bteaching assistant\b", str((e or {}).get("title") or ""), re.I)]
    if real:
        return None                                   # a real job is on file: this module does not count its years
    return 0.0


# ---------------------------------------------------------------------------------------------------------------------
# what an answer's own words claim

_NEEDS_SPONSOR = re.compile(r"\b(need|needs|require|requires|requiring|seek|seeking)\b[^|]{0,30}\bsponsor", re.I)
_PERMIT_HOLDER = re.compile(r"\b(opt(?!\s*-?\s*(?:in|out|ing|ed)\b)|cpt|h-?1b|f-?1|j-?1|ead|stem extension|work permit|work visa|student visa|"
                            r"employment authori[sz]ation document)\b", re.I)
_OWN_STATUS = re.compile(r"\bcitizen|\bnational\b|\bpermanent resident|\bgreen card|\bany employer\b|\bunrestricted", re.I)
_NOT_CITIZEN = re.compile(r"\b(am|i'm) not an? (u\.?s\.?|united states|american) (citizen|person)|\bnon-?citizen\b(?! national)|"
                          r"\bforeign (national|person)\b|\bnot an? u\.?s\.? person", re.I)
_NOT_AUTHORIZED = re.compile(r"\b(am|i'm) not (legally |currently |lawfully )?(authori[sz]ed|eligible|permitted) to work", re.I)
_WORKS_HERE = re.compile(r"^\W*(i am an? |i was an? |yes\W+)?(current|former|previous|past|prior)\b[^|]{0,40}"
                         r"\b(employee|contractor|intern|worker|temp|vendor|consultant)", re.I)
_HELD_CLEARANCE = re.compile(r"\b(have|had|has) held (one|a clearance|an? \w+ clearance)|\bheld (one|a clearance) in the past|"
                             r"\bpreviously (held|cleared)|\bformerly cleared|\b(inactive|expired|lapsed) clearance", re.I)
_HOLDS_CLEARANCE = re.compile(r"^\W*(us\W+|u\.s\.\W+)?(active |current |interim )?(top secret|secret|ts/sci|ts sci|confidential|"
                              r"public trust|q clearance|l clearance)\b", re.I)
_OTHER_BACHELOR = re.compile(r"\bbachelor(?:'s)? (?:of|in) (music|arts|fine arts|business|business administration|laws?|"
                             r"education|nursing|architecture|commerce|social work|theology|divinity)\b", re.I)
_DEGREE_LEVEL = re.compile(r"\b(associate|bachelor|master|doctor|ph\.?d|mba|juris)", re.I)

# ---------------------------------------------------------------------------------------------------------------------
# what a plain Yes or No claims, for question shapes whose meaning is certain

_ABROAD = re.compile(r"\b(canada|canadian|united kingdom|\buk\b|britain|ireland|europe|european|germany|france|netherlands|"
                     r"india|singapore|australia|japan|mexico|poland|israel|switzerland|hong kong|china|brazil|spain|italy)\b", re.I)
_EMBARGOED = re.compile(r"\b(cuba|iran|north korea|syria|sudan|crimea|russia|belarus|venezuela|china|burma|myanmar|"
                        r"embargo|sanction)", re.I)
_OTHER_COUNTRY = re.compile(r"\b(another|other|second|dual|additional|any other|more than one|besides|in addition)\b[^.?]{0,40}"
                            r"\b(country|countries|citizenship|nationalit)", re.I)

_Q_WITHOUT_SPONSOR = re.compile(r"\bwithout\b[^.?|]{0,60}\bsponsor\w*", re.I)
_Q_NEEDS_SPONSOR = re.compile(r"\b(will|would|do|does|did|shall|may|might)\b[^.?|]{0,30}\byou\b[^.?|]{0,60}"
                              r"\b(require|need|seek)\b[^.?|]{0,80}\bsponsor", re.I)
_Q_AUTHORIZED = re.compile(r"\bare you\b[^.?|]{0,40}\b(authori[sz]ed|eligible|permitted|entitled|allowed)\b[^.?|]{0,25}\bto work\b"
                           r"[^.?|]{0,60}\b(united states|u\.?s\.?a?\b|this country|the country)", re.I)
_Q_US_LIST = re.compile(r"\bare you (one|any|either) of the following\b", re.I)
_Q_US_STATUS = re.compile(r"\b(citizen|national)s? (or (a )?national )?of the (united states|u\.?s\.?)|\bu\.?s\.? citizen|"
                          r"\bunited states citizen", re.I)
_Q_US_DIRECT = re.compile(r"\bare you (currently )?an? (u\.?s\.?|united states|american) (citizen|person)\b", re.I)
_Q_ADULT = re.compile(r"\bare you\b[^.?|]{0,20}\b(at least|over|above|older than)\b[^.?|]{0,25}\b(18|eighteen)\b|"
                      r"\bare you\b[^.?|]{0,10}\b(18|eighteen)\b[^.?|]{0,25}\bor (older|over|above)", re.I)
_Q_MINOR = re.compile(r"\bare you\b[^.?|]{0,15}\b(under|younger than|below)\b[^.?|]{0,20}\b(18|eighteen)\b", re.I)
_Q_CONVICTED = re.compile(r"\bhave you (ever )?been (convicted|found guilty)\b|\bhave you (ever )?ple(a|d|aded) guilty\b", re.I)
_Q_HAS_CLEARANCE = re.compile(r"\bdo you (currently |presently )?(have|hold|possess|maintain)\b[^.?|]{0,25}"
                              r"\b(security )?clearance\b", re.I)
_Q_EVER_CLEARED = re.compile(r"\bhave you (ever |previously )(held|had|been granted|been processed)\b[^.?|]{0,50}\bclearance", re.I)
_Q_WORKED_HERE = re.compile(r"\b(have you (ever |previously |at any time )?(worked|been employed|been an employee|been a contractor)|"
                            r"are you (currently |presently )?(a |an )?(current |former |previous |past )+"
                            r"(or (current|former|previous|past) )?[^.?|]{0,25}(employee|contractor|intern)|"
                            r"are you (currently|presently) (employed|an employee|a contractor|working))\b"
                            r"[^.?|]{0,60}\b(by|at|for|of|with)\b", re.I)
_Q_INTERNED = re.compile(r"\b(previous|prior|any|past)\b[^.?|]{0,25}\bexperience\b[^.?|]{0,25}\b(as an? )?(intern\b|internship)|"
                         r"\bhave you (ever |previously )?(had|done|completed|held|worked)\b[^.?|]{0,20}\b(an internship|as an intern)"
                         r"(?![^.?|]{0,25}\b(at|with|by|for|here)\b)", re.I)
_Q_ENROLLED_AT = re.compile(r"\benrolled\b[^.?|]{0,30}\b(?:at|in)\s+(?:the\s+)?((?:University|College|Institute) of [A-Z][\w&'.-]+"
                            r"(?: [A-Z][\w&'.-]+)?|[A-Z][\w&'.-]+(?: [A-Z][\w&'.-]+)? (?:University|College|Institute))")
_Q_YEARS = re.compile(r"\b(how many|number of|total)\b[^.?|]{0,15}\byears\b|^\W*years of\b", re.I)
_Q_FULL_TIME_WORK = re.compile(r"\bfull[- ]time\b[^.?|]{0,30}\b(industry|professional|work|post)|\bpost[- ]?graduat\w+\b|"
                               r"\b(after|since) (receiving|completing|earning|finishing) your\b[^.?|]{0,30}\bdegree|"
                               r"\b(do not|don't|not|without) (include|including|count|counting)\b[^.?|]{0,40}\bintern|"
                               r"\bexclud\w+\b[^.?|]{0,30}\bintern|\bmanag(ed|ing) (a |an? \w+ )?(team|people|direct reports)", re.I)
_Q_RECENT_EMPLOYER = re.compile(r"\bmost recent (or current )?(employer|company|job|place of (work|employment))\b|"
                                r"\bwhere have you (most recently|last) worked\b|\blast employer\b", re.I)
_Q_HIGH_SCHOOL = re.compile(r"\b(what|which|name of( the| your)?)\b[^.?|]{0,20}\bhigh school\b|\bhigh school (name|attended)\b", re.I)
_Q_GRADUATION = re.compile(r"\bwhen (do|will|did) you (expect to )?graduate\b|\b(expected|anticipated|planned) (date of )?graduation\b|"
                           r"\bgraduation (date|year|month)\b", re.I)
_MONTHS = {m: i + 1 for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"))}
_Q_HIGHEST_DONE = re.compile(r"\bhighest\b[^.?|]{0,40}\b(completed|attained|earned|obtained|achieved)\b", re.I)
_Q_DATE_PART = re.compile(r"^\W*(day|month|year|dd|mm|yyyy|yy)\W*$", re.I)


def _first_number(answer: str) -> float | None:
    m = re.search(r"(?<![\w.])(\d+(?:\.\d+)?)", answer)
    return float(m.group(1)) if m else None


def contradiction(label, value, profile: dict, company: str = "") -> str:
    q = " ".join(str(label or "").translate(_QUOTES).split())
    a = _text(value)
    if not q or not a:
        return ""
    yn = yes_no(value)
    citizen = _fact(profile, "work_eligibility", "us_citizen")
    authorized = _fact(profile, "work_eligibility", "authorized_us")
    sponsor = _fact(profile, "work_eligibility", "needs_sponsorship")
    adult = _fact(profile, "work_eligibility", "age_18_plus")
    active = _fact(profile, "work_eligibility", "clearance_active")
    ever = _fact(profile, "history", "clearance_ever_held")
    record = _fact(profile, "history", "criminal_record")

    # ---- the answer's own words
    if sponsor is False and _claims(a, _NEEDS_SPONSOR):
        return "the answer says you need sponsorship; the bank says you do not"
    if citizen is True and yn is not True and _PERMIT_HOLDER.search(a) and not _OWN_STATUS.search(a) \
            and _claims(a, _PERMIT_HOLDER) and not re.search(r"sponsor", a):
        return "the answer is the one for a work-permit holder; the bank says you are a U.S. citizen"
    if citizen is True and _NOT_CITIZEN.search(a):
        return "the answer says you are not a U.S. citizen; the bank says you are"
    if authorized is True and _NOT_AUTHORIZED.search(a):
        return "the answer says you may not work in the U.S.; the bank says you may"
    if ever is False and _claims(a, _HELD_CLEARANCE):
        return "the answer says you held a clearance before; the bank says you never did"
    if active is False and ever is False and _HOLDS_CLEARANCE.search(a) and re.search(r"clearance", q, re.I) \
            and not re.search(r"\b(obtain|eligible|willing|able to get|require[sd]?|level (is )?required)\b", q, re.I):
        return "the answer names a clearance you hold; the bank says you hold none"
    if not _worked_there(profile, company) and _WORKS_HERE.search(a) and _claims(a, _WORKS_HERE) \
            and re.search(r"employ|worked|contractor|work (for|at|with)", q, re.I):
        return f"the answer says you work or worked for {company}; the bank says you never did"
    degree = str(_fact(profile, "education", "degree") or "")
    m = _OTHER_BACHELOR.search(a)
    if m and re.search(r"bachelor of science|\bb\.?s\.?\b", degree, re.I) and not re.search(r"science", a):
        return f"the answer names a bachelor's in {m.group(1)}; the bank says {degree}"

    # ---- a short answer to a question whose meaning is certain
    if _Q_DATE_PART.match(q):
        if not re.fullmatch(r"\d{1,4}|[a-z]{3,9}", a):
            return "a day, month or year box holds something else"
        return ""
    if _Q_RECENT_EMPLOYER.search(q) and _NOTHING.match(a) and (_fact(profile, "history", "employment") or []) \
            and not re.search(r"^\W*if\b|\bif (you are )?(currently )?(studying|a student)|first job\b", q, re.I):
        return "the answer says you have no recent employer; history.employment lists one"
    if _Q_HIGH_SCHOOL.search(q) and _NOTHING.match(a) and _fact(profile, "education", "high_school"):
        return "the answer says there is no high school; the bank names one"
    grad = re.match(r"(\d{4})-(\d{1,2})", str(_fact(profile, "education", "graduation") or ""))
    if grad and _Q_GRADUATION.search(q) and not re.search(r"high school|secondary", q, re.I):
        years = set(re.findall(r"\b(20\d\d)\b", a))
        months = [_MONTHS[m] for m in re.findall(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b", a)]
        if len(years) == 1 and grad.group(1) not in years:
            return f"the answer gives another graduation year; the bank says {grad.group(0)}"
        if len(years) == 1 and len(months) == 2 and not min(months) <= int(grad.group(2)) <= max(months):
            return f"the answer's months leave out your graduation; the bank says {grad.group(0)}"
    if _Q_HIGHEST_DONE.search(q) and _DEGREE_LEVEL.search(a) and yn is None \
            and not re.search(r"\bworking toward|\bpursuing\b|\bexpected\b|\banticipated\b|\bor will\b", q, re.I):
        done = str(_fact(profile, "education", "highest_completed") or "")
        if done and not _DEGREE_LEVEL.search(done) and not re.search(r"some college|no degree|in progress|pursuing|"
                                                                     r"high school|credits", a):
            return f"the answer names a finished degree; the bank's highest finished schooling is {done}"
    if _Q_YEARS.search(q) and _Q_FULL_TIME_WORK.search(q) and _full_time_years(profile) == 0.0:
        n = _first_number(a)
        if n is not None and n >= 1 and not re.search(r"\b(less|fewer|under|up to|below) ", a) \
                and not re.match(r"^\W*0\b", a):
            return "the answer gives years of full-time work; history.employment holds internships only"
    if yn is None:
        return ""

    # work status: the readings must not disagree with one another before any of them is used
    without = bool(_Q_WITHOUT_SPONSOR.search(q))
    needs = bool(_Q_NEEDS_SPONSOR.search(_Q_WITHOUT_SPONSOR.sub(" ", q)))
    asks_auth = bool(_Q_AUTHORIZED.search(q)) and not re.search(r"\bnot (currently |legally )?(authori[sz]ed|eligible)", q, re.I)
    abroad = bool(_ABROAD.search(q))
    if not abroad and sponsor is False and authorized is True:
        if needs and not without and not asks_auth and yn is True:
            return "Yes to needing sponsorship; the bank says you need none"
        if (without or asks_auth) and not needs and yn is False:
            return "No to being free to work in the U.S.; the bank says you are authorized and need no sponsorship"
    if citizen is True and not _EMBARGOED.search(q) and not _OTHER_COUNTRY.search(q) and yn is False \
            and not re.search(r"\b(require|need)\b[^.?|]{0,40}\blicen[sc]e", q, re.I):
        if _Q_US_DIRECT.search(q) or (_Q_US_LIST.search(q) and _Q_US_STATUS.search(q)):
            return "No to a question that lists U.S. citizens; the bank says you are one"
    if adult is True and not re.search(r"\bif (you are )?under\b", q, re.I):
        if _Q_ADULT.search(q) and yn is False:
            return "No to being 18 or older; the bank says you are"
        if _Q_MINOR.search(q) and yn is True:
            return "Yes to being under 18; the bank says you are an adult"
    if record is False and _Q_CONVICTED.search(q) and yn is True:
        return "Yes to a conviction; the bank says there is none"
    if re.search(r"clearance", q, re.I):
        if active is False and _Q_HAS_CLEARANCE.search(q) and yn is True \
                and not re.search(r"\b(obtain|eligib\w*|willing|able to)\b", q, re.I):
            return "Yes to holding a clearance; the bank says you hold none"
        if ever is False and _Q_EVER_CLEARED.search(q) and yn is True:
            return "Yes to having held or been processed for a clearance; the bank says you never held one"
    if not _worked_there(profile, company) and yn is True and _Q_WORKED_HERE.search(q) \
            and _names(q, company):
        return f"Yes to working or having worked for {company}; the bank says you never did"
    if _interned(profile) and yn is False and _Q_INTERNED.search(q) and not _names(q, company):
        return "No to having been an intern; history.employment lists internships"
    school = " ".join(str(_fact(profile, "education", "school") or "").lower().split())
    m = _Q_ENROLLED_AT.search(q)
    if m and school and yn is True:
        named = " ".join(m.group(1).lower().split())
        if named not in school and school not in named:
            return f"Yes to being enrolled at {m.group(1)}; the bank says {_fact(profile, 'education', 'school')}"
    return ""


def _names(question: str, company: str) -> bool:
    """Whether the question is about the employer applied to: it names it, or says "us", "our company", "this company"."""
    if re.search(r"\b(with|at|for|by) (us|our (company|firm|organi[sz]ation)|this (company|firm|organi[sz]ation|employer))\b",
                 question, re.I):
        return True
    words = [w for w in re.findall(r"[A-Za-z0-9&]+", str(company or "")) if len(w) > 2
             and w.lower() not in ("the", "inc", "llc", "ltd", "corp", "corporation", "company", "group", "and")]
    return any(re.search(rf"\b{re.escape(w)}\b", question, re.I) for w in words if len(w) > 3 or w.isupper())


# The questions whose answer must also be showing in the form when Submit is pressed: the facts an employer screens on.
FACT_QUESTION = re.compile(r"\bcitizen|\bsponsor|\bauthori[sz]ed to work\b|\bwork authori[sz]ation\b|\blegally (able|eligible|permitted)"
                           r"\b|\bsecurity clearance\b|\bexport (control|licen[sc])|\b(18|eighteen) years\b|\bconvicted\b", re.I)


def review(plan: list[dict], profile: dict, company: str = "") -> list[dict]:
    """The entries of a filled plan that must not be sent, each as {"label", "value", "why", "kind"}: an answer that
    contradicts the bank ("contradicts"), and an answer to one of the screening questions that the form no longer
    shows at Submit ("not_holding", from run._held_at_submit's res["held"]). The latest entry for a question counts."""
    out, seen = [], set()
    for p in reversed(plan or []):
        res, q = p.get("res") or {}, p.get("q") or {}
        label = " ".join(str(q.get("label") or "").split())
        if not label or label.lower() in seen:
            continue
        seen.add(label.lower())
        action = res.get("action")
        value = res.get("value")
        if action not in ("fill", "choose", "kept") or value in (None, "", []):
            continue
        why = contradiction(label, value, profile, company)
        if why:
            out.append({"label": label, "value": _text(value)[:120], "why": why, "kind": "contradicts"})
        elif action != "kept" and res.get("held") is False and FACT_QUESTION.search(label):
            # The read-back calls "United States of America (USA)" lost when "United States" was planned. So what the
            # form shows is read as an answer in its own right: empty, or saying what the facts deny, holds the
            # posting; other wording passes.
            shows = res.get("shows")
            if shows in (None, "", []):
                out.append({"label": label, "value": "(empty)", "kind": "not_holding",
                            "why": f"the form shows no answer at Submit; \"{_text(value)[:40]}\" was planned"})
            elif (why := contradiction(label, shows, profile, company)):
                out.append({"label": label, "value": _text(shows)[:120], "kind": "not_holding",
                            "why": "the form shows this instead of the planned answer: " + why})
    out.reverse()
    return out


def message(found: list[dict]) -> str:
    """The reason recorded for a posting the gate held back. It starts with the question, so two postings stopped by
    one question on one site read as the same failure and two different questions do not."""
    f = found[0]
    more = f" (and {len(found) - 1} more)" if len(found) > 1 else ""
    return (f"Answer check: \"{f['label'][:70]}\" would have been answered \"{f['value'][:60]}\": {f['why']}{more}. "
            "Nothing was sent.")
