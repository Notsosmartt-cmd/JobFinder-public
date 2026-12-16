"""Scoring and variant routing.

score = freshness * tier_weight * title_match * knockout_penalty

Phase 1 implements all four factors."""
from __future__ import annotations

import json
import html
import re
import time

from . import settings
from .normalize import NON_US_HINT, TRUNCATED_LOCATIONS, US_HINT, _named_places_are_us, clean_text

# Effort allocation from the resume evaluation doc, used directly as weights.
TIER_WEIGHT = {
    "A": 0.30,   # security engineering at Big Tech / big finance
    "X": 0.30,   # crypto & blockchain security
    "B": 0.25,   # AI infrastructure & inference
    "C": 0.20,   # Big Tech generalist SWE
    "D": 0.15,   # cloud & data center
    # Quant & trading. Was 0.10, which capped a posting at 0.33 even in its first 24 hours - under the 0.55 apply bar
    # - so a day-old "Graduate Software Engineer" at Optiver or IMC could never reach Apply today, while the same req
    # also carried by a GitHub new-grad list (tier C, 0.20) scored 0.67.
    "E": 0.20,
    "F": 0.05,   # cleared / government floor
    "G": 0.12,   # consulting & professional services
    "H": 0.10,   # supply chain, logistics & industrial tech
    "S": 0.22,   # startups (venture-backed, emerging)
}

# Data center, server, cloud and systems-administration titles. Before this, "Cloud Engineer", "Systems
# Administrator", "Server Technician" and "NOC Technician" were not technical titles at all, "Cloud Support Engineer"
# was zeroed as customer support, and data center critical-facilities roles were zeroed as office facilities. A bare
# "server" is a restaurant job, so the word only counts beside a technical noun.
INFRA_TITLE = re.compile(
    r"\b(data ?cent(er|re)s?|datacenter|"
    r"server (technician|engineer\w*|administrat\w*|operations|hardware|support)|"
    r"hardware (technician|operations|systems)|"
    r"systems? administrat\w*|sys ?admin|linux (admin\w*|engineer\w*|systems)|"
    r"cloud (engineer\w*|developer|operations|ops|infrastructure|architect|associate|"
    r"consultant|administrat\w*|technician|specialist|analyst|support)|"
    r"(it|network|systems?) infrastructure|"
    r"infrastructure (engineer\w*|analyst|specialist|technician|operations|associate)|"
    r"site reliability|\bsre\b|devops|platform engineer|production engineer|"
    r"network (engineer\w*|administrat\w*|technician|operations)|\bnoc\b|"
    r"database administrat\w*|dba|virtuali[sz]ation (engineer\w*|administrat\w*|specialist)|"
    r"(?:it|information technology) (?:specialist|operations(?: engineer\w*)?|"
    r"systems? (?:engineer\w*|administrat\w*|specialist))|"
    r"critical (facilities|environment))\b", re.I)

# Building trades and non-software disciplines that work *at* data centers.
DC_TRADES = re.compile(
    r"\b(mechanical|structural|civil|hvac|electricians?|plumb\w*|pipefitter|millwright|welder|"
    r"carpenter|construction|superintendent|foreman|estimator|mep|chiller|"
    r"fire (protection|alarm)|real estate|site selection|land acquisition|architectural|"
    r"project controls)\b", re.I)
DATA_CENTER_WORD = re.compile(
    r"\b(data ?cent(er|re)s?|datacenter|critical (facilities|environment))\b", re.I)

# Which resume master to send. Order matters - first match wins.
VARIANT_PATTERNS = [
    ("SEC", re.compile(
        r"\b(security|appsec|infosec|cyber\w*|detection|threat|vulnerab\w*|"
        r"penetration|pentest|red team|blue team|purple team|offensive|"
        r"devsecops|sec ?ops|exploit\w*|"
        r"cryptograph|crypto engineer|blockchain security|smart contract|"
        r"security audit\w*|(security|smart contract|code|it) auditor|"
        r"trust and safety|product security|firewall|zero[- ]trust|"
        r"(fraud|cyber|threat|security) investigat\w*|threat intel\w*|"
        r"(cyber|security) intelligence|incident response|"
        r"(digital|computer|cyber|network) forensic\w*|forensic (analyst|investigator|engineer)|"
        r"soc analyst|malware|reverse engineer|"
        r"security research\w*|security consultant|security analyst|"
        r"identity and access|iam engineer|grc engineer)\b", re.I)),
    ("AII", re.compile(
        r"\b(inference|gpu|cuda|machine learning|ml systems|ml infra|ml platform|"
        r"deep learning|model (performance|optimization|serving)|quantization|"
        r"ai infra|accelerat|performance engineer|hpc|kernel)\b", re.I)),
    ("SRE", re.compile(
        r"\b(site reliability|sre|infrastructure engineer|systems? engineer|"
        r"cloud support|data ?cent(er|re)|network engineer|platform engineer|"
        r"devops|linux|systems development|production engineer)\b|" + INFRA_TITLE.pattern, re.I)),
    ("SWE", re.compile(
        r"\b(software (engineer|developer)|software (development|dev) engineer|"
        r"swe|sde|sdet|full[- ]?stack|backend|back-end|"
        r"frontend|front-end|developer|programmer|quantitative developer|"
        r"sw (?:engineer|developer)|founding (?:software |product |full[- ]?stack |back-?end |front-?end |ai |ml )?engineer|"
        r"growth engineer|software (?:development|interns?|internship|co-?ops?|apprentice\w*)|"
        r"application development (?:interns?|internship|analyst|program\w*|co-?ops?))\b", re.I)),
]

# Titles that are worth surfacing regardless of family.
# The level marker must be attached to a role noun: a bare "1" also matches
# "Customer Support Engineer (Tier 1)", which is not an entry-level SWE req.
EARLY_CAREER = re.compile(
    r"\b(new ?grad(uate)?s?|university|campus|college|early[- ]careers?|"
    r"early[- ]in[- ]career|entry[- ]level|"
    r"students?|interns?|internships?|apprentice(ship)?s?|rotational|trainees?|"
    r"junior|jr|recent[- ]grad(uate)?s?|"
    r"(engineer\w*|developer|scientist|analyst|researcher|programmer)\s*(-\s*)?grad(uate)?"
    r"(?!\s+(student|research|teaching|intern|assistant))|"
    r"20\d\d\s+[a-z&]+\s+program(me)?|"
    r"(?<!continuity of operations \()"
    r"co-?ops?(?!\)?\s+(?:officer|planner|plan|planning|coordinator|specialist|manager))"
    r"(?!.*\bcontinuity\b)|"
    r"(early|emerging|future|next[- ]gen(eration)?) talent|"
    r"graduate (software|systems?|hardware|fpga|cyber\w*|security|network|data|"
    r"cloud|ml|ai|machine learning|quantitative|firmware|embedded|test|"
    r"application|it|technology|engineer\w*|developer|analyst|programmer|"
    r"scientist|technologist|trainee)|"
    r"technology graduates?|graduate ([\w+#./-]+ ){1,2}(developer|engineer\w*|programmer|scientist)|"
    r"graduate (\w+ )?program(me)?|graduate(?=\s*[-–—(,|]|\s*$)|"
    r"(ai|ml|aiml|ai/ml|machine learning|research|engineering) residen(t|cy)|"
    r"(?<!data )(?<!order )entry(?!\s+(door|clerk|operator|specialist))|"
    r"class of 20\d\d|20\d\d (new )?grad(uate)?s?|20\d\d start|"
    r"summer (analyst|associate|student)s?|pathways|"
    # Named early-career tracks at the exchanges: "Binance Accelerator
    # Program - Software Engineer (Cryptography)", "Pioneer Talent Program".
    r"accelerator program(me)?|talent program(me)?|"
    r"graduate program|development program|analyst program|"
    r"rotation(al)? program(me)?|launch (graduate )?program(me)?|"
    r"leadership (development )?program(me)?|e?ldp|new professionals?|"
    r"technology analysts?|(?<!manufacturing )(?<!process )(?<!quality )(?<!industrial )"
    r"(?<!mechanical )engineering analysts?|"
    r"analyst\s*[-–—,:|]\s*(software|security|cyber\w*|engineering|technology|"
    r"infrastructure|platform)|"
    # A level-1 marker attached to a role noun. Up to two plain words may sit
    # between them because HII (and other primes) write the discipline after
    # the noun: "ENGINEER SOFTWARE 1", "ENGINEER SYSTEMS TEST 1",
    # "BUS TECH PROGRAMMER 1". Punctuation breaks the chain on purpose so
    # "Support Engineer (Tier 1)" still does not qualify.
    r"(engineer|developer|programmer|analyst|sde|swe|sdet|scientist|technologist|"
    r"administrator|technician|specialist|consultant)"
    r"(?:\s+[a-z&/-]+){0,2}\s+(i|1)\b(?!\w))\b", re.I)

# "Associate" is genuinely early-career at banks (Cyber Security Associate,
# Technology Analyst) and pure noise everywhere else, so it only counts when
# the title also carries an engineering signal.
ASSOCIATE = re.compile(r"\bassociate\b", re.I)

# ...except where "Associate" is the bank's second corporate rank, written as its own segment: "Quantitative Research
# - Wholesale Credit Risk - Associate", "Associate, Software Engineering", "Global Security Investigator - Associate".
# At these firms that is two to five years in, and they scored 1.00 as early-career reqs. "Associate Software
# Engineer" and a Big Four "Associate" are entry level, so the rule needs both the segment form and one of these
# firms.
CORPORATE_ASSOCIATE = re.compile(
    r"(?:^|[-–—,:|/(]\s*)associates?\s*(?=$|[-–—,:|/)(])", re.I)
IB_RANK_FIRMS = frozenset({
    "goldman sachs", "morgan stanley", "jpmorgan chase", "jpmorgan", "j p morgan",
    "jp morgan chase", "jp morgan", "j p morgan chase", "citi",
    "citigroup", "bank of america", "barclays", "deutsche bank", "ubs", "jefferies", "nomura",
    "hsbc", "mizuho", "bnp paribas", "societe generale", "lazard", "evercore", "rbc",
    "royal bank of canada", "bmo", "wells fargo", "blackrock"})


def bank_rank_associate(company: str | None, title: str) -> bool:
    """The title is a Wall Street bank's mid-level Associate rank. At these firms "Associate" is the rank wherever it
    sits - "Associate, Software Engineering", "HR BI Developer Associate", "Associate Applied AI" - unless a program
    marker says otherwise ("Summer Associate", "Analyst Program")."""
    from .normalize import norm_company
    if not company or norm_company(company) not in IB_RANK_FIRMS:
        return False
    title = (title or "").replace("_", " ")
    return bool(ASSOCIATE.search(title)) and not EARLY_CAREER.search(title)


# At the same firms a "Summer Associate" is the graduate-school internship (MBA, master's or PhD students);
# undergraduates are "Summer Analysts". JPMorgan's "2027 Machine Learning Center of Excellence (NLP) - Summer
# Associate" scored 1.00 on a 129-character stub of a JD.
SUMMER_ASSOCIATE = re.compile(r"\bsummer associates?\b", re.I)


def bank_graduate_program(company: str | None, title: str) -> bool:
    """A Wall Street bank's Summer Associate internship: a graduate program."""
    from .normalize import norm_company
    if not company or norm_company(company) not in IB_RANK_FIRMS:
        return False
    return bool(SUMMER_ASSOCIATE.search((title or "").replace("_", " ")))


QUANT_RESEARCH_TITLE = re.compile(
    r"\bquant(?:itative)?\s+(?:research\w*|strateg(?:y|ist)\w*|strats?|trad(?:er|ing)\w*|analyst\w*)\b"
    r"|\bstrats\b|\b(?:algo(?:rithmic)?\s+|options\s+|junior\s+)?traders?\b", re.I)
QUANT_BUILDS = re.compile(
    r"\b(engineer\w*|software|programmer|swe|sde|infrastructure|devops|sre|platform)\b", re.I)
QUANT_RESEARCH_WEIGHT = 0.30


def is_quant_research(title: str) -> bool:
    title = (title or "").replace("_", " ")
    return bool(QUANT_RESEARCH_TITLE.search(title) and not QUANT_BUILDS.search(title))

# Seniority that puts a req out of reach. Buried, not deleted - occasionally a
# company mislabels, and the row is still visible further down the brief.
SENIOR = re.compile(
    r"\b(senior|sr\.?|staff|principal|distinguished|fellow|lead|manager|"
    r"director|head of|vice president|vp\b|chief|architect|"
    # A subject matter expert is hired for years in the field.
    r"sme|subject matter expert|"
    r"\b(iii|iv|v|3|4|5)\b(?!\w))\b", re.I)
MID = re.compile(r"\b(ii|2)\b(?!\w)|(?<!['’])\bll\b", re.I)
# Mid-level said in words.
MID_WORDS = re.compile(r"\b(mid|mid[- ]level|mid[- ]career|intermediate|experienced)\b", re.I)

# The title says outright that the job is entry level. Checked before
# SENIOR so a role noun like "Architect" or "Lead" cannot bury it.
EXPLICIT_ENTRY = re.compile(
    r"\b(entry[- ]level|new[- ]grad(uate)?s?|recent[- ]grad(uate)?s?|early[- ]careers?|"
    r"early[- ]in[- ]career|new college grad(uate)?s?|university grad(uate)?s?|"
    r"junior|jr)\b",
    re.I)

# Big Four and consulting firms print the grade last, and their entry grade is "Staff" (Staff < Senior < Manager):
# "Technology Consulting - Cyber Security - Staff" is a new-grad job at EY. A tech "Staff Software Engineer" is senior
# and keeps that reading - the grade has to stand alone after a separator, or name a consulting role ("Staff
# Consultant").
_CONSULTING_STAFF_RE = re.compile(
    r"(?<!\bsenior)(?<!\bsenior )(?<!\bsr)(?<!\bsr\.)(?<!\bsr )(?<!\bmid)(?<!\bmid )"
    r"[-\u2013\u2014,|:(]\s*staff\s*(?=$|[-\u2013\u2014,|)(])|"
    r"\bstaff\s+(?:consultant|accountant|auditor|analyst|associate)\b", re.I)
_CONSULTING_CONTEXT = re.compile(
    r"\b(consult\w*|advisory|assurance|audit\w*|tax|deals|forensic\w*|risk|transactions?|valuation|accountant|"
    r"analysts?|associates?|cyber\w*)\b", re.I)   # "Cyber Security - Staff (Federal)": the Big Four's cyber practice


class _ConsultingStaff:
    """CONSULTING_STAFF with the consulting-work condition; search and sub as on a pattern."""

    def search(self, title):
        title = title or ""
        return _CONSULTING_STAFF_RE.search(title) if _CONSULTING_CONTEXT.search(title) else None

    def sub(self, repl, title):
        return _CONSULTING_STAFF_RE.sub(repl, title) if self.search(title) else title


CONSULTING_STAFF = _ConsultingStaff()

# One requisition that hires at several levels, the lowest of them entry: "Software Engineer (Entry-Senior)",
# "Software Engineer I/II", "Cyber Engineer, Levels 1-4", "Software Engineer - All Levels".
MULTI_LEVEL = re.compile(
    r"\b(?:all|multiple|multi)[- ]levels?\b|"
    r"\b(?:entry(?:[- ]level)?|junior|jr\.?|associate|i|1)\s*(?:-|\u2013|\u2014|/|to|through|thru)\s*"
    r"(?:senior|sr\.?|mid|principal|lead|experienced|expert|advanced|"
    r"full[- ]performance|iii|iv|v|ii|2|3|4|5)\b|"
    r"\blevels?\s*(?:i|1)\s*(?:-|\u2013|/|to|through|thru)\s*(?:iii|iv|v|ii|2|3|4|5)\b", re.I)

