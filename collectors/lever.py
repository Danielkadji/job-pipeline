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

def _parse_lever_timestamp_ms(value: Any) -> datetime | None:
    """
    Lever stores dates as millisecond timestamps (Unix epoch * 1000).
    e.g. 1709558400000 → 2024-03-04 08:00:00 UTC
    """
    if value is None:
        return None
    try:
        return datetime.fromtimestamp(int(value) / 1000, tz=timezone.utc)
    except (TypeError, ValueError, OSError) as exc:
        log.debug("Could not parse Lever timestamp '%s': %s", value, exc)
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


# ─── Normalization ────────────────────────────────────────────────────────────

def _normalize_lever_job(
    company_slug: str,
    company_display: str,
    raw_job: dict[str, Any],
) -> dict[str, Any]:
    """
    Convert a raw Lever API job dict into our standard pipeline schema.

    company_slug    — the API slug e.g. "vercel"
    company_display — the human name e.g. "Vercel"
    """
    posted_dt = _parse_lever_timestamp_ms(raw_job.get("createdAt"))
    categories = raw_job.get("categories") or {}

    # Prefer plain text description for LLM scoring
    # fall back to HTML description if plain not available
    description = (
        raw_job.get("descriptionPlain")
        or raw_job.get("description")
    )

    # Prefer direct apply URL, fall back to hosted job page
    url = raw_job.get("applyUrl") or raw_job.get("hostedUrl")

    return {
        # Prefix with lv_ so IDs never collide with Greenhouse (gh_) or LinkedIn (li_)
        "ats_id":       f"lv_{company_slug}_{raw_job.get('id')}",
        "source":       "lever",
        "title":        raw_job.get("text"),
        "company":      company_display,
        "location":     categories.get("location"),
        "description":  description,
        "job_type":     categories.get("commitment"),   # "Full-time", "Contract" etc
        "url":          url,
        "linkedin_url": None,
        "date_posted":  posted_dt.strftime("%Y-%m-%d") if posted_dt else None,
    }


def _iter_companies(companies: dict[str, str] | list[str]) -> list[tuple[str, str]]:
    """
    Normalize company config into (slug, display_name) pairs.
    Supports both:
    - {"vercel": "Vercel"}
    - ["vercel", "retool"]
    """
    if isinstance(companies, dict):
        return list(companies.items())
    return [(slug, slug.replace("-", " ").title()) for slug in companies]


# ─── Main collector ───────────────────────────────────────────────────────────

def collect_lever_jobs(
    companies: dict[str, str] | list[str],
    days_lookback: int = 2,
    timeout_seconds: int = 20,
    request_delay: float = 0.5,
) -> list[dict[str, Any]]:
    """
    Collect recent job postings from Lever for a list of companies.

    Args:
        companies:        dict of {slug: display_name} e.g. {"vercel": "Vercel"}
        days_lookback:    how many days back to include jobs from
        timeout_seconds:  HTTP request timeout per company
        request_delay:    seconds to wait between company requests (rate limiting)

    Returns:
        List of normalized job dicts ready for insert_job()
    """
    all_jobs: list[dict[str, Any]] = []

    for company_slug, company_display in _iter_companies(companies):
        # mode=json returns full job details including description
        url = f"https://api.lever.co/v0/postings/{company_slug}?mode=json"

        # ── Fetch ──────────────────────────────────────────────────────────────
        try:
            request = Request(url, headers={"User-Agent": "job-pipeline/1.0"})
            with urlopen(request, timeout=timeout_seconds) as response:
                raw_jobs = json.loads(response.read().decode("utf-8"))

        except HTTPError as exc:
            if exc.code == 404:
                log.warning("Lever: no board found for '%s' (404)", company_slug)
            elif exc.code == 429:
                log.warning("Lever: rate limited for '%s' — try increasing request_delay", company_slug)
            else:
                log.warning("Lever: HTTP %s for '%s': %s", exc.code, company_slug, exc)
            time.sleep(request_delay)
            continue

        except (URLError, TimeoutError) as exc:
            log.warning("Lever: network error for '%s': %s", company_slug, exc)
            time.sleep(request_delay)
            continue

        except json.JSONDecodeError as exc:
            log.warning("Lever: could not parse response for '%s': %s", company_slug, exc)
            time.sleep(request_delay)
            continue

        # ── Filter and normalize ───────────────────────────────────────────────
        # Lever returns a list directly (unlike Greenhouse which wraps in {"jobs": []})
        if not isinstance(raw_jobs, list):
            log.warning("Lever: unexpected response format for '%s'", company_slug)
            time.sleep(request_delay)
            continue

        company_jobs = 0
        for raw_job in raw_jobs:
            posted_dt = _parse_lever_timestamp_ms(raw_job.get("createdAt"))
            if not _is_recent(posted_dt, days_lookback):
                continue

            normalized = _normalize_lever_job(company_slug, company_display, raw_job)

            if not normalized.get("title"):
                log.warning(
                    "Lever: skipping job with no title at '%s' (id=%s)",
                    company_slug,
                    raw_job.get("id"),
                )
                continue

            all_jobs.append(normalized)
            company_jobs += 1

        log.info(
            "Lever %-20s %s new jobs (of %s total)",
            company_display,
            company_jobs,
            len(raw_jobs),
        )

        # ── Rate limiting ──────────────────────────────────────────────────────
        time.sleep(request_delay)

    log.info("Lever total: %s jobs collected", len(all_jobs))
    return all_jobs


# ─── Quick test ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    test_companies = {
        "vercel":  "Vercel",
        "retool":  "Retool",
        "mercury": "Mercury",
    }

    jobs = collect_lever_jobs(
        companies=test_companies,
        days_lookback=90,   # wide window for testing
    )

    print(f"\nFound {len(jobs)} jobs\n")
    for job in jobs[:3]:
        print(f"  {job['title']} @ {job['company']}")
        print(f"  URL:    {job['url']}")
        print(f"  Posted: {job['date_posted']}")
        print()
