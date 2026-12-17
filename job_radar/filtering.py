from __future__ import annotations

import re
import unicodedata

from .models import Job


ROLE_PATTERNS: list[tuple[str, tuple[str, ...]]] = [
    ("Software Engineer", ("software engineer", "software development engineer", "software developer", "sde", "swe")),
    ("Backend / distributed systems", ("backend", "back-end", "distributed systems", "distributed computing")),
    ("Full-stack", ("full stack", "full-stack", "frontend", "front-end", "web engineer")),
    ("ML Engineer", ("machine learning engineer", "ml engineer", "machine learning")),
    ("AI Engineer", ("ai engineer", "artificial intelligence", "applied ai")),
    ("Data/ML Platform", ("data platform", "ml platform", "machine learning platform", "data engineer")),
    ("MLOps / infrastructure", ("mlops", "mle platform", "platform engineer", "infrastructure engineer")),
    ("Computer vision", ("computer vision", "perception engineer", "image processing")),
    ("NLP / LLMs", ("natural language", "nlp", "large language model", "llm", "generative ai")),
    ("Data science / analytics", ("data scientist", "analytics engineer", "data analyst")),
]

US_MARKERS = (
    "united states", "u.s.", "usa", "us -", "us remote", "remote - us", "remote, us",
    "new york", "san francisco", "seattle", "boston", "austin", "chicago", "atlanta",
    "los angeles", "denver", "dallas", "washington, dc", "washington dc", "palo alto",
    "mountain view", "san jose", "portland", "philadelphia", "miami", "salt lake city",
    "raleigh", "bellevue", "redmond", "minneapolis", "detroit", "houston", "phoenix",
)
US_STATE_CODES = {
    "al", "ak", "az", "ar", "ca", "co", "ct", "de", "fl", "ga", "hi", "id", "il", "in", "ia",
    "ks", "ky", "la", "me", "md", "ma", "mi", "mn", "ms", "mo", "mt", "ne", "nv", "nh", "nj",
    "nm", "ny", "nc", "nd", "oh", "ok", "or", "pa", "ri", "sc", "sd", "tn", "tx", "ut", "vt",
    "va", "wa", "wv", "wi", "wy", "dc",
}
US_STATE_NAMES = (
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado", "connecticut", "delaware",
    "florida", "georgia", "hawaii", "idaho", "illinois", "indiana", "iowa", "kansas", "kentucky",
    "louisiana", "maine", "maryland", "massachusetts", "michigan", "minnesota", "mississippi", "missouri",
    "montana", "nebraska", "nevada", "new hampshire", "new jersey", "new mexico", "north carolina",
    "north dakota", "ohio", "oklahoma", "oregon", "pennsylvania", "rhode island", "south carolina",
    "south dakota", "tennessee", "texas", "utah", "vermont", "virginia", "washington", "west virginia",
    "wisconsin", "wyoming",
)
NON_US_MARKERS = (
    "worldwide", "global remote", "europe", "emea", "canada", "united kingdom", "uk",
    "india", "australia", "singapore", "germany", "ireland", "israel", "japan",
    "latin america", "latam", "mexico", "brazil", "france", "netherlands",
)


MAX_REQUIRED_YEARS = 3.5
OPTIONAL_SECTION_MARKERS = re.compile(
    r"\b(?:preferred|desired|nice to have|bonus)(?:\s+(?:qualifications?|requirements?|experience|skills?))?\s*:|\b(?:preferred|desired|nice to have|bonus)\s+(?:qualifications?|requirements?|experience|skills?)\b"
)
REQUIRED_SECTION_MARKERS = re.compile(
    r"\b(?:required|basic|minimum)(?:\s+(?:qualifications?|requirements?|experience|skills?))?\s*:|\b(?:required|basic|minimum)\s+(?:qualifications?|requirements?|experience|skills?)\b"
)


def normalized(value: str) -> str:
    value = (value or "").replace("–", "-").replace("—", "-")
    value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode().lower()
    return re.sub(r"\s+", " ", value).strip()


def relevant_title(title: str) -> bool:
    """Cheap first pass for large cross-company search results."""
    name = normalized(title)
    if re.search(r"\b(?:intern|internship|student|apprentice|co-?op)\b", name):
        return False
    if not target_level_title(name):
        return False
    return any(pattern in name for _, patterns in ROLE_PATTERNS for pattern in patterns) or any(
        word in name for word in ("devops engineer", "cloud engineer", "site reliability engineer")
    )