# Non-engineering roles that flood large boards. "Solutions/Sales Engineer" and "GTM ... Associate" are the big
# offenders: they carry engineering-sounding titles and early-career markers, so without this they score 1.0. Found by
# actually running the poller.
NON_ENG = re.compile(
    r"\b(sales|account executive|account manager|recruit\w*|marketing|"
    r"customer success|customer support|technical support|(?<!cloud )(?<!trade )(?<!trading )support engineer|"
    r"solutions (engineer|architect|consultant)|sales engineer|"
    r"gtm|go[- ]to[- ]market|business development|bizops|"
    r"strategy (and|/|&) operations|operations associate|revenue|"
    r"product (manager|management|owner)|program manager|project manager|"
    r"internal audit|trade surveillance|compliance|risk analyst|"
    r"business analyst|strategy analyst|financial (advisor|analyst|planner)|"
    r"advisor|banker|wealth|"
    # "Analyst/Associate: Equity Research - Telecommunication, Data Center and Tower" scored 1.00 on its data-center
    # words.
    r"equity research|investment banking|private equity|"
    r"securit(?:y|ies) (?:and|&) derivatives|"
    r"underwrit\w*|actuar\w*|teller|branch manager|military|veteran|skillbridge|"
    r"events?|community|social media|"
    r"support specialist|counsel|legal|finance|accounting|payroll|"
    r"human resources|people ops|office manager|executive assistant|"
    r"business partner|procurement|(?<!critical )facilities|nurse|coordinator|"
    # Office work at a data center is office work, in English or Spanish.
    r"administrativ\w*|asistente|"
    r"veterinar|driver|warehouse|barista|chef|designer|content writer|"
    r"instructors?|teachers?|professors?|lecturers?|trainers?|linguists?|technical writers?|"
    r"language (?:analysts?|instructors?|training|specialists?)|fraud investigat\w*)\b", re.I)

# Operations and property work that borrows a technical-sounding word. Unlike NON_ENG this yields to any builder word
# in the title (QUANT_BUILDS: engineer, software, developer-adjacent terms), since "Securities Lending Technology
# Software Engineer" and "Real Estate Software Engineer" are engineering jobs.
OPS_NOT_BUILD = re.compile(
    r"\b(securit(?:y|ies) settlements?|settlements? (?:analyst|associate|specialist|operations)|"
    r"securities (?:operations|lending|processing|servicing)|"
    r"site (?:development|selection|acquisition)|land acquisition|real estate)\b", re.I)


def ops_not_build(title: str) -> bool:
    return bool(OPS_NOT_BUILD.search(title) and not QUANT_BUILDS.search(title))


# Anything here is unambiguously a technical security role and wins outright.
TECHNICAL_SECURITY = re.compile(
    r"\b(security (engineer\w*|architect|researcher?|research|developer|"
    r"software|automation|data scientist)|"
    r"(application|product|platform|cloud|infrastructure|network|endpoint|"
    r"offensive|defensive|corporate information|information|cyber) security|"
    r"appsec|infosec|devsecops|secdevops|sec ?ops|secops|"
    # An ISSO runs a classified system's RMF controls - cyber work, and an
    # entry rung at defense contractors. "Information Systems Security
    # Officer" read as a guard ("security officer") and scored 0.01.
    r"information systems? security|iss[oem]|"
    r"cyber\w*|threat (intel\w*|hunt\w*|research\w*|detection)|"
    r"detection (and response|engineer\w*)|incident response|"
    r"vulnerability (research|management|engineer)|penetration test\w*|pentest|"
    r"red team|blue team|purple team|malware|reverse engineer\w*|exploit|"
    r"digital forensic\w*|forensic (analyst|engineer|investigator)|"
    r"soc analyst|security operations center|siem|"
    r"identity and access|iam engineer|grc engineer|"
    r"crypt\w*|blockchain security|smart contract|trust and safety|"
    # "Firewall Engineer 792" and "Zero Trust Engineer" read as not engineering: no security word the rules knew.
    r"firewall\w*|zero[- ]trust|"
    r"security (analyst|consultant|specialist), (cyber|information|cloud|network))\b",
    re.I)

# Physical / guarding work. Only consulted when TECHNICAL_SECURITY did not fire.
PHYSICAL_SECURITY = re.compile(
    r"\b(security (associate|officer|guard|ambassador|attendant|receptionist|"
    r"screener|dispatcher|patrol|monitor|host|agent|supervisor|lead|manager)|"
    r"safe ?(and|&) ?secure|loss prevention|asset protection|"
    r"physical security|site security|facility security|gate|"
    r"armed|unarmed|surveillance operator|control room operator|"
    r"corporate security (officer|associate|specialist)|"
    r"fire (safety|watch)|life safety|"
    r"personnel security|industrial security|persec|"
    r"security clearance (specialist|processor|coordinator|technician|administrator|assistant)|"
    r"clearance (specialist|processor|coordinator|technician|administrator)|"
    r"security processor|security adjudicat\w*|adjudicators?|background investigators?)\b",
    re.I)

# JD markers of a boots-on-the-ground job. A backstop for titles that give
# nothing away ("Security Specialist II"), since no technical security role
# asks you to lift 60lb or hold a CPR certification.
PHYSICAL_LABOR = re.compile(
    r"\b(lift(ing)? (up to )?\d{2,3} ?(lbs?|pounds)|"
    r"stand(ing)? for extended periods|"
    r"cpr|aed\b|first aid|"
    r"snow removal|patrol the|foot patrol|guard card|"
    r"valid driver'?s license.{0,40}(required|must)|"
    r"must be able to walk|climb ladders)\b", re.I)


_SECURITY_TITLE = re.compile(r"\b(?:security|protector|protective)\b", re.I)
_COMPUTER_TITLE = re.compile(r"(?i:\b(?:engineer\w*|developer|software|cyber\w*|information|infosec|network\w*|cloud|"
                             r"application|appsec|devsecops|data|systems?|technology|technical|computer|digital|soc|"
                             r"iam|grc)\b)|\bIT\b")
# Two different kinds of these say the work is guarding people or places, whatever else the posting says.
_GUARD_DUTIES = [re.compile(p, re.I) for p in (
    r"\bfirearms?\b|\barmed (?:security|officer|guard|protect\w*)|\bgun (?:permit|licen[sc]e)",
    r"\bpatrol(?:s|ling)?\b",
    r"\bguard (?:card|licen[sc]e|registration)\b|\bsecurity (?:guard|officer) licen[sc]",
    r"\bphysical protection\b|\bexecutive protection\b|\bclose protection\b|\bbodyguard",
    r"\bphysical (?:readiness|fitness|ability) (?:test|standards?)\b|\bpush-?ups?\b",
    r"\bscreen(?:ing)? (?:visitors|vendors)\b|\bcontrol (?:all )?access to (?:the )?(?:protected )?"
    r"(?:site|premises|facility|building)",
)]
_COMPUTER_WORDS = re.compile(
    r"\b(cyber\w*|linux|unix|python|powershell|java(?:script)?|c\+\+|golang|programming|source code|coding|scripting|"
    r"cloud|aws|azure|gcp|siem|splunk|firewalls?|malware|encryption|cryptograph\w+|phishing|penetration test\w*|"
    r"endpoints?|network (?:security|engineering|protocols?|traffic|infrastructure)|tcp/ip|sql|"
    r"information (?:security|technology|systems|assurance)|infosec|appsec|devsecops|identity and access|"
    r"active directory|user provisioning|user access|role[- ]based access|authori[sz]ation objects|"
    r"it (?:systems|infrastructure|security|solutions|executives|authority|consulting|services))(?![\w+])", re.I)
# Office words a guarding or paperwork job uses too: they count only beside one of the words above.
_OFFICE_COMPUTER_WORDS = re.compile(r"\b(computers?|computing|software|databases?)\b", re.I)
_JUDGEABLE_CHARS = 600


def not_computer_security(title: str, description: str) -> str | None:
    """Why a "security" posting is not computer security work, or None. Judged only where the title names no computer
    discipline and there is a description to judge."""
    title = title or ""
    if not _SECURITY_TITLE.search(title) or TECHNICAL_SECURITY.search(title) or _COMPUTER_TITLE.search(title) \
            or INFRA_TITLE.search(title):
        return None
    text = " ".join(re.sub(r"<[^>]+>", " ", (description or "")[:12000]).split())
    if len(text) < _JUDGEABLE_CHARS:
        return None
    if sum(1 for rx in _GUARD_DUTIES if rx.search(text)) >= 2:
        return "guarding or protective work, not computer security"
    named = {m.group(1).lower()[:5] for m in _COMPUTER_WORDS.finditer(text)}
    if not named or len(named | {m.group(1).lower()[:5] for m in _OFFICE_COMPUTER_WORDS.finditer(text)}) < 2:
        return "not computer security work (its description names almost nothing to do with computers)"
    return None


# Advanced-degree reqs. The title is a more reliable signal than the JD body,
# where "PhD or equivalent experience" is common boilerplate.
ADVANCED_DEGREE = re.compile(
    r"\b(ph\.?d|doctora|postdoc|master'?s|mba|"
    # Intel's "Graduate Technical Intern" and a lab's "Graduate Research
    # Assistant" are for students already in a master's or PhD program; a
    # "Graduate Software Engineer" is a new-grad req and stays out of this.
    r"graduate (student|research|teaching|technical intern|intern)\w*)\b", re.I)

# Research-track scientist titles. At the companies that post them, Research Scientist, Applied Scientist and Deep
# Learning Scientist internships and new-grad reqs are PhD (sometimes MS) programs.
PHD_TRACK_TITLE = re.compile(
    r"\b(research|applied|deep[- ]learning|machine[- ]learning|ml|ai)\s+scientists?\b", re.I)

# Named early-career tech programs at banks and Big Tech.
TECH_PROGRAM = re.compile(
    r"\b(technology (development|analyst|summer|internship|intern|program|early|entry|"
    r"leadership|undergraduate|graduate|rotation\w*|co-?op)|"
    r"summer (analyst|associate)s?( interns?)?\s*[-–—,:|(]?\s*([a-z]+\s*[-–—,:|]\s*)?"
    r"(engineering|technology|software|cyber\w*)|"
    r"(engineering|software|cyber\w*) summer (analyst|associate)s?|"
    r"software engineer(ing)? program|technology development program|"
    r"cyber ?security (development|analyst) program|explore program|"
    r"engineering (analyst|program|development)|developer program|"
    r"technical development program|technology rotation\w*( program(me)?)?|"
    r"technology graduates?( program(me)?)?)\b", re.I)

# Internship terms that have already started or passed. Today's target is
# Summer 2027 and 2027 new-grad; a "Fall 2026" intern req is not actionable.
GRAD_YEAR, GRAD_MONTH = settings.graduation()        # settings target.graduation
_PAST = "|".join(str(y) for y in range(2010, GRAD_YEAR))
PAST_TERM = re.compile(rf"\b(fall|winter|spring|summer)\s*'?(?:{_PAST})\b", re.I)
TARGET_YEAR = re.compile(rf"\b({GRAD_YEAR}|summer\s*'?{GRAD_YEAR})\b", re.I)
# A past year with no season: "2026 Associate/Electrical Engineer", "Off-Cycle 2026 Cybersecurity Internship", "2026
# Summer Intern". Not a requisition number or a range into the target year.
PAST_YEAR = re.compile(rf"(?<![\w#/.-])(?:{_PAST})(?![\w/]|\s*[-–]\s*\d)")
_MONTH_WORDS = ("jan(?:uary)?", "feb(?:ruary)?", "mar(?:ch)?", "apr(?:il)?", "may", "june?", "july?", "aug(?:ust)?",
                "sep(?:t(?:ember)?)?", "oct(?:ober)?", "nov(?:ember)?", "dec(?:ember)?")
STARTS_BEFORE_GRAD = re.compile(
    r"\b(" + ("|".join(_MONTH_WORDS[:GRAD_MONTH - 1]) or "(?!)") + rf")\.?\s*'?{GRAD_YEAR}\b", re.I)
STUDENT_TITLE = re.compile(r"\b(interns?(?:hip)?s?|co-?ops?|apprentice\w*|part[- ]time)\b", re.I)
# A student role named in the title, for says_entry_level.
STUDENT_ROLE = re.compile(r"\b(interns?(?:hip)?s?|co-?ops?|apprentice\w*)\b", re.I)
# A student's year written after the internship is not a grade: BAE's "Software Developer Intern III, Summer 2027"
# read as senior, and V2X's "AI Engineering Intern - Senior" (for rising seniors) at 0.05.
_STUDENT_GRADE = re.compile(
    r"\b(interns?(?:hip)?s?|co-?ops?)\s*[-–—,:(]?\s*(?:i{1,3}|iv|[1-4]|senior|junior|sophomore|freshman)\b(?![\w.'-])",
    re.I)


def without_student_grade(title: str) -> str:
    """The title with a student's year after "Intern" or "Co-op" taken out ("Intern III", "Intern - Senior")."""
    return _STUDENT_GRADE.sub(lambda m: m.group(1), title or "")


def past_or_early_start(title: str) -> str | None:
    """'past_term' or 'starts_before_grad' when the title's own dates rule the
    posting out, else None."""
    if TARGET_YEAR.search(title):
        if STARTS_BEFORE_GRAD.search(title) and not STUDENT_TITLE.search(title):
            return "starts_before_grad"
        return None
    if PAST_TERM.search(title) or PAST_YEAR.search(title):
        return "past_term"
    return None


# Data and science roles lean on the AI-infra master (ML, CV, HPC evidence).
DATA_SCIENCE = re.compile(
    r"\b(data scien\w+|research scientist|applied scientist|"
    r"research engineer|algorithm\w* engineer|"
    # "Model Engineer, Post-Training & RL", "Model Engineer, Voice": an engineer of AI models.
    r"model engineer\w*|"
    r"ml engineer|ai engineer|computer vision|nlp engineer|"
    r"(llm|genai|gen ai|generative ai|agentic ai|ai/ml|ml/ai) (engineer\w*|developer|scientist)|"
    r"ai (developer|research engineer|scientist|researcher|resident|residency|agents?)|"
    r"aiml \w+|applied (ai|ml|machine learning)|agentic \w+|forward[- ]deployed ai \w+|"
    r"(ml|machine learning) (resident|residency)|"
    r"(ai|ml|machine learning|artificial intelligence) (interns?|internship|co-?ops?|research (interns?|engineer\w*)|"
    r"product engineer\w*|software engineer\w*)|"
    r"data (platform|infrastructure) engineer)\b", re.I)

