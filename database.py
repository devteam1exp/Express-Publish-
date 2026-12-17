import sqlite3
import paths
import json
from datetime import datetime, timedelta

DB_FILE = paths.data("publisher.db")

def init_db():
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS history (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            filename    TEXT,
            media_type  TEXT,
            platforms   TEXT,
            captions    TEXT,
            status      TEXT,
            created_at  TEXT
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS schedule (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            filename     TEXT,
            filepath     TEXT,
            media_type   TEXT,
            platforms    TEXT,
            captions     TEXT,
            scheduled_at TEXT,
            status       TEXT,
            created_at   TEXT
        )
    """)
    # Newer column: per-platform results of a scheduled post (added to old databases too)
    cols = [r[1] for r in c.execute("PRAGMA table_info(schedule)").fetchall()]
    if "result" not in cols:
        c.execute("ALTER TABLE schedule ADD COLUMN result TEXT")
    # Newer column: per-platform results (with each post's link) for the History page
    hcols = [r[1] for r in c.execute("PRAGMA table_info(history)").fetchall()]
    if "results" not in hcols:
        c.execute("ALTER TABLE history ADD COLUMN results TEXT")
    conn.commit()
    conn.close()

def add_history(filename, media_type, platforms, captions, status, results=None):
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute("""
        INSERT INTO history (filename, media_type, platforms, captions, status, created_at, results)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (
        filename,
        media_type,
        json.dumps(platforms),
        json.dumps(captions),
        status,
        datetime.now().strftime("%Y-%m-%d %H:%M"),
        json.dumps(results or {}),
    ))
    conn.commit()
    conn.close()

def get_history():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    c.execute("SELECT * FROM history ORDER BY id DESC LIMIT 100")
    rows = [dict(r) for r in c.fetchall()]
    conn.close()
    return rows

def add_schedule(filename, filepath, media_type, platforms, captions, scheduled_at):
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute("""
        INSERT INTO schedule
            (filename, filepath, media_type, platforms, captions, scheduled_at, status, created_at)
        VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
    """, (
        filename, filepath, media_type,
        json.dumps(platforms), json.dumps(captions),
        scheduled_at,
        datetime.now().strftime("%Y-%m-%d %H:%M")
    ))
    job_id = c.lastrowid
    conn.commit()
    conn.close()
    return job_id

def get_schedule(include_recent=False):
    """Waiting posts; with include_recent also the ones that ran in the last 7 days."""
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    if include_recent:
        since = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d %H:%M")
        c.execute("""SELECT * FROM schedule
                     WHERE status IN ('pending','running') OR scheduled_at >= ?
                     ORDER BY scheduled_at ASC""", (since,))
    else:
        c.execute("SELECT * FROM schedule WHERE status='pending' ORDER BY scheduled_at ASC")
    rows = [dict(r) for r in c.fetchall()]
    conn.close()
    return rows

def get_pending_jobs():
    return get_schedule()

def get_job(job_id):
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM schedule WHERE id=?", (job_id,)).fetchone()
    conn.close()
    return dict(row) if row else None

def get_jobs_with_status(status):
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute("SELECT * FROM schedule WHERE status=?", (status,)).fetchall()]
    conn.close()
    return rows

def update_schedule_status(job_id, status, result=None):
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    if result is None:
        c.execute("UPDATE schedule SET status=? WHERE id=?", (status, job_id))
    else:
        c.execute("UPDATE schedule SET status=?, result=? WHERE id=?", (status, json.dumps(result), job_id))
    conn.commit()
    conn.close()

def delete_schedule(job_id):
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute("DELETE FROM schedule WHERE id=?", (job_id,))
    conn.commit()
    conn.close()