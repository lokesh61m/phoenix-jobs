"""Cross-company discovery through Headcount Labs' public, keyless MCP search.

The source returns links to the employer's original posting. Its search is
incremental so frequent runs do not repeatedly retrieve the same records.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any

from .filtering import relevant_title, target_level_title
from .models import Job
from .sources import SSL_CONTEXT, SourceError, parse_date


ENDPOINT = "https://api.headcountlabs.com/mcp/public"
TITLE_QUERIES = (
    '(software OR backend OR frontend OR "full stack" OR SDE OR SWE OR developer) AND NOT (senior OR staff OR principal OR manager OR director OR lead)',
    '("machine learning" OR MLOps OR "AI engineer" OR "computer vision" OR NLP OR LLM) AND NOT (senior OR staff OR principal OR manager OR director OR lead)',
    '("data engineer" OR "data scientist" OR "analytics engineer" OR "data analyst" OR "platform engineer" OR infrastructure) AND NOT (senior OR staff OR principal OR manager OR director OR lead)',
)
_last_request_at = 0.0


def rfc3339(value: datetime) -> str:
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def mcp_request(method: str, params: dict[str, Any], session: str = "") -> tuple[dict[str, Any], str]:
    global _last_request_at
    elapsed = time.monotonic() - _last_request_at
    # Public MCP conversations allow 20 tool calls per minute. Keep a small
    # margin so a busy discovery window does not abort after the first page.
    if _last_request_at and elapsed < 3.1:
        time.sleep(3.1 - elapsed)
    _last_request_at = time.monotonic()
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "User-Agent": "PhoenixJobRadar/1.0 (personal job alerts)",
    }
    if session:
        headers["Mcp-Session-Id"] = session
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    request = urllib.request.Request(ENDPOINT, data=json.dumps(payload).encode(), headers=headers)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=25, context=SSL_CONTEXT) as response:
                result = json.loads(response.read().decode())
                return result, response.headers.get("mcp-session-id", session)
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt < 2:
                try:
                    delay = min(30.0, max(1.0, float(exc.headers.get("Retry-After", "5"))))
                except ValueError:
                    delay = 5.0
                time.sleep(delay)
                continue
            raise SourceError(f"Headcount Labs MCP: HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise SourceError(f"Headcount Labs MCP: {exc}") from exc
    raise SourceError("Headcount Labs MCP: request exhausted retries")


def tool_call(name: str, arguments: dict[str, Any], session: str) -> dict[str, Any]:
    response, _ = mcp_request("tools/call", {"name": name, "arguments": arguments}, session)
    result = response.get("result") or {}
    content = result.get("structuredContent") or {}
    error = content.get("error") or response.get("error")
    if result.get("isError") or error:
        raise SourceError(f"Headcount Labs {name}: {str(error or result)[:300]}")
    if not isinstance(content, dict):
        raise SourceError(f"Headcount Labs {name}: no structured response")
    return content


def search_window(session: str, query: str, start: datetime, end: datetime, posted_since: datetime) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    cursor = ""
    while True:
        arguments: dict[str, Any] = {
            "filters": {
                "country": "US",
                "first_seen_since": rfc3339(start),
                "first_seen_until": rfc3339(end),
                "posted_since": rfc3339(posted_since),
                "title_advanced": query,
                "stale": "false",
            },
            "sort": "updated",
            "limit": 50,
        }
        if cursor:
            arguments["cursor"] = cursor
        result = tool_call("search_jobs", arguments, session)
        rows.extend(result.get("data") or [])
        cursor = str(result.get("next_cursor") or "")
        if len(rows) >= 250:
            # Public search caps one request series at 250. Split the time
            # window so a busy period cannot silently hide later employers.
            if (end - start).total_seconds() < 600:
                raise SourceError("Headcount Labs public search exceeded 250 jobs in a 10-minute window")
            middle = start + (end - start) / 2
            return search_window(session, query, start, middle, posted_since) + search_window(session, query, middle, end, posted_since)
        if not cursor:
            break
    return rows


def fetch_headcount(since: datetime | None = None, now: datetime | None = None) -> list[Job]:
    now = now or datetime.now(timezone.utc)
    start = max(now - timedelta(hours=24), (since - timedelta(minutes=2)) if since else now - timedelta(hours=2))
    response, session = mcp_request(
        "initialize",
        {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "phoenix-job-radar", "version": "1.0"}},
    )
    if "result" not in response or not session:
        raise SourceError("Headcount Labs MCP: initialization failed")

    previews: dict[str, dict[str, Any]] = {}
    for query in TITLE_QUERIES:
        for row in search_window(session, query, start, now, now - timedelta(hours=24)):
            title = str((row.get("job_ad") or {}).get("title") or "")
            job_id = str(row.get("job_id") or "")
            if job_id and relevant_title(title) and target_level_title(title):
                previews[job_id] = row

    jobs: list[Job] = []
    for job_id, preview in previews.items():
        result = tool_call("get_job", {"job_id": job_id}, session)
        item = result.get("data") or {}
        ad = item.get("job_ad") or {}
        url = str(item.get("posting_url") or preview.get("posting_url") or "")
        if not url.startswith("https://") or item.get("currentness") not in (None, "current") or item.get("stale") is True:
            continue
        posted_at = parse_date(item.get("posted_at") or preview.get("posted_at"))
        if posted_at is None:
            continue
        locations = item.get("locations") or preview.get("locations") or []
        location = ", ".join(str(value) for value in locations if value)
        if item.get("work_arrangement") == "remote":
            location = f"Remote - {location}" if location else "Remote"
        location = f"{location}, United States" if location else "United States"
        jobs.append(
            Job(
                company=str(ad.get("employer") or "").strip(),
                source_type="headcountlabs",
                source_id=job_id,
                title=str(ad.get("title") or "").strip(),
                location=location,
                url=url,
                apply_url=url,
                description=str(ad.get("description") or ""),
                published_at=posted_at,
            )
        )
    return [job for job in jobs if job.company and job.title]
