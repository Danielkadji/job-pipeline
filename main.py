from __future__ import annotations

import logging
import json
import os
from datetime import datetime

from collectors import (
    collect_greenhouse_jobs,
    collect_github_jobs,
    collect_lever_jobs,
)
from config import (
    DAYS_LOOKBACK,
    GITHUB_DAYS_LOOKBACK,
    GITHUB_JOB_REPOS,
    GREENHOUSE_COMPANIES,
    LEVER_COMPANIES,
    REQUEST_TIMEOUT_SECONDS,
    TOP_CANDIDATES_PER_RUN,
)
from storage.database import init_db, insert_job

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)


def _safe_date(text: str | None) -> datetime:
    if not text:
        return datetime.min
    try:
        return datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        return datetime.min


def _fingerprint(job: dict) -> str:
    """
    Cross-source dedupe key.
    Uses URL path if possible, else title/company/location triple.
    """
    url = (job.get("url") or "").strip().lower().split("?", 1)[0]
    title = (job.get("title") or "").strip().lower()
    company = (job.get("company") or "").strip().lower()
    location = (job.get("location") or "").strip().lower()
    if url:
        return f"url::{url}"
    return f"meta::{company}::{title}::{location}"


def _shortlist_top_jobs(jobs: list[dict], limit: int = 20) -> list[dict]:
    ranked = sorted(
        jobs,
        key=lambda job: (
            int(job.get("score") or 0),
            _safe_date(job.get("date_posted")),
            _safe_date(job.get("date_found")),
        ),
        reverse=True,
    )
    return ranked[:limit]


def _write_shortlist(shortlist: list[dict], file_path: str = "data/top_candidates.json") -> None:
    os.makedirs(os.path.dirname(file_path), exist_ok=True)
    with open(file_path, "w", encoding="utf-8") as handle:
        json.dump(shortlist, handle, indent=2)


def run_collection() -> dict[str, int]:
    greenhouse_jobs = collect_greenhouse_jobs(
        GREENHOUSE_COMPANIES,
        days_lookback=DAYS_LOOKBACK,
        timeout_seconds=REQUEST_TIMEOUT_SECONDS,
    )
    lever_jobs = collect_lever_jobs(
        LEVER_COMPANIES,
        days_lookback=DAYS_LOOKBACK,
        timeout_seconds=REQUEST_TIMEOUT_SECONDS,
    )
    github_jobs = collect_github_jobs(
        GITHUB_JOB_REPOS,
        days_lookback=GITHUB_DAYS_LOOKBACK,
        timeout_seconds=REQUEST_TIMEOUT_SECONDS,
    )

    all_jobs = greenhouse_jobs + lever_jobs + github_jobs
    deduped_jobs: list[dict] = []
    seen_fingerprints: set[str] = set()
    batch_duplicates = 0
    for job in all_jobs:
        key = _fingerprint(job)
        if key in seen_fingerprints:
            batch_duplicates += 1
            continue
        seen_fingerprints.add(key)
        deduped_jobs.append(job)

    shortlist = _shortlist_top_jobs(deduped_jobs, limit=TOP_CANDIDATES_PER_RUN)
    _write_shortlist(shortlist)

    inserted = 0
    skipped = 0

    for job in deduped_jobs:
        if insert_job(job):
            inserted += 1
        else:
            skipped += 1

    return {
        "greenhouse_collected": len(greenhouse_jobs),
        "lever_collected": len(lever_jobs),
        "github_collected": len(github_jobs),
        "collected": len(all_jobs),
        "after_batch_dedupe": len(deduped_jobs),
        "batch_duplicates": batch_duplicates,
        "shortlisted": len(shortlist),
        "inserted": inserted,
        "skipped": skipped,
    }


if __name__ == "__main__":
    init_db()
    summary = run_collection()
    log.info(
        "Collection complete: greenhouse=%s lever=%s github=%s collected=%s deduped=%s batch_duplicates=%s shortlisted=%s inserted=%s skipped=%s",
        summary["greenhouse_collected"],
        summary["lever_collected"],
        summary["github_collected"],
        summary["collected"],
        summary["after_batch_dedupe"],
        summary["batch_duplicates"],
        summary["shortlisted"],
        summary["inserted"],
        summary["skipped"],
    )
