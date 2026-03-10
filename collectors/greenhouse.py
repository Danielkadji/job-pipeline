from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

log = logging.getLogger(__name__)


# ─── Date helpers ─────────────────────────────────────────────────────────────

def _parse_iso_datetime(value: str) -> datetime | None:
    """Parse an ISO 8601 string into a timezone-aware datetime. Returns None on failure."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        log.debug("Could not parse datetime string: %s", value)
        return None


def _is_recent(dt: datetime | None, days_lookback: int) -> bool:
    """
    Returns True if dt is within the lookback window.
    If dt is None (no date available), we include the job — better to
    include something uncertain than silently miss it.
    """
    if dt is None:
        return True
    cutoff = datetime.now(timezone.utc) - timedelta(days=days_lookback)
    # Handle naive datetimes by assuming UTC
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt >= cutoff


# ─── Normalization ────────────────────────────────────────────────────────────

def _normalize_greenhouse_job(
    company_slug: str,
    company_display: str,
    raw_job: dict[str, Any],
) -> dict[str, Any]:
    """
    Convert a raw Greenhouse API job dict into our standard pipeline schema.

    company_slug    — the API slug e.g. "doordash"
    company_display — the human name e.g. "DoorDash"
    """
    # Prefer created_at for date posted — updated_at changes on edits
    # and would make old jobs look new after a typo fix
    posted_dt = _parse_iso_datetime(
        raw_job.get("created_at") or raw_job.get("updated_at")
    )

    return {
        # Prefix with gh_ so IDs never collide with Lever (lv_) or LinkedIn (li_)
        "ats_id":       f"gh_{company_slug}_{raw_job.get('id')}",
        "source":       "greenhouse",
        "title":        raw_job.get("title"),
        "company":      company_display,
        "location":     (raw_job.get("location") or {}).get("name"),
        "description":  raw_job.get("content"),       # full HTML description
        "job_type":     None,                          # Greenhouse doesn't expose this
        "url":          raw_job.get("absolute_url"),   # real application URL
        "linkedin_url": None,
        "date_posted":  posted_dt.strftime("%Y-%m-%d") if posted_dt else None,
    }


def _iter_companies(companies: dict[str, str] | list[str]) -> list[tuple[str, str]]:
    """
    Normalize company config into (slug, display_name) pairs.
    Supports both:
    - {"doordash": "DoorDash"}
    - ["doordash", "figma"]
    """
    if isinstance(companies, dict):
        return list(companies.items())
    return [(slug, slug.replace("-", " ").title()) for slug in companies]


# ─── Main collector ───────────────────────────────────────────────────────────

def collect_greenhouse_jobs(
    companies: dict[str, str] | list[str],
    days_lookback: int = 2,
    timeout_seconds: int = 20,
    request_delay: float = 0.5,
) -> list[dict[str, Any]]:
    """
    Collect recent job postings from Greenhouse for a list of companies.

    Args:
        companies:        dict of {slug: display_name} e.g. {"doordash": "DoorDash"}
        days_lookback:    how many days back to include jobs from
        timeout_seconds:  HTTP request timeout per company
        request_delay:    seconds to wait between company requests (rate limiting)

    Returns:
        List of normalized job dicts ready for insert_job()
    """
    all_jobs: list[dict[str, Any]] = []

    for company_slug, company_display in _iter_companies(companies):
        url = (
            f"https://boards-api.greenhouse.io/v1/boards"
            f"/{company_slug}/jobs?content=true"
        )

        # ── Fetch ──────────────────────────────────────────────────────────────
        try:
            request = Request(url, headers={"User-Agent": "job-pipeline/1.0"})
            with urlopen(request, timeout=timeout_seconds) as response:
                payload = json.loads(response.read().decode("utf-8"))

        except HTTPError as exc:
            # 404 = company slug doesn't exist on Greenhouse
            # 429 = rate limited
            if exc.code == 404:
                log.warning("Greenhouse: no board found for '%s' (404)", company_slug)
            elif exc.code == 429:
                log.warning("Greenhouse: rate limited for '%s' — try increasing request_delay", company_slug)
            else:
                log.warning("Greenhouse: HTTP %s for '%s': %s", exc.code, company_slug, exc)
            time.sleep(request_delay)
            continue

        except (URLError, TimeoutError) as exc:
            log.warning("Greenhouse: network error for '%s': %s", company_slug, exc)
            time.sleep(request_delay)
            continue

        except json.JSONDecodeError as exc:
            log.warning("Greenhouse: could not parse response for '%s': %s", company_slug, exc)
            time.sleep(request_delay)
            continue

        # ── Filter and normalize ───────────────────────────────────────────────
        raw_jobs = payload.get("jobs", [])
        company_jobs = 0

        for raw_job in raw_jobs:
            # Check if job is within our lookback window
            posted_dt = _parse_iso_datetime(
                raw_job.get("created_at") or raw_job.get("updated_at")
            )
            if not _is_recent(posted_dt, days_lookback):
                continue

            normalized = _normalize_greenhouse_job(
                company_slug, company_display, raw_job
            )

            # Skip jobs with no title — not worth inserting
            if not normalized.get("title"):
                log.warning(
                    "Greenhouse: skipping job with no title at '%s' (id=%s)",
                    company_slug,
                    raw_job.get("id"),
                )
                continue

            all_jobs.append(normalized)
            company_jobs += 1

        log.info(
            "Greenhouse %-20s %s new jobs (of %s total)",
            company_display,
            company_jobs,
            len(raw_jobs),
        )

        # ── Rate limiting ──────────────────────────────────────────────────────
        # Pause between companies so we don't hammer the API
        time.sleep(request_delay)

    log.info("Greenhouse total: %s jobs collected", len(all_jobs))
    return all_jobs


# ─── Quick test ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # Test with a few real companies
    test_companies = {
        "doordash": "DoorDash",
        "cloudfare": "Cloudflare",
        "linkedin": "LinkedIn",
        'ibm': 'IBM',
        'dropbox': 'Dropbox',
        'intel': 'Intel',
        'atlassian': 'Atlassian',
    }

    jobs = collect_greenhouse_jobs(
        companies=test_companies,
        days_lookback=90,   # wide window for testing — narrow to 2 in production
    )

    print(f"\nFound {len(jobs)} jobs\n")
    for job in jobs[:3]:    # print first 3
        print(f"  {job['title']} @ {job['company']}")
        print(f"  URL:    {job['url']}")
        print(f"  Posted: {job['date_posted']}")
        print()