# Everything else technical routes to the generalist SWE master.
TECHNICAL_ENG = re.compile(
    r"\b((data|analytics|database|etl|pipeline|bi) engineer|analytics develop\w+|"
    r"(hardware|firmware|embedded|silicon|asic|fpga|rtl|verification|"
    r"validation|signal|electrical|computer) engineer\w*|"
    r"(qa|test|automation|tooling|build|release|compiler|graphics|audio|"
    r"simulation|robotics|controls|integration|api|database) engineer\w*|"
    r"software (quality|test|engineering)|"
    r"quantitative (analyst|research\w*|develop\w*|engineer|strateg\w*)|"
    r"quant\b|financial engineer\w*|"
    r"(web|mobile|ios|android|game|application|applications) (developer|engineer)|"
    r"technology (analyst|associate|intern\w*)|"
    r"it (analyst|intern\w*|engineer)|"
    r"computer (science|engineering) (intern\w*|student)|"
    # Only ever reached for an entry-level title - SENIOR buries the rest.
    r"(computer|systems?|software|security|network|cloud|enterprise|data) "
    r"(systems )?architect|network (systems? )?(officer|administrator|analyst)|"
    r"software (development|dev|r&d|research and development) engineer\w*|sdet|"
    r"forward[- ]deployed (software |ai |ml )?engineer\w*|"
    # Noun-first titles: "ENGINEER SOFTWARE 1", "ENGINEER SYSTEMS TEST 1", and with a separator, "New Graduate
    # Engineer - Software". A level may sit between them: "Engineer 1 - Software" read as non-technical.
    r"engineer(ing)?(?:\s+(?:[ivx]{1,3}|\d))?\s*[-,:/]?\s+(software|systems?|network|cyber\w*|computer|data|firmware|"
    r"embedded|devops|cloud|security|information|test)|"
    r"computer scientists?|quality assurance engineer\w*|embedded software|"
    r"(?:fpga|asic|digital|analog|mixed[- ]signal|physical|ic|rtl|soc|chip|hardware) design engineer\w*|"
    r"dft engineer\w*|design for test\w*|signal integrity engineer\w*|"
    r"(?:test|qa|quality|software) automation|performance test\w*|"
    r"(?<!flight )(?<!aircraft )(?<!vehicle )(?<!engine )(?<!propulsion )(?<!thermal )performance engineer\w*|"
    r"(?:scale|scalability) (?:and|&) performance)\b", re.I)

# A trading firm's production engineers: the people who keep the trading systems running, in Linux, networking and
# market-data plumbing.
TRADING_PRODUCTION = re.compile(
    r"\b(?:trad(?:e|ing)|market data|exchange)\s+(?:operations?|support|application)"
    r"(?:\s+support)?\s+(?:engineer\w*|developer)\b", re.I)

# NON_ENG titles that stay fatal even alongside a technical signal. These are
# the reqs NON_ENG was written for: engineering-sounding customer-facing roles
# that otherwise score 1.0. "Technical Support Engineer, Data Platform" is
# support, whatever the suffix says.
_HARD_NON_ENG_RE = re.compile(
    r"\b(sales|account executive|account manager|recruit\w*|marketing|"
    r"customer success|customer support|technical support|(?<!cloud )(?<!trade )(?<!trading )support engineer|"
    r"solutions (engineer|architect|consultant)|sales engineer|"
    r"gtm|go[- ]to[- ]market|business development|"
    # "Presales Systems Engineer - HPE Networking".
    r"pre-?sales|"
    r"product (manager|management|owner)|program manager|project manager|"
    r"teller|branch manager|nurse|veterinar|driver|warehouse|barista|chef|"
    # A course sold as a job: "UI DEVELOPERS TRAINING AND PLACEMENT".
    r"training (?:and|&) placement|"
    # Manufacturing floor work: M.C. Dean's "Security Assembly Technician 1" read as an entry-level security role.
    r"assembl(?:y|er|ers)\s+(?:technician|tech|operator|associate|worker)|assemblers?)\b",
    re.I)

# A software job named for the business it serves: "Software Engineer 1 - Finance Technology", "Software Engineer II -
# Asset & Wealth Management Technology", "Staff Software Engineer - Payroll Data" (Rippling), "Senior Software
# Engineer - CUDA Driver", "Data Warehouse Developer" read as not engineering for the business word. The job is the
# software noun; the business word is only the team. A title that also names another job (a manager of product,
# programs or accounts, support, solutions, a recruiter, designer, instructor or writer) or limits who may apply
# (military fellows, SkillBridge) keeps the business reading.
SOFTWARE_ROLE = re.compile(
    r"\b(?:software (?:engineer\w*|developers?|development engineers?)|programmer analysts?|"
    r"(?:full[- ]?stack|back[- ]?end|front[- ]?end|java|\.net|dot net|python|c\+\+|c#|database|data warehouse|sql|"
    r"abap|sitecore|salesforce|sales ?force|android|ios|mobile app|web|bi|business intelligence|kernel|"
    r"platform) (?:software )?(?:developers?|engineers?|programmers?))(?!\w)", re.I)
_OTHER_ROLE = re.compile(
    r"\b(?:account (?:executive|manager)|product (?:manager|management|owner)|program manager|project manager|"
    r"customer success|support (?:engineer|specialist)|technical support|solutions (?:engineer|architect|consultant)|"
    r"sales engineer|recruiter|marketer|marketing manager|designer|instructor|trainer|technical writer|advocate|"
    r"military|skillbridge|veteran|fellows? only|fellowship|training (?:and|&) placement)s?\b", re.I)


def software_role_in_a_business(title: str) -> bool:
    """A software job whose other words only name the business it serves."""
    title = title or ""
    return bool(SOFTWARE_ROLE.search(title)) and not _OTHER_ROLE.search(title)


class _HardNonEng:
    """_HARD_NON_ENG_RE, except for a software job named for its business ("Software Engineer, Sales Platform")."""

    def search(self, title):
        title = title or ""
        return None if software_role_in_a_business(title) else _HARD_NON_ENG_RE.search(title)


HARD_NON_ENG = _HardNonEng()

# "Java Developers", "Software Engineers (All levels)": a plural job noun read as the singular.
_PLURAL_ROLE = re.compile(r"\b(developer|engineer|programmer)s\b", re.I)


def singular_roles(title: str) -> str:
    return _PLURAL_ROLE.sub(lambda m: m.group(1), title or "")


# "Data Engineering Intern" is the same job as "Data Engineer Intern", but the discipline patterns were written for
# the noun: TECHNICAL_ENG's "data engineer" wants a word boundary after "engineer", and nothing at all matched "AI
# Engineering", "Platform Engineering" or "Trading System Engineering".
_DISCIPLINE_ENGINEERING = re.compile(r"\b([a-z0-9+#]+)\s+engineering\b", re.I)


def as_engineer(title: str) -> str:
    """The title with "<word> Engineering" read as "<word> engineer"."""
    return _DISCIPLINE_ENGINEERING.sub(lambda m: m.group(1) + " engineer", title or "")


def _readings(title: str) -> tuple[str, ...]:
    """The title, and its engineer reading when that adds something. The
    reading is only extra evidence for a technical job: it never makes a title
    non-technical ("Software Engineer, Game Solutions Engineering" is still
    software), and a reading the support/sales rule rejects ("Solutions
    Engineering Intern") or that names a technician is dropped."""
    alt = as_engineer(title)
    if alt == title or HARD_NON_ENG.search(alt) or _TECHNICIAN.search(alt):
        return (title,)
    return (title, alt)


_TECHNICIAN = re.compile(r"\btechnicians?\b", re.I)

# Robotics and autonomy work.
ROBOTICS_WORK = re.compile(
    r"\b(robot\w*|autonom\w*|drones?|uavs?|uas|c-uas|counter-uas|unmanned|perception|"
    r"motion planning|path planning|slam|localization|manipulation|embodied|humanoids?|"
    r"teleop\w*|gnc|guidance,? navigation|guidance (?:and|&) control|flight software|"
    r"(?:motion|flight|robot\w*|vehicle|feedback|embedded) controls?|"
    r"controls? (?:engineer\w*|systems?|software)|control systems? (?:engineer\w*|software)|"
    r"mechatronic\w*|ros2?|sensor fusion|state estimation)\b", re.I)
ROBOTICS_ROLE = re.compile(
    r"\b(engineer\w*|engineering|developer|interns?(?:hip)?s?|co-?ops?|research(?:er)?s?|"
    r"scientists?|programmer|software)\b", re.I)
_NOT_ROBOTICS_ROLE = re.compile(r"\b(technicians?|operators?|pilots?|mechanics?|assembl\w+)\b", re.I)


def is_robotics_title(title: str) -> bool:
    """Engineering, research or student work in robotics or autonomy."""
    title = title or ""
    return bool(ROBOTICS_WORK.search(title) and ROBOTICS_ROLE.search(title)
                and not _NOT_ROBOTICS_ROLE.search(title))


OTHER_TECH = re.compile(r"\b(?<!business )(?:computer )?systems? analysts?\b", re.I)


NOT_SOFTWARE_DEVELOPER = re.compile(
    r"\b(?:brand|(?<!data )(?<!software )(?<!digital )(?<!ai )product|materials?|fabrics?|textiles?|apparel|"
    r"footwear|garments?|trims?|colou?r|packaging|flavou?r|formulation|recipe|food|beverage|fragrance|"
    r"cosmetics?|training|curriculum|course|instructional|(?<!machine )(?<!deep )learning|content|business|"
    r"real estate|land|property|leasing|merchandise) developers?\b", re.I)


def is_technical_title(title: str) -> bool:
    """A technical role by title, across every family we care about.

    Used to decide `is_eng`, which is only consulted after NON_ENG, the
    physical-security rules and the seniority rules have had their say - so it
    can afford the broad variant patterns.
    """
    title = singular_roles(title)
    if HARD_NON_ENG.search(title):
        return False
    if NOT_SOFTWARE_DEVELOPER.search(title):
        stripped = NOT_SOFTWARE_DEVELOPER.sub(" ", title)
        return bool(stripped.strip()) and is_technical_title(stripped)
    readings = _readings(title)
    # A trade whose only technical word is the site it works at: judge it without that word.
    if DC_TRADES.search(title) and DATA_CENTER_WORD.search(title):
        return is_technical_title(DATA_CENTER_WORD.sub(" ", title))
    return any(DATA_SCIENCE.search(t) or TECHNICAL_ENG.search(t) or OTHER_TECH.search(t)
               or TECHNICAL_SECURITY.search(t) or TECH_PROGRAM.search(t)
               or TRADING_PRODUCTION.search(t) or is_robotics_title(t)
               or any(pat.search(t) for _, pat in VARIANT_PATTERNS)
               for t in readings)


def is_infra_role(title: str) -> bool:
    """A data center, server, cloud or systems-administration role."""
    title = title or ""
    return (bool(INFRA_TITLE.search(title)) and is_technical_title(title)
            and route_variant(title, "") == "SRE")


def names_a_discipline(title: str) -> bool:
    """High-precision: the title names an engineering discipline outright.

    This is the only thing allowed to overrule NON_ENG, and it deliberately
    excludes the broad variant patterns. The SEC pattern matches a bare
    "security" and TECHNICAL_SECURITY a bare "crypt*", which is correct for
    choosing a resume master and far too loose here - it would promote
    "Financial Analyst, Security Products" and "Events Associate, Crypto".
    """
    title = singular_roles(title)
    if HARD_NON_ENG.search(title):
        return False
    if software_role_in_a_business(title):
        return True
    readings = _readings(title)
    return any(DATA_SCIENCE.search(t) or TECHNICAL_ENG.search(t)
               or TECH_PROGRAM.search(t) or TRADING_PRODUCTION.search(t)
               or is_robotics_title(t)
               for t in readings)


# --- knockouts -------------------------------------------------------------
# Hard zeros only. Deliberately absent: "2+ years experience" - the evaluation
# doc is explicit that these are aspirational in security and infra, and
# filtering on them costs real opportunities.
KNOCKOUTS = [
    ("requires_polygraph", re.compile(r"\b(full[- ]scope|ci)\s+poly", re.I)),
    ("phd_required", re.compile(r"\b(ph\.?d\.?|doctorate)\s+(is\s+)?required\b", re.I)),
    ("gpa_floor_above_36", re.compile(r"\bgpa\s*(?:of\s*)?(?:at least\s*)?3\.[7-9]", re.I)),
    ("no_sponsorship_non_citizen", re.compile(
        r"\bmust be (a )?(uk|eu|canadian|australian|indian) (citizen|national)\b", re.I)),
]

# An MS or PhD the JD asks the candidate to hold or be studying for, with no bachelor's alternative: "Currently
# pursuing a Ph.D.", "Recently completed a MS or PhD", "in the process of obtaining a M.S., or PhD", "Enrolled in a
# master's degree or PhD program". "Pursuing a BS/BA, MS, or PhD" names a bachelor's and stays; so does a preference.
ADVANCED_DEGREE_KNOCKOUT = "advanced_degree_required"
_DEGREE_REQ_VERB = re.compile(
    r"\b(recently (?:completed|obtained|earned|received)|(?:have|has) (?:recently )?completed|"
    r"(?:currently )?(?:pursuing|enrolled in|working towards?|a candidate for|"
    r"in the process of obtaining)|must (?:have|hold|possess))\b", re.I)
_DEGREE_TOKEN = re.compile(
    r"\b(?:(?P<bach>bachelor\w*|b\.?\s?[sa]\.?(?=[\s,/);])|bsc|undergrad\w*|"
    r"4[- ]year degree)|"
    r"(?P<adv>ph\.?\s?d\b\.?|doctora\w*|master(?:'|’)?s\b|master of\b|"
    r"m\.?\s?s\.?(?=[\s,/);])|msc\b|m\.sc\b|mba\b|"
    r"graduate (?:program|degree|stud\w*)|advanced degree))", re.I)
_DEGREE_PREFERENCE = re.compile(
    r"\b(preferred|a plus|nice to have|bonus|ideally|desired)\b", re.I)
# Galaxy: "Students enrolled in PhD, MBA, or JD programs are not eligible".
_DEGREE_EXCLUDED = re.compile(
    r"\b(not eligible|ineligible|are not|is not|not accepted|excluded|cannot)\b", re.I)


def advanced_degree_required(description: str) -> bool:
    """True when the JD requires an MS or PhD and offers no bachelor's route."""
    if not description:
        return False
    body = description[:20000]
    for sentence in _SENTENCE.split(body):
        if len(sentence) < 15:
            continue
        # A sentence that names a bachelor's anywhere is offering one: JPL's
        # pay table runs "(undergrad) ... $21.00 as a freshman ... pursuing a
        # Master's or PhD".
        if any(t.group("bach") for t in _DEGREE_TOKEN.finditer(sentence)):
            continue
        for verb in _DEGREE_REQ_VERB.finditer(sentence):
            # The degree must be the verb's object, not a word further on:
            # some JDs arrive as one run-on block with no sentence breaks.
            window = sentence[verb.end():verb.end() + 120]
            tokens = list(_DEGREE_TOKEN.finditer(window))
            if not tokens or tokens[0].start() > 45:
                continue
            if _DEGREE_EXCLUDED.search(window):
                continue
            if _DEGREE_PREFERENCE.search(sentence):
                continue
            if _in_preferred_section(body, max(body.find(sentence), 0)):
                continue
            return True
    return False


def bachelors_accepted(description: str) -> bool:
    """The JD names a bachelor's and requires nothing above it."""
    if not description:
        return False
    body = description[:20000]
    return any(m.group("bach") for m in _DEGREE_TOKEN.finditer(body)) \
        and not advanced_degree_required(body)

