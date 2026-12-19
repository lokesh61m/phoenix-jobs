import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from job_radar import app
from job_radar.filtering import passes, relevant_title, sponsorship_status
from job_radar.headcount import fetch_headcount
from job_radar.links import employer_page
from job_radar.models import Job
from job_radar.sponsorship import SponsorHistory, parse_history_page, same_employer
from job_radar.sources import (
    amd,
    ashby,
    goldman,
    greenhouse,
    himalayas,
    jpmorgan,
    jobicy,
    microsoft,
    official_board_from_url,
    parse_date,
    remoteok,
    search_page_count,
    workday_job_url,
)
from job_radar.storage import Store
from job_radar.telegram import TelegramError, format_job, resolve_chat_ids


def make_job(title="Software Engineer", description="Build backend services.", source_id="1"):
    return Job(
        company="Example",
        source_type="test",
        source_id=source_id,
        title=title,
        location="Seattle, WA, USA",
        url=f"https://example.com/jobs/{source_id}",
        apply_url=f"https://example.com/jobs/{source_id}",
        description=description,
    )


class FilteringTests(unittest.TestCase):
    def test_sponsorship_labels_and_explicit_exclusion(self):
        self.assertEqual(sponsorship_status("Visa sponsorship is available for this role."), "confirmed in posting")
        self.assertEqual(sponsorship_status("We cannot provide visa sponsorship."), "not available")
        self.assertEqual(sponsorship_status("Must be authorized to work without employer sponsorship."), "not available")
        self.assertEqual(sponsorship_status("Must work without current or future need for visa sponsorship."), "not available")
        self.assertEqual(sponsorship_status("This position is not eligible for visa sponsorship."), "not available")
        self.assertEqual(sponsorship_status("Build systems with Python."), "unverified")
        self.assertFalse(passes(make_job(description="Requires 2 years. We will not sponsor visas.")))
        self.assertTrue(passes(make_job(description="Requires 2 years. Visa sponsorship is available.")))

    def test_data_science_is_in_scope(self):
        self.assertTrue(passes(make_job(title="Data Scientist I", description="Build ML models with 2 years experience.")))
        self.assertFalse(passes(make_job(title="Cancer Data Analyst", description="Maintain patient cancer registry records.")))
        self.assertTrue(passes(make_job(title="Data Analyst, BI", description="Build SQL dashboards with 2 years of experience.")))
        self.assertFalse(relevant_title("Summer 2027 Software Engineering Intern"))
        self.assertFalse(relevant_title("Sr. Software Engineer"))
        ambiguous = make_job(title="Member of Technical Staff, Robotics", description="Build robots with Python.")
        ambiguous.department = "Software Engineering"
        self.assertFalse(passes(ambiguous))
        self.assertFalse(passes(make_job(title="Application Engineer (FAE/AE)", description="Build Python tools.")))

    def test_excludes_senior_and_manager_titles(self):
        self.assertFalse(passes(make_job(title="Senior Software Engineer")))
        self.assertFalse(passes(make_job(title="Sr. Software Engineer")))
        self.assertFalse(passes(make_job(title="Software Engineer, Staff")))
        self.assertFalse(passes(make_job(title="Software Engineer, Principal")))
        self.assertFalse(passes(make_job(title="Software Engineering Manager")))
        self.assertFalse(passes(make_job(title="Lead Software Engineer")))
        self.assertFalse(passes(make_job(title="Software Engineer III")))
        self.assertFalse(passes(make_job(title="Software Engineer L3")))
        self.assertFalse(passes(make_job(title="Software Engineer IC4")))
        self.assertFalse(passes(make_job(title="Software Engineer, Level 4")))
        self.assertFalse(passes(make_job(title="Software Engineering MTS III")))
        self.assertFalse(passes(make_job(title="SWE 3")))
        self.assertTrue(passes(make_job(title="Software Engineer II")))
        self.assertTrue(passes(make_job(title="Software Engineer 2")))

    def test_accepts_up_to_three_and_a_half_years(self):
        self.assertTrue(passes(make_job(description="Requires 3.5+ years of experience.")))
        self.assertTrue(passes(make_job(description="Requires 2-3 years of experience.")))

    def test_rejects_more_than_three_and_a_half_years(self):
        self.assertFalse(passes(make_job(description="Requires 4 years of experience.")))
        self.assertFalse(passes(make_job(description="Requires 3-5 years of experience.")))
        self.assertFalse(passes(make_job(description="Requires five years of experience.")))
        self.assertFalse(passes(make_job(description="Required: 5 years of experience. Preferred: Python.")))
        self.assertFalse(passes(make_job(description="Minimum qualifications: 5 years of experience Preferred: Python")))
        self.assertFalse(passes(make_job(description="5 years preferred; 4 years required.")))

    def test_allows_higher_preferred_experience(self):
        self.assertTrue(passes(make_job(description="5+ years preferred; 3 years required.")))

    def test_allows_higher_experience_in_a_preferred_section(self):
        self.assertTrue(
            passes(
                make_job(
                    description=(
                        "Required Qualifications: Bachelor's degree and 2+ years of experience. "
                        "Preferred Qualifications: Master's degree and 5+ years of experience."
                    )
                )
            )
        )


