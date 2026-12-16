"""Canonical job record, normalization, and dedupe keys.

The dedupe key is sha1(company_norm|title_norm|location_norm). The same
requisition reaches us from an ATS API, an aggregator, and a tracker with
cosmetically different strings, so normalization has to be aggressive enough
to collapse those without collapsing genuinely different reqs (SDE I and
SDE II at the same office must stay distinct).
"""
from __future__ import annotations

import hashlib
import html
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

# Source authority: when the same req arrives twice, keep the apply URL from
# the most authoritative source. This is what automates the evaluation doc's
# "find it on LinkedIn, apply on the company's own portal" rule.
URL_AUTHORITY = {
    "greenhouse": 100, "ashby": 100, "lever": 100, "workday": 100,
    "workable": 100, "rippling": 100, "smartrecruiters": 100,
    "eightfold": 95, "pcsx": 95, "oracle_cloud": 95, "phenom": 95, "jibe": 95, "pinpoint": 95,
    "ic_careers": 95, "custom": 90, "html_list": 75, "changedetection": 70,
    "yc": 60, "tracker": 40, "feed": 30, "linkedin_alert": 25, "jobspy": 20,
}

_COMPANY_SUFFIXES = re.compile(
    r"\b(inc|inc\.|llc|l\.l\.c|ltd|limited|corp|corporation|co|company|"
    r"technologies|technology|labs|group|holdings|plc|gmbh|ag|sa|nv|bv)\b",
    re.I,
)
_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_REQ_ID = re.compile(r"\b(?:req|jr|r|job|id)[-_ ]?\d{3,}\b", re.I)
_PAREN_NOISE = re.compile(
    r"\((?:remote|hybrid|onsite|on-site|us|usa|united states|f/m/d|m/f/d|all genders)\)",
    re.I,
)
_TAGS = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")

REMOTE_HINT = re.compile(r"\bremote\b|\bwork from home\b|\banywhere\b", re.I)

US_HINT = re.compile(
    r"\b(us|usa|u\.s\.|united states|remote - us|alabama|alaska|arizona|arkansas|"
    r"california|colorado|connecticut|delaware|florida|georgia|hawaii|idaho|illinois|"
    r"indiana|iowa|kansas|kentucky|louisiana|maine|maryland|massachusetts|michigan|"
    r"minnesota|mississippi|missouri|montana|nebraska|nevada|new hampshire|new jersey|"
    r"new mexico|new york|north carolina|north dakota|ohio|oklahoma|oregon|"
    r"pennsylvania|rhode island|south carolina|south dakota|tennessee|texas|utah|"
    r"vermont|virginia|washington|west virginia|wisconsin|wyoming|"
    r"\bd\.?c\.?\b|san francisco|new york|seattle|austin|boston|chicago|denver|"
    r"atlanta|mclean|arlington|reston|herndon|bethesda|laurel|norfolk|"
    r"santa clara|sunnyvale|mountain view|palo alto|menlo park|redmond|bellevue|"
    r"cupertino|los angeles|san diego|san jose|dallas|houston|philadelphia|"
    r"phoenix|miami|nashville|charlotte|raleigh|pittsburgh|detroit|minneapolis)\b",
    re.I,
)