# Years of experience demanded by the JD. The evaluation doc is right that
# "2+ years" is aspirational in security and infra and must not be a knockout -
# but it is still a real signal, so it ranks rather than filters. A 5-year
# requirement stays visible and applyable; it just stops outranking an
# internship that is genuinely aimed at you.
YEARS_REQUIRED = re.compile(
    r"\b(\d{1,2})\s*\+?\s*(?:-\s*\d{1,2}\s*)?(?:or more\s*)?"
    r"(?:years?|yrs?)\b[^.]{0,40}?\b(?:experience|exp\b|industry|professional)",
    re.I)
# "0-2 years", "no prior experience", new-grad phrasing cancels it out.
NO_EXPERIENCE = re.compile(
    r"\b(0\s*-\s*\d|no prior|entry[- ]level|new grad|recent graduate|"
    r"currently enrolled|pursuing a (bachelor|master))\b", re.I)

# The JD says outright that a plainly titled job is entry level. A defense
# prime's "Software Engineer" whose qualifications read "Bachelor's degree and
# 0 years of experience" is the same req as an "Engineer 1" elsewhere, and
# scored 0.75 against the Engineer 1's 1.0 - the difference between "Apply
# today" and the Watchlist at a tier C company. Strict phrasings only: "mentor
# junior engineers" in a senior JD must not count, so neither does a bare
# "junior" or "entry-level" somewhere in the text.
DESC_ENTRY = re.compile(
    r"\b(this|the)\s+(is\s+an?\s+)?(entry[- ]level|new[- ]grad(uate)?|early[- ]career|"
    r"junior[- ]level|university[- ]grad(uate)?|recent[- ]grad(uate)?)\s+"
    r"(position|role|opportunity|job|program(me)?|requisition)\b"
    r"|\b(is|as)\s+an\s+(entry[- ]level|early[- ]career|new[- ]grad(uate)?)\s+"
    r"(position|role|opportunity|job|engineer|developer)\b"
    r"|\b(new|recent)\s+(college\s+|university\s+)?grad(uate)?s?\s+(are\s+|is\s+)?(also\s+)?"
    r"(welcome|encouraged|eligible|invited)\b"
    r"|\b(open|ideal|perfect|designed|intended|suited|tailored)\s+(to|for)\s+(new|recent)\s+"
    r"(college\s+|university\s+)?grad"
    r"|\b0\s*(-|–|to)\s*[12]\s*\+?\s*(years?|yrs?)\b"
    r"|\b(0|zero)\s*\+?\s*(years?|yrs?)\s+(of\s+)?(\w+\s+){0,2}experience\b"
    r"|\bless than\s+(1|one|2|two)\s+years?\b"
    r"|\bno\s+(prior\s+|previous\s+|professional\s+|work\s+|industry\s+|relevant\s+)*"
    r"experience\s+(is\s+)?(required|necessary|needed)\b"
    r"|\b(graduating|recently graduated|about to graduate)\s+(with|from)\s+(an?\s+|your\s+)?"
    r"(bachelor\W?s|master\W?s|undergraduate|b\.?s\.?|ba\b|bs\b|degree)"
    r"|\bbachelor'?s(\s+degree)?[^.]{0,80}?\b(and|with|plus|\+)\s*(0|zero)\s*\+?\s*(years?|yrs?)\b"
    rf"|\bclass\s+of\s+{GRAD_YEAR}\b", re.I)


def entry_in_description(description: str) -> bool:
    """The JD (not the title) says the job is for new graduates."""
    if not description:
        return False
    body = description[:12000]
    return bool(DESC_ENTRY.search(body)) or grad_window_names_target(body)


def senior_grade(title: str) -> bool:
    """The title names a senior grade, read as title_verdict reads it: a SENIOR word once a consulting "Staff"
    grade is set aside, with no multi-level range and no explicit entry word beside it."""
    t = without_student_grade((title or "").replace("_", " "))
    graded = CONSULTING_STAFF.sub(" ", t) if CONSULTING_STAFF.search(t) else t
    return bool(SENIOR.search(graded)) and not (MULTI_LEVEL.search(t) or EXPLICIT_ENTRY.search(t))


def says_entry_level(title: str, description: str | None = "") -> bool:
    """The posting's own words say it is for a student or a new graduate: the title names an internship, co-op,
    new-grad, early-career, junior or level-one role, a cohort or class year, an "all levels" req, a consulting
    entry grade or an engineering Associate, or the description says so (entry_in_description). rank.rank_key puts
    these ahead of postings that say no level. A title with a senior grade (senior_grade) is never entry level
    whatever else it says, unless it names a student role: "Senior Engineer I", "Associate Director", "Principal
    Associate", "2027 Principal ... Engineer" and "Avionics Production Engineer (Senior-Staff)" were ranked first,
    while "Product Manager Intern" and "Member of Technical Staff Intern" are internships."""
    t = (title or "").replace("_", " ")
    if STUDENT_ROLE.search(t):
        return True
    if senior_grade(t):
        return False
    if (EARLY_CAREER.search(t) or EXPLICIT_ENTRY.search(t) or MULTI_LEVEL.search(t)
            or CONSULTING_STAFF.search(t) or TARGET_YEAR.search(t)
            or (ASSOCIATE.search(t) and is_technical_title(t))):
        return True
    return entry_in_description(description or "")


EXPERIENCE_WEIGHT = [   # (max years, multiplier)
    (0, 1.00), (2, 1.00), (3, 0.80), (4, 0.65), (6, 0.45), (99, 0.30),
]

FRESH_24H, FRESH_72H, FRESH_WEEK = 86400, 259200, 604800


def years_required(description: str) -> int:
    """Largest plausible years-of-experience figure in the JD. 0 if none."""
    if not description:
        return 0
    body = description[:20000]
    if NO_EXPERIENCE.search(body):
        return 0
    years = []
    for m in YEARS_REQUIRED.finditer(body):
        before = body[max(0, m.start() - 90):m.start()]
        if not m.group(1).isdigit() or _route_without_bachelors(before):
            continue
        clause = re.split(r"[.;\n]", before)[-1] + re.split(r"[.;\n]", body[m.start():m.end()+60])[0]
        if not re.search(r"\b(must|required|minimum|mandatory)\b", clause, re.I) and (
                re.search(r"\b(preferred|optional|nice to have|a plus|bonus)\b", clause, re.I)
                or _in_preferred_section(body, m.start())):
            continue
        years.append(int(m.group(1)))
    years = [y for y in years if 0 < y <= 20]     # "401k" and years like 2026
    return max(years) if years else 0


_NO_DEGREE_ROUTE = re.compile(
    r"\b(high school|h\.s\.|ged|diploma|associate'?s?\s+degree|aa/as|in lieu of|"
    r"instead of a degree|without a (bachelor'?s?|degree)|no degree)\b[^;.]{0,60}$", re.I)
_DEGREE_OR = re.compile(r"\bdegree\b[^.]{0,70}?\bor\s*$", re.I)


def _route_without_bachelors(before: str) -> bool:
    return bool(_NO_DEGREE_ROUTE.search(before) or _DEGREE_OR.search(before))


def experience_weight(description: str) -> float:
    y = years_required(description)
    for cap, w in EXPERIENCE_WEIGHT:
        if y <= cap:
            return w
    return 0.30


def freshness(first_seen: int, now: int | None = None) -> float:
    """The 72-hour rule as a gradient, not a cliff - a genuine target seen on
    day four should still surface, just lower."""
    age = (now or int(time.time())) - first_seen
    if age <= FRESH_24H:
        return 1.0
    if age <= FRESH_72H:
        return 0.7
    if age <= FRESH_WEEK:
        return 0.3
    return 0.1


def route_variant(title: str, description: str = "") -> str | None:
    """Which resume master this posting wants, from the title where possible.

    Returns None when nothing matches, so the caller can fall back to the
    company's default variant from sources.yaml before defaulting to SWE.
    """
    for name, pat in VARIANT_PATTERNS:
        if pat.search(title):
            return name
    # A named bank/Big Tech tech program with no security or ML signal in its title is a generalist program.
    if TECH_PROGRAM.search(title):
        return "SWE"
    # Technical families outside the four variant patterns. Data and science
    # work shows best on the AI-infra master (CV, HPC, quantized inference);
    # the rest is generalist SWE.
    if DATA_SCIENCE.search(title):
        return "AII"
    if TECHNICAL_ENG.search(title):
        return "SWE"
    for name, pat in VARIANT_PATTERNS:
        if pat.search(description[:2000]):
            return name
    return None


def is_technical_security(title: str, description: str = "") -> bool:
    """True only for cybersecurity, never for guarding work."""
    if TECHNICAL_SECURITY.search(title):
        return True
    if PHYSICAL_SECURITY.search(title):
        return False
    # A title with no tell either way: let the JD break the tie.
    if description and PHYSICAL_LABOR.search(description[:8000]):
        return False
    return bool(VARIANT_PATTERNS[0][1].search(title))


# A title that names no discipline ("Summer Intern 2027", "Engineer I", "Intern - Multiple Teams") is read from its
# description: software work there makes it a software posting at the generic weight. The words must name code, not a
# company that sells software: four different ones in the first 4,000 characters, after the employer's own "About us"
# paragraph where one leads. A title that names a business function, a trade or another engineering discipline is
# never read this way.
_CODE_WORDS = re.compile(
    r"\b(python|java|javascript|typescript|c\+\+|c#|golang|rust|sql|kotlin|swift|scala|ruby|"
    r"software (?:development|engineering|developers?|engineers?)|coding|programming|codebases?|git(?:hub)?|apis?|"
    r"linux|kubernetes|docker|react|node\.?js|data structures|algorithms?|machine learning|back-?end|front-?end|"
    r"full[- ]stack|devops|unit tests?|scripting|object[- ]oriented|computer science|"
    r"(?:write|writing|build|building|ship|shipping) (?:software|code)|postgres\w*|mysql|mongodb|redis|databases?|"
    r"aws|gcp|azure|terraform|ci/cd|microservices?)\b", re.I)
_ABOUT_US = re.compile(r"^\s*(?:about (?:us|the company|[A-Z][\w&.,' -]{1,40})|who we are|our company|company overview)\b",
                       re.I | re.M)
_ROLE_HEAD = re.compile(r"^\s*(?:about the (?:role|job|position|team|internship|opportunity)|the role|the opportunity|"
                        r"what you(?:'|’)ll do|responsibilities|your role|job description|position summary|"
                        r"qualifications|requirements|what we(?:'|’)re looking for)\b", re.I | re.M)


_NOT_SOFTWARE_TITLE = re.compile(r"\b(teach\w*|tutor\w*|instructor|professor|lecturer|counsel\w*|coach|strategist|content|writer|editor|copywrit\w*|communications?|journalis\w*|operations|business|policy|program|project|(?<!special )programs|(?<!special )projects|assistant)\b", re.I)

_AI_GIG_TITLE = re.compile(
    r"\b(ai (?:experts?|tutors?|trainers?|reviewers?|evaluators?|annotators?|raters?|data specialists?)|"
    r"(?:workflow|response|model|output|educational|search|ads?) (?:reviewers?|evaluators?|annotators?|raters?)|"
    r"raters?|annotators?|freelance|flexible hours|ai training partnership)\b", re.I)
_AI_GIG_PAY = re.compile(
    r"(?i:\b(?:independent )?contractor\b|\bfreelance\b|\bper hour\b|/\s?(?:hour|hr)\b|\bhourly\b|\bper task\b|"
    r"\bflexible hours\b)")
_AI_GIG_WORK = re.compile(
    r"\b(?:evaluat\w+|improv\w+|train\w*|assess\w*|refin\w+|grad\w+|review\w*)\b[^.]{0,80}?"
    r"\b(?:artificial intelligence|ai|llms?|language|frontier|foundation) (?:systems|models|agents)\b", re.I)


def ai_training_gig(title: str, description: str = "") -> bool:
    """Contract work training, grading or reviewing AI models, by its title or by its description's opening."""
    if _AI_GIG_TITLE.search(title or ""):
        return True
    head = clean_text(description or "")[:1500]
    return bool(head and _AI_GIG_PAY.search(head) and _AI_GIG_WORK.search(head))


_PRODUCTION_ENGINEER = re.compile(r"\bproduction engineer", re.I)
_PRODUCTION_TECH = re.compile(
    r"\b(software|site reliability|sre|reliability|devops|cloud|compute|iaas|paas|storage|network\w*|platform|"
    r"infrastructure|data|trading|markets?|banking|frontline|gpu|dgx|linux|systems?|security|ml|ai|kubernetes)\b",
    re.I)


def code_words(description: str) -> int:
    """How many different code words (_CODE_WORDS) the description's first 4,000 characters name."""
    text = clean_text(description or "")[:4000]
    return len({_code_word(m.group(1)) for m in _CODE_WORDS.finditer(text)})


def _code_word(word: str) -> str:
    w = word.lower().replace("-", "")
    return w[:-1] if w.endswith("s") and w not in ("kubernetes", "devops") else w


def describes_software_work(title: str, description: str = "") -> bool:
    """A title that names no discipline whose description is about writing software."""
    if not description or not title:
        return False
    t = title.replace("_", " ")
    if HARD_NON_ENG.search(t) or NON_ENG.search(t) or is_other_engineering(t) or PHYSICAL_SECURITY.search(t)             or _TECHNICIAN.search(t) or is_technical_title(t) or _NOT_SOFTWARE_TITLE.search(t) \
            or NOT_SOFTWARE_DEVELOPER.search(t) or ai_training_gig(t, description):
        return False
    text = clean_text(description)[:12000]
    if _ABOUT_US.search(text[:400]):
        role = _ROLE_HEAD.search(text)
        if role:
            text = text[role.start():]
    return len({_code_word(m.group(1)) for m in _CODE_WORDS.finditer(text[:4000])}) >= 4


def title_verdict(title: str, description: str = "") -> tuple[float, str]:
    """(weight, which rule decided it).

    The rule name is what lets an LLM verdict be merged safely: a specific rule
    firing (non-engineering, senior, advanced degree, stale term, explicit
    early-career marker) is high-precision and keeps priority. The generic
    fallbacks are guesses, and those are where a model actually helps.
    """
    # "Software Engineering Co-op_Spring 2027": an underscore is a word
    # character, so it hides the word boundary every pattern here relies on.
    title = singular_roles(without_student_grade((title or "").replace("_", " ")))
    if HARD_NON_ENG.search(title):
        return 0.02, "non_eng"
    if ai_training_gig(title, description):
        return 0.02, "non_eng"
    # A technical discipline in the title outranks NON_ENG's broad keywords:
    # "Risk Data Engineer" is an engineer and "Financial Engineering" is
    # engineering. Without this, `finance`/`risk analyst`/`compliance` zeroed
    # real reqs at fintech and bank technology groups.
    if NON_ENG.search(title) and not names_a_discipline(title):
        return 0.02, "non_eng"
    if ops_not_build(title):
        return 0.02, "non_eng"
    # Guarding work, before the seniority rules - "Security Manager" is a
    # physical role far more often than a cyber one.
    if PHYSICAL_SECURITY.search(title) and not TECHNICAL_SECURITY.search(title):
        return 0.02, "physical_security"
    if description and PHYSICAL_LABOR.search(description[:8000]) \
            and not TECHNICAL_SECURITY.search(title) and not INFRA_TITLE.search(title):
        return 0.02, "physical_security"
    if description and not_computer_security(title, description):
        return 0.02, "physical_security"
    multi = bool(MULTI_LEVEL.search(title))
    staff = bool(CONSULTING_STAFF.search(title))
    graded = CONSULTING_STAFF.sub(" ", title) if staff else title
    if SENIOR.search(graded) and not (multi or EXPLICIT_ENTRY.search(title)):
        return 0.05, "senior"
    if ADVANCED_DEGREE.search(title):
        return 0.03, "degree"
    if PHD_TRACK_TITLE.search(title) and not bachelors_accepted(description):
        return 0.03, "degree"
    dated = past_or_early_start(title)
    if dated:
        return 0.03, dated

    is_eng = is_technical_title(title)
    if not is_eng and describes_software_work(title, description):
        # Read from the description: the generic weight, never an early-career 1.0 on the description's word.
        return 0.75, "desc_software"
    if is_eng and is_quant_research(title):
        return QUANT_RESEARCH_WEIGHT, "quant_research"
    if is_eng and multi:
        return 1.0, "multi_level"
    if is_eng and MID_WORDS.search(title) and not EXPLICIT_ENTRY.search(title):
        return MID_WEIGHT, "mid_title"
    early = (bool(EARLY_CAREER.search(title)) or staff
             or (is_eng and ASSOCIATE.search(title)))
    if is_eng and early:
        return 1.0, "early_career"
    if is_eng and MID.search(title):
        return 0.35, "mid"
    if is_eng and entry_in_description(description):
        return 1.0, "desc_entry"
    if is_eng:
        return (min(0.75 * 1.15, 1.0) if TARGET_YEAR.search(title) else 0.75), "generic_eng"
    if early:
        return 0.30, "early_other"
    return 0.15, "generic"


