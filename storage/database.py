import sqlite3
import os
import logging
from datetime import datetime

# ─── Logging setup ───────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)
log = logging.getLogger(__name__)

# ─── DB Path ─────────────────────────────────────────────────────────────────
DB_PATH = os.path.abspath(os.path.join(
    os.path.dirname(__file__),
    '..',
    'data',
    'jobs.db'
))

# ─── Connection ──────────────────────────────────────────────────────────────
def get_connection():
    """
    Returns a SQLite connection.
    row_factory lets us access columns by name (row['title'])
    instead of index (row[1]).
    """
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

# ─── Init ────────────────────────────────────────────────────────────────────
def init_db():
    """
    Creates the jobs table if it doesn't exist.
    Safe to run multiple times — won't wipe existing data.
    Called once at the start of every pipeline run.
    """
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)

    conn = get_connection()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS jobs (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,

            -- Source identification
            ats_id          TEXT NOT NULL,
            source          TEXT,

            -- Job details
            title           TEXT NOT NULL,
            company         TEXT NOT NULL,
            location        TEXT,
            description     TEXT,
            job_type        TEXT,

            -- URLs
            url             TEXT,
            linkedin_url    TEXT,

            -- Scoring
            score           INTEGER,
            score_reason    TEXT,

            -- Status tracking
            status          TEXT DEFAULT 'new',

            -- Dates (all stored as YYYY-MM-DD for consistent ordering)
            date_found      TEXT,
            date_posted     TEXT,
            date_applied    TEXT,

            -- Extra
            notes           TEXT,
            custom_answers  TEXT,
            screenshot_path TEXT,

            UNIQUE(ats_id)
        );
    """)
    conn.commit()
    conn.close()
    log.info("Database ready.")

# ─── Write operations ────────────────────────────────────────────────────────
def insert_job(job: dict) -> bool:
    """
    Insert a new job row.
    Returns True if inserted, False if duplicate or invalid.

    Required keys: title, company
    ats_id is preferred; if absent, we generate a deterministic fallback.
    All other fields are optional.
    """
    # Validate required fields
    required = ['title', 'company']
    for field in required:
        if not job.get(field):
            log.error(f"insert_job missing required field: '{field}' — job: {job}")
            return False

    # Generate fallback ats_id when source data has no stable id
    if not job.get('ats_id'):
        job['ats_id'] = (
            f"{job.get('company', 'unknown')}_"
            f"{job.get('title', 'unknown')}_"
            f"{job.get('date_found', datetime.now().strftime('%Y-%m-%d'))}"
        ).lower().replace(' ', '_')
        log.warning(f"Generated fallback ats_id: {job['ats_id']}")

    # Set defaults for all optional fields
    job.setdefault('source', None)
    job.setdefault('location', None)
    job.setdefault('description', None)
    job.setdefault('job_type', None)
    job.setdefault('url', None)
    job.setdefault('linkedin_url', None)
    job.setdefault('score', None)
    job.setdefault('score_reason', None)
    job.setdefault('status', 'new')
    job.setdefault('date_found', datetime.now().strftime('%Y-%m-%d'))
    job.setdefault('date_posted', None)
    job.setdefault('notes', None)
    job.setdefault('custom_answers', None)
    job.setdefault('screenshot_path', None)

    conn = get_connection()
    try:
        conn.execute("""
            INSERT INTO jobs (
                ats_id, source, title, company, location,
                description, job_type, url, linkedin_url,
                score, score_reason, status,
                date_found, date_posted, notes,
                custom_answers, screenshot_path
            ) VALUES (
                :ats_id, :source, :title, :company, :location,
                :description, :job_type, :url, :linkedin_url,
                :score, :score_reason, :status,
                :date_found, :date_posted, :notes,
                :custom_answers, :screenshot_path
            )
        """, job)
        conn.commit()
        log.info(f"  + {job['title']} @ {job['company']} ({job['source']})")
        return True

    except sqlite3.IntegrityError:
        log.debug(f"Duplicate skipped: ats_id={job.get('ats_id')} ({job.get('company')})")
        return False

    except Exception as e:
        log.error(f"Failed to insert job: {e}")
        log.error(f"Job data was: {job}")
        return False

    finally:
        conn.close()

def update_status(job_id: int, status: str):
    """
    Update a job's status.
    Sets date_applied only if not already set — preserves original date
    if status is toggled multiple times.
    """
    valid = ['new', 'applied', 'interview', 'rejected', 'offer']
    if status not in valid:
        log.error(f"Invalid status '{status}'. Must be one of {valid}")
        return

    conn = get_connection()
    try:
        if status == 'applied':
            # COALESCE keeps original date_applied if already set
            conn.execute("""
                UPDATE jobs
                SET status = ?,
                    date_applied = COALESCE(date_applied, ?)
                WHERE id = ?
            """, (status, datetime.now().strftime('%Y-%m-%d'), job_id))
        else:
            conn.execute(
                "UPDATE jobs SET status = ? WHERE id = ?",
                (status, job_id)
            )
        conn.commit()
        log.info(f"Job {job_id} status → {status}")

    except Exception as e:
        log.error(f"Failed to update status for job {job_id}: {e}")
    finally:
        conn.close()

def update_score(job_id: int, score, reason: str = None):
    """
    Update a job's LLM fit score.
    Validates and clamps score to 0-100 range.
    """
    try:
        score = int(score)
        score = max(0, min(100, score))
    except (TypeError, ValueError):
        log.error(f"Invalid score value '{score}' for job {job_id} — must be numeric")
        return

    conn = get_connection()
    try:
        conn.execute(
            "UPDATE jobs SET score = ?, score_reason = ? WHERE id = ?",
            (score, reason, job_id)
        )
        conn.commit()
        log.info(f"Job {job_id} score → {score}")
    except Exception as e:
        log.error(f"Failed to update score for job {job_id}: {e}")
    finally:
        conn.close()

def update_notes(job_id: int, notes: str):
    """Update personal notes on a job."""
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE jobs SET notes = ? WHERE id = ?",
            (notes, job_id)
        )
        conn.commit()
        log.info(f"Job {job_id} notes updated")
    except Exception as e:
        log.error(f"Failed to update notes for job {job_id}: {e}")
    finally:
        conn.close()

def save_screenshot_path(job_id: int, path: str):
    """Record where the pre-submit screenshot was saved."""
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE jobs SET screenshot_path = ? WHERE id = ?",
            (path, job_id)
        )
        conn.commit()
        log.info(f"Job {job_id} screenshot → {path}")
    except Exception as e:
        log.error(f"Failed to save screenshot path for job {job_id}: {e}")
    finally:
        conn.close()

# ─── Read operations ─────────────────────────────────────────────────────────
def job_exists(ats_id: str) -> bool:
    """
    Deduplication check.
    Called before inserting — if True, skip this job entirely.
    """
    if not ats_id:
        return False
    conn = get_connection()
    try:
        result = conn.execute(
            "SELECT id FROM jobs WHERE ats_id = ?", (ats_id,)
        ).fetchone()
        return result is not None
    except Exception as e:
        log.error(f"Failed to check job_exists for ats_id={ats_id}: {e}")
        return False
    finally:
        conn.close()

def get_all_jobs() -> list:
    """Fetch all jobs, newest first. Used by server.py for dashboard."""
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT * FROM jobs ORDER BY date_found DESC"
        ).fetchall()
        return [dict(row) for row in rows]
    except Exception as e:
        log.error(f"Failed to fetch all jobs: {e}")
        return []
    finally:
        conn.close()

def get_jobs_by_status(status: str) -> list:
    """Fetch jobs filtered by status."""
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT * FROM jobs WHERE status = ? ORDER BY date_found DESC",
            (status,)
        ).fetchall()
        return [dict(row) for row in rows]
    except Exception as e:
        log.error(f"Failed to fetch jobs by status '{status}': {e}")
        return []
    finally:
        conn.close()

def get_new_jobs() -> list:
    """Shortcut — fetch only jobs not yet acted on."""
    return get_jobs_by_status('new')

def get_unscored_jobs() -> list:
    """
    Fetch jobs that haven't been scored yet.
    Used by scorer.py to know what still needs LLM scoring.
    """
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT * FROM jobs WHERE score IS NULL ORDER BY date_found DESC"
        ).fetchall()
        return [dict(row) for row in rows]
    except Exception as e:
        log.error(f"Failed to fetch unscored jobs: {e}")
        return []
    finally:
        conn.close()

def get_stats() -> dict:
    """
    Summary counts by status.
    Used by notifications and dashboard header.
    """
    conn = get_connection()
    try:
        rows = conn.execute("""
            SELECT status, COUNT(*) as count
            FROM jobs
            GROUP BY status
        """).fetchall()

        stats = {
            'total': 0,
            'new': 0,
            'applied': 0,
            'interview': 0,
            'rejected': 0,
            'offer': 0
        }
        for row in rows:
            if row['status'] in stats:
                stats[row['status']] = row['count']
            stats['total'] += row['count']

        return stats

    except Exception as e:
        log.error(f"Failed to fetch stats: {e}")
        return {}
    finally:
        conn.close()

# ─── Run directly to initialize and test ─────────────────────────────────────
if __name__ == "__main__":
    init_db()

    # Insert a test job
    test_job = {
        'ats_id':      'test_001',
        'source':      'greenhouse',
        'title':       'Software Engineer',
        'company':     'Test Company',
        'location':    'San Francisco, CA',
        'url':         'https://boards.greenhouse.io/test/jobs/001',
        'date_posted': '2026-03-04',
        'description': 'A test job posting.'
    }

    inserted = insert_job(test_job)
    print(f"Inserted:          {inserted}")

    # Duplicate should be blocked
    duplicate = insert_job(test_job)
    print(f"Duplicate blocked: {not duplicate}")

    # Missing required field should be blocked
    bad_job = {'title': 'No Company Job'}
    invalid = insert_job(bad_job)
    print(f"Invalid blocked:   {not invalid}")

    # Score validation
    job_id = get_all_jobs()[0]['id']
    update_score(job_id, 150)   # should clamp to 100
    update_score(job_id, -10)   # should clamp to 0
    update_score(job_id, 85, "Strong Python background, matches requirements")

    # Status update
    update_status(job_id, 'applied')
    update_status(job_id, 'applied')  # second call — date should not overwrite

    # Stats
    print(f"Stats:             {get_stats()}")

    # Cleanup
    conn = get_connection()
    conn.execute("DELETE FROM jobs WHERE ats_id = 'test_001'")
    conn.commit()
    conn.close()
    print("Test complete. DB is ready.")