NON_US_HINT = re.compile(
    r"\b(india|bangalore|bengaluru|hyderabad|pune|mumbai|delhi|gurgaon|noida|chennai|"
    r"united kingdom|uk|england|scotland|wales|london|manchester|edinburgh|"
    r"nottingham|birmingham|bristol|leeds|glasgow|cardiff|belfast|sheffield|"
    r"liverpool|cambridge|oxford|reading|slough|dublin|ireland|"
    r"germany|berlin|munich|hamburg|france|paris|spain|madrid|barcelona|"
    r"netherlands|amsterdam|belgium|brussels|switzerland|zurich|geneva|"
    r"poland|warsaw|krakow|romania|bucharest|portugal|lisbon|porto|"
    r"sweden|stockholm|norway|oslo|denmark|copenhagen|finland|helsinki|"
    r"israel|tel aviv|singapore|japan|tokyo|china|beijing|shanghai|shenzhen|"
    r"korea|seoul|australia|sydney|melbourne|canada|toronto|vancouver|montreal|"
    r"ottawa|brazil|sao paulo|mexico|mexico city|argentina|colombia|"
    r"taiwan|taipei|hong kong|vietnam|hanoi|ho chi minh|saigon|da nang|philippines|manila|indonesia|jakarta|"
    r"czech|prague|hungary|budapest|austria|vienna|italy|milan|rome|"
    r"greece|athens|turkey|istanbul|uae|dubai|abu dhabi|saudi|riyadh|"
    r"south africa|nigeria|kenya|egypt|cairo|emea|apac|latam|"
    # Exchange boards locate whole regions: Binance says "Asia", OANDA says "Europe".
    r"asia|europe|bulgaria|sofia|cyprus|luxembourg|malta|"
    r"lithuania|vilnius|estonia|tallinn|latvia|riga|slovenia|ljubljana|"
    r"serbia|belgrade|ukraine|kyiv|kazakhstan|thailand|bangkok|malaysia|"
    r"kuala lumpur|new zealand|auckland|"
    # Left over after the exchange boards were scored: a Binance "Pakistan,
    # Islamabad" accelerator req sat in the Watchlist at 0.30 as if it were
    # domestic. "CIS" alone is not listed - it is also an abbreviation in
    # security titles ("CIS Benchmarks") - only the region spellings are.
    r"pakistan|islamabad|karachi|lahore|cayman|cis region|remote roles - cis|"
    r"middle east|north africa|latin america|t[uü]rkiye|ankara|"
    r"seychelles|el salvador|"
    # PwC's "Amancio, Cuba +2". Guantanamo Bay is a US base and stays.
    r"(?<!bay, )cuba|havana|"
    r"costa rica|chile|santiago de chile|santiago|"
    r"gurugram|kochi|trivandrum|cebu|taguig|quezon|mandaluyong|milano|torino|turin|"
    r"assago|cluj|napoca|buenos aires|bogota|bogot[aá]|semarang|petaling jaya|ebene|"
    r"mauritius|midrand|johannesburg|bratislava|slovakia|braga|coimbra|kronberg|"
    r"ballarat|canberra|barueri|nova lima|recife|pernambuco|vitrolles|frankfurt|doha|qatar|"
    r"sri lanka|colombo|croatia|zagreb|bahrain|manama|makati|lugano|bordeaux|toulouse|"
    r"blagnac|rio de janeiro|s[aã]o jos[eé] dos campos|campinas|calgary|edmonton|"
    r"nicosia|limassol|prachin buri|wiltshire|thane|maharashtra|karnataka|telangana)\b",
    re.I,
)

# Workday abbreviates UK counties as ", Eng" - "Nottingham, Eng" is England,
# not an engineering department. Location fields only; never applied to titles.
NON_US_ABBREV = re.compile(r",\s*(eng|scot|wales|nir|ont|bc|qc|nsw|vic)\b", re.I)

_ISO3_AT = re.compile(r"(?:^|;\s*)([A-Z]{3})(?:\s*[-|]|\s+(?=[A-Z][a-z]))|,\s*([A-Z]{3})\s*(?=;|$)")
ISO3_NON_US = frozenset(
    "ARE ARG AUS AUT BEL BGR BRA CAN CHE CHL CHN COL CRI CYP CZE DEU DNK EGY ESP EST FIN FRA "
    "GBR GRC HKG HRV HUN IDN IND IRL ISL ISR ITA JOR JPN KEN KOR KSA LTU LUX LVA MAR MEX MLT MYS "
    "NGA NLD NOR NZL PAK PER PHL POL PRT QAT ROU SAU SGP SRB SVK SVN SWE THA TUR TWN UKR URY "
    "VNM ZAF".split())


def _iso3_codes(loc: str) -> set[str]:
    return {a or b for a, b in _ISO3_AT.findall(loc)}