def title_match(title: str) -> float:
    title = singular_roles((title or "").replace("_", " "))
    if HARD_NON_ENG.search(title):
        return 0.02
    if (NON_ENG.search(title) and not names_a_discipline(title)) or ops_not_build(title):
        return 0.02
    multi = bool(MULTI_LEVEL.search(title))
    staff = bool(CONSULTING_STAFF.search(title))
    graded = CONSULTING_STAFF.sub(" ", title) if staff else title
    if SENIOR.search(graded) and not (multi or EXPLICIT_ENTRY.search(title)):
        return 0.05
    if ADVANCED_DEGREE.search(title) or PHD_TRACK_TITLE.search(title):
        return 0.03
    if past_or_early_start(title):
        return 0.03

    is_eng = is_technical_title(title)
    early = (bool(EARLY_CAREER.search(title)) or (is_eng and ASSOCIATE.search(title))
             or multi or staff)

    # Early-career markers only mean something alongside an engineering signal.
    # "Business Analyst Intern" and "Advisor Development Program" are genuinely
    # early-career and genuinely not for us.
    if is_eng and MID_WORDS.search(title) and not (multi or EXPLICIT_ENTRY.search(title)):
        score = MID_WEIGHT
    elif is_eng and early:
        score = 1.0
    elif is_eng:
        score = 0.35 if (MID.search(title) and not multi) else 0.75
    elif early:
        score = 0.30
    else:
        score = 0.15

    if TARGET_YEAR.search(title):
        score = min(score * 1.15, 1.0)
    return score


# Where a graduation requirement is stated, and every year it mentions. The
# window is read as a range rather than scanned for a single disqualifying year
# - see grad_window_excludes_target.
# Amazon writes "Expected degree conferral date between October 2027 -
# September 2029", which never says "graduate".
GRAD_CONTEXT = re.compile(r"\b(graduat\w*|conferr\w*)\b", re.I)
A_YEAR = re.compile(r"\b(20[2-3]\d)\b")
TARGET_GRAD_YEAR = GRAD_YEAR
TARGET_GRAD_MONTH = GRAD_MONTH
GRAD_KNOCKOUT = "grad_window_excludes_target"

# A class year in the title names the cohort the req hires: the GitHub lists print "New Grad 2026: Algorithm
# Developer", and Wolverine posts "Entry Level C++ Software Engineer - December 2026 Graduates" beside the Spring 2027
# one.
CLASS_YEAR_KNOCKOUT = "class_year_excludes_target"
_MONTH_OR_SEASON = (r"(?:(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
                    r"|spring|summer|fall|autumn|winter)")
_YEAR_SPAN = r"(20[2-3]\d)(?:\s*(?:[-–—/&]|to|or|and)\s*'?(20[2-3]\d))?"
_CLASS_AFTER_WORD = re.compile(
    r"\b(?:new[- ]?grad(?:uate)?s?|grads?|graduates?|class of)\b\W{0,4}"
    r"(?:" + _MONTH_OR_SEASON + r"\W+)?'?" + _YEAR_SPAN + r"\b", re.I)
_CLASS_BEFORE_WORD = re.compile(
    r"\b" + _YEAR_SPAN + r"\W{0,3}(?:new[- ]?)?(?:grad(?:uate)?s?|graduates)\b", re.I)


HIGH_SCHOOL_TITLE = re.compile(r"\bhigh[- ]school\b", re.I)


def class_year_excludes_target(title: str) -> bool:
    """True when the title names a graduating class and it is not 2027, or names high-school students as its audience."""
    title = title or ""
    if HIGH_SCHOOL_TITLE.search(title):
        return True
    years = set()
    for rx in (_CLASS_AFTER_WORD, _CLASS_BEFORE_WORD):
        for m in rx.finditer(title):
            first, last = int(m.group(1)), int(m.group(2) or m.group(1))
            years |= set(range(min(first, last), max(first, last) + 1))
    return bool(years) and TARGET_GRAD_YEAR not in years

_MONTHS = {m: i + 1 for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}
# A season is a span of months, so "Spring 2027" contains May and "Fall 2027"
# does not.
_SEASONS = {"spring": (1, 5), "summer": (6, 8), "fall": (9, 12),
            "autumn": (9, 12), "winter": (12, 12)}
A_TERM = re.compile(
    r"\b(jan\w*|feb\w*|mar\w*|apr\w*|may|jun\w*|jul\w*|aug\w*|sep\w*|oct\w*|"
    r"nov\w*|dec\w*|spring|summer|fall|autumn|winter)\.?,?\s*(?:of\s+)?'?(20[2-3]\d)\b"
    r"|\b(20[2-3]\d)\b", re.I)
OPEN_ABOVE = re.compile(r"\b(or later|or after|and later|and beyond|or beyond|onwards?|"
                        r"and after|at the earliest)\b", re.I)
OPEN_BELOW = re.compile(r"\b(by|before|prior to|not? later th[ae]n|on or before|"
                        r"or earlier|or sooner|at the latest|up to|"
                        r"(?:or|and) prior|and earlier)\b", re.I)
NEGATED_BELOW = re.compile(
    r"\b(not|no|never|cannot|can't|won't)\b[^.]{0,25}\b(before|prior to|earlier than|"
    r"until)\b|\bno earlier than\b|\bnot before\b", re.I)
START_CONTEXT = re.compile(r"\b(start\w*|begin\w*|commenc\w*|join\w*|onboard\w*)\b", re.I)
START_NEXT = re.compile(r"\W*(start\w*|begin\w*|commenc\w*|join\w*|onboard\w*)\b", re.I)


def _is_start_date(near: str, t: re.Match) -> bool:
    """A term is a start date when "start"/"join" sits right beside it in the
    SAME sentence: "Fall 2027 start date", "join us in August 2027". An F5
    req that said "graduating between December 2026 and September 2027. Must
    be able to start ..." lost its upper bound to a looser check and became
    a false knockout. The look-back is long enough for "seeking to join IMC
    full-time in February or August 2027" (an IMC req) to read as the start
    date it is."""
    before = near[max(0, t.start() - 45):t.start()].rsplit(".", 1)[-1]
    # After the term the start word must be the very next word ("Fall 2027
    # start date"); "June 2027 to join our team" is a graduation bound with
    # a purpose clause after it (OneImaging), not a start date.
    after = near[t.end():t.end() + 14].split(".", 1)[0]
    return bool(START_CONTEXT.search(before) or START_NEXT.match(after))
FALL_ENROLMENT = re.compile(
    r"\b(enrol\w+|return\w*|continuing)\b[^.]{0,80}\bfall\s*(?:of\s*|semester\s*)?'?" + str(GRAD_YEAR) + r"\b|"
    r"\bfall\s*(?:of\s*)?'?" + str(GRAD_YEAR) + r"\b[^.]{0,40}\b(enrol\w+|return\w*)\b", re.I)


def _term_bounds(m: re.Match) -> tuple[tuple[int, int], tuple[int, int]]:
    """((year, first_month), (year, last_month)) for one matched term."""
    if m.group(3):
        y = int(m.group(3))
        return (y, 1), (y, 12)
    word, y = m.group(1).lower(), int(m.group(2))
    if word in _SEASONS:
        lo, hi = _SEASONS[word]
        return (y, lo), (y, hi)
    mo = _MONTHS[word[:3]]
    return (y, mo), (y, mo)


def grad_window_excludes_target(description: str,
                                target: tuple[int, int] = (TARGET_GRAD_YEAR,
                                                           TARGET_GRAD_MONTH)) -> bool:
    """True only when every stated graduation window rules the target out."""
    windows = _grad_windows(description)
    if not windows:
        return False
    return all(not (lo <= target <= hi) for lo, hi in windows)


def grad_window_names_target(description: str,
                             target: tuple[int, int] = (TARGET_GRAD_YEAR,
                                                        TARGET_GRAD_MONTH)) -> bool:
    return any(lo <= target <= hi and lo != (0, 0) and hi != (9999, 12)
               for lo, hi in _grad_windows(description))


# Where a graduation requirement's sentence or bullet ends. Descriptions are often one line with their bullets run
# together, so a bullet's first word ends the one before it ("... May 2028 Must be available ... in 2027"; "... June
# 2029 Passion for solving problems by ..."). A full stop ends a sentence only after a word or a number, never after a
# month's own short form ("Dec. 2027") or inside "e.g." and "U.S.".
_CLAUSE_END = re.compile(r"(?:(?<=[a-z]{3})|(?<=\d)|(?<=\)))(?<!\b[Jj]an)(?<!\b[Ff]eb)(?<!\b[Mm]ar)(?<!\b[Aa]pr)"
                         r"(?<!\b[Aa]ug)(?<!\b[Ss]ep)(?<!\b[Ss]ept)(?<!\b[Oo]ct)(?<!\b[Nn]ov)(?<!\b[Dd]ec)\.(?=\s+[A-Z])"
                         r"|[•●▪;]|\b(?=(?:Must|Should|Available|Availability|Minimum|Preferred|Required|"
                         r"Requirements|Qualifications|Responsibilities|Passion|Experience|Experienced|Ability|Excellent|"
                         r"Proficient|Proficiency|Strong|Knowledge|Familiarity|Interest|Demonstrated|Able)\b)")
_PAIRED_TERM = re.compile(r"\b(spring|summer|fall|autumn|winter|january|february|march|april|may|june|july|august|"
                          r"september|october|november|december)\s*(?:/|-|–|\bor\b|\band\b|&)\s*(spring|summer|fall|autumn|"
                          r"winter|january|february|march|april|may|june|july|august|september|october|november|december)"
                          r"\s*(?:of\s+)?'?(20[2-3]\d)\b", re.I)


def _grad_windows(description: str) -> list[tuple[tuple[int, int], tuple[int, int]]]:
    windows = []
    for m in GRAD_CONTEXT.finditer(description):
        # The window is stated alongside the word, either side of it, within the requirement's own sentence or bullet.
        before = description[max(0, m.start() - 80):m.start()]
        cuts = [c.end() for c in _CLAUSE_END.finditer(before)]
        after = description[m.end():m.end() + 150]
        end = _CLAUSE_END.search(after)
        near = (before[cuts[-1]:] if cuts else before) + m.group(0) + (after[:end.start()] if end else after)
        near = _PAIRED_TERM.sub(r"\1 \3 or \2 \3", near)        # "spring/summer of 2027" is both
        # A month or season that sits next to "start"/"begin" is a start
        # date, not a graduation bound, and is left out of the window.
        terms = [t for t in A_TERM.finditer(near) if not _is_start_date(near, t)]
        if not terms:
            continue
        bounds = [_term_bounds(t) for t in terms]
        lo = min(b[0] for b in bounds)
        hi = max(b[1] for b in bounds)
        if NEGATED_BELOW.search(near):
            hi = (9999, 12)          # "not before X": X is the floor
        elif OPEN_BELOW.search(near):
            lo = (0, 0)
        if OPEN_ABOVE.search(near):
            hi = (9999, 12)
        windows.append((lo, hi))
    return windows


RETURN_KNOCKOUT = "must_return_to_school"

STUDENT_ROLE = re.compile(
    r"\b(interns?|internships?|co-?ops?|students?|summer (analyst|associate)s?)\b", re.I)
_SCHOOL = re.compile(
    r"\b(school|college|universit\w+|campus|classes|semesters?|quarters?|terms?|trimesters?|"
    r"academic|degree[\s-]*(seeking\s+)?program|studies|study|coursework|enrol\w+|education)\b",
    re.I)
# "attend": HII Ingalls' "Attend a college/university ... in the fall
# following the internship" and the CIA's "Attending school on a full-time
# basis before/following this internship".
_CARRY_ON = re.compile(
    r"\b(return\w*|remain\w*|continu\w+|left|additional|another|at least one|one more|resum\w+|"
    r"attend\w*)\b", re.I)
# Remaining school time stated with no "after the internship" (NSA: "a
# college junior, senior, or graduate student with at least one semester
# remaining").
_TERMS_REMAINING = re.compile(
    r"\b(at least|a minimum of|minimum of)\s+(one|1|a|an|two|2)\s+(additional\s+|more\s+|"
    r"full[- ]time\s+|full\s+)?(academic\s+)?(semesters?|quarters?|terms?|trimesters?|years?)\s+"
    r"(of\s+(school|study|studies|coursework|classes|academic\s+study|undergraduate\s+study)\s+)?"
    r"(remaining|left|to complete)\b", re.I)
# A cohort named for a later class: MFS's "rising seniors (class of 2028)".
_CLASS_OF = re.compile(r"\bclass of '?(20\d\d)\b", re.I)
_AFTER_INTERNSHIP = re.compile(
    r"\b(after|following|upon|post|once|at the (end|conclusion|completion) of)\s+"
    r"(the\s+|your\s+|this\s+|their\s+)?((completion|conclusion|end)\s+of\s+(the\s+|your\s+|this\s+)?)?"
    r"([\w/-]+\s+){0,3}?(internship|co-?op|work\s+term|assignment|program(me)?)\b", re.I)
# Money and travel clauses mention going back to school without requiring it:
# GE Vernova reimburses "returning to school/home upon completion of the
# assignment", and offer letters go to interns "who return to school".
_NOT_A_REQUIREMENT = re.compile(
    r"\b(reimburs\w*|expens\w*|expenditure\w*|relocat\w*|travel\w*|housing|lodging|"
    r"stipend|bonus|salary|offers?|opportunit\w*|may (continue|return|extend|convert))\b",
    re.I)
_ENROLLED_DURING = re.compile(
    r"\b(remain|be|stay|being)\s+(currently\s+|actively\s+|continuously\s+)?enrolled\b[^.;\n]{0,60}?"
    r"\b(throughout|during|for\s+the\s+(duration|entirety|length)\s+of|"
    r"through\s+(the\s+)?(completion|end|conclusion)\s+of)\s+"
    r"(the\s+|your\s+|this\s+)?([\w-]+\s+){0,2}?(internship|co-?op|program(me)?|assignment|work\s+term)\b"
    r"|\bnot\s+(have\s+)?graduat\w*\s+(before|prior\s+to)\s+the\s+(start|beginning|end|completion|"
    r"conclusion)\s+of\s+(the\s+|your\s+)?(internship|co-?op|program(me)?)\b", re.I)
