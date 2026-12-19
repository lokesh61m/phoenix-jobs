from __future__ import annotations

import argparse
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import companies_path, db_path, env_int, setup_environment
from .filtering import categories_for, is_us_role, passes, passes_experience, sponsorship_status, target_level_title
from .links import employer_page
from .models import Job
from .sources import fetch_source, official_board_from_url
from .sponsorship import fetch_history
from .storage import AGGREGATE_SOURCES, Store, compact
from .telegram import TelegramError, resolve_chat_ids, send_company_activity, send_jobs


def load_companies(path: Path) -> list[dict[str, str]]:
    return [entry for entry in json.loads(path.read_text()) if entry.get("enabled", True)]


def is_fresh(job: Job, cutoff: datetime) -> bool:
    source_date = job.effective_date
    return source_date is None or source_date >= cutoff


def scan(dry_run: bool = False) -> int:
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=env_int("LOOKBACK_HOURS", 24))
    week_ago = now - timedelta(days=7)
    store = Store(str(db_path()))
    activity: dict[str, dict[str, Job]] = {}
    source_count = 0
    source_errors = 0

    entries = load_companies(companies_path())
    fixed_boards = {(entry["type"], entry.get("board", "").lower()) for entry in entries}
    entries.extend(
        entry for entry in store.discovered_entries(now - timedelta(days=30))
        if (entry["type"], entry["board"].lower()) not in fixed_boards
    )
    due_entries = []
    for entry in entries:
        source_key = f"{entry['type']}:{entry['company']}"
        if store.source_due(source_key, now, int(entry.get("min_interval_minutes", 0))):
            ready = dict(entry)
            if entry["type"] == "headcountlabs":
                last_fetch = store.last_source_fetch(source_key)
                if last_fetch:
                    ready["_since"] = last_fetch.isoformat()
            due_entries.append(ready)
    skipped = len(entries) - len(due_entries)
    workers = max(1, min(16, env_int("FETCH_WORKERS", 12)))
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(fetch_source, entry): (entry, time.monotonic()) for entry in due_entries}
        for future in as_completed(futures):
            entry, started_at = futures[future]
            elapsed = time.monotonic() - started_at
            if elapsed >= 60:
                print(f"[source timing] {entry['company']} ({entry['type']}): {elapsed:.0f}s")
            try:
                fetched = future.result()
                source_count += 1
                store.mark_source_fetched(f"{entry['type']}:{entry['company']}", now)
            except Exception as exc:
                source_errors += 1
                print(f"[source error] {entry['company']} ({entry['type']}): {exc}")
                store.mark_source_failed(f"{entry['type']}:{entry['company']}", now)
                if entry.get("discovered"):
                    store.record_discovered_error(entry)
                continue
            for job in fetched:
                career_url = employer_page(job)
                if career_url is None:
                    continue
                job.url = career_url
                if job.effective_date and job.effective_date >= week_ago and not any(word in job.title.lower() for word in ("intern", "apprentice", "co-op", "co op", "student")) and target_level_title(job.title) and categories_for(job) and is_us_role(job) and passes_experience(job):
                    activity.setdefault(compact(job.company), {})[f"{job.source_type}:{job.source_id}"] = job
                if not is_fresh(job, cutoff):
                    continue
                if passes(job):
                    store.upsert(job)
                    if job.source_type in AGGREGATE_SOURCES:
                        board = official_board_from_url(job.url, job.company) or official_board_from_url(job.apply_url, job.company)
                        if board:
                            store.register_discovered_source(board, now)

    # Pending jobs remain in SQLite when Telegram is unavailable or one busy
    # scan finds more than a safe single-batch limit. Drain them on later runs.
    history_lookups = 0
    history_errors = 0

    def sponsorship_decision(job: Job) -> bool | None:
        nonlocal history_lookups, history_errors
        status = sponsorship_status(job.description)
        if status == "not available":
            return False
        if status == "confirmed in posting":
            job.sponsorship_signal = "Yes · stated in job posting"
            job.sponsorship_url = job.url
            return True
        cached, history = store.cached_sponsor_history(job.company, now - timedelta(days=7))
        if not cached:
            if history_lookups >= 20:
                return None  # Keep pending until a later scan can check this employer.
            history_lookups += 1
            try:
                history = fetch_history(job.company)
            except Exception as exc:
                history_errors += 1
                print(f"[sponsorship lookup error] {job.company}: {exc}")
                return None
            store.save_sponsor_history(job.company, history, now)
        if history is None:
            return False
        job.sponsorship_signal = f"Employer history: {history.filings} H-1B LCA records in {history.year} · this role unconfirmed"
        job.sponsorship_url = history.url
        return True

    accepted, rejected = [], []
    for job in store.pending_jobs(cutoff, limit=10000):
        career_url = employer_page(job)
        if not career_url or not passes(job):
            rejected.append(job)
            continue
        job.url = career_url
        decision = sponsorship_decision(job)
        if decision is True:
            accepted.append(job)
        elif decision is False:
            rejected.append(job)
    if rejected:
        store.dismiss_pending(rejected, now)
    new_jobs = accepted[:100]
    for job in new_jobs:
        total, recent, first_seen = store.company_stats(job.company, week_ago)
        if recent >= 3:
            job.hiring_signal = f"Strong hiring activity · {recent} qualifying posts found in 7 days"
        elif first_seen and first_seen >= cutoff and total == recent:
            job.hiring_signal = "New company discovered · hiring now"
        else:
            job.hiring_signal = "Hiring now"
    alerted_companies = {compact(job.company) for job in accepted}
    company_alerts = []
    for key, postings in activity.items():
        job = max(postings.values(), key=lambda item: item.effective_date or week_ago)
        if (len(postings) >= 2 or (job.effective_date and job.effective_date >= cutoff)) and key not in alerted_companies:
            if not store.company_sent_recently(job.company, week_ago) and store.company_alert_due(job.company, now):
                if sponsorship_decision(job) is True:
                    company_alerts.append(job)
    new_jobs.sort(key=lambda job: (job.company.lower(), job.title.lower()))
    company_alerts.sort(key=lambda job: job.company.lower())
    print(f"[scan] sources={source_count} skipped={skipped} errors={source_errors} sponsorship_lookups={history_lookups} sponsorship_errors={history_errors} new_jobs={len(new_jobs)} company_alerts={len(company_alerts)}")
    if dry_run:
        for job in new_jobs:
            print(f"- {job.company} | {job.title} | {job.location} | {job.url}")
        for job in company_alerts:
            print(f"[company hiring] {job.company} | {job.title} | {job.url}")
        return len(new_jobs)
    if not new_jobs and not company_alerts:
        return 0

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        print("[notify] TELEGRAM_BOT_TOKEN is not configured; jobs remain unsent and will retry next scan")
        return len(new_jobs)
    try:
        chat_ids = resolve_chat_ids(token)
        if new_jobs:
            send_jobs(token, chat_ids, new_jobs, now)
            store.mark_sent(new_jobs, now)
            print(f"[notify] sent {len(new_jobs)} jobs to {len(chat_ids)} Telegram subscriber(s)")
        if company_alerts:
            send_company_activity(token, chat_ids, company_alerts)
            store.mark_company_alerted([job.company for job in company_alerts], now)
            print(f"[notify] sent {len(company_alerts)} company hiring signals to {len(chat_ids)} Telegram subscriber(s)")
    except (TelegramError, OSError) as exc:
        print(f"[notify error] {exc}")
    return len(new_jobs)


def main() -> None:
    setup_environment()
    parser = argparse.ArgumentParser(description="Monitor fresh US software and AI jobs")
    parser.add_argument("--once", action="store_true", help="run one scan and exit")
    parser.add_argument("--dry-run", action="store_true", help="scan and print new jobs without Telegram")
    args = parser.parse_args()
    if args.once:
        scan(dry_run=args.dry_run)
        return

    interval = max(5, env_int("POLL_INTERVAL_MINUTES", 20)) * 60
    print(f"Software Job Radar running; refresh interval={interval // 60} minutes")
    while True:
        started = time.monotonic()
        scan(dry_run=args.dry_run)
        remaining = interval - (time.monotonic() - started)
        if remaining > 0:
            time.sleep(remaining)