# US cities that share a name on the list above, told apart by their state code.
_US_NAMESAKES = {
    "cambridge": "MA", "vienna": "VA|WV", "melbourne": "FL", "rome": "NY|GA",
    "birmingham": "AL|MI", "athens": "GA|OH|AL|TN|TX|CA", "malta": "NY", "wales": "PA|WI",
    "bristol": "PA|VA|CT|TN|RI", "dublin": "OH|CA|VA|GA|PA", "warsaw": "IN",
    "manchester": "NH|CT|IA|NJ|MO|VT", "london": "CT|KY|OH|NH", "berlin": "WI|NH|CT|MD|NJ|PA",
    "reading": "PA|MA", "ottawa": "IL|OH|KS", "paris": "TX|TN|KY|IL", "oxford": "MS|OH|AL|CT|NC|PA",
    "lisbon": "ME|OH", "delhi": "NY", "amsterdam": "NY", "hamburg": "NY|PA", "turkey": "TX|NC",
    "glasgow": "KY|MT", "sheffield": "AL|MA", "leeds": "AL", "liverpool": "NY",
    "geneva": "NY|IL|AL", "mexico": "MO|NY|ME", "belfast": "ME", "toronto": "OH",
    "edinburgh": "IN", "stockholm": "NJ|WI", "cardiff": "CA",
}
US_NAMESAKE = re.compile("|".join(
    rf"\b(?i:(?:new |north |south |east |west )?{city}),\s*(?:{codes})\b(?![\w-])"
    for city, codes in _US_NAMESAKES.items()))


# A tracker and an ATS describe the same requisition differently enough that
# company|title|location misses the match ("SF" vs "San Francisco, Seattle,
# New York"). But the tracker links to the ATS req, so the URL carries the
# requisition id verbatim - a much higher-precision merge signal.
_FINGERPRINTS = [
    ("gh", re.compile(r"[?&]gh_jid=(\d+)", re.I)),
    ("gh", re.compile(r"(?:job-)?boards\.greenhouse\.io/[^/]+/jobs/(\d+)", re.I)),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/[^/]+/([0-9a-f-]{36})", re.I)),
    ("lever", re.compile(r"jobs\.lever\.co/[^/]+/([0-9a-f-]{36})", re.I)),
    ("rippling", re.compile(r"ats\.rippling\.com/[^/]+/jobs/([0-9a-f-]{36})", re.I)),
    ("workable", re.compile(r"workable\.com/[^/]+/j/([0-9A-F]{8,})", re.I)),
    ("amzn", re.compile(r"amazon\.jobs/(?:[a-z-]+/)?jobs/(\d+)", re.I)),
    ("wd", re.compile(r"myworkdayjobs\.com/.*?_([A-Z]{1,4}[-_]?\d{4,}(?:-\d+)?)\b")),
    ("smartr", re.compile(r"smartrecruiters\.com/[^/]+/(\d{6,})", re.I)),
    # An iCIMS req id is unique within its portal only, so the portal host stays in the fingerprint
    # ("careers-sig.icims.com/jobs/11555").
    ("icims", re.compile(r"([a-z0-9-]+\.icims\.com/jobs/\d+)", re.I)),
    # A LinkedIn job id is the same posting whether JobSpy found it or a
    # job-alert email did ("/comm/jobs/view/<id>" is the email's form).
    ("li", re.compile(r"linkedin\.com/(?:comm/)?jobs/view/(\d{6,})", re.I)),
    ("pinpoint", re.compile(r"/postings/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
                            r"[0-9a-f]{4}-[0-9a-f]{12})", re.I)),
]


def url_fingerprint(url: str | None) -> str | None:
    """Stable requisition id extracted from an apply URL, or None."""
    if not url:
        return None
    for label, pat in _FINGERPRINTS:
        m = pat.search(url)
        if m:
            return f"{label}:{m.group(1).lower()}"
    return None


def strip_html(text: str | None) -> str:
    """Plain text from an HTML fragment.

    Greenhouse's `content` is escaped twice (`&lt;p&gt;...&amp;nbsp;`): the first unescape yields the tags, and the
    entities written inside the original HTML come out only on a second pass. Without it, 25,000 stored JDs kept a
    literal "&nbsp;", which splits phrases like "years&nbsp;of" that the scorer and tagger match on."""
    if not text:
        return ""
    return _WS.sub(" ", html.unescape(_TAGS.sub(" ", html.unescape(text)))).strip()


def clean_text(text: str | None) -> str:
    """Stored text with any HTML entities left in it decoded. Rows collected
    before strip_html learned the second pass still carry them."""
    if not text:
        return ""
    return html.unescape(text) if "&" in text else text


