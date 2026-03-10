from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

log = logging.getLogger(__name__)

DATE_PATTERNS = (
    "%Y-%m-%d",
    "%m/%d/%Y",
    "%m/%d/%y",
    "%b %d, %Y",
    "%B %d, %Y",
    "%b %d %Y",
    "%B %d %Y",
)

FIELD_ALIASES = {
    "company": ("company", "employer", "company name"),
    "title": ("title", "role", "position", "job title", "position title"),
    "location": ("location",),
    "url": (
        "url",
        "link",
        "application",
        "application/link",
        "application link",
        "application url",
        "apply",
        "posting",
    ),
    "date_posted": ("date", "date posted", "posted", "posting date", "date added"),
    "age": ("age", "posted ago", "time ago"),
}


def _http_get_text(url: str, timeout_seconds: int = 20) -> str:
    request = Request(url, headers={"User-Agent": "job-pipeline/1.0"})
    with urlopen(request, timeout=timeout_seconds) as response:
        return response.read().decode("utf-8", errors="replace")


def _parse_repo(repo_url: str) -> tuple[str, str]:
    """
    Converts:
    - https://github.com/SimplifyJobs/New-Grad-Positions
    - github.com/SimplifyJobs/New-Grad-Positions
    into: ("SimplifyJobs", "New-Grad-Positions")
    """
    parsed = urlparse(repo_url if "://" in repo_url else f"https://{repo_url}")
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) < 2:
        raise ValueError(f"Unsupported GitHub repo URL: {repo_url}")
    return parts[0], parts[1]


def _parse_date(value: Any) -> datetime | None:
    if value is None:
        return None

    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)

    text = str(value).strip()
    if not text:
        return None
    text = re.sub(r"\s+", " ", text)
    text = text.replace("st,", ",").replace("nd,", ",").replace("rd,", ",").replace("th,", ",")

    for pattern in DATE_PATTERNS:
        try:
            parsed = datetime.strptime(text, pattern)
            return parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            pass

    maybe_iso = text.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(maybe_iso)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _age_to_days(value: Any) -> int | None:
    """
    Converts relative-age strings to approximate day count.
    Supported examples: 3d, 2w, 1mo, 5h, 2 days ago, today, new.
    """
    if value is None:
        return None

    text = str(value).strip().lower()
    if not text:
        return None

    if text in {"today", "new", "just now", "now"}:
        return 0

    compact = text.replace(" ", "")
    match = re.match(r"^(\d+)(h|hr|hrs|hour|hours|d|day|days|w|wk|wks|week|weeks|mo|month|months|y|yr|yrs|year|years)$", compact)
    if not match:
        match = re.match(
            r"^(\d+)\s*(hour|hours|day|days|week|weeks|month|months|year|years)\s*ago$",
            text,
        )
    if not match:
        return None

    amount = int(match.group(1))
    unit = match.group(2)

    if unit in {"h", "hr", "hrs", "hour", "hours"}:
        return 0
    if unit in {"d", "day", "days"}:
        return amount
    if unit in {"w", "wk", "wks", "week", "weeks"}:
        return amount * 7
    if unit in {"mo", "month", "months"}:
        return amount * 30
    if unit in {"y", "yr", "yrs", "year", "years"}:
        return amount * 365

    return None


def _is_recent(date_posted: datetime | None, days_lookback: int) -> bool:
    if date_posted is None:
        return True
    cutoff = datetime.now(timezone.utc) - timedelta(days=days_lookback)
    return date_posted >= cutoff


def _extract_markdown_link(text: str | None) -> str | None:
    if not text:
        return None
    match = re.search(r"""href=["'](https?://[^"']+)["']""", text, flags=re.IGNORECASE)
    if match:
        return match.group(1)
    match = re.search(r"\((https?://[^)]+)\)", text)
    if match:
        return match.group(1)
    match = re.search(r"(https?://\S+)", text)
    if match:
        return match.group(1).rstrip(")")
    return None


def _normalize_key(text: str) -> str:
    text = text.strip().lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _find_value(row: dict[str, Any], aliases: tuple[str, ...]) -> Any:
    normalized_aliases = {_normalize_key(alias) for alias in aliases}
    for key, value in row.items():
        normalized = _normalize_key(key)
        if normalized in normalized_aliases:
            return value
    return None


