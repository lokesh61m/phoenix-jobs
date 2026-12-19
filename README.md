# Software Job Radar

A monitor for fresh US software, ML, AI, and data jobs. It checks direct company career feeds and cross-company sources, filters for US roles and postings asking for no more than 3.5 years of experience, deduplicates reposts, and sends grouped Telegram alerts.

## Current behavior

- The external cron-job.org scheduler triggers every 5 minutes. GitHub queues overlapping scans, so completed scans can be less frequent.
- Uses a 24-hour freshness window.
- Prefers direct company career feeds, including Greenhouse, Lever, Ashby,
  SmartRecruiters, Amazon Jobs, Apple Jobs, Google Careers, Microsoft Careers,
  Workday, Eightfold, AMD, Goldman Sachs, JPMorgan Chase, Mastercard, and
  Oracle career sites.
- Accepts US locations and explicit US-remote roles; rejects ambiguous worldwide/remote listings.
- Accepts roles whose maximum stated required experience is 3.5 years or less.
- Keeps entry-level and unstated-experience roles. Posts saying sponsorship is unavailable are excluded. A silent post is sent only when the employer has a matching public H-1B LCA history record on [H1BData](https://h1bdata.info/); the alert links to the evidence and says that sponsorship for this role is unconfirmed. If no positive evidence is found, the job is omitted. A company filing history does not guarantee sponsorship for a particular role. History lookups are cached for seven days and deferred when the source is unavailable.
- Excludes senior roles and abbreviations such as `Sr.`, plus manager, lead, staff, principal, director, architect, and explicit level III/3+ titles. Company hiring notices use the same level and experience limits.
- Adds US-eligible remote listings from Himalayas, Jobicy, and Remote OK. Headcount Labs' public search adds US onsite, hybrid, and remote employer postings from outside the configured roster, including startups. The cross-company sources are checked every 30–60 minutes; direct feeds are attempted on each scan. Aggregator listings are sent only when an employer or ATS job-page URL is available; source-only aggregator links are omitted. Alerts credit the discovery source.
- Adds Cloudflare's public career feed. Greenhouse office locations are read when the top-level location is only `Hybrid`, `Distributed`, or similar.
- When a qualifying cross-company listing links to a Greenhouse, Lever, or Ashby job, Phoenix adds that employer's board to its SQLite follow list and checks the direct board hourly. Discovered boards remain active for 30 days after a relevant discovery; three consecutive source errors suspend a board.
- Tags matching jobs with `New company discovered`, `Hiring now`, or `Strong hiring activity` when at least three qualifying roles were posted in seven days. These are posting signals, not interview confirmations or a prediction of interview odds.
- Sends a company hiring note once per seven days when a source finds recent US software/AI/data openings at an employer but no job passes the personal filters. One role posted in 24 hours or at least two in seven days is required. Each note links to a posting as evidence.
- Stores first-seen state in SQLite so a role is not alerted twice, even when a URL changes. Telegram links open the job description page first.
- Rechecks queued jobs before Telegram delivery and dismisses older queued roles that fail the current filters.
- Sends compact Telegram job and company activity batches. Up to 100 unsent jobs are drained per scan; the rest stay queued in SQLite.

## Setup

1. Create the local environment file:

   ```sh
   cp .env.example .env
   ```

2. Put the Telegram bot token from BotFather in `.env`. Do not commit `.env` or share the token.

3. Open the bot in Telegram and send `/start`. The monitor discovers every private chat that sends `/start`, so multiple subscribers can receive the same alerts. You may also set `TELEGRAM_CHAT_ID` or comma-separated `TELEGRAM_CHAT_IDS` explicitly. Telegram expires `/start` updates after 24 hours, so use explicit chat IDs for reliable long-term delivery.

4. Run a test scan:

   ```sh
   python3 -m job_radar --once --dry-run
   ```

5. Run the monitor continuously:

   ```sh
   python3 -m job_radar
   ```

The first run sends only postings published in the last 24 hours. Later runs send only newly discovered postings. Add or edit sources in `config/companies.json`.

## Source format

Each entry has a company name, source type, and public board identifier where needed. Supported source values are `greenhouse`, `lever`, `ashby`, `smartrecruiters`, `amazon`, `apple`, `google`, `microsoft`, `eightfold`, `amd`, `workday`, `goldman`, `jpmorgan`, `oracle`, `himalayas`, `jobicy`, `remoteok`, and `headcountlabs`.

The source roster is intentionally editable. Public career systems change their board identifiers occasionally, so an unavailable source is logged and skipped without stopping the rest of the scan.

The direct-career roster has 64 active sources. Meta, Uber, ServiceNow, Walmart, and Dell are recorded but disabled until their official portals can be queried without a session-dependent or anti-bot workaround. The four cross-company feeds may surface roles from those employers. Headcount Labs' [keyless public search](https://headcountlabs.com/docs/mcp-tools/) is incremental and capped per search, so it is scanned in time windows. No free feed guarantees every employer or opening. Reddit and Blind anecdotes are not labeled as verified interview activity; the automated tags use dated live job postings.

## GitHub Actions deployment

`.github/workflows/job-radar.yml` is triggered by cron-job.org every 5 minutes. It stores the SQLite state as a short-lived GitHub Actions artifact so deduplication survives between runners without committing the database to the repository.

Add these repository Actions secrets before enabling the workflow:

- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_CHAT_ID`

`TELEGRAM_CHAT_ID` is optional for discovery, but keeping your existing value is fine. Friends without a configured chat ID need to send `/start` again if their update expires.