# "Rising junior or senior" in a summer-2027 req means the class of 2028 and
# later. "rising senior (graduating in 2027)" is a 2026 req and is left alone.
_RISING = re.compile(
    r"\brising\s+(sophomores?|juniors?|seniors?|(second|third|fourth|final)[\s-]years?|2nd|3rd|4th)\b",
    re.I)
# "Rising" is only a requirement when the sentence states one.
_RISING_FRAMED = re.compile(
    r"^\W*rising\b|\b(must|required|eligib\w*|open to|seeking|looking for|qualif\w*|"
    r"candidates?|applicants?|education|enrolled|pursuing|working towards|standing)\b", re.I)
_NEGATED = re.compile(r"\b(cannot|can't|not|never|no longer)\b[^.]{0,20}$", re.I)
_PART_TIME_SCHOOL_YEAR = re.compile(
    r"\b(part[- ]time|school[- ]year|academic[- ]year|during the (semester|school year|academic year))\b",
    re.I)
_TERM = re.compile(
    r"\b(spring|summer|fall|autumn|winter)\s*(?:semester\s*|term\s*|of\s*)?'?(20[2-3]\d)\b"
    r"|\b(20[2-3]\d)\s+(spring|summer|fall|autumn|winter)\b", re.I)
_TERM_END = {"spring": 5, "summer": 8, "fall": 12, "autumn": 12, "winter": 4}
# A requirement listed as "preferred" is not a requirement.
_PREFERRED_HEAD = re.compile(
    r"\b(preferred|nice[- ]to[- ]haves?|bonus points|desired|pluses|a plus)\b", re.I)
_REQUIRED_HEAD = re.compile(
    r"\b(required|requirements|minimum|basic|must[- ]haves?|eligibility|what you need|you must)\b",
    re.I)
_MUST = re.compile(r"\b(must|required|requirement|eligib\w*)\b", re.I)
_SENTENCE = re.compile(r"(?<=[.!?;])\s+|\s*[\r\n]+\s*|\s+[•·*]\s+|\s+-\s+(?=[A-Z])")


def _term_ends(text: str) -> list[tuple[int, int]]:
    out = []
    for m in _TERM.finditer(text):
        season = (m.group(1) or m.group(4)).lower()
        year = int(m.group(2) or m.group(3))
        out.append((year, _TERM_END[season]))
    return out


def _in_preferred_section(text: str, pos: int) -> bool:
    window = text[max(0, pos - 700):pos]
    pref = [m.end() for m in _PREFERRED_HEAD.finditer(window)]
    req = [m.end() for m in _REQUIRED_HEAD.finditer(window)]
    return bool(pref) and (not req or pref[-1] > req[-1])


def must_return_to_school(description: str, title: str = "",
                          target: tuple[int, int] = (TARGET_GRAD_YEAR,
                                                     TARGET_GRAD_MONTH)) -> bool:
    if not description:
        return False
    title = (title or "").replace("_", " ")
    if title and not STUDENT_ROLE.search(title) \
            and not re.search(r"\b(internship|co-?op)\b", description[:1500], re.I):
        return False
    body = description[:20000]
    terms = _term_ends(f"{title} {body[:4000]}")
    last_term_before_final_semester = (target[0] - 1, 12)
    classes = [int(y) for y in _CLASS_OF.findall(f"{title} {body}")]
    if classes and min(classes) > target[0]:
        return True

    for sentence in _SENTENCE.split(body):
        if len(sentence) < 20:
            continue
        hard = bool(_MUST.search(sentence))
        at = max(body.find(sentence), 0)
        for m in _AFTER_INTERNSHIP.finditer(sentence):
            near = sentence[max(0, m.start() - 160):m.end() + 40]
            if not (_SCHOOL.search(near) and _CARRY_ON.search(near)):
                continue
            if _NOT_A_REQUIREMENT.search(sentence):
                continue
            # The heading can open the same line: "Preferred: ... intent to return to school after the internship".
            if not hard and _in_preferred_section(body, at + m.start()):
                continue
            if terms and all(t <= last_term_before_final_semester for t in terms):
                continue
            return True
        remaining = _TERMS_REMAINING.search(sentence)
        # Southwest's "At least 3 semesters remaining ... is preferred" is a preference.
        if remaining and not _NOT_A_REQUIREMENT.search(sentence) \
                and not re.search(r"\bpreferred\b", sentence, re.I) \
                and not _in_preferred_section(body, at + remaining.start()) \
                and not (terms and all(t <= last_term_before_final_semester for t in terms)):
            return True
        during = _ENROLLED_DURING.search(sentence)
        if during and not _NEGATED.search(sentence[:during.start()]):
            if terms and all(t <= target for t in terms):
                continue
            if not terms and _PART_TIME_SCHOOL_YEAR.search(f"{title} {body[:4000]}"):
                continue
            return True
        rising = _RISING.search(sentence)
        if rising and _RISING_FRAMED.search(sentence) \
                and not re.search(rf"\b{GRAD_YEAR}\b|\bpreferred\b", sentence, re.I) \
                and not _in_preferred_section(body, at + rising.start()):
            return True
    return False


# An active clearance the applicant must already hold.
CLEARANCE_KNOCKOUT = "requires_active_clearance"
_CL_LEVEL = r"(?:ts\s*/\s*sci|top[- ]secret|secret|ts(?=\s+clearance)|(?:security\s+)?clearance)"
_CL_STRICT = r"(?:ts\s*/\s*sci|top[- ]secret|secret)"
_CL_ISSUER = r"(?:(?:us|dod|doe|dhs|government|federal|interim|final)\s+)*"
_HELD_CLEARANCE = re.compile(
    rf"\b(?:active|current|existing|valid)(?:\s*/\s*(?:active|current))?\s+{_CL_ISSUER}{_CL_LEVEL}\b"
    rf"|\b(?:must|required to|needs? to)\s+(?:currently\s+)?(?:have|hold|possess|maintain)\s+(?:and\s+maintain\s+)?"
    rf"(?:an?\s+)?{_CL_ISSUER}{_CL_STRICT}\b"
    rf"|\b(?:currently\s+)?(?:holds?|holding|possess(?:es)?)\s+an?\s+{_CL_ISSUER}{_CL_STRICT}\b"
    rf"|\b(?:ts\s*/\s*sci|top[- ]secret)(?:\s+clearance)?\s+(?:with|w/)\s*(?:an?\s+)?(?:active\s+|current\s+)?"
    rf"(?:full[- ]scope\s+|ci\s+|counterintelligence\s+)?poly"
    rf"|\bclearance(?:\s+requirements?|\s+level|\s+required)?\s*:\s*(?:active\s+)?{_CL_ISSUER}{_CL_STRICT}\b"
    rf"|\bts(?:\s*/\s*sci)?\s+clearance\s+with\s+(?:[\w-]+\s+){{0,3}}poly"
    rf"|\b{_CL_STRICT}\s+(?:security\s+)?clearance\s+(?:is\s+)?(?:required|mandatory)\b",
    re.I)
# Words just before the match that make it something to get, not to hold.
_CL_TO_GET = re.compile(
    r"(?:obtain|acquire|get|attain|granted|eligib\w*(?:\s+(?:for|to))?|(?:ability|able) to(?:\s+maintain)?|sponsor\w*|"
    r"process(?:ing)?\s+for|apply\s+for|upgrade\s+to|investigation\s+for|or)"
    r"(?:\s+and(?:\s+(?:maintain|hold|keep))?)?\s+(?:an?\s+|the\s+)?" + _CL_ISSUER + r"$", re.I)
# An alternative or a denial near the match.
_CL_ALTERNATIVE = re.compile(
    r"\b(?:or|and/or)\s+(?:the\s+)?(?:ability|able|eligib\w*|willing\w*|obtain\w*)\b|\bnot\s+(?:required|necessary|needed)\b|"
    r"\bno\s+(?:(?:active|current|security)\s+)*clearance\b|\bdoes\s+not\s+require\b|\bnot\s+a\s+requirement\b",
    re.I)
# A preference right beside the match ("Active TS/SCI preferred"), not the next heading ("Preferred Qualifications").
_CL_PREFERENCE = re.compile(
    r"\b(?:preferred|desired|desirable|a\s+plus|nice[- ]to[- ]have|bonus|ideally|preference)\b"
    r"(?!\s*(?:qualifications?|skills|experience|requirements?|education|certifications?|knowledge|points?|:))", re.I)
_CL_HEADING = re.compile(r"clearance(?:\s+requirements?|\s+level)?\s*:\s*(?:must\s+(?:have|hold|possess)\s+)?(?:an?\s+)?$",
                         re.I)
_CL_CITIZEN = re.compile(r"citizen(?:ship)?(?:\s+status)?\s+(?:is|are|will be)\s+$", re.I)
_CL_TYPE_LINE = re.compile(r"clearance\s+type\s*:\s*(?:dod\s+)?$", re.I)
# "monitors active clearance statuses" is a duty, not a requirement.
_CL_DUTY = re.compile(r"^\s+(?:status\w*|holders?|records?|files?|tracking|requests?|process\w*|investigat\w*|"
                      r"adjudicat\w*|data\w*|rosters?|actions?|paperwork|lists?|verification)\b", re.I)
_CLEARED_TITLE = re.compile(
    r"\bts\s*/\s*sci\b|\btop[- ]secret\b|\bsecret\s+clearance\b|\bcleared\b|\bpolygraph\b|\bw/\s*poly\b|"
    r"\bfull[- ]scope\b|\bci\s+poly\b", re.I)
_CL_AT_START = re.compile(
    r"\bto\s+start\b|\b(?:before|prior\s+to)\s+(?:the\s+|your\s+)?(?:start(?:ing)?(?:\s+date)?|first\s+day|"
    r"day\s+(?:one|1))\b|\b(?:at|upon|by|as\s+of)\s+(?:the\s+|your\s+|time\s+of\s+)?(?:start\s+date|start\s+of\s+"
    r"(?:employment|work)|start\b|hire\b|date\s+of\s+hire)|\b(?:on|after|by)\s+(?:your\s+)?(?:day\s+(?:one|1)|"
    r"first\s+day)\b", re.I)
_CL_AT_APPLY = re.compile(
    r"\bcurrently\b|\b(?:at|by|upon)\s+(?:the\s+)?(?:time\s+of\s+)?(?:application|applying|submission)\b|"
    r"\bto\s+(?:apply|be\s+considered)\b|\bfor\s+consideration\b|\bprior\s+to\s+(?:application|applying)\b", re.I)
# Lists of extras under other names.
_CL_EXTRAS_HEAD = re.compile(r"\bstand\s+out\b|\babove\s+and\s+beyond\b|\bimpressive\s+if\b|\bsets?\s+you\s+apart\b",
                             re.I)


def _plain(text: str) -> str:
    """Tags and entities out, "U.S." as "US" so the sentence splitter keeps it whole."""
    if "<" in text or "&" in text:
        import html as _html
        text = _html.unescape(re.sub(r"<[^>]+>", " ", text))
    return re.sub(r"\bU\.\s?S\.(?:\s?A\.)?", "US", text)


def _label_eased(label: str, body: str) -> bool:
    """A "Clearance: Secret" label names a level; the posting then says that level is preferred, or only that one must
    be able to get it (Synectic: "Active Secret clearance preferred; candidates must be eligible to obtain ...")."""
    # "Secret" is not "Top Secret": AGE's "Clearance: Secret ... Top Secret clearance preferred" still wants Secret
    level = r"(?<!top )(?<!top-)\b" + re.escape(label.rsplit(":", 1)[-1].strip())
    return bool(re.search(rf"{level}\s+(?:security\s+)?clearance\s+(?:is\s+)?preferred\b|\b(?:eligib\w*|ability|able)"
                          rf"\s+to\s+(?:obtain|acquire|get)(?:\s+and\s+maintain)?\s+an?\s+{level}\s+(?:security\s+)?"
                          rf"clearance\b", body, re.I))


def _in_extras(text: str, pos: int) -> bool:
    window = text[max(0, pos - 2000):pos]
    extras = [m.end() for m in _CL_EXTRAS_HEAD.finditer(window)]
    req = [m.end() for m in _REQUIRED_HEAD.finditer(window)]
    return bool(extras) and (not req or extras[-1] > req[-1])


def clearance_requirement(description: str, title: str = "") -> str | None:
    """The words that require a clearance the applicant already holds, or None."""
    if title and _CLEARED_TITLE.search(title) and not _CL_AT_START.search(title):
        return f"title: {title}"
    if not description:
        return None
    body = _plain(description[:30000])
    for sentence in _SENTENCE.split(body):
        if len(sentence) < 8:
            continue
        at = max(body.find(sentence), 0)
        for m in _HELD_CLEARANCE.finditer(sentence):
            before = sentence[max(0, m.start() - 60):m.start()]
            if _CL_TO_GET.search(before) or _CL_DUTY.search(sentence[m.end():m.end() + 30]):
                continue
            # RTX: "Security Clearance Type: DoD Clearance: Secret" names the kind; the "Security Clearance Status:"
            # after it says whether it must be held ("Active and existing security clearance required on/after day 1")
            # or got ("Ability to obtain INTERIM ... prior to start date"). "Note: US Citizenship is required to
            # maintain a Top Secret Clearance": the sentence requires citizenship, not a clearance already held.
            if _CL_CITIZEN.search(before):
                continue
            if _CL_TYPE_LINE.search(before):
                continue
            if _CL_ALTERNATIVE.search(sentence[m.start():m.end() + 70]):
                continue
            if _CL_AT_START.search(sentence[max(0, m.start() - 100):m.end() + 110]) \
                    and not _CL_AT_APPLY.search(sentence):
                continue
            if m.group(0).lower().startswith("clearance") and "active" not in m.group(0).lower() \
                    and _label_eased(m.group(0), body):
                continue
            # "Active Secret clearance (TS preferred)": the bracket prefers a higher level; the Secret stays.
            # The window reads on past its end so "Preferred qualif..." is still seen as a heading.
            near = sentence[max(0, m.start() - 30):m.end() + 30]
            more = sentence[max(0, m.start() - 30):m.end() + 60]
            near_end = len(re.sub(r"\([^)]*\)", " ", near))
            if any(p.start() < near_end for p in _CL_PREFERENCE.finditer(re.sub(r"\([^)]*\)", " ", more))):
                continue
            heading = (m.group(0).lower().startswith("clearance") or bool(_CL_HEADING.search(before))
                       or bool(_CL_HEADING.search(body[max(0, at - 40):at])))
            hard = heading or bool(_MUST.search(sentence[max(0, m.start() - 30):m.end() + 60]))
            if not hard and (_in_preferred_section(body, at + m.start()) or _in_extras(body, at + m.start())):
                continue
            return sentence[max(0, m.start() - 60):m.end() + 60].strip()
    return None


# A language besides English the posting requires.
_LANGUAGE = (r"(?:Mandarin(?:\s+Chinese)?|Cantonese|Chinese|Spanish|Japanese|Korean|French|German|Portuguese|Arabic|"
             r"Russian|Hindi|Italian|Vietnamese|Dutch|Hebrew|Polish|Turkish|Thai)")