def norm_company(name: str) -> str:
    s = _COMPANY_SUFFIXES.sub(" ", (name or "").lower())
    return _NON_ALNUM.sub(" ", s).strip()


def norm_title(title: str) -> str:
    s = (title or "").lower()
    s = _PAREN_NOISE.sub(" ", s)
    s = _REQ_ID.sub(" ", s)
    # Keep level markers (I / II / 1 / 2) - they distinguish real reqs.
    s = _NON_ALNUM.sub(" ", s)
    return _WS.sub(" ", s).strip()


def norm_location(loc: str | None) -> str:
    if not loc:
        return ""
    s = loc.lower().split(";")[0].split(" or ")[0]
    s = re.sub(r"\b(multiple locations|\d+ locations?)\b", "", s)
    return _NON_ALNUM.sub(" ", s).strip()


def parse_ts(value) -> int | None:
    """Accept unix seconds, unix milliseconds, or an ISO-8601 string."""
    if value in (None, "", 0):
        return None
    if isinstance(value, (int, float)):
        v = float(value)
        return int(v / 1000) if v > 1e11 else int(v)
    s = str(value).strip()
    if s.isdigit():
        return parse_ts(int(s))
    try:
        s = s.replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return None


TRUNCATED_LOCATIONS = re.compile(r"\+\s*\d+\s*$")


# Workday names a posting's place - its first one, for a multi-place req - in the apply URL's path:
# ".../job/Madrid/Junior-Cloud-..._14916938-1", ".../job/US---MD-Aberdeen/...", ".../job/Richmond-VA/...".
_WD_PLACE = re.compile(r"myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?[^/]+/job/([^/?#]+)/")
_WD_COUNTS = re.compile(r"^\s*(\d+)\s+locations?\s*$", re.I)
_US_STATE_CODES = frozenset(
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH "
    "NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC".split())
_ISO2_TO_ISO3 = {
    "AE": "ARE", "AR": "ARG", "AT": "AUT", "AU": "AUS", "BE": "BEL", "BG": "BGR", "BR": "BRA",
    "CA": "CAN", "CH": "CHE", "CL": "CHL", "CN": "CHN", "CO": "COL", "CR": "CRI", "CZ": "CZE",
    "DE": "DEU", "DK": "DNK", "EG": "EGY", "ES": "ESP", "FI": "FIN", "FR": "FRA", "GB": "GBR",
    "GR": "GRC", "HK": "HKG", "HU": "HUN", "ID": "IDN", "IE": "IRL", "IL": "ISR", "IN": "IND",
    "IT": "ITA", "JP": "JPN", "KE": "KEN", "KR": "KOR", "LU": "LUX", "MX": "MEX", "MY": "MYS",
    "NG": "NGA", "NL": "NLD", "NO": "NOR", "NZ": "NZL", "PH": "PHL", "PK": "PAK", "PL": "POL",
    "PT": "PRT", "QA": "QAT", "RO": "ROU", "SA": "SAU", "SE": "SWE", "SG": "SGP", "SK": "SVK",
    "TH": "THA", "TR": "TUR", "TW": "TWN", "UK": "GBR", "VN": "VNM", "ZA": "ZAF",
}


def workday_place(url: str | None) -> str | None:
    """The place a Workday apply URL names, written so is_us() can read it:
    "Madrid", "MD Aberdeen, US", "Richmond VA, US", "ON Oakville, CAN"."""
    m = _WD_PLACE.search(url or "")
    if not m:
        return None
    from urllib.parse import unquote
    parts = [p for p in unquote(m.group(1)).split("---") if p.strip("-")]
    country = None
    if len(parts) > 1 and re.fullmatch(r"[A-Z]{2}", parts[0]):
        country, parts = parts[0], parts[1:]
    if not parts:
        return None
    first = [w for w in parts[0].split("-") if w]
    if country is None and len(first) > 1 and first[-1] in _US_STATE_CODES:
        country = "US"
    place = ", ".join(" ".join(w for w in p.split("-") if w) for p in parts)
    if country == "US":
        return f"{place}, US"
    if country:
        return f"{place}, {_ISO2_TO_ISO3.get(country, country)}"
    return place