class SourceUrlTests(unittest.TestCase):
    def test_discovered_job_links_resolve_to_official_boards(self):
        board = official_board_from_url("https://jobs.ashbyhq.com/Clera/7f9b5b4f-c78f-4309-a9b7-1fef97abab3a", "Clera")
        self.assertEqual((board["type"], board["board"]), ("ashby", "Clera"))
        self.assertEqual(official_board_from_url("https://boards.greenhouse.io/cloudflare/jobs/123?gh_jid=123", "Cloudflare")["board"], "cloudflare")
        self.assertIsNone(official_board_from_url("https://boards.greenhouse.io.evil.example/cloudflare/jobs/123", "Cloudflare"))

    def test_greenhouse_uses_office_location_when_label_is_hybrid(self):
        payload = {"jobs": [{"id": 123, "title": "Software Engineer", "location": {"name": "Hybrid"}, "offices": [{"name": "Austin", "location": "Austin, TX, United States"}], "absolute_url": "https://boards.greenhouse.io/cloudflare/jobs/123", "first_published": "2026-12-15T10:00:00Z", "content": "Requires 2 years."}]}
        with patch("job_radar.sources.get_json", return_value=payload):
            job = greenhouse("Cloudflare", "cloudflare")[0]
        self.assertIn("Austin, TX", job.location)
        self.assertTrue(passes(job))

    def test_headcount_uses_original_career_url_and_full_description(self):
        preview = {"job_id": "job-1", "job_ad": {"title": "Software Engineer"}, "locations": ["Denver, US-CO, US"], "posted_at": "2026-12-15T10:00:00Z"}
        detail = {"data": {"job_id": "job-1", "job_ad": {"title": "Software Engineer", "employer": "New Startup", "description": "Requires 2 years. Visa sponsorship is available."}, "locations": ["Denver, US-CO, US"], "posting_url": "https://jobs.ashbyhq.com/new-startup/job-1", "posted_at": "2026-12-15T10:00:00Z", "currentness": "current", "stale": False}}
        now = datetime(2026, 12, 15, 11, tzinfo=timezone.utc)
        with patch("job_radar.headcount.mcp_request", return_value=({"result": {}}, "session")), patch("job_radar.headcount.search_window", side_effect=[[preview], [], []]), patch("job_radar.headcount.tool_call", return_value=detail):
            jobs = fetch_headcount(now=now)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].company, "New Startup")
        self.assertEqual(jobs[0].url, "https://jobs.ashbyhq.com/new-startup/job-1")
        self.assertTrue(passes(jobs[0]))

    def test_himalayas_accepts_only_explicit_us_and_keeps_source_attribution(self):
        item = {"companyName": "NewCo", "title": "Software Engineer", "guid": "https://himalayas.app/companies/newco/jobs/software-engineer", "applicationLink": "https://newco.example/apply", "locationRestrictions": ["United States"], "pubDate": 1797000000, "description": "Build services."}
        other = {**item, "guid": "https://himalayas.app/companies/newco/jobs/worldwide", "locationRestrictions": ["Worldwide"]}
        with patch("job_radar.sources.get_json", return_value={"jobs": [item, other]}):
            jobs = himalayas()
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].apply_url, "https://newco.example/apply")
        self.assertIn("Source:", format_job(jobs[0]))

    def test_jobicy_and_remoteok_normalize_us_remote(self):
        with patch("job_radar.sources.get_json", return_value={"jobs": [{"id": 42, "url": "https://jobicy.com/jobs/42", "companyName": "NewCo", "jobTitle": "ML Engineer", "jobDescription": "Build ML systems", "pubDate": "2026-12-15T10:00:00Z"}]}):
            jobs = jobicy()
        self.assertEqual(jobs[0].location, "Remote - United States")
        self.assertTrue(passes(jobs[0]))
        with patch("job_radar.sources.get_json", return_value=[{"legal": "metadata"}, {"id": 1, "company": "NewCo", "position": "Software Engineer", "location": "US Only", "date": "2026-12-15T10:00:00Z", "url": "https://remoteok.com/remote-jobs/1"}, {"id": 2, "company": "NewCo", "position": "Software Engineer", "location": "Worldwide", "date": "2026-12-15T10:00:00Z", "url": "https://remoteok.com/remote-jobs/2"}]):
            jobs = remoteok()
        self.assertEqual(len(jobs), 1)
        self.assertTrue(passes(jobs[0]))

    def test_search_page_count_uses_api_total(self):
        payload = {"data": {"count": 474}}
        self.assertEqual(search_page_count(payload, configured_pages=3), 48)
        self.assertEqual(search_page_count(payload, configured_pages=3, maximum_pages=20), 20)
        self.assertEqual(search_page_count(payload, configured_pages=2, page_size=20), 24)

    def test_microsoft_stops_after_old_date_sorted_page(self):
        recent = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        old = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
        pages = [
            {"data": {"count": 100, "positions": [{"id": "fresh", "name": "Software Engineer II", "postedTs": recent, "locations": ["United States"], "positionUrl": "/job/fresh"}]}},
            {"data": {"count": 100, "positions": [{"id": "old", "name": "Software Engineer II", "postedTs": old, "locations": ["United States"], "positionUrl": "/job/old"}]}},
        ]
        with patch("job_radar.sources.get_page_json", side_effect=pages) as search, patch(
            "job_radar.sources.get_json", return_value={"data": {"jobDescription": "Build software."}}
        ) as detail:
            jobs = microsoft("Microsoft", ["software engineer"], pages=3)
        self.assertEqual(search.call_count, 2)
        self.assertEqual(detail.call_count, 1)
        self.assertEqual(len(jobs), 2)

    def test_parse_date_handles_yesterday(self):
        self.assertIsNotNone(parse_date("Posted Yesterday"))

    def test_ashby_uses_stable_id_and_canonical_urls(self):
        payload = {
            "jobs": [
                {
                    "id": "job-123",
                    "title": "Software Engineer",
                    "jobUrl": "https://jobs.ashbyhq.com/example/job-123/application",
                    "applyUrl": "https://jobs.ashbyhq.com/old-board/removed-job/application",
                }
            ]
        }
        with patch("job_radar.sources.get_json", return_value=payload):
            job = ashby("Example", "example")[0]
        self.assertEqual(job.source_id, "job-123")
        self.assertEqual(job.url, "https://jobs.ashbyhq.com/example/job-123")
        self.assertEqual(job.apply_url, "https://jobs.ashbyhq.com/example/job-123/application")
        self.assertIn('href="https://jobs.ashbyhq.com/example/job-123"', format_job(job))

    def test_amd_uses_public_job_page_for_telegram_link(self):
        payload = {
            "jobs": [
                {
                    "data": {
                        "req_id": "123",
                        "slug": "123",
                        "title": "Software Engineer",
                        "location_name": "Austin, TX, United States",
                        "apply_url": "https://careers-amd.icims.com/jobs/123/login",
                        "posted_date": "2026-10-19",
                    }
                }
            ]
        }
        with patch("job_radar.sources.get_page_json", return_value=payload):
            job = amd("AMD", ["software engineer"], pages=1)[0]

        self.assertEqual(job.url, "https://careers.amd.com/careers-home/jobs/123")
        self.assertEqual(job.apply_url, "https://careers-amd.icims.com/jobs/123/login")
        rendered = format_job(job)
        self.assertIn('href="https://careers.amd.com/careers-home/jobs/123"', rendered)
        self.assertIn(">View job</a>", rendered)
        self.assertNotIn("careers-amd.icims.com", rendered)

    def test_workday_url_includes_site_path(self):
        self.assertEqual(
            workday_job_url(
                "zoom.wd5.myworkdayjobs.com",
                "Zoom",
                "/job/San-Jose-CA/Software-Engineer_R19747-1",
            ),
            "https://zoom.wd5.myworkdayjobs.com/Zoom/job/San-Jose-CA/Software-Engineer_R19747-1",
        )

    def test_workday_url_does_not_duplicate_existing_site_path(self):
        self.assertEqual(
            workday_job_url(
                "salesforce.wd12.myworkdayjobs.com",
                "External_Career_Site",
                "/External_Career_Site/job/California---San-Francisco/Job_JR123",
            ),
            "https://salesforce.wd12.myworkdayjobs.com/External_Career_Site/job/California---San-Francisco/Job_JR123",
        )

    def test_goldman_uses_external_source_id_and_role_url(self):
        search = {
            "data": {
                "roleSearch": {
                    "totalCount": 1,
                    "items": [
                        {
                            "roleId": "role-1_GS_EARLY_CAREER",
                            "jobTitle": "Software Engineer - Analyst - New York",
                            "jobFunction": "Software Engineering",
                            "locations": [{"city": "New York", "state": "NY", "country": "United States"}],
                            "externalSource": {"sourceId": "role-1"},
                        }
                    ],
                }
            }
        }
        detail = {
            "data": {
                "role": {
                    "roleId": "role-1_GS_EARLY_CAREER",
                    "jobTitle": "Software Engineer - Analyst - New York",
                    "jobFunction": "Software Engineering",
                    "locations": [{"city": "New York", "state": "NY", "country": "United States"}],
                    "shortDescription": "Build software.",
                    "descriptionHtml": "<p>Requires 2+ years of experience.</p>",
                    "lastPostedDate": "2026-10-13T10:00:00Z",
                    "lastModifiedDate": "2026-10-13T10:00:00Z",
                }
            }
        }
        with patch("job_radar.sources.post_json", side_effect=[search, detail]):
            job = goldman("Goldman Sachs", ["software engineer"], pages=1)[0]
        self.assertEqual(job.source_id, "role-1")
        self.assertEqual(job.url, "https://higher.gs.com/roles/role-1")
        self.assertIn("2+ years", job.description)

    def test_jpmorgan_uses_stable_requisition_id_and_public_detail_url(self):
        recent_date = datetime.now(timezone.utc).date().isoformat()
        search = {
            "items": [
                {
                    "TotalJobsCount": 1,
                    "requisitionList": [
                        {
                            "Id": "210123456",
                            "Title": "Software Engineer II",
                            "PostedDate": recent_date,
                            "PrimaryLocation": "Jersey City, NJ, United States",
                            "secondaryLocations": [],
                            "JobFamily": "Software Engineering",
                            "JobFunction": "Technology",
                        }
                    ],
                }
            ]
        }
        detail = {
            "items": [
                {
                    "Id": "210123456",
                    "Title": "Software Engineer II",
                    "ExternalPostedStartDate": f"{recent_date}T10:00:00+00:00",
                    "ExternalDescriptionStr": "<p>Requires 2+ years of experience.</p>",
                }
            ]
        }
        with patch("job_radar.sources.get_json", side_effect=[search, detail]):
            job = jpmorgan(
                "JPMorgan Chase",
                "jpmc.fa.oraclecloud.com",
                "CX_1001",
                ["software engineer"],
                pages=1,
            )[0]
        self.assertEqual(job.source_id, "210123456")
        self.assertEqual(
            job.url,
            "https://jpmc.fa.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001/job/210123456",
        )
        self.assertIn("2+ years", job.description)