_LANG_IN_TITLE = re.compile(
    rf"\b(?i:bilingual)\b[\s:(–—-]*(?:(?i:in)\s+)?(?:(?i:english)\s*(?:/|&|,|(?i:and))\s*)?({_LANGUAGE})\b"
    rf"|\b({_LANGUAGE})[\s-]*(?i:speaking|speaker|required|bilingual|fluent|fluency)\b")
_LANG_FLUENCY = re.compile(
    rf"\b(?i:fluent|fluency|native|bilingual|business[- ]level|proficient|proficiency)\b[^.;:!?]{{0,25}}?\b({_LANGUAGE})\b")
_LANG_REQUIRED = re.compile(
    rf"\b({_LANGUAGE})\b(?:\s*(?:\([^)]*\)|(?i:language|skills?|fluency|proficiency|speaking|written|spoken|verbal|"
    rf"and|english|is|are|would be|will be)\b|[&,/]))*\s*(?i:required|mandatory|a must|essential)\b")
_LANG_SOFT = re.compile(
    rf"(?i:\b(?:prefer\w*|nice[- ]to[- ]have|plus|bonus|advantag\w*|desir\w*|ideal\w*|optional\w*|helpful|beneficial|"
    rf"asset|valuable|useful|may be|welcomed?|encouraged|not (?:a )?require\w*|one of|one or more|at least one|either|any of|such as|"
    rf"or other|another)\b|\band/or\b|e\.g\.)|\b(?i:or)\s+(?:{_LANGUAGE}|(?i:english))\b|\b(?i:english)\s+(?i:or)\b"
    rf"|\b(?i:no|not)\s+{_LANGUAGE}\b")


def required_language(title: str, description: str = "") -> str | None:
    """The language other than English a posting requires, or None."""
    if (m := _LANG_IN_TITLE.search(title or "")) and not _LANG_SOFT.search(title or ""):
        return next(g for g in m.groups() if g)
    body = html.unescape(re.sub(r"<(?:br|/p|/li|/h\d|/div)\b[^>]*>", ". ", description or ""))
    body = re.sub(r"<[^>]+>", " ", body)
    for sentence in re.finditer(r"[^.;!?•\n]+", body):
        s = sentence.group(0)
        m = _LANG_FLUENCY.search(s) or _LANG_REQUIRED.search(s)
        # "Bilingual English and Spanish. (preferred)": the softener may stand just past the full stop
        after = re.match(r"\W{0,4}\([^)]{0,30}\)", body[sentence.end():sentence.end() + 40])
        if m and not _LANG_SOFT.search(s + (after.group(0) if after else "")) \
                and not _in_extras(body, sentence.start()):
            return m.group(1)
    return None


def active_clearance_required(description: str, title: str = "") -> bool:
    """True when the posting requires a clearance the applicant already holds."""
    return clearance_requirement(description, title) is not None


def find_knockouts(description: str, title: str = "") -> list[str]:
    found = [CLASS_YEAR_KNOCKOUT] if class_year_excludes_target(title) else []
    if active_clearance_required(description or "", title):
        found.append(CLEARANCE_KNOCKOUT)
    if not description:
        return found
    body = description[:20000]
    found += [name for name, pat in KNOCKOUTS if pat.search(body)]
    if advanced_degree_required(body):
        found.append(ADVANCED_DEGREE_KNOCKOUT)
    if grad_window_excludes_target(body) or FALL_ENROLMENT.search(body):
        found.append(GRAD_KNOCKOUT)
    if must_return_to_school(body, title):
        found.append(RETURN_KNOCKOUT)
    from . import hardqual
    hard = hardqual.knockout(title, body)
    if hard:
        found.append(hard)
    return found


def tier_weight(tiers: str | None) -> float:
    if not tiers:
        return 0.10
    return max((TIER_WEIGHT.get(t.strip(), 0.05) for t in tiers.split(",") if t.strip()),
               default=0.10)


def best_tier(tiers: str | None) -> str:
    if not tiers:
        return "?"
    parts = [t.strip() for t in tiers.split(",") if t.strip()]
    return max(parts, key=lambda t: TIER_WEIGHT.get(t, 0), default="?")


# Security-routed postings never score below this company weight - see score_row.
SEC_FLOOR = 0.25
# Data center, server and cloud titles get the same floor. Their employers sit in tier D (0.15), where a fresh
# technician posting peaked near 0.37 and never reached "Apply today".
INFRA_FLOOR = 0.25

DATA_ENG = re.compile(
    r"\b((data|analytics|etl|elt|pipeline|database|bi|big data) engineer\w*|"
    r"data (platform|infrastructure|pipeline|warehouse|warehousing|integration) \w+|"
    r"(etl|analytics) develop\w+)\b", re.I)
QA_TEST = re.compile(
    r"\b(qa|quality assurance|quality engineer\w*|test|tester|testing|sdet|"
    r"verification|validation)\b", re.I)
HARDWARE = re.compile(
    r"\b(hardware|firmware|embedded|fpga|asic|rtl|silicon|electrical|circuit|pcb|"
    r"vlsi|analog|rf|radar|avionics|mechatronics|cnc|plc|machining|"
    # "Chip Design" alone is not: "Rust Software Engineer Intern - Chip Design Tools" is software work.
    r"digital design|physical design|ic design|chip design engineer\w*|soc design|dft|design for test\w*|signal integrity|"
    r"mixed[- ]signal)\b", re.I)
AI_ML = re.compile(
    r"\b(machine learning|deep learning|ml|ai|aiml|a\.i\.|artificial intelligence|llms?|genai|"
    r"generative ai|agentic|computer vision|nlp|inference|gpu|cuda|mlops|"
    r"model (serving|optimization|performance|training)|quantization|hpc|"
    r"high[- ]performance computing)\b", re.I)
# Engineering disciplines a CS graduate is not hired into by default. Firmware
# and embedded are left out on purpose: they are routinely CS jobs.
OTHER_DISCIPLINE = re.compile(
    r"\b(electrical|hardware|fpga|asic|rtl|silicon|circuits?|pcb|vlsi|analog|rf|"
    r"radar|avionics|mechatronics|power electronics|mechanical)\b", re.I)
CS_ACCEPTED = re.compile(r"(?i:\bcomputer science\b|\bcomputing\b)|\bCS\b")
DISCIPLINE_WEIGHT = 0.5


SOFTWARE_WORK = re.compile(
    r"\b(software|firmware|embedded|programm\w*|developer|simulation|algorithms?|data)\b", re.I)


OTHER_ENGINEERING = re.compile(
    r"\b(mechanical|civil|geotechnical|geolog\w*|structural|structures|aerostructures|aerospace engineer\w*|"
    r"industrial engineer\w*|industrial engineering|manufacturing|chemical engineer\w*|chemical engineering|nuclear|"
    r"propulsion|process engineer\w*|piping|hvac|mep|environmental engineer\w*|biomedical|mass properties|thermal|"
    r"stress (?:engineer\w*|analy\w*)|materials engineer\w*|metallurg\w*|petroleum|mining engineer\w*|"
    r"packaging engineer\w*|(?:manufacturing|industrial|plant|process|factory) automation|quality engineer\w*|"
    r"quality engineering|reliability engineer\w*|design reliability|mechanical design|product design engineer\w*|"
    r"drafting|revit|construction|surveying|transportation engineer\w*|water resources|electrical design|"
    r"power systems? engineer\w*|substation|facilities engineer\w*|aerodynamic\w*|optical|photonic\w*|"
    r"lifecycle engineer\w*|materials scien\w*|chemist\w*|biolog\w*)\b", re.I)
_OTHER_ENG_SOFTWARE = re.compile(
    r"\b(software|firmware|embedded|programm\w*|developer|data|algorithms?|site reliability|devops|sre|cloud|"
    r"cyber\w*|security|(?:test|qa) automation|machine learning|ml|ai|agentic|simulations?|modell?ing|computer|"
    r"computing|it|network\w*|systems? "
    r"administrat\w*)\b", re.I)


def is_other_engineering(title: str) -> bool:
    """Engineering or science outside computing, with no software work named in the title."""
    t = (title or "").replace("_", " ")
    return bool(OTHER_ENGINEERING.search(t) and not _OTHER_ENG_SOFTWARE.search(t))


def other_discipline(title: str, description: str = "") -> bool:
    """The title names a discipline other than CS and no software work, and
    the JD (when there is one) does not accept a computer science degree."""
    if not OTHER_DISCIPLINE.search(title or "") or SOFTWARE_WORK.search(title or ""):
        return False
    return not CS_ACCEPTED.search(description or "")


FAMILY_LABEL = {
    "security": "Security", "ai_ml": "AI/ML & AI infrastructure",
    "data_eng": "Data engineering", "infra": "Cloud, DevOps, SRE & data center",
    "swe": "Software (general)", "qa_test": "QA & test", "hardware": "Hardware & embedded",
    "robotics": "Robotics & autonomy",
    "systems_eng": "Systems engineering",
    "other_tech": "Other technical",
    "other_engineering": "Other engineering (mechanical, civil, manufacturing...)", "non_tech": "Not engineering",
}
DEFAULT_FAMILY_FLOORS = {"security": SEC_FLOOR, "infra": INFRA_FLOOR,
                         "ai_ml": 0.25, "data_eng": 0.20, "robotics": 0.25}
_family_floors: dict | None = None


def family_floors() -> dict:
    """Company-weight floor per role family, from sources.yaml when it says so."""
    global _family_floors
    if _family_floors is None:
        floors = dict(DEFAULT_FAMILY_FLOORS)
        try:
            from . import config
            override = (config.load().get("role_focus") or {}).get("floors") or {}
            floors.update({k: float(v) for k, v in override.items()})
        except Exception:           # noqa: BLE001 - a bad config must not stop scoring
            pass
        _family_floors = floors
    return _family_floors


_EMBEDDED_WORD = re.compile(r"\b(embedded|firmware)\b", re.I)
_SOFTWARE_WORD = re.compile(r"\b(software|programm\w*|developer)\b", re.I)


def embedded_software(title: str, description: str = "") -> bool:
    """An embedded or firmware title whose work is software (see _EMBEDDED_WORD). An "Embedded Systems" title that
    names no software stays hardware; a firmware title counts when the description takes computer science."""
    t = title or ""
    if not _EMBEDDED_WORD.search(t) or HARDWARE.search(_EMBEDDED_WORD.sub(" ", t)):
        return False
    if _SOFTWARE_WORD.search(t):
        return True
    return bool(re.search(r"\bfirmware\b", t, re.I) and CS_ACCEPTED.search(clean_text(description or "")[:8000]))


_ROBOTICS_CORE = re.compile(
    r"\b(robot\w*|autonom\w*|drones?|uavs?|uas|c-uas|counter-uas|unmanned|perception|motion planning|path planning|"
    r"slam|localization|manipulation|embodied|humanoids?|teleop\w*|gnc|guidance|flight software|flight controls?|"
    r"mechatronic\w*|ros2?|sensor fusion|state estimation)\b", re.I)
_SOFTWARE_ROLE = re.compile(r"\bsoftware (?:engineer\w*|developer|interns?(?:hip)?|development)\b", re.I)

_AI_WORD = re.compile(r"\b(ai|a\.i\.|artificial intelligence|genai|gen ai|generative ai)\b", re.I)
_AI_BESIDE_BUSINESS = re.compile(
    r"\b(hr|human resources|people|operations|transformation|enablement|adoption|literacy|strategy|business|"
    r"marketing|sales|finance|legal|policy|governance|communications|change management|it support|help ?desk)\b",
    re.I)
_ENGINEERING_NOUN = re.compile(
    r"\b(engineer\w*|engineering|developer|scientists?|research\w*|software|programmer|ml|machine learning|data)\b",
    re.I)

_CHIP_POWER = re.compile(
    r"\b(analog|mixed[- ]signal|ic design|physical design|asic|rtl|vlsi|pcb|power electronics|"
    r"(?:low|medium|high)[- ]voltage|voltage|power semiconductors?|power devices?|silicon photonics)\b", re.I)
_ML_WORK = re.compile(r"\b(machine learning|ml engineer\w*|data scien\w*|scientists?)\b", re.I)

_AI_MODEL_WORK = re.compile(
    r"\b(reinforcement learning|rl|post[- ]?training|pre[- ]?training|mid[- ]?training|pretraining|foundation models?|"
    r"language models?|model engineer\w*|interpretability)\b", re.I)
# Systems engineering: "Systems Engineer I", "Associate Systems Engineer", "Systems Engineering Intern" were other
# technical work, which the bot skips. A systems engineer named for servers, networks or the cloud is infrastructure;
# field service stays other technical work.
SYSTEMS_ENG = re.compile(r"\bsystems? engineer(?:s|ing)?\b", re.I)
_SYSTEMS_INFRA = re.compile(r"\b(cloud|linux|unix|windows|network\w*|vmware|server|storage|azure|aws)\b", re.I)
_FIELD_SERVICE = re.compile(r"\bfield (?:service|support)\b", re.I)
# Systems engineering of physical things is other engineering unless it names software.
_SYSTEMS_PHYSICAL = re.compile(
    r"\b(magnetics?|mems|optics?|optical|photonics?|fluids?|thermal|propulsion|structures?|structural|mechanical|"
    r"body controls?|chassis|powertrain|power|energy|battery|batteries|electrical|electronics?|rf|antennas?|analog|"
    r"hvac|vehicle|in-vehicle|hydraulics?|pneumatics?|vacuum|cryogenics?)\b", re.I)
_RESEARCH_ROLE = re.compile(r"\bresearch (?:engineer|scientist)s?\b", re.I)
_TRADING_WORD = re.compile(r"\b(options|trading|quant|quantitative|derivatives|market making|systematic)\b", re.I)
_ML_DESC = re.compile(
    r"\b(machine learning|deep learning|neural networks?|reinforcement learning|large language models?|llms?|"
    r"transformers?|pytorch|jax|tensorflow|foundation models?|pre-?training|post-?training|fine-?tuning|"
    r"computer vision|natural language processing)\b", re.I)
_OPS_TECH = re.compile(r"\b(technicians?|systems? administrat\w*|sys ?admins?|help ?desk|desktop support)\b", re.I)


