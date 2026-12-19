from __future__ import annotations

import hashlib
import re
import sqlite3
import urllib.parse
from datetime import datetime, timezone
from difflib import SequenceMatcher

from .models import Job
from .sponsorship import SponsorHistory


AGGREGATE_SOURCES = {"himalayas", "jobicy", "remoteok", "headcountlabs"}


def iso(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).isoformat() if value else None


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value)


def compact(value: str) -> str:
    return re.sub(r"\W+", " ", value.lower()).strip()


def canonical_url(value: str) -> str:
    parsed = urllib.parse.urlparse(value)
    return f"{parsed.netloc.lower()}{parsed.path.rstrip('/')}" if parsed.netloc else ""


def make_fingerprint(job: Job) -> str:
    stable = "|".join((compact(job.company), compact(job.title), compact(job.location), compact(job.description)[:2500]))
    return hashlib.sha256(stable.encode("utf-8")).hexdigest()


class Store:
    def __init__(self, path: str) -> None:
        self.connection = sqlite3.connect(path)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS jobs (
                fingerprint TEXT PRIMARY KEY,
                source_type TEXT NOT NULL,
                source_id TEXT NOT NULL,
                company TEXT NOT NULL,
                title TEXT NOT NULL,
                location TEXT NOT NULL,
                url TEXT NOT NULL,
                apply_url TEXT NOT NULL,
                published_at TEXT,
                updated_at TEXT,
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                last_sent_at TEXT,
                dismissed_at TEXT,
                description TEXT NOT NULL,
                categories TEXT NOT NULL
            )
            """
        )
        if "dismissed_at" not in {row["name"] for row in self.connection.execute("PRAGMA table_info(jobs)")}:
            self.connection.execute("ALTER TABLE jobs ADD COLUMN dismissed_at TEXT")
        self.connection.execute("CREATE INDEX IF NOT EXISTS jobs_lookup ON jobs(company, title, location)")
        self.connection.execute("CREATE INDEX IF NOT EXISTS jobs_source_lookup ON jobs(company, source_type, source_id)")
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS source_fetches (source_key TEXT PRIMARY KEY, fetched_at TEXT NOT NULL)"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS source_failures (source_key TEXT PRIMARY KEY, failed_at TEXT NOT NULL)"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS company_alerts (company_key TEXT PRIMARY KEY, alerted_at TEXT NOT NULL)"
        )
        self.connection.execute(
            """CREATE TABLE IF NOT EXISTS sponsor_history (
                company_key TEXT PRIMARY KEY, checked_at TEXT NOT NULL,
                employer TEXT, year INTEGER, filings INTEGER, url TEXT
            )"""
        )
        self.connection.execute(
            """CREATE TABLE IF NOT EXISTS discovered_sources (
                source_type TEXT NOT NULL,
                board TEXT NOT NULL,
                company TEXT NOT NULL,
                discovered_at TEXT NOT NULL,
                last_relevant_at TEXT NOT NULL,
                errors INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (source_type, board)
            )"""
        )
        self.connection.commit()

    def cached_sponsor_history(self, company: str, cutoff: datetime) -> tuple[bool, SponsorHistory | None]:
        row = self.connection.execute(
            "SELECT * FROM sponsor_history WHERE company_key = ? AND checked_at >= ?",
            (compact(company), iso(cutoff)),
        ).fetchone()
        if row is None:
            return False, None
        if row["year"] is None:
            return True, None
        return True, SponsorHistory(row["employer"], row["year"], row["filings"], row["url"])

    def save_sponsor_history(self, company: str, history: SponsorHistory | None, now: datetime) -> None:
        self.connection.execute(
            """INSERT INTO sponsor_history(company_key, checked_at, employer, year, filings, url)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(company_key) DO UPDATE SET checked_at = excluded.checked_at,
            employer = excluded.employer, year = excluded.year,
            filings = excluded.filings, url = excluded.url""",
            (compact(company), iso(now), history.employer if history else None,
             history.year if history else None, history.filings if history else None,
             history.url if history else None),
        )
        self.connection.commit()

    def register_discovered_source(self, entry: dict, now: datetime) -> None:
        self.connection.execute(
            """INSERT INTO discovered_sources(source_type, board, company, discovered_at, last_relevant_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(source_type, board) DO UPDATE SET company = excluded.company,
                last_relevant_at = excluded.last_relevant_at, errors = 0""",
            (entry["type"], entry["board"], entry["company"], iso(now), iso(now)),
        )
        self.connection.commit()

    def discovered_entries(self, cutoff: datetime) -> list[dict]:
        rows = self.connection.execute(
            "SELECT * FROM discovered_sources WHERE last_relevant_at >= ? AND errors < 3 ORDER BY last_relevant_at DESC",
            (iso(cutoff),),
        ).fetchall()
        return [
            {"company": row["company"], "type": row["source_type"], "board": row["board"], "min_interval_minutes": 60, "discovered": True}
            for row in rows
        ]

    def record_discovered_error(self, entry: dict) -> None:
        self.connection.execute(
            "UPDATE discovered_sources SET errors = errors + 1 WHERE source_type = ? AND board = ?",
            (entry["type"], entry["board"]),
        )
        self.connection.commit()

    def last_source_fetch(self, source_key: str) -> datetime | None:
        row = self.connection.execute(
            "SELECT fetched_at FROM source_fetches WHERE source_key = ?", (source_key,)
        ).fetchone()
        return parse_iso(row["fetched_at"]) if row else None

    def source_due(self, source_key: str, now: datetime, interval_minutes: int) -> bool:
        failed = self.connection.execute(
            "SELECT failed_at FROM source_failures WHERE source_key = ?", (source_key,)
        ).fetchone()
        if failed and (now - (parse_iso(failed["failed_at"]) or now)).total_seconds() < max(30, interval_minutes) * 60:
            return False
        if interval_minutes <= 0:
            return True
        last = self.last_source_fetch(source_key)
        return last is None or (now - last).total_seconds() >= interval_minutes * 60

    def mark_source_failed(self, source_key: str, at: datetime) -> None:
        self.connection.execute(
            "INSERT INTO source_failures(source_key, failed_at) VALUES (?, ?) ON CONFLICT(source_key) DO UPDATE SET failed_at = excluded.failed_at",
            (source_key, iso(at)),
        )
        self.connection.commit()

    def mark_source_fetched(self, source_key: str, at: datetime) -> None:
        self.connection.execute(
            "INSERT INTO source_fetches(source_key, fetched_at) VALUES (?, ?) ON CONFLICT(source_key) DO UPDATE SET fetched_at = excluded.fetched_at",
            (source_key, iso(at)),
        )
        self.connection.execute("DELETE FROM source_failures WHERE source_key = ?", (source_key,))
        self.connection.commit()

    def recent_jobs(self, cutoff: datetime) -> list[Job]:
        rows = self.connection.execute(
            "SELECT * FROM jobs WHERE last_seen_at >= ? ORDER BY last_seen_at DESC", (iso(cutoff),)
        ).fetchall()
        return [
            Job(
                company=row["company"], source_type=row["source_type"], source_id=row["source_id"],
                title=row["title"], location=row["location"], url=row["url"],
                apply_url=row["apply_url"], description=row["description"],
                published_at=parse_iso(row["published_at"]), updated_at=parse_iso(row["updated_at"]),
                first_seen_at=parse_iso(row["first_seen_at"]) or datetime.now(timezone.utc),
                last_seen_at=parse_iso(row["last_seen_at"]) or datetime.now(timezone.utc),
                last_sent_at=parse_iso(row["last_sent_at"]), fingerprint=row["fingerprint"],
                categories=row["categories"].split(",") if row["categories"] else [],
            )
            for row in rows
        ]

    def pending_jobs(self, cutoff: datetime, limit: int = 100) -> list[Job]:
        rows = self.connection.execute(
            "SELECT * FROM jobs WHERE last_sent_at IS NULL AND dismissed_at IS NULL AND COALESCE(published_at, updated_at, first_seen_at) >= ? ORDER BY first_seen_at LIMIT ?",
            (iso(cutoff), limit),
        ).fetchall()
        return [
            Job(
                company=row["company"], source_type=row["source_type"], source_id=row["source_id"],
                title=row["title"], location=row["location"], url=row["url"], apply_url=row["apply_url"],
                description=row["description"], published_at=parse_iso(row["published_at"]),
                updated_at=parse_iso(row["updated_at"]), first_seen_at=parse_iso(row["first_seen_at"]) or datetime.now(timezone.utc),
                last_seen_at=parse_iso(row["last_seen_at"]) or datetime.now(timezone.utc),
                fingerprint=row["fingerprint"], categories=row["categories"].split(",") if row["categories"] else [],
            )
            for row in rows
        ]

    def dismiss_pending(self, jobs: list[Job], at: datetime) -> None:
        for job in jobs:
            self.connection.execute(
                "UPDATE jobs SET dismissed_at = ? WHERE fingerprint = ? AND last_sent_at IS NULL",
                (iso(at), job.fingerprint),
            )
        self.connection.commit()

    def company_stats(self, company: str, cutoff: datetime) -> tuple[int, int, datetime | None]:
        row = self.connection.execute(
            "SELECT COUNT(*) AS total, SUM(CASE WHEN published_at >= ? THEN 1 ELSE 0 END) AS recent, MIN(first_seen_at) AS first_seen FROM jobs WHERE LOWER(company) = LOWER(?) AND dismissed_at IS NULL",
            (iso(cutoff), company),
        ).fetchone()
        return int(row["total"] or 0), int(row["recent"] or 0), parse_iso(row["first_seen"])

    def company_alert_due(self, company: str, now: datetime, interval_days: int = 7) -> bool:
        row = self.connection.execute(
            "SELECT alerted_at FROM company_alerts WHERE company_key = ?", (compact(company),)
        ).fetchone()
        return row is None or (now - (parse_iso(row["alerted_at"]) or now)).days >= interval_days

    def mark_company_alerted(self, companies: list[str], now: datetime) -> None:
        for company in companies:
            self.connection.execute(
                "INSERT INTO company_alerts(company_key, alerted_at) VALUES (?, ?) ON CONFLICT(company_key) DO UPDATE SET alerted_at = excluded.alerted_at",
                (compact(company), iso(now)),
            )
        self.connection.commit()

    def company_sent_recently(self, company: str, cutoff: datetime) -> bool:
        return self.connection.execute(
            "SELECT 1 FROM jobs WHERE LOWER(company) = LOWER(?) AND last_sent_at >= ? LIMIT 1",
            (company, iso(cutoff)),
        ).fetchone() is not None

    def company_has_eligible_recent(self, company: str, cutoff: datetime) -> bool:
        return self.connection.execute(
            "SELECT 1 FROM jobs WHERE LOWER(company) = LOWER(?) AND published_at >= ? LIMIT 1",
            (company, iso(cutoff)),
        ).fetchone() is not None

    def upsert(self, job: Job) -> tuple[Job, bool]:
        job.fingerprint = make_fingerprint(job)
        current = self.connection.execute("SELECT * FROM jobs WHERE fingerprint = ?", (job.fingerprint,)).fetchone()
        if not current and job.source_type and job.source_id:
            # A posting's description or URL can change while its source ID
            # remains stable. Prefer that stable career-page identity before
            # treating the changed payload as a new posting.
            current = self.connection.execute(
                "SELECT * FROM jobs WHERE company = ? AND source_type = ? AND source_id = ? ORDER BY last_seen_at DESC LIMIT 1",
                (job.company, job.source_type, job.source_id),
            ).fetchone()
        if not current and canonical_url(job.url):
            # Broad indexes sometimes use a longer legal employer name than
            # the company's career board. The same public job URL is still
            # one posting, even when those company labels differ.
            url_base = job.url.split("?", 1)[0].rstrip("/")
            candidates = self.connection.execute(
                "SELECT * FROM jobs WHERE url LIKE ? ORDER BY last_seen_at DESC LIMIT 20",
                (url_base + "%",),
            ).fetchall()
            current = next((row for row in candidates if canonical_url(row["url"]) == canonical_url(job.url)), None)
        if current:
            if job.source_type in AGGREGATE_SOURCES and current["source_type"] not in AGGREGATE_SOURCES:
                self.connection.execute(
                    "UPDATE jobs SET last_seen_at = ?, dismissed_at = NULL WHERE fingerprint = ?", (iso(job.last_seen_at), current["fingerprint"])
                )
                self.connection.commit()
                job.fingerprint = current["fingerprint"]
                job.first_seen_at = parse_iso(current["first_seen_at"]) or job.first_seen_at
                job.last_sent_at = parse_iso(current["last_sent_at"])
                job.source_type, job.source_id = current["source_type"], current["source_id"]
                job.url, job.apply_url = current["url"], current["apply_url"]
                return job, False
            job.fingerprint = current["fingerprint"]
            self.connection.execute(
                """
                UPDATE jobs SET source_type = ?, source_id = ?, company = ?, title = ?, location = ?,
                    url = ?, apply_url = ?, published_at = ?, last_seen_at = ?, updated_at = ?,
                    description = ?, categories = ?, dismissed_at = NULL WHERE fingerprint = ?
                """,
                (
                    job.source_type, job.source_id, job.company, job.title, job.location,
                    job.url, job.apply_url, iso(job.published_at), iso(job.last_seen_at),
                    iso(job.updated_at), job.description, ",".join(job.categories), job.fingerprint,
                ),
            )
            job.first_seen_at = parse_iso(current["first_seen_at"]) or job.first_seen_at
            job.last_sent_at = parse_iso(current["last_sent_at"])
            self.connection.commit()
            return job, False

        # URL changes and small text edits are common during reposts. Treat a close
        # match from the same company/title/location as the same posting. Some
        # boards also publish duplicate requisition IDs with slightly different
        # descriptions on the same day, so the posting date is another strong
        # duplicate signal.
        candidates = self.connection.execute(
            "SELECT * FROM jobs WHERE company = ? AND title = ? ORDER BY last_seen_at DESC LIMIT 50",
            (job.company, job.title),
        ).fetchall()
        new_body = compact(job.description)[:2500]
        published_day = iso(job.published_at)[:10] if job.published_at else None
        for candidate in candidates:
            same_url = candidate["url"].split("?", 1)[0].rstrip("/") == job.url.split("?", 1)[0].rstrip("/")
            if not same_url and compact(candidate["location"]) != compact(job.location):
                continue
            old_body = compact(candidate["description"])[:2500]
            candidate_day = (candidate["published_at"] or "")[:10] or None
            same_posting_day = published_day and candidate_day == published_day
            similar_body = new_body and old_body and SequenceMatcher(None, new_body, old_body).ratio() >= 0.92
            if same_url or same_posting_day or similar_body:
                if job.source_type in AGGREGATE_SOURCES and candidate["source_type"] not in AGGREGATE_SOURCES:
                    self.connection.execute(
                        "UPDATE jobs SET last_seen_at = ?, dismissed_at = NULL WHERE fingerprint = ?", (iso(job.last_seen_at), candidate["fingerprint"])
                    )
                    self.connection.commit()
                    job.fingerprint = candidate["fingerprint"]
                    job.first_seen_at = parse_iso(candidate["first_seen_at"]) or job.first_seen_at
                    job.last_sent_at = parse_iso(candidate["last_sent_at"])
                    job.source_type, job.source_id = candidate["source_type"], candidate["source_id"]
                    job.url, job.apply_url = candidate["url"], candidate["apply_url"]
                    return job, False
                job.fingerprint = candidate["fingerprint"]
                job.first_seen_at = parse_iso(candidate["first_seen_at"]) or job.first_seen_at
                job.last_sent_at = parse_iso(candidate["last_sent_at"])
                self.connection.execute(
                    """
                    UPDATE jobs SET source_type = ?, source_id = ?, url = ?, apply_url = ?,
                        published_at = ?, last_seen_at = ?, updated_at = ?, description = ?, categories = ?, dismissed_at = NULL
                    WHERE fingerprint = ?
                    """,
                    (
                        job.source_type, job.source_id, job.url, job.apply_url, iso(job.published_at),
                        iso(job.last_seen_at), iso(job.updated_at), job.description, ",".join(job.categories),
                        job.fingerprint,
                    ),
                )
                self.connection.commit()
                return job, False

        self.connection.execute(
            """
            INSERT INTO jobs (
                fingerprint, source_type, source_id, company, title, location, url, apply_url,
                published_at, updated_at, first_seen_at, last_seen_at, description, categories
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job.fingerprint, job.source_type, job.source_id, job.company, job.title,
                job.location, job.url, job.apply_url, iso(job.published_at), iso(job.updated_at),
                iso(job.first_seen_at), iso(job.last_seen_at), job.description, ",".join(job.categories),
            ),
        )
        self.connection.commit()
        return job, True

    def mark_sent(self, jobs: list[Job], sent_at: datetime) -> None:
        for job in jobs:
            self.connection.execute("UPDATE jobs SET last_sent_at = ? WHERE fingerprint = ?", (iso(sent_at), job.fingerprint))
        self.connection.commit()
