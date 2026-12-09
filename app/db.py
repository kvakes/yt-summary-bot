"""SQLite storage: users, paid jobs, and a cache of finished summaries."""

import sqlite3
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    name TEXT,
    lang TEXT,              -- summary language override (NULL = Telegram's)
    free_used INTEGER NOT NULL DEFAULT 0,
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,    -- also the invoice payload
    user_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    msg_id INTEGER,         -- the user's message with the link
    video_id TEXT NOT NULL,
    url TEXT NOT NULL,
    title TEXT NOT NULL,
    duration INTEGER NOT NULL,
    lang TEXT NOT NULL,
    price INTEGER NOT NULL, -- stars; 0 for free
    status TEXT NOT NULL,   -- pending | paid | done | failed | refunded
    charge_id TEXT,         -- telegram_payment_charge_id
    error TEXT,
    created REAL NOT NULL,
    updated REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_charge ON jobs(charge_id);
CREATE TABLE IF NOT EXISTS summaries (
    video_id TEXT NOT NULL,
    lang TEXT NOT NULL,
    text TEXT NOT NULL,
    model TEXT,
    input_tokens INTEGER,
    output_tokens INTEGER,
    created REAL NOT NULL,
    PRIMARY KEY (video_id, lang)
);
"""


class DB:
    def __init__(self, path: Path):
        self.c = sqlite3.connect(path, isolation_level=None)  # autocommit
        self.c.row_factory = sqlite3.Row
        self.c.execute("PRAGMA journal_mode=WAL")
        self.c.executescript(SCHEMA)

    # users
    def touch_user(self, uid: int, name: str) -> sqlite3.Row:
        self.c.execute(
            "INSERT INTO users(id, name, created) VALUES(?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET name=excluded.name",
            (uid, name, time.time()))
        return self.c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()

    def set_lang(self, uid: int, lang: str | None):
        self.c.execute("UPDATE users SET lang=? WHERE id=?", (lang, uid))

    def use_free(self, uid: int):
        self.c.execute("UPDATE users SET free_used=free_used+1 WHERE id=?", (uid,))

    # jobs
    def add_job(self, **j):
        now = time.time()
        j.setdefault("status", "pending")
        j.update(created=now, updated=now)
        cols = ",".join(j)
        self.c.execute(f"INSERT INTO jobs({cols}) VALUES({','.join('?' * len(j))})", tuple(j.values()))

    def job(self, jid: str) -> sqlite3.Row | None:
        return self.c.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()

    def job_by_charge(self, charge_id: str) -> sqlite3.Row | None:
        return self.c.execute("SELECT * FROM jobs WHERE charge_id=?", (charge_id,)).fetchone()

    def update_job(self, jid: str, **fields):
        fields["updated"] = time.time()
        sets = ",".join(f"{k}=?" for k in fields)
        self.c.execute(f"UPDATE jobs SET {sets} WHERE id=?", (*fields.values(), jid))

    def stuck_jobs(self) -> list[sqlite3.Row]:
        """Paid but never finished (e.g. the container restarted mid-summary)."""
        return self.c.execute("SELECT * FROM jobs WHERE status='paid'").fetchall()

    def stats(self) -> dict:
        q = lambda sql: self.c.execute(sql).fetchone()[0]
        return {
            "users": q("SELECT COUNT(*) FROM users"),
            "done": q("SELECT COUNT(*) FROM jobs WHERE status='done'"),
            "paid_done": q("SELECT COUNT(*) FROM jobs WHERE status='done' AND price>0"),
            "stars": q("SELECT COALESCE(SUM(price),0) FROM jobs WHERE status='done'"),
            "refunded": q("SELECT COUNT(*) FROM jobs WHERE status='refunded'"),
            "failed": q("SELECT COUNT(*) FROM jobs WHERE status='failed'"),
            "in_tok": q("SELECT COALESCE(SUM(input_tokens),0) FROM summaries"),
            "out_tok": q("SELECT COALESCE(SUM(output_tokens),0) FROM summaries"),
        }

    def recent_paid(self, limit=10) -> list[sqlite3.Row]:
        return self.c.execute(
            "SELECT j.*, u.name FROM jobs j LEFT JOIN users u ON u.id=j.user_id "
            "WHERE j.charge_id IS NOT NULL ORDER BY j.updated DESC LIMIT ?", (limit,)).fetchall()

    # summary cache
    def summary(self, video_id: str, lang: str) -> str | None:
        r = self.c.execute("SELECT text FROM summaries WHERE video_id=? AND lang=?",
                           (video_id, lang.lower())).fetchone()
        return r["text"] if r else None

    def save_summary(self, video_id, lang, text, model, in_tok, out_tok):
        self.c.execute(
            "INSERT OR REPLACE INTO summaries VALUES(?,?,?,?,?,?,?)",
            (video_id, lang.lower(), text, model, in_tok, out_tok, time.time()))