def target_level_title(title: str) -> bool:
    """Keep entry and mid level roles, including level I and II titles."""
    name = normalized(title)
    if re.search(r"\b(?:senior|sr|snr|staff|principal|lead|leader|manager|director|head|architect|distinguished|fellow|chief|expert)\b", name):
        return False
    if re.search(r"\b(?:level\s*)?(?:iii|iv|v|vi|vii|viii|ix|[3-9])\b", name):
        # A bare number can be a technology/version or a team name. Only
        # reject level numbers attached to an engineering title or preceded
        # by an explicit level label.
        if re.search(r"\b(?:level|l|ic|sde|swe|mts|engineer|developer|scientist)\s*[-:/ ]*\s*(?:iii|iv|v|vi|vii|viii|ix|[3-9])\b", name):
            return False
    if re.search(r"\b(?:l|ic|e|sde|swe|mts)[3-9]\b", name):
        return False
    return True


def sponsorship_status(description: str) -> str:
    """Only explicit job-ad text can confirm or rule out sponsorship."""
    text = normalized(description)
    negative = (
        r"\b(?:cannot|can't|can not|unable to|not able to)\s+(?:provide|offer|support)\s+(?:visa\s+)?sponsorship\b",
        r"\b(?:cannot|can't|can not|don't|do not|doesn't|does not|will not)\s+(?:visa\s+)?sponsor\b",
        r"\b(?:do|does|will|can)\s+not\s+(?:provide|offer|support|consider)?\s*(?:visa\s+)?sponsor(?:ship|ing)?\b",
        r"\b(?:no|without)\s+(?:(?:the\s+need\s+for|current\s+or\s+future|employer|visa)\s+)*sponsorship\b",
        r"\b(?:visa\s+)?sponsorship\s+(?:is\s+)?not\s+available\b",
        r"\bnot\s+eligible\s+for\s+(?:visa\s+)?sponsorship\b",
        r"\b(?:do|does|will|must)\s+not\s+require\s+(?:visa\s+|employer\s+)?sponsorship\b",
        r"\b(?:unable|not able)\s+to\s+(?:provide\s+)?(?:visa\s+)?sponsor(?:ship)?\b",
        r"\bwithout\s+(?:current\s+or\s+future\s+)?(?:visa\s+)?sponsorship\b",
        r"\bwithout\s+(?:current\s+or\s+future\s+)?(?:the\s+)?need\s+for\s+(?:visa\s+|employer\s+)?sponsorship\b",
    )
    if any(re.search(pattern, text) for pattern in negative):
        return "not available"
    positive = (
        r"\b(?:visa|h-?1b)\s+sponsorship\s+(?:is\s+)?(?:available|provided|offered)\b",
        r"\b(?:will|can|do)\s+(?:provide|offer|support)\s+(?:visa\s+)?sponsorship\b",
        r"\b(?:we|company)\s+(?:will|can|do)\s+sponsor\b",
        r"\bsponsor\s+(?:h-?1b|visas?)\b",
        r"\beligible\s+for\s+(?:visa\s+)?sponsorship\b",
    )
    if any(re.search(pattern, text) for pattern in positive):
        return "confirmed in posting"
    return "unverified"


def categories_for(job: Job) -> list[str]:
    title = normalized(job.title)
    direct = [label for label, patterns in ROLE_PATTERNS if any(pattern in title for pattern in patterns)]
    if "data analyst" in title and "Data science / analytics" in direct:
        technical = normalized(job.description[:5000])
        if not re.search(r"\bbi\b", title) and not any(
            word in technical for word in ("sql", "python", "dbt", "data warehouse", "machine learning", "business intelligence", "tableau", "power bi")
        ):
            direct.remove("Data science / analytics")
    if direct:
        return direct

    # Generic engineering titles are allowed only when their body clearly
    # describes software/ML work. This prevents titles like Account Director
    # or Product Manager from matching because the description mentions AI.
    non_building = ("sales", "solutions", "pre sales", "customer", "success", "support", "account", "recruit", "product manager", "program manager", "designer")
    if any(word in title for word in non_building) or not any(word in title for word in ("engineer", "developer")):
        return []
    body = normalized(job.description[:5000])
    technical_terms = (
        "software development", "backend", "distributed systems", "machine learning", "deep learning",
        "computer vision", "natural language", "large language model", "llm", "mlops", "data platform",
        "python", "java", "c++", "golang", "kubernetes", "aws", "api design",
    )
    if any(term in body for term in technical_terms):
        return ["Software Engineer"]
    return []


