from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

log = logging.getLogger(__name__)

try:
    from jobspy import scrape_jobs
except ImportError:
    scrape_jobs = None


# ─── Date helpers ─────────────────────────────────────────────────────────────

def _parse_linkedin_datetime(value: Any) -> datetime | None:
    """
    Jobspy can return dates as datetime objects or ISO strings.
    Handle both cases and always return timezone-aware datetime.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        text = str(value).strip()
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        log.debug("Could not parse LinkedIn datetime: %s", value)
        return None


def _is_recent(dt: datetime | None, days_lookback: int) -> bool:
    """
    Returns True if dt is within the lookback window.
    If dt is None we include the job — better to include than silently miss.
    """
    if dt is None:
        return True
    cutoff = datetime.now(timezone.utc) - timedelta(days=days_lookback)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt >= cutoff


def _make_ats_id(raw: dict[str, Any], company: str, title: str) -> str:
    """
    Build a unique ats_id for a LinkedIn job.
    Prefer Jobspy's job_id. Fall back to a generated ID from
    company + title + date so we still deduplicate reliably.
    """
    source_id = raw.get("job_id") or raw.get("id")
    if source_id:
        return f"li_{source_id}"

    # Fallback — generated from content
    date_str = str(raw.get("date_posted", "nodate"))
    fallback = (
        f"li_{company}_{title}_{date_str}"
        .lower()
        .replace(" ", "_")
        .replace("/", "_")
    )
    log.debug("Generated fallback ats_id: %s", fallback)
    return fallback


# ─── Main collector ───────────────────────────────────────────────────────────

def collect_linkedin_jobs(
    search_term: str,
    location: str,
    max_results: int = 50,
    days_lookback: int = 2,
) -> list[dict[str, Any]]:
    """
    Collect recent LinkedIn job postings via Jobspy.

    Args:
        search_term:  what to search e.g. "software engineer"
        location:     where to search e.g. "San Francisco, CA"
        max_results:  max number of results to request from LinkedIn
        days_lookback: how many days back to include

    Returns:
        List of normalized job dicts ready for insert_job()

    Note:
        LinkedIn results are less reliable than Greenhouse/Lever.
        This collector is intentionally the last fallback — use it
        for companies not found on either ATS platform.
    """
    if scrape_jobs is None:
        log.warning("LinkedIn collector skipped: python-jobspy is not installed.")
        return []

    # Jobspy uses hours_old not days — convert
    hours_old = 24 * max(1, days_lookback)

    try:
        frame = scrape_jobs(
            site_name=["linkedin"],
            search_term=search_term,
            location=location,
            results_wanted=max_results,
            hours_old=hours_old,
            country_indeed="USA",   # required param even for LinkedIn only
        )
    except Exception as exc:
        log.warning("LinkedIn collection failed: %s", exc)
        return []

    if frame is None or frame.empty:
        log.info("LinkedIn: no results returned")
        return []

    jobs: list[dict[str, Any]] = []

    for _, row in frame.iterrows():
        raw = row.to_dict()

        title = raw.get("title")
        if not title:
            continue

        company = raw.get("company") or "Unknown"

        # Secondary date filter — Jobspy's hours_old isn't always precise
        posted_dt = _parse_linkedin_datetime(raw.get("date_posted"))
        if not _is_recent(posted_dt, days_lookback):
            continue

        jobs.append({
            "ats_id":       _make_ats_id(raw, company, title),
            "source":       "linkedin",
            "title":        title,
            "company":      company,
            "location":     raw.get("location"),
            "description":  raw.get("description"),
            "job_type":     raw.get("job_type"),
            # job_url       = LinkedIn wrapper URL
            # job_url_direct = real application URL if LinkedIn found it
            "url":          raw.get("job_url_direct") or raw.get("job_url"),
            "linkedin_url": raw.get("job_url"),
            "date_posted":  posted_dt.strftime("%Y-%m-%d") if posted_dt else None,
        })

    log.info("LinkedIn: collected %s jobs for '%s' in %s", len(jobs), search_term, location)
    return jobs


# ─── Quick test ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    jobs = collect_linkedin_jobs(
        search_term="software engineer",
        location="San Francisco, CA",
        max_results=10,
        days_lookback=7,    # wider window for testing
    )

    print(f"\nFound {len(jobs)} jobs\n")
    for job in jobs[:3]:
        print(f"  {job['title']} @ {job['company']}")
        print(f"  URL:    {job['url']}")
        print(f"  Posted: {job['date_posted']}")
        print()