def _normalize_job(
    raw: dict[str, Any],
    owner: str,
    repo: str,
    file_path: str,
) -> dict[str, Any] | None:
    title = _find_value(raw, FIELD_ALIASES["title"])
    company = _find_value(raw, FIELD_ALIASES["company"])
    location = _find_value(raw, FIELD_ALIASES["location"])
    date_value = _find_value(raw, FIELD_ALIASES["date_posted"])
    age_value = _find_value(raw, FIELD_ALIASES["age"])
    url_value = _find_value(raw, FIELD_ALIASES["url"])

    title = _strip_html(str(title)).strip() if title else None
    company = _strip_html(str(company)).strip() if company else None
    location = _strip_html(str(location)).strip() if location else None

    url = _extract_markdown_link(str(url_value) if url_value else None)
    if not url:
        return None

    if not title:
        title = "Unknown Role"
    if not company:
        company = "Unknown Company"

    posted_dt = _parse_date(date_value)
    date_posted = posted_dt.strftime("%Y-%m-%d") if posted_dt else None

    stable_input = f"{owner}/{repo}|{file_path}|{company}|{title}|{url}"
    stable_hash = hashlib.sha1(stable_input.encode("utf-8")).hexdigest()[:16]
    ats_id = f"ghrepo_{stable_hash}"

    return {
        "ats_id": ats_id,
        "source": "github",
        "title": title,
        "company": company,
        "location": location,
        "description": f"Imported from GitHub repo: {owner}/{repo} ({file_path})",
        "job_type": None,
        "url": url,
        "linkedin_url": None,
        "date_posted": date_posted,
        "notes": f"source_age={age_value}" if age_value else None,
    }


def _parse_csv_jobs(content: str) -> list[dict[str, Any]]:
    reader = csv.DictReader(io.StringIO(content))
    return [dict(row) for row in reader]


def _parse_json_jobs(content: str) -> list[dict[str, Any]]:
    data = json.loads(content)
    if isinstance(data, list):
        return [row for row in data if isinstance(row, dict)]
    if isinstance(data, dict):
        # Support common wrappers like {"jobs":[...]}
        for key in ("jobs", "positions", "data", "items"):
            value = data.get(key)
            if isinstance(value, list):
                return [row for row in value if isinstance(row, dict)]
    return []


def _parse_markdown_table_jobs(content: str) -> list[dict[str, Any]]:
    lines = content.splitlines()
    jobs: list[dict[str, Any]] = []

    header_cells: list[str] | None = None
    for line in lines:
        if "|" not in line:
            continue

        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) < 3:
            continue

        lowered = [cell.lower() for cell in cells]
        if any("company" in c for c in lowered) and (
            any("role" in c for c in lowered) or any("title" in c for c in lowered)
        ):
            header_cells = [_normalize_key(cell) for cell in lowered]
            continue

        # skip markdown separator row
        if all(set(cell) <= {"-", ":", " "} for cell in cells):
            continue

        if not header_cells or len(header_cells) != len(cells):
            continue

        row = {header_cells[i]: cells[i] for i in range(len(cells))}
        jobs.append(row)

    return jobs


def _strip_html(text: str) -> str:
    return re.sub(r"<[^>]+>", "", text).strip()


def _parse_html_table_jobs(content: str) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", content, flags=re.IGNORECASE | re.DOTALL)
    if not rows:
        return jobs

    headers: list[str] | None = None
    for row in rows:
        header_cells = re.findall(r"<th[^>]*>(.*?)</th>", row, flags=re.IGNORECASE | re.DOTALL)
        if header_cells:
            headers = [_normalize_key(_strip_html(cell)) for cell in header_cells]
            continue

        data_cells = re.findall(r"<td[^>]*>(.*?)</td>", row, flags=re.IGNORECASE | re.DOTALL)
        if not data_cells or not headers or len(data_cells) != len(headers):
            continue

        jobs.append({headers[i]: data_cells[i].strip() for i in range(len(headers))})

    return jobs