def is_us_role(job: Job) -> bool:
    location = normalized(job.location)
    if any(marker in location for marker in NON_US_MARKERS):
        return any(marker in location for marker in US_MARKERS)
    if any(marker in location for marker in US_MARKERS):
        return True
    if re.search(r"(?:^|[ ,/])(?:" + "|".join(sorted(US_STATE_CODES, key=len, reverse=True)) + r")(?:$|[ ,/])", location):
        return True
    if any(state in location for state in US_STATE_NAMES):
        return True
    if "remote" in location:
        body = normalized(job.description[:5000])
        return any(phrase in body for phrase in ("remote in the united states", "remote within the united states", "us remote", "remote - us", "remote, us"))
    return False


def passes_experience(job: Job, max_required_years: float = MAX_REQUIRED_YEARS) -> bool:
    text = normalized(job.description)
    for word, digit in {"zero": "0", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9", "ten": "10"}.items():
        text = re.sub(rf"\b{word}\b(?=\s*(?:\+|years?|yrs?))", digit, text)
    number = r"\d+(?:\.\d+)?"

    def is_optional(match: re.Match[str]) -> bool:
        # A preferred-qualifications section can be separated from its years
        # phrase by a long degree/skills bullet. Looking only a few characters
        # around the number incorrectly rejected valid jobs such as a role
        # requiring 2+ years but preferring 5+ years.
        before = text[:match.start()]
        last_optional = list(OPTIONAL_SECTION_MARKERS.finditer(before))
        last_required = list(REQUIRED_SECTION_MARKERS.finditer(before))
        if last_optional and (not last_required or last_optional[-1].start() > last_required[-1].start()):
            return True

        # Inline qualifiers must belong to this exact years phrase. A broad
        # surrounding window can borrow "preferred" from the next section
        # and let a required senior-level minimum through.
        before = text[max(0, match.start() - 80):match.start()]
        after = text[match.end():match.end() + 80]
        before = re.split(r"[;.!?]", before)[-1]
        after = re.split(r"[;.!?]", after)[0]
        if re.search(r"\b(?:preferred|desired|bonus|nice to have)\s+(?:\w+\s+){0,3}$", before):
            return True
        return bool(re.match(r"\s*(?:of\s+(?:relevant\s+)?experience\s*)?(?:is\s+)?(?:preferred|desired|a\s+bonus|nice\s+to\s+have)\b(?!\s*(?::|qualifications?|requirements?|skills?))", after))

    # For ranges, use the upper bound: a posting asking for 3-5 years can
    # require more than the user's 3.5-year ceiling.
    range_pattern = rf"\b({number})\s*(?:-|to)\s*({number})\s*(?:years?|yrs?)\b"
    for match in re.finditer(range_pattern, text):
        if not is_optional(match) and float(match.group(2)) > max_required_years:
            return False

    # Catch 4 years, 4+ years, and similar wording.
    single_pattern = rf"\b({number})\s*\+?\s*(?:years?|yrs?)\b"
    for match in re.finditer(single_pattern, text):
        if not is_optional(match) and float(match.group(1)) > max_required_years:
            return False

    # "More than 3.5 years" exceeds the ceiling even though the number itself
    # is not greater than 3.5.
    more_than_pattern = rf"\b(?:more than|over)\s+({number})\s*(?:years?|yrs?)\b"
    for match in re.finditer(more_than_pattern, text):
        if not is_optional(match) and float(match.group(1)) >= max_required_years:
            return False

    return True


def passes(job: Job, max_required_years: float = MAX_REQUIRED_YEARS) -> bool:
    job.categories = categories_for(job)
    title = normalized(job.title)
    obvious_mismatch = ("intern", "internship", "apprentice", "co op", "co-op", "staff ", "principal ", "director", "architect", "field application")
    return bool(
        job.title
        and job.url
        and job.categories
        and not any(term in title for term in obvious_mismatch)
        and not re.search(r"\bfae\b", title)
        and target_level_title(title)
        and is_us_role(job)
        and passes_experience(job, max_required_years=max_required_years)
        and sponsorship_status(job.description) != "not available"
    )
