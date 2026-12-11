"""SQLite storage: users (with their encrypted API keys), paid jobs, and a summary cache."""

import secrets
import sqlite3
import time
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    name TEXT,
    lang TEXT,              -- summary language override (NULL = Telegram's)
    free_used INTEGER NOT NULL DEFAULT 0,
    provider TEXT,          -- Anthropic | Gemini | OpenRouter | OpenAI
    api_key BLOB,           -- Fernet-encrypted with KEY_ENCRYPTION_SECRET
    model TEXT,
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
    provider TEXT,
    model TEXT,
    price INTEGER NOT NULL, -- stars; 0 for free
    status TEXT NOT NULL,   -- pending | paid | done | failed | refunded
    charge_id TEXT,         -- telegram_payment_charge_id
    error TEXT,
    created REAL NOT NULL,
    updated REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_charge ON jobs(charge_id);
CREATE INDEX IF NOT EXISTS jobs_user ON jobs(user_id);
CREATE TABLE IF NOT EXISTS summaries (
    video_id TEXT NOT NULL,
    lang TEXT NOT NULL,
    model TEXT NOT NULL,
    text TEXT NOT NULL,
    input_tokens INTEGER,
    output_tokens INTEGER,
    created REAL NOT NULL,
    PRIMARY KEY (video_id, lang, model)
);
"""


class DB:
    def __init__(self, path: Path, fernet: Fernet):
        self.f = fernet
        self.c = sqlite3.connect(path, isolation_level=None)  # autocommit
        self.c.row_factory = sqlite3.Row
        self.c.execute("PRAGMA journal_mode=WAL")
        self.c.executescript(SCHEMA)
        self._migrate()

    MIGRATIONS = {  # columns added after the first release
        "users": {"audio": "INTEGER NOT NULL DEFAULT 1",  # send audio summaries
                  "feed_token": "TEXT"},                  # secret part of the RSS URL
        "jobs": {"channel": "TEXT",
                 "audio": "INTEGER NOT NULL DEFAULT 0",   # audio requested for this job
                 "tts": "TEXT",                           # OpenAI | Gemini | piper
                 "audio_file": "TEXT", "audio_duration": "INTEGER", "audio_size": "INTEGER"},
        "summaries": {"script": "TEXT"},                  # spoken version for TTS
    }

    def _migrate(self):
        for table, cols in self.MIGRATIONS.items():
            have = {r["name"] for r in self.c.execute(f"PRAGMA table_info({table})")}
            for col, ddl in cols.items():
                if col not in have:
                    self.c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
        self.c.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_feed ON users(feed_token)")

    # users
    def touch_user(self, uid: int, name: str) -> sqlite3.Row:
        self.c.execute(
            "INSERT INTO users(id, name, created) VALUES(?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET name=excluded.name",
            (uid, name, time.time()))
        return self.c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()

    def user(self, uid: int) -> sqlite3.Row | None:
        return self.c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()

    def set_audio(self, uid: int, on: bool):
        self.c.execute("UPDATE users SET audio=? WHERE id=?", (int(on), uid))

    def feed_token(self, uid: int, reset: bool = False) -> str:
        tok = self.user(uid)["feed_token"]
        if reset or not tok:
            tok = secrets.token_urlsafe(18)
            self.c.execute("UPDATE users SET feed_token=? WHERE id=?", (tok, uid))
        return tok

    def user_by_feed(self, token: str) -> sqlite3.Row | None:
        return self.c.execute("SELECT * FROM users WHERE feed_token=?", (token,)).fetchone()

    def feed_items(self, uid: int, limit=100) -> list[sqlite3.Row]:
        return self.c.execute(
            "SELECT j.*, s.text AS summary FROM jobs j LEFT JOIN summaries s "
            "ON s.video_id=j.video_id AND s.lang=lower(j.lang) AND s.model=j.model "
            "WHERE j.user_id=? AND j.audio_file IS NOT NULL ORDER BY j.updated DESC LIMIT ?",
            (uid, limit)).fetchall()

    def existing_audio(self, video_id, lang, model, tts) -> sqlite3.Row | None:
        """Audio already made for the same summary and voice (by anyone)."""
        return self.c.execute(
            "SELECT audio_file, audio_duration, audio_size FROM jobs WHERE video_id=? AND lower(lang)=lower(?) "
            "AND model=? AND tts=? AND audio_file IS NOT NULL LIMIT 1",
            (video_id, lang, model, tts)).fetchone()

    def set_lang(self, uid: int, lang: str | None):
        self.c.execute("UPDATE users SET lang=? WHERE id=?", (lang, uid))

    def set_key(self, uid: int, provider: str, key: str, model: str):
        self.c.execute("UPDATE users SET provider=?, api_key=?, model=? WHERE id=?",
                       (provider, self.f.encrypt(key.encode()), model, uid))

    def set_model(self, uid: int, model: str):
        self.c.execute("UPDATE users SET model=? WHERE id=?", (model, uid))

    def forget_key(self, uid: int):
        self.c.execute("UPDATE users SET provider=NULL, api_key=NULL, model=NULL WHERE id=?", (uid,))

    def api_key(self, user: sqlite3.Row) -> str | None:
        if not user["api_key"]:
            return None
        try:
            return self.f.decrypt(user["api_key"]).decode()
        except InvalidToken:  # KEY_ENCRYPTION_SECRET changed
            return None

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
            "with_key": q("SELECT COUNT(*) FROM users WHERE api_key IS NOT NULL"),
        }

    def recent_paid(self, limit=10) -> list[sqlite3.Row]:
        return self.c.execute(
            "SELECT j.*, u.name FROM jobs j LEFT JOIN users u ON u.id=j.user_id "
            "WHERE j.charge_id IS NOT NULL ORDER BY j.updated DESC LIMIT ?", (limit,)).fetchall()

    # summary cache
    def summary(self, video_id: str, lang: str, model: str) -> sqlite3.Row | None:
        return self.c.execute("SELECT text, script FROM summaries WHERE video_id=? AND lang=? AND model=?",
                              (video_id, lang.lower(), model)).fetchone()

    def save_summary(self, video_id, lang, model, text, in_tok, out_tok, script=None):
        self.c.execute(
            "INSERT OR REPLACE INTO summaries(video_id, lang, model, text, input_tokens, output_tokens, "
            "created, script) VALUES(?,?,?,?,?,?,?,?)",
            (video_id, lang.lower(), model, text, in_tok, out_tok, time.time(), script))

    def set_script(self, video_id, lang, model, script):
        self.c.execute("UPDATE summaries SET script=? WHERE video_id=? AND lang=? AND model=?",
                       (script, video_id, lang.lower(), model))
