"""Public employer H-1B filing history used as role-level screening evidence.

Historical filings show that an employer has sponsored before. They do not
promise sponsorship for any particular job; the job ad always takes priority.
"""

from __future__ import annotations

import html
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from .sources import SSL_CONTEXT, SourceError


HISTORY_BASE = "https://h1bdata.info/index.php"
YEARS = (2025, 2024)
ALIASES = {
    "amd": "advanced micro devices",
    "aws": "amazon web services",
    "ibm": "international business machines",
    "meta": "meta platforms",
    "uber": "uber technologies",
}
LEGAL_SUFFIXES = {"inc", "incorporated", "llc", "ltd", "limited", "corp", "corporation", "co", "company"}


@dataclass(frozen=True)
class SponsorHistory:
    employer: str
    year: int
    filings: int
    url: str


def company_words(value: str) -> list[str]:
    words = re.findall(r"[a-z0-9]+", value.lower())
    while words and words[-1] in LEGAL_SUFFIXES:
        words.pop()
    return words


def same_employer(company: str, filing_name: str) -> bool:
    requested = company_words(ALIASES.get(company.lower(), company))
    recorded = company_words(filing_name)
    if not requested or not recorded:
        return False
    if recorded == requested:
        return True
    # Brand names can have several filing entities, such as Amazon Services.
    # Require a complete word prefix to avoid matching unrelated short names.
    return len("".join(requested)) >= 5 and recorded[:len(requested)] == requested


def parse_history_page(page: str, company: str, year: int) -> SponsorHistory | None:
    heading = re.search(r"Employers\s*\(\d+\)", page, re.I)
    if not heading:
        return None
    start = page.find("<ul", heading.end())
    end = page.find("</ul>", start)
    if start < 0 or end < 0:
        raise SourceError("H1BData: employer summary was incomplete")
    matches: list[SponsorHistory] = []
    for anchor in re.finditer(r"<a\b([^>]*)>(.*?)</a>", page[start:end], re.I | re.S):
        href = re.search(r"\bhref\s*=\s*(['\"])(.*?)\1", anchor.group(1), re.I | re.S)
        count = re.search(r"\bclass\s*=\s*(['\"])badge\1[^>]*>\s*([\d,]+)", anchor.group(2), re.I | re.S)
        if not href or not count:
            continue
        query = urllib.parse.parse_qs(urllib.parse.urlparse(html.unescape(href.group(2))).query)
        employer = str((query.get("em") or [""])[0]).strip()
        filings = int(count.group(2).replace(",", ""))
        if filings > 0 and same_employer(company, employer):
            url = HISTORY_BASE + "?" + urllib.parse.urlencode({"em": employer, "year": year})
            matches.append(SponsorHistory(employer, year, filings, url))
    return max(matches, key=lambda item: item.filings, default=None)


def fetch_history(company: str) -> SponsorHistory | None:
    query_name = ALIASES.get(company.lower(), company)
    for year in YEARS:
        url = HISTORY_BASE + "?" + urllib.parse.urlencode({"em": query_name, "year": year})
        request = urllib.request.Request(url, headers={"User-Agent": "PhoenixJobRadar/1.0 (personal job alerts)"})
        try:
            with urllib.request.urlopen(request, timeout=20, context=SSL_CONTEXT) as response:
                parts = bytearray()
                while len(parts) < 512_000:
                    chunk = response.read(32_768)
                    if not chunk:
                        break
                    parts.extend(chunk)
                    marker = parts.find(b"Employers (")
                    if marker >= 0 and parts.find(b"</ul>", marker) >= 0:
                        break
                page = parts.decode("utf-8", "replace")
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError) as exc:
            raise SourceError(f"H1BData history lookup for {company}: {exc}") from exc
        result = parse_history_page(page, company, year)
        if result:
            return result
    return None