def _candidate_files(tree_items: list[dict[str, Any]]) -> list[str]:
    candidates: list[str] = []
    for item in tree_items:
        if item.get("type") != "blob":
            continue

        path = str(item.get("path", ""))
        lower = path.lower()
        if not lower.endswith((".md", ".csv", ".json")):
            continue
        if "archive" in lower:
            continue
        if "readme.md" in lower:
            candidates.append(path)
            continue
        if not any(token in lower for token in ("new", "grad", "job", "position", "hiring", "2026", "2027")):
            continue
        candidates.append(path)

    # Prefer likely primary files first
    candidates.sort(key=lambda p: (0 if "readme" in p.lower() else 1, p))
    return candidates[:25]


def collect_github_jobs(
    repo_urls: list[str],
    days_lookback: int = 30,
    timeout_seconds: int = 20,
) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []
    for repo_url in repo_urls:
        jobs.extend(
            collect_github_repo_jobs(
                repo_url=repo_url,
                days_lookback=days_lookback,
                timeout_seconds=timeout_seconds,
            )
        )
    return jobs


def collect_github_repo_jobs(
    repo_url: str,
    days_lookback: int = 30,
    timeout_seconds: int = 20,
) -> list[dict[str, Any]]:
    owner, repo = _parse_repo(repo_url)

    try:
        repo_meta_raw = _http_get_text(
            f"https://api.github.com/repos/{owner}/{repo}",
            timeout_seconds=timeout_seconds,
        )
        repo_meta = json.loads(repo_meta_raw)
        branch = repo_meta.get("default_branch") or "main"
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError) as exc:
        log.warning("GitHub collector: failed to read repo metadata for %s: %s", repo_url, exc)
        return []

    try:
        tree_raw = _http_get_text(
            f"https://api.github.com/repos/{owner}/{repo}/git/trees/{branch}?recursive=1",
            timeout_seconds=timeout_seconds,
        )
        tree_payload = json.loads(tree_raw)
        tree_items = tree_payload.get("tree", [])
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError) as exc:
        log.warning("GitHub collector: failed to read repo tree for %s: %s", repo_url, exc)
        return []

    paths = _candidate_files(tree_items)
    if not paths:
        log.warning("GitHub collector: no candidate job files found in %s", repo_url)
        return []

    jobs: list[dict[str, Any]] = []
    for path in paths:
        raw_url = f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{path}"
        try:
            content = _http_get_text(raw_url, timeout_seconds=timeout_seconds)
        except (HTTPError, URLError, TimeoutError) as exc:
            log.debug("GitHub collector: failed reading %s: %s", path, exc)
            continue

        try:
            if path.lower().endswith(".csv"):
                parsed_rows = _parse_csv_jobs(content)
            elif path.lower().endswith(".json"):
                parsed_rows = _parse_json_jobs(content)
            else:
                parsed_rows = _parse_markdown_table_jobs(content)
                if not parsed_rows:
                    parsed_rows = _parse_html_table_jobs(content)
        except Exception as exc:  # parsing should never crash collection
            log.debug("GitHub collector: parse failed for %s: %s", path, exc)
            continue

        for row in parsed_rows:
            age_value = _find_value(row, FIELD_ALIASES["age"])
            normalized = _normalize_job(row, owner, repo, path)
            if not normalized:
                continue
            posted_dt = _parse_date(normalized.get("date_posted"))
            if posted_dt and not _is_recent(posted_dt, days_lookback):
                continue
            age_days = _age_to_days(age_value)
            if age_days is not None and age_days > days_lookback:
                continue
            jobs.append(normalized)

    # Intra-source dedupe by ats_id
    deduped: dict[str, dict[str, Any]] = {}
    for job in jobs:
        deduped[job["ats_id"]] = job

    output = list(deduped.values())
    log.info(
        "GitHub repo %s/%s: collected %s jobs from %s files",
        owner,
        repo,
        len(output),
        len(paths),
    )
    return output


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    test_repo = "https://github.com/SimplifyJobs/New-Grad-Positions"
    jobs = collect_github_repo_jobs(test_repo, days_lookback=30, timeout_seconds=20)
    print(f"Found {len(jobs)} jobs")
    for job in jobs[:5]:
        print(f"- {job['title']} @ {job['company']} ({job.get('date_posted')})")