class NotificationDeduplicationTests(unittest.TestCase):
    def test_same_career_url_with_different_employer_labels_is_not_new(self):
        direct = make_job(source_id="career-123", description="Build backend systems.")
        direct.company = "Cloudflare"
        direct.url = "https://job-boards.greenhouse.io/cloudflare/jobs/123"
        direct.apply_url = direct.url
        direct.source_type = "greenhouse"
        indexed = make_job(source_id="index-123", description="Build services for the Internet.")
        indexed.company = "Cloudflare Inc."
        indexed.url = direct.url + "?utm_source=index"
        indexed.apply_url = indexed.url
        indexed.source_type = "headcountlabs"
        with tempfile.TemporaryDirectory() as directory:
            store = Store(os.path.join(directory, "jobs.sqlite3"))
            saved, _ = store.upsert(direct)
            store.mark_sent([saved], saved.first_seen_at)
            merged, is_new = store.upsert(indexed)
            self.assertFalse(is_new)
            self.assertEqual(merged.url, direct.url)
            self.assertIsNotNone(merged.last_sent_at)

    def test_discovered_board_is_scanned_on_next_run(self):
        job = Job(
            company="Clera", source_type="headcountlabs", source_id="j1",
            title="AI Engineer", location="San Francisco, CA, United States",
            url="https://jobs.ashbyhq.com/Clera/j1", apply_url="https://jobs.ashbyhq.com/Clera/j1",
            description="Build AI systems with 2 years of experience.",
            published_at=datetime.now(timezone.utc),
        )
        fetched_types = []

        def fetch(entry):
            fetched_types.append(entry["type"])
            return [job] if entry["type"] == "headcountlabs" else []

        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"DB_PATH": os.path.join(directory, "jobs.sqlite3")}), patch.object(
            app, "load_companies", return_value=[{"company": "Headcount Labs", "type": "headcountlabs", "min_interval_minutes": 30}]
        ), patch.object(app, "fetch_source", side_effect=fetch):
            app.scan(dry_run=True)
            app.scan(dry_run=True)
        self.assertEqual(fetched_types, ["headcountlabs", "ashby"])

    def test_new_company_board_is_followed_and_bad_board_stops_after_three_errors(self):
        now = datetime.now(timezone.utc)
        board = official_board_from_url("https://jobs.ashbyhq.com/Clera/id", "Clera")
        with tempfile.TemporaryDirectory() as directory:
            store = Store(os.path.join(directory, "jobs.sqlite3"))
            store.register_discovered_source(board, now)
            self.assertEqual(store.discovered_entries(now - timedelta(days=30))[0]["company"], "Clera")
            for _ in range(3):
                store.record_discovered_error(board)
            self.assertEqual(store.discovered_entries(now - timedelta(days=30)), [])

    def test_explicit_no_sponsorship_does_not_generate_company_alert(self):
        fresh = datetime.now(timezone.utc) - timedelta(days=2)
        first = make_job(title="Software Engineer", description="Immigration sponsorship is not available.", source_id="engineer-1")
        second = make_job(title="Backend Engineer", description="Immigration sponsorship is not available.", source_id="engineer-2")
        first.published_at = second.published_at = fresh
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"DB_PATH": os.path.join(directory, "jobs.sqlite3"), "TELEGRAM_BOT_TOKEN": "test-token"}), patch.object(
            app, "load_companies", return_value=[{"company": "Example", "type": "test"}]
        ), patch.object(app, "fetch_source", return_value=[first, second]), patch.object(
            app, "resolve_chat_ids", return_value=["123"]
        ), patch.object(app, "send_company_activity") as send_company, patch.object(app, "send_jobs") as send_jobs:
            app.scan()
            app.scan()
        send_company.assert_not_called()
        send_jobs.assert_not_called()

    def test_senior_only_openings_do_not_generate_company_alerts(self):
        fresh = datetime.now(timezone.utc)
        senior = make_job(title="Sr. Software Engineer", source_id="senior-1")
        experienced = make_job(title="Software Engineer", description="Requires 5 years of experience.", source_id="senior-2")
        senior.published_at = experienced.published_at = fresh
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"DB_PATH": os.path.join(directory, "jobs.sqlite3"), "TELEGRAM_BOT_TOKEN": "test-token"}), patch.object(
            app, "load_companies", return_value=[{"company": "Example", "type": "test"}]
        ), patch.object(app, "fetch_source", return_value=[senior, experienced]), patch.object(app, "send_company_activity") as send_company, patch.object(app, "send_jobs") as send_jobs:
            app.scan()
        send_company.assert_not_called()
        send_jobs.assert_not_called()

    def test_previous_queued_senior_job_is_dismissed_before_notification(self):
        now = datetime.now(timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            database = os.path.join(directory, "jobs.sqlite3")
            store = Store(database)
            queued, _ = store.upsert(make_job(title="Sr. Software Engineer"))
            with patch.dict(os.environ, {"DB_PATH": database, "TELEGRAM_BOT_TOKEN": "test-token"}), patch.object(
                app, "load_companies", return_value=[]
            ), patch.object(app, "send_jobs") as send_jobs:
                app.scan()
            self.assertEqual(store.pending_jobs(now - timedelta(days=1)), [])
            row = store.connection.execute("SELECT last_sent_at, dismissed_at FROM jobs WHERE fingerprint = ?", (queued.fingerprint,)).fetchone()
            self.assertIsNone(row["last_sent_at"])
            self.assertIsNotNone(row["dismissed_at"])
        send_jobs.assert_not_called()

    def test_existing_database_gets_dismissed_column(self):
        with tempfile.TemporaryDirectory() as directory:
            database = os.path.join(directory, "jobs.sqlite3")
            legacy = sqlite3.connect(database)
            legacy.execute("CREATE TABLE jobs (fingerprint TEXT PRIMARY KEY, source_type TEXT NOT NULL, source_id TEXT NOT NULL, company TEXT NOT NULL, title TEXT NOT NULL, location TEXT NOT NULL, url TEXT NOT NULL, apply_url TEXT NOT NULL, published_at TEXT, updated_at TEXT, first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL, last_sent_at TEXT, description TEXT NOT NULL, categories TEXT NOT NULL)")
            legacy.close()
            store = Store(database)
            self.assertIn("dismissed_at", {row["name"] for row in store.connection.execute("PRAGMA table_info(jobs)")})
            store.connection.close()

    def test_cross_company_feed_is_paced_across_runs(self):
        now = datetime.now(timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            store = Store(os.path.join(directory, "jobs.sqlite3"))
            self.assertTrue(store.source_due("himalayas:Himalayas", now, 60))
            store.mark_source_fetched("himalayas:Himalayas", now)
            self.assertFalse(store.source_due("himalayas:Himalayas", now + timedelta(minutes=30), 60))
            self.assertTrue(store.source_due("himalayas:Himalayas", now + timedelta(minutes=60), 60))
            store.mark_source_failed("himalayas:Himalayas", now + timedelta(minutes=60))
            self.assertFalse(store.source_due("himalayas:Himalayas", now + timedelta(minutes=65), 60))
            self.assertTrue(store.source_due("himalayas:Himalayas", now + timedelta(minutes=120), 60))

    def test_failed_direct_feed_waits_before_retry(self):
        now = datetime.now(timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            store = Store(os.path.join(directory, "jobs.sqlite3"))
            store.mark_source_failed("amd:AMD", now)
            self.assertFalse(store.source_due("amd:AMD", now + timedelta(minutes=5), 0))
            self.assertTrue(store.source_due("amd:AMD", now + timedelta(minutes=30), 0))

    def test_career_link_wins_over_aggregator_duplicate(self):
        posted = datetime.now(timezone.utc)
        direct = make_job(source_id="direct", description="Build backend services.")
        direct.published_at = posted
        direct.location = "Remote - United States"
        direct.source_type = "greenhouse"
        aggregator = make_job(source_id="aggregator", description="Build backend services and APIs.")
        aggregator.published_at = posted
        aggregator.location = "Remote - United States"
        aggregator.source_type = "jobicy"
        aggregator.url = "https://jobicy.com/jobs/aggregator"
        aggregator.apply_url = aggregator.url
        with tempfile.TemporaryDirectory() as directory:
            store = Store(os.path.join(directory, "jobs.sqlite3"))
            saved, _ = store.upsert(direct)
            store.mark_sent([saved], posted)
            merged, is_new = store.upsert(aggregator)
            self.assertFalse(is_new)
            self.assertEqual(merged.url, direct.url)
            self.assertEqual(merged.source_type, "greenhouse")
            self.assertIsNotNone(merged.last_sent_at)

    def test_same_posting_from_two_requisition_ids_is_sent_once(self):
        first = make_job(source_id="req-1", description="Build backend services. Visa sponsorship is available.")
        second = make_job(source_id="req-2", description="Build backend services. Visa sponsorship is available.")

        with tempfile.TemporaryDirectory() as directory:
            database = os.path.join(directory, "jobs.sqlite3")
            with patch.dict(os.environ, {"DB_PATH": database}), patch.object(
                app, "load_companies", return_value=[{"company": "Example", "type": "test"}]
            ), patch.object(app, "fetch_source", return_value=[first, second]):
                self.assertEqual(app.scan(dry_run=True), 1)

    def test_changed_description_with_same_source_id_is_not_new(self):
        first = make_job(source_id="stable-id", description="Build backend services.")
        second = make_job(source_id="stable-id", description="Build backend services and APIs.")

        with tempfile.TemporaryDirectory() as directory:
            store = Store(os.path.join(directory, "jobs.sqlite3"))
            saved, is_new = store.upsert(first)
            self.assertTrue(is_new)
            store.mark_sent([saved], saved.first_seen_at)

            updated, is_new = store.upsert(second)
            self.assertFalse(is_new)
            self.assertIsNotNone(updated.last_sent_at)


class SponsorshipAndLinkTests(unittest.TestCase):
    def test_history_parser_requires_the_same_employer(self):
        page = '''<h2>Employers (2)</h2><ul>
          <li><a href="index.php?em=CLOUDFLARE+INC&year=2025">CLOUDFLARE INC <span class="badge">122</span></a></li>
          <li><a href="index.php?em=CLOUDFLARE+PARTNERS&year=2025">CLOUDFLARE PARTNERS <span class="badge">2</span></a></li>
        </ul>'''
        history = parse_history_page(page, "Cloudflare", 2025)
        self.assertEqual(history.employer, "CLOUDFLARE INC")
        self.assertEqual(history.filings, 122)
        self.assertFalse(same_employer("Meta", "Metaverse Corporation"))

    def test_silent_posting_needs_positive_company_history(self):
        job = make_job()
        history = SponsorHistory("EXAMPLE INC", 2025, 12, "https://h1bdata.info/index.php?em=EXAMPLE+INC&year=2025")
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"DB_PATH": os.path.join(directory, "jobs.sqlite3")}), patch.object(
            app, "load_companies", return_value=[{"company": "Example", "type": "test"}]
        ), patch.object(app, "fetch_source", return_value=[job]), patch.object(app, "fetch_history", return_value=history) as lookup:
            self.assertEqual(app.scan(dry_run=True), 1)
            self.assertEqual(app.scan(dry_run=True), 1)  # Pending; history is cached.
            lookup.assert_called_once_with("Example")

    def test_no_history_omits_silent_posting(self):
        job = make_job()
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"DB_PATH": os.path.join(directory, "jobs.sqlite3")}), patch.object(
            app, "load_companies", return_value=[{"company": "Example", "type": "test"}]
        ), patch.object(app, "fetch_source", return_value=[job]), patch.object(app, "fetch_history", return_value=None):
            self.assertEqual(app.scan(dry_run=True), 0)

    def test_posting_no_sponsorship_overrides_history(self):
        job = make_job(description="We cannot provide visa sponsorship for this role.")
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"DB_PATH": os.path.join(directory, "jobs.sqlite3")}), patch.object(
            app, "load_companies", return_value=[{"company": "Example", "type": "test"}]
        ), patch.object(app, "fetch_source", return_value=[job]), patch.object(app, "fetch_history") as lookup:
            self.assertEqual(app.scan(dry_run=True), 0)
            lookup.assert_not_called()

    def test_aggregator_uses_employer_page_and_omits_source_only(self):
        job = make_job(description="Visa sponsorship is available.")
        job.source_type = "himalayas"
        job.url = "https://himalayas.app/companies/example/jobs/1"
        job.apply_url = "https://jobs.ashbyhq.com/example/abc/application"
        self.assertEqual(employer_page(job), "https://jobs.ashbyhq.com/example/abc")
        job.apply_url = job.url
        self.assertIsNone(employer_page(job))

    def test_scan_sends_only_aggregator_job_with_employer_link(self):
        linked = make_job(source_id="linked", description="Visa sponsorship is available.")
        linked.source_type = "himalayas"
        linked.url = "https://himalayas.app/companies/example/jobs/linked"
        linked.apply_url = "https://jobs.ashbyhq.com/example/linked/application"
        unlinked = make_job(source_id="unlinked", description="Visa sponsorship is available.")
        unlinked.source_type = "jobicy"
        unlinked.url = unlinked.apply_url = "https://jobicy.com/jobs/unlinked"
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"DB_PATH": os.path.join(directory, "jobs.sqlite3")}), patch.object(
            app, "load_companies", return_value=[{"company": "Cross-company", "type": "test"}]
        ), patch.object(app, "fetch_source", return_value=[linked, unlinked]):
            self.assertEqual(app.scan(dry_run=True), 1)
            stored = Store(os.path.join(directory, "jobs.sqlite3")).pending_jobs(datetime.now(timezone.utc) - timedelta(days=1))
            self.assertEqual(len(stored), 1)
            self.assertEqual(stored[0].url, "https://jobs.ashbyhq.com/example/linked")

    def test_telegram_message_contains_employer_and_sponsor_evidence_links(self):
        job = make_job()
        job.sponsorship_signal = "Employer history: 12 H-1B filings in 2025 · this role unconfirmed"
        job.sponsorship_url = "https://h1bdata.info/index.php?em=EXAMPLE+INC&year=2025"
        rendered = format_job(job)
        self.assertIn('href="https://example.com/jobs/1"', rendered)
        self.assertIn("this role unconfirmed", rendered)
        self.assertIn("h1bdata.info", rendered)

    def test_same_posting_day_and_location_is_not_new(self):
        posted = datetime(2026, 10, 10, tzinfo=timezone.utc)
        first = make_job(source_id="req-1", description="Build backend services.")
        second = make_job(source_id="req-2", description="Build backend services for a different team.")
        first.published_at = posted
        second.published_at = posted

        with tempfile.TemporaryDirectory() as directory:
            store = Store(os.path.join(directory, "jobs.sqlite3"))
            saved, is_new = store.upsert(first)
            self.assertTrue(is_new)
            store.mark_sent([saved], saved.first_seen_at)

            updated, is_new = store.upsert(second)
            self.assertFalse(is_new)
            self.assertIsNotNone(updated.last_sent_at)


