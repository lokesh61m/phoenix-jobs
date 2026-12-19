"""Choose an employer job page before an aggregator or application form."""

from __future__ import annotations

import urllib.parse

from .models import Job
from .storage import AGGREGATE_SOURCES


AGGREGATOR_HOSTS = {
    "himalayas.app", "jobicy.com", "remoteok.com", "linkedin.com",
    "indeed.com", "glassdoor.com", "ziprecruiter.com", "monster.com",
}


def employer_page(job: Job) -> str | None:
    if job.source_type not in AGGREGATE_SOURCES:
        return job.url
    for candidate in (job.url, job.apply_url):
        parsed = urllib.parse.urlparse(candidate)
        host = (parsed.hostname or "").lower().removeprefix("www.")
        if parsed.scheme != "https" or not host or any(host == name or host.endswith("." + name) for name in AGGREGATOR_HOSTS):
            continue
        path = parsed.path
        if host == "jobs.ashbyhq.com" and path.endswith("/application"):
            path = path.removesuffix("/application")
        elif host.endswith("myworkdayjobs.com") and path.endswith("/apply"):
            path = path.removesuffix("/apply")
        return urllib.parse.urlunparse((parsed.scheme, parsed.netloc, path, "", "", ""))
    return None