# A country named in a Workday URL's place.
_WD_ABROAD = re.compile(
    r"\b(india|china|canada|(?<!new )mexico|brazil|argentina|colombia|chile|peru|costa rica|united kingdom|england|"
    r"scotland|ireland|germany|france|spain|portugal|italy|netherlands|belgium|switzerland|austria|poland|romania|"
    r"hungary|czech(?:ia| republic)?|slovakia|bulgaria|serbia|croatia|ukraine|sweden|norway|denmark|finland|israel|"
    r"egypt|south africa|nigeria|kenya|philippines|vietnam|malaysia|singapore|indonesia|thailand|japan|korea|taiwan|"
    r"hong kong|australia|new zealand|pakistan|united arab emirates|uae|t[uü]rkiye|"
    r"hyderabad|bengaluru|bangalore|pune|noida|gurgaon|gurugram|mumbai|kolkata|chennai)\b", re.I)


def workday_url_abroad(url: str | None) -> bool:
    """Whether a Workday apply URL's place names a foreign country (see _WD_ABROAD)."""
    place = workday_place(url)
    return bool(place) and not place.endswith(", US") and not re.match(r"(US|USA|United States)\b", place) \
        and bool(_WD_ABROAD.search(place))


def listed_place_disagrees(location: str | None, url: str | None, platform: str | None) -> bool:
    """A place another site (a GitHub tracker, a mail alert) gave a Workday req whose own URL names a foreign country.
    Only a single stated place: "2 Locations" and "... +47" may hold both. The employer's own board is believed."""
    loc = (location or "").strip()
    return bool(loc) and platform != "workday" and not _WD_COUNTS.match(loc) \
        and not TRUNCATED_LOCATIONS.search(loc) and not re.search(r"[;|]", loc) and workday_url_abroad(url)


def posting_is_us(location: str | None, url: str | None, remote: bool = False,
                  platform: str | None = None) -> bool | None:
    """is_us for a posting: its stated place (or its Workday URL's), except that a U.S. place another site gave a
    Workday req whose URL names a foreign country is unknown (listed_place_disagrees)."""
    v = is_us(place_or_url_place(location, url), remote)
    if v and listed_place_disagrees(location, url, platform):
        return None
    return v


def place_or_url_place(location: str | None, url: str | None) -> str | None:
    """The location to judge US-ness by: the stated one, or for a Workday req
    that states none (or only "3 Locations") the place its URL names - with
    the count kept as "+N", so a list that starts abroad stays unknown."""
    loc = (location or "").strip()
    count = _WD_COUNTS.match(loc)
    if loc and not count:
        return location
    place = workday_place(url)
    if not place:
        return location
    if count and int(count.group(1)) > 1:
        return f"{place} +{int(count.group(1)) - 1}"
    return place


def is_us(location: str | None, remote: bool = False) -> bool | None:
    """True / False / None (unknown). Unknown is not the same as non-US.

    A truncated list whose visible part is foreign is unknown: the places it leaves out may be American."""
    loc = location or ""
    result = _named_places_are_us(loc, remote)
    if result is False and TRUNCATED_LOCATIONS.search(loc):
        return None
    return result


_US_ABBREV = re.compile(r"\b(NYC|SFO?|Bay Area|Silicon Valley|NY Metro|Tri-State Area)\b")
# New York's boroughs: Adzuna writes "Grand Central, Manhattan" and "Brooklyn Heights, Brooklyn". Weaker than a state:
# read only once nothing foreign is named ("Brooklyn, Tasman, nz" is in New Zealand).
_NYC_BOROUGH = re.compile(r"\b(Manhattan|Brooklyn|Bronx|Queens|Staten Island)\b")
_TRAILING_CODE = re.compile(r",\s*(?!us\b|usa\b)[a-z]{2,3}\s*$", re.I)     # a country code after it: "..., nz"
# "Columbia, Howard County": a place, a comma and "<Name> County", with nothing after it, is how Adzuna's U.S. search
# names a place. Other countries that write "County" after the name put the country after it ("Stockholm, Stockholm
# County, SE"), and the British and Irish write it first ("County Dublin"), so neither form is matched; the counties
# of Sweden, Norway, Kenya, Taiwan, China, Romania, Croatia, Hungary, Estonia and Liberia that a posting may give bare
# are named below.
_US_COUNTY = re.compile(r"[^,;|/()]+,\s*(?:[A-Z][\w.'-]*\s+){1,4}County")
_FOREIGN_COUNTY = re.compile(
    r"\b(stockholm|v[aä]stra g[oö]taland|sk[aå]ne|uppsala|v[aä]stmanland|s[oö]dermanland|[oö]sterg[oö]tland|"
    r"halland|j[oö]nk[oö]ping|kalmar|blekinge|dalarna|g[aä]vleborg|v[aä]rmland|[oö]rebro|norrbotten|v[aä]sterbotten|"
    r"oslo|viken|nairobi|kiambu|mombasa|nakuru|kisumu|hsinchu|taoyuan|changhua|yilan|pingtung|miaoli|"
    r"harju|tartu|cluj|ilfov|timi[sș]|bra[sș]ov|zagreb|split-dalmatia|pest|montserrado)\s+county\b", re.I)
