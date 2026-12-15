from __future__ import annotations

import hashlib
import re
import sqlite3
from datetime import datetime, timezone
from difflib import SequenceMatcher

from .models import Job


def iso(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).isoformat() if value else None


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value)


def compact(value: str) -> str:
    return re.sub(r"\W+", " ", value.lower()).strip()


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
                description TEXT NOT NULL,
                categories TEXT NOT NULL
            )
            """
        )
        self.connection.execute("CREATE INDEX IF NOT EXISTS jobs_lookup ON jobs(company, title, location)")
        self.connection.execute("CREATE INDEX IF NOT EXISTS jobs_source_lookup ON jobs(company, source_type, source_id)")
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS source_fetches (source_key TEXT PRIMARY KEY, fetched_at TEXT NOT NULL)"
        )
        self.connection.commit()

    def source_due(self, source_key: str, now: datetime, interval_minutes: int) -> bool:
        if interval_minutes <= 0:
            return True
        row = self.connection.execute(
            "SELECT fetched_at FROM source_fetches WHERE source_key = ?", (source_key,)
        ).fetchone()
        return row is None or (now - (parse_iso(row["fetched_at"]) or now)).total_seconds() >= interval_minutes * 60

    def mark_source_fetched(self, source_key: str, at: datetime) -> None:
        self.connection.execute(
            "INSERT INTO source_fetches(source_key, fetched_at) VALUES (?, ?) ON CONFLICT(source_key) DO UPDATE SET fetched_at = excluded.fetched_at",
            (source_key, iso(at)),
        )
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
        if current:
            if job.source_type in {"himalayas", "jobicy", "remoteok"} and current["source_type"] not in {"himalayas", "jobicy", "remoteok"}:
                self.connection.execute(
                    "UPDATE jobs SET last_seen_at = ? WHERE fingerprint = ?", (iso(job.last_seen_at), current["fingerprint"])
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
                    description = ?, categories = ? WHERE fingerprint = ?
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
            if compact(candidate["location"]) != compact(job.location):
                continue
            old_body = compact(candidate["description"])[:2500]
            candidate_day = (candidate["published_at"] or "")[:10] or None
            same_posting_day = published_day and candidate_day == published_day
            similar_body = new_body and old_body and SequenceMatcher(None, new_body, old_body).ratio() >= 0.92
            if same_posting_day or similar_body:
                if job.source_type in {"himalayas", "jobicy", "remoteok"} and candidate["source_type"] not in {"himalayas", "jobicy", "remoteok"}:
                    self.connection.execute(
                        "UPDATE jobs SET last_seen_at = ? WHERE fingerprint = ?", (iso(job.last_seen_at), candidate["fingerprint"])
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
                        published_at = ?, last_seen_at = ?, updated_at = ?, description = ?, categories = ?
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