def role_family(title: str, description: str = "") -> str:
    """Which family of work the title names. One of FAMILY_LABEL's keys."""
    title = singular_roles((title or "").replace("_", " "))
    readings = _readings(title)
    if HARD_NON_ENG.search(title) or (NON_ENG.search(title) and not names_a_discipline(title)):
        return "non_tech"
    if PHYSICAL_SECURITY.search(title) and not TECHNICAL_SECURITY.search(title):
        return "non_tech"
    if ai_training_gig(title, description):
        return "non_tech"
    if is_other_engineering(title):
        return "other_engineering"
    if _PRODUCTION_ENGINEER.search(title) and not _PRODUCTION_TECH.search(title) and description \
            and code_words(description) < 3:
        return "other_engineering"
    if not is_technical_title(title):
        if not describes_software_work(title, description):
            return "non_tech"
        # "Hardware Lab Engineer Intern", "Firmware Intern", "Physical Design & DFT Intern": hardware work that the
        # description reads as code.
        hw = (HARDWARE.search(title) and not embedded_software(title, description)) \
            or re.search(r"\b(physical design|chip|soc|hw)\b", title, re.I)
        return "hardware" if hw else "swe"
    if _CHIP_POWER.search(title) and not (_SOFTWARE_WORD.search(title) or _ML_WORK.search(title)):
        return "hardware"
    if route_variant(title, "") == "SEC" and is_technical_security(title, description):
        return "security"
    if _AI_WORD.search(title) and _AI_BESIDE_BUSINESS.search(title) and not _ENGINEERING_NOUN.search(title):
        return "other_tech"
    if DATA_ENG.search(title):
        return "data_eng"
    if _RESEARCH_ROLE.search(title) and not AI_ML.search(title) and not is_robotics_title(title):
        # "Research Engineer (Options)" is quant development; a research engineer or scientist whose description
        # trains or evaluates models is AI/ML work. Otherwise it stays other technical work.
        if _TRADING_WORD.search(title):
            return "swe"
        if description and len({m.lower() for m in _ML_DESC.findall(clean_text(description)[:8000])}) >= 2:
            return "ai_ml"
    if AI_ML.search(title):
        return "ai_ml"
    if _AI_MODEL_WORK.search(title) and not is_robotics_title(title):
        return "ai_ml"
    if _OPS_TECH.search(title):
        return "other_tech"
    if any(is_infra_role(t) or TRADING_PRODUCTION.search(t) for t in readings):
        return "infra"
    if is_robotics_title(title) and (_ROBOTICS_CORE.search(title) or not _SOFTWARE_ROLE.search(title)):
        return "robotics"
    if QA_TEST.search(title):
        return "qa_test"
    if HARDWARE.search(title) and not embedded_software(title, description):
        return "hardware"
    if SYSTEMS_ENG.search(title) and not _FIELD_SERVICE.search(title):
        if _SYSTEMS_PHYSICAL.search(title) and not _SOFTWARE_WORD.search(title):
            return "other_engineering"
        return "infra" if _SYSTEMS_INFRA.search(title) else "systems_eng"
    if any(VARIANT_PATTERNS[3][1].search(t) or TECHNICAL_ENG.search(t)
           or TECH_PROGRAM.search(t) for t in readings):
        return "swe"
    return "other_tech"


def is_entry_level_title(title: str, company: str | None = None) -> bool:
    """The title alone marks the job as an internship, new-grad or entry-level
    req - the same reading title_verdict gives it. Used by the dashboard's
    "Entry level & internships only" filter so the filter and the score agree.
    With `company`, a Wall Street bank's mid-level Associate rank is not, and
    nor is its Summer Associate graduate program."""
    title = (title or "").replace("_", " ")
    if company and bank_graduate_program(company, title):
        return False
    if MULTI_LEVEL.search(title) or EXPLICIT_ENTRY.search(title) \
            or EARLY_CAREER.search(title) or CONSULTING_STAFF.search(title):
        return True
    if company and bank_rank_associate(company, title):
        return False
    return bool(ASSOCIATE.search(title) and is_technical_title(title))


MID_WEIGHT = 0.35


def _company(row) -> str | None:
    try:
        return row["company"]
    except (KeyError, IndexError, TypeError):
        return None


# Rules precise enough that a model verdict must not override them. Everything else is a deterministic guess, and that
# is where the LLM earns its place. Rules the model may not override.
TRUSTED_RULES = {"non_eng", "senior", "degree", "past_term", "early_career",
                 "multi_level", "physical_security", "mid_title", "starts_before_grad"}
LLM_MIN_CONFIDENCE = 0.6


def merge_llm(title: str, verdict: dict | None,
              description: str = "") -> tuple[float, str | None, str]:
    """Combine the regex verdict with an LLM one. Returns (weight, variant, why).

    Measured behaviour that shaped this: * the model routes variants better than the regexes - it called NVIDIA's
    "AI Developer Technology Engineering Intern" AII where the regex said SWE, because "Developer" matched first; *
    but it called "Customer Support Engineer (Tier 1)" an entry-level engineering role, which the NON_ENG rule gets
    right. So: the model may resolve level only where no specific rule fired, and it may always propose a variant."""
    weight, rule = title_verdict(title, description)
    if not verdict or verdict.get("confidence", 0) < LLM_MIN_CONFIDENCE:
        return weight, None, rule
    llm_variant = verdict.get("variant")
    if rule in TRUSTED_RULES:
        return weight, llm_variant, f"{rule}+llm_variant"
    llm_weight = LEVEL_WEIGHT_LLM.get(verdict.get("level", ""), weight)
    return llm_weight, llm_variant, f"llm:{verdict.get('level')}"


# Kept here rather than imported from llm.py so scoring has no dependency on
# the optional module.
LEVEL_WEIGHT_LLM = {
    "intern": 1.0, "new_grad": 1.0, "entry": 0.85,
    "mid": 0.35, "senior": 0.05, "not_engineering": 0.02,
    # "unknown" is absent on purpose: merge_llm then falls back to the regex
    # weight, which is the honest answer when a posting states no level.
}


# A location list cut to a foreign first place is half-known: the places it leaves out may be American, so it is worth
# half a US posting rather than the 0.05 of one that is foreign throughout.
TRUNCATED_GEO = 0.5


def _truncated_foreign(row) -> bool:
    """The location is a list cut after a foreign first place. Read from the
    text, not from the stored `us` flag: rows stored before the flag learned
    this still carry us=0, and an ingest cannot lift it (it keeps the old value
    when the new one is unknown)."""
    try:
        loc = row["location"] or ""
    except (KeyError, IndexError):
        return False
    if row["us"] == 1 or not TRUNCATED_LOCATIONS.search(loc):
        return False
    return _named_places_are_us(loc) is False


def score_row(row, now: int | None = None, verdict: dict | None = None):
    """Return (job_id, score, tier, variant, knockouts_json)."""
    from . import config
    try:
        company = row["company"]
    except (KeyError, IndexError):              # a bare row in a test has no company
        company = None
    if config.is_banned(company):
        return row["id"], 0.0, row["tier"], None, json.dumps(["banned_company"])
    base, routed, kos = score_parts(row, verdict)
    return (row["id"], finish_score(base, row["first_seen"], now, local_evergreen(row)),
            row["tier"], routed, kos)


def finish_score(base: float, first_seen: int, now: int | None = None,
                 evergreen: bool = False) -> float:
    """The clock's share of a score. Freshness is the only input that changes
    while a posting sits still, so a stored `base` plus this is the full score.
    An `evergreen` posting keeps freshness 1.0 (see local_evergreen)."""
    fresh = 1.0 if evergreen else freshness(first_seen, now)
    # Normalize into a readable 0-1 range (max raw value is 0.30).
    return round(min(fresh * base / 0.30, 1.0), 4)


LOCAL_EVERGREEN_RULES = frozenset({"early_career", "multi_level", "desc_entry", "generic_eng", "desc_software"})


FOCUS_EVERGREEN_RULES = frozenset({"early_career", "multi_level", "desc_entry"})


def _get(row, key):
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return None


BIG_TECH_TIERS = frozenset({"A", "B", "C"})
BIG_TECH_FAMILIES = frozenset({"swe", "security", "infra", "ai_ml", "data_eng"})


def local_evergreen(row) -> bool:
    from . import area
    title = row["title"] or ""
    local = area.is_local(_get(row, "location"), _get(row, "url"))
    if not local:
        from . import focus
        if not focus.is_finance(row):
            tiers = {t.strip() for t in (_get(row, "tier") or "").split(",")}
            if not (tiers & BIG_TECH_TIERS) or role_family(title, (_get(row, "description") or "")[:8000]) \
                    not in BIG_TECH_FAMILIES:
                return False
    rule = title_verdict(title, clean_text(row["description"] or ""))[1]
    if local:
        return rule in LOCAL_EVERGREEN_RULES
    if rule not in FOCUS_EVERGREEN_RULES:
        return False
    from .campus import is_research_or_trader
    return not is_research_or_trader(title)


def score_parts(row, verdict: dict | None = None) -> tuple[float, str, str]:
    """Everything in a score that does not depend on the clock:
    (base, variant, knockouts_json). The score is finish_score(base, ...)."""
    title = row["title"] or ""
    desc = clean_text(row["description"] or "")
    kos = find_knockouts(desc, title)
    penalty = 0.0 if kos else 1.0

    # Non-US is not a knockout (it may be a remote-US role described oddly),
    # but it is heavily down-weighted. Unknown location is left alone.
    #
    # The title carries the geography as often as the location field does -
    # "Associate Solutions Engineer - Beijing" arrives with location "Remote".
    geo = 1.0
    if NON_US_HINT.search(title) and not US_HINT.search(title):
        geo = 0.05
    elif _truncated_foreign(row):
        geo = TRUNCATED_GEO
    elif row["us"] == 0:
        geo = 0.05

    tw, llm_variant, _why = merge_llm(title, verdict, desc)
    # A Wall Street bank's "Associate" rank is mid-level, not the entry rank
    # the generic ASSOCIATE rule reads it as (see bank_rank_associate), and its
    # "Summer Associate" is a graduate program. Both need the company, which
    # is why _SCORE_COLUMNS carries it.
    company = _company(row)
    if bank_graduate_program(company, title):
        tw = min(tw, 0.03)
    elif _why.startswith("early_career") and bank_rank_associate(company, title):
        tw = MID_WEIGHT
    routed = llm_variant or route_variant(title, desc) or row["variant"] or "SWE"

    company_w = tier_weight(row["tier"])
    family = role_family(title, desc)
    # Technicians and systems administrators left the infra family so the bot skips them, but they keep its floor:
    # data center and server jobs still surface in Apply today.
    floor_family = "infra" if family == "other_tech" and is_infra_role(title) else family
    company_w = max(company_w, family_floors().get(floor_family, 0.0))
    # A computer science degree does not qualify for an electrical or hardware engineering req unless the JD says so:
    # Northrop's "Associate Electrical Engineer" sat at 1.00 in Apply today.
    discipline = (DISCIPLINE_WEIGHT if family in ("hardware", "robotics")
                  and other_discipline(title, desc) else 1.0)

    # Years demanded by the JD rank the posting down without hiding it.
    exp = 1.0 if MULTI_LEVEL.search(title) else experience_weight(desc)

    base = company_w * tw * penalty * geo * exp * discipline
    # The posting's own language wins over the company's default variant:
    # Cloudflare defaults to SEC, but a GPU systems req there wants AI_Infra.
    return base, routed, json.dumps(kos)


# `company` is an input too: the Wall Street "Associate" rules read it.
_SCORE_COLUMNS = "id, company, title, description, tier, us, location, url, variant, first_seen, " \
                 "score, score_base, score_sig"


def inputs_signature() -> str:
    """The scoring rules outside any one row: this file and normalize.py (the
    code), the tier weights and the role-family floors (the configuration).
    Changing any of them changes this, and every row is recomputed once."""
    import hashlib
    from pathlib import Path
    from . import normalize
    h = hashlib.sha1()
    for path in (Path(__file__), Path(normalize.__file__)):
        h.update(path.read_bytes())
    h.update(json.dumps([TIER_WEIGHT, family_floors()], sort_keys=True).encode("utf-8"))
    return h.hexdigest()


def _row_signature(inputs: str, row, variant: str | None, verdict: dict | None) -> str:
    import hashlib
    parts = (inputs, _company(row) or "", row["title"] or "", row["description"] or "",
             row["tier"] or "",
             str(row["us"]), row["location"] or "", variant or "",
             json.dumps(verdict, sort_keys=True, default=str) if verdict else "")
    return hashlib.sha1("\0".join(parts).encode("utf-8")).hexdigest()


# A rule change recomputes every open row: ~75,000 x 0.7-1.2 ms on one core, 80-105 s, and the scoring rules change
# often. score_parts reads nothing but its row, so past this many rows the work is split across worker processes.
# Below it, starting the workers costs more than it saves.
PARALLEL_MIN_ROWS = 3000
MAX_WORKERS = 16


def _parts_chunk(items: list) -> list:
    """Worker-process half of _parallel_parts."""
    return [score_parts(row, verdict) for row, verdict in items]


def _parallel_parts(rows: list, verdicts: dict) -> list:
    """score_parts for many rows on several cores, in input order. Falls back
    to one core if the workers cannot start."""
    import os
    from concurrent.futures import ProcessPoolExecutor
    items = [({k: r[k] for k in r.keys()}, verdicts.get(r["id"])) for r in rows]
    workers = max(1, min(MAX_WORKERS, (os.cpu_count() or 2) - 2))
    size = max(500, -(-len(items) // (workers * 4)))
    chunks = [items[i:i + size] for i in range(0, len(items), size)]
    try:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            return [p for done in pool.map(_parts_chunk, chunks) for p in done]
    except Exception:  # noqa: BLE001 - a pool that will not start must not stop scoring
        return _parts_chunk(items)


def _rescore(store, rows, now: int | None, verdicts: dict, force: bool) -> int:
    now = now or int(time.time())
    inputs = inputs_signature()
    todo, clock_only = [], []
    for r in rows:
        verdict = verdicts.get(r["id"])
        if (not force and r["score_base"] is not None
                and r["score_sig"] == _row_signature(inputs, r, r["variant"], verdict)):
            score = finish_score(r["score_base"], r["first_seen"], now, local_evergreen(r))
            if score != r["score"]:
                clock_only.append((score, r["id"]))
            continue
        todo.append(r)
    if len(todo) >= PARALLEL_MIN_ROWS:
        parts = _parallel_parts(todo, verdicts)
    else:
        parts = [score_parts(r, verdicts.get(r["id"])) for r in todo]
    full = []
    for r, (base, routed, kos) in zip(todo, parts):
        verdict = verdicts.get(r["id"])
        # Signed with the variant being stored: next scan reads it back as
        # the row's variant, and the signature must match then.
        full.append((finish_score(base, r["first_seen"], now, local_evergreen(r)),
                     r["tier"], routed, kos,
                     base, _row_signature(inputs, r, routed, verdict), r["id"]))
    store.db.executemany(
        "UPDATE jobs SET score=?, tier=?, variant=?, knockouts=?, score_base=?, score_sig=? "
        "WHERE id=?", full)
    store.db.executemany("UPDATE jobs SET score=? WHERE id=?", clock_only)
    store.db.commit()
    return len(full)


def rescore_all(store, now: int | None = None, verdicts: dict | None = None,
                force: bool = False) -> int:
    """Rescore every open posting. Returns how many open postings there are.

    `verdicts` maps job id -> an LLM classification. Passing None (the default)
    keeps scoring fully deterministic, which is what every scheduled run does
    unless --llm was given. Rows whose text, tier and verdict are unchanged
    keep their stored base and only get freshness re-applied; `force`
    recomputes every row from scratch.
    """
    rows = store.db.execute(
        f"SELECT {_SCORE_COLUMNS} FROM jobs WHERE status != 'closed'").fetchall()
    _rescore(store, rows, now, verdicts or {}, force)
    return len(rows)


def rescore_ids(store, ids, now: int | None = None, verdicts: dict | None = None) -> int:
    """Rescore only these open postings - for a pass that changed a known few,
    such as the JD fetch. score_row reads nothing but its own row, so the
    result is what rescore_all would give those rows."""
    ids = list(dict.fromkeys(ids))
    rows = []
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        rows += store.db.execute(
            f"SELECT {_SCORE_COLUMNS} FROM jobs WHERE status != 'closed' AND id IN "
            f"({','.join('?' * len(chunk))})", chunk).fetchall()
    _rescore(store, rows, now, verdicts or {}, force=True)
    return len(rows)