_SAN_JOSE_CR = re.compile(r"costa rica\s*[,-]?\s*san jos[eé]|san jos[eé]\s*[,-]?\s*costa rica", re.I)


def _named_places_are_us(location: str, remote: bool = False) -> bool | None:
    loc = location or ""
    if not loc.strip():
        return None
    # Intel's "Costa Rica, San Jose" read as San Jose, California.
    loc = _SAN_JOSE_CR.sub("Costa Rica", loc)
    # A US location anywhere in the string wins, as US_HINT does below.
    if US_NAMESAKE.search(loc):
        return True
    if _US_COUNTY.fullmatch(loc.strip()) and not _FOREIGN_COUNTY.search(loc):
        return True
    # "Montreal, QC, Canada; London, UK; Houston, TX; NYC" offers Houston: the province abbreviation only settles a
    # string with no US place in it.
    us_here = US_HINT.search(loc) or _US_ABBREV.search(loc)
    if NON_US_ABBREV.search(loc) and not us_here:
        return False
    codes = _iso3_codes(loc)
    if codes & ISO3_NON_US and "USA" not in codes and not us_here:
        return False
    if NON_US_HINT.search(loc) and not us_here:
        return False
    if us_here:
        return True
    # "Gilbert, AZ": a town with a US state code after it.
    if _CITY_STATE.search(loc) or (_NYC_BOROUGH.search(loc) and not _TRAILING_CODE.search(loc)):
        return True
    if remote and REMOTE_HINT.search(loc):
        return None
    return None


_CITY_STATE = re.compile(
    r"[A-Za-z.')\]]\s*,\s*(?:" + "|".join(sorted(_US_STATE_CODES)) + r")"
    r"(?=\s*(?:$|[;|/)]|\+\s*\d|\d{5}|,\s*(?:US|USA|United States)\b))")


@dataclass
class Job:
    company: str
    title: str
    url: str
    source: str                      # e.g. "greenhouse:stripe"
    platform: str = "custom"         # e.g. "greenhouse"
    location: str | None = None
    description: str = ""
    posted_at: int | None = None
    remote: bool = False
    tiers: list[str] = field(default_factory=list)
    variant: str | None = None
    external_id: str | None = None
    # A second link to the same requisition, used only to recognise it: an iCIMS Jibe board (careers.sig.com) links its
    # own page while the new-grad lists link the req's iCIMS page (careers-sig.icims.com), and both carry one req id.
    apply_url: str | None = None

    @property
    def company_norm(self) -> str:
        return norm_company(self.company)

    @property
    def title_norm(self) -> str:
        return norm_title(self.title)

    @property
    def location_norm(self) -> str:
        return norm_location(self.location)

    @property
    def key(self) -> str:
        raw = f"{self.company_norm}|{self.title_norm}|{self.location_norm}"
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()

    @property
    def fingerprint(self) -> str | None:
        return url_fingerprint(self.url) or url_fingerprint(self.apply_url)

    @property
    def authority(self) -> int:
        return URL_AUTHORITY.get(self.platform, 10)

    @property
    def us(self) -> bool | None:
        return posting_is_us(self.location, self.url, self.remote, self.platform)

    @property
    def stored_location(self) -> str | None:
        """What the row shows as its location. A Workday req with no location
        text shows the place its URL names. The dedupe key still reads
        `location`, so a row keeps its id when its board starts sending text."""
        if (self.location or "").strip():
            return self.location
        return workday_place(self.url) or self.location