class TelegramSubscriptionTests(unittest.TestCase):
    def test_resolves_configured_and_private_start_chats(self):
        updates = {
            "result": [
                {"message": {"chat": {"id": 222, "type": "private"}, "text": "/start"}},
                {"message": {"chat": {"id": 333, "type": "private"}, "text": "hello"}},
                {"message": {"chat": {"id": -444, "type": "group"}, "text": "/start"}},
            ]
        }
        with patch.dict(
            os.environ,
            {"TELEGRAM_CHAT_ID": "111", "TELEGRAM_CHAT_IDS": "555, 666"},
            clear=False,
        ), patch("job_radar.telegram.call", return_value=updates):
            self.assertEqual(resolve_chat_ids("token"), ["111", "222", "555", "666"])

    def test_requires_a_configured_or_started_private_chat(self):
        with patch.dict(
            os.environ,
            {"TELEGRAM_CHAT_ID": "", "TELEGRAM_CHAT_IDS": ""},
            clear=False,
        ), patch("job_radar.telegram.call", return_value={"result": []}), self.assertRaisesRegex(
            TelegramError, "No Telegram subscribers found"
        ):
            resolve_chat_ids("token")

    def test_configured_chat_works_after_start_update_expires(self):
        with patch.dict(
            os.environ, {"TELEGRAM_CHAT_ID": "222", "TELEGRAM_CHAT_IDS": ""}, clear=False
        ), patch("job_radar.telegram.call", return_value={"result": []}):
            self.assertEqual(resolve_chat_ids("token"), ["222"])


if __name__ == "__main__":
    unittest.main()
