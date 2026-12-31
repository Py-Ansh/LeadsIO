"""SQLite database layer for ig_lead_engine.

Uses only the Python standard library (sqlite3, no ORM).
"""

from __future__ import annotations

import logging
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Generator, Iterable

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DB_PATH = BASE_DIR / "leads.db"
SESSIONS_DIR = BASE_DIR / "sessions"

VALID_STATUSES = (
    "queued",
    "scraped",
    "emailed",
    "replied",
    "accepted",
    "rejected",
)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    return utc_now().replace(microsecond=0).isoformat()


def today_utc() -> str:
    return utc_now().strftime("%Y-%m-%d")


def normalize_username(raw: str) -> str:
    """Clean an Instagram username (strip whitespace, leading @, and lowercase)."""
    return raw.strip().lstrip("@").strip("/").lower()


@contextmanager
def get_conn(db_path: Path | str = DEFAULT_DB_PATH) -> Generator[sqlite3.Connection, None, None]:
    """Yield a SQLite connection configured with row dicts and WAL mode."""
    conn = sqlite3.connect(str(db_path), timeout=15.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: Path | str = DEFAULT_DB_PATH) -> None:
    """Create tables and ensure the sessions directory exists."""
    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    with get_conn(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS creators (
                username TEXT PRIMARY KEY,
                pk TEXT,
                followers INTEGER,
                email TEXT,
                external_url TEXT,
                source_seed TEXT,
                status TEXT DEFAULT 'queued',
                reply_snippet TEXT,
                reply_received_at TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );

            CREATE INDEX IF NOT EXISTS idx_creators_status
                ON creators (status);

            CREATE INDEX IF NOT EXISTS idx_creators_email_lower
                ON creators (LOWER(email));

            CREATE TABLE IF NOT EXISTS ig_accounts (
                account_id TEXT PRIMARY KEY,
                session_file TEXT,
                proxy_url TEXT,
                daily_requests INTEGER DEFAULT 0,
                last_reset_date TEXT,
                cooldown_until TEXT
            );

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT
            );

            CREATE TABLE IF NOT EXISTS seen_usernames (
                username TEXT PRIMARY KEY,
                followers_approx INTEGER,
                in_range INTEGER,
                checked_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        # Safe lightweight migrations
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(creators)").fetchall()}
        if "full_name" not in cols:
            conn.execute("ALTER TABLE creators ADD COLUMN full_name TEXT")
        if "expanded_at" not in cols:
            conn.execute("ALTER TABLE creators ADD COLUMN expanded_at TEXT")
    logger.info("Database initialized at %s", db_path)


# ---------------------------------------------------------------------------
# Creator helpers
# ---------------------------------------------------------------------------

def insert_seed_usernames(
    usernames: Iterable[str],
    source_seed: str = "manual",
    db_path: Path | str = DEFAULT_DB_PATH,
) -> int:
    """Insert usernames as queued creators, skipping duplicates via INSERT OR IGNORE."""
    cleaned = []
    seen = set()
    for raw in usernames:
        u = normalize_username(raw)
        if u and u not in seen:
            seen.add(u)
            cleaned.append((u, source_seed))

    if not cleaned:
        return 0

    with get_conn(db_path) as conn:
        before = conn.total_changes
        conn.executemany(
            """
            INSERT OR IGNORE INTO creators (username, source_seed, status)
            VALUES (?, ?, 'queued')
            """,
            cleaned,
        )
        return conn.total_changes - before


def get_queued_count(db_path: Path | str = DEFAULT_DB_PATH) -> int:
    """Return how many creators still have status='queued' waiting for email verification."""
    with get_conn(db_path) as conn:
        return int(
            conn.execute("SELECT COUNT(*) AS cnt FROM creators WHERE status = 'queued'").fetchone()["cnt"]
        )


def get_next_expandable_creator(
    min_followers: int = 50000,
    max_followers: int = 200000,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> dict[str, Any] | None:
    """Return the next verified in-range creator that has not been expanded yet."""
    with get_conn(db_path) as conn:
        row = conn.execute(
            """
            SELECT * FROM creators
            WHERE status IN ('scraped', 'emailed', 'replied', 'accepted')
              AND pk IS NOT NULL
              AND TRIM(pk) != ''
              AND followers BETWEEN ? AND ?
              AND expanded_at IS NULL
            ORDER BY created_at ASC, rowid ASC
            LIMIT 1
            """,
            (min_followers, max_followers),
        ).fetchone()
        return dict(row) if row else None


def get_expandable_count(
    min_followers: int = 50000,
    max_followers: int = 200000,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> int:
    """Count verified in-range creators waiting to have their followings expanded."""
    with get_conn(db_path) as conn:
        return int(
            conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM creators
                WHERE status IN ('scraped', 'emailed', 'replied', 'accepted')
                  AND pk IS NOT NULL
                  AND TRIM(pk) != ''
                  AND followers BETWEEN ? AND ?
                  AND expanded_at IS NULL
                """,
                (min_followers, max_followers),
            ).fetchone()["cnt"]
        )


def mark_creator_expanded(
    username: str,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> None:
    """Mark a creator as already expanded so BFS never fetches its followings twice."""
    with get_conn(db_path) as conn:
        conn.execute(
            "UPDATE creators SET expanded_at = ? WHERE username = ?",
            (utc_now_iso(), normalize_username(username)),
        )


def pop_next_queued(db_path: Path | str = DEFAULT_DB_PATH) -> dict[str, Any] | None:
    """Fetch the oldest queued creator without deleting it (BFS FIFO order)."""
    with get_conn(db_path) as conn:
        row = conn.execute(
            """
            SELECT * FROM creators
            WHERE status = 'queued'
            ORDER BY created_at ASC, rowid ASC
            LIMIT 1
            """
        ).fetchone()
        return dict(row) if row else None


def update_creator_scraped(
    username: str,
    pk: str | None,
    followers: int | None,
    email: str | None,
    external_url: str | None,
    full_name: str | None = None,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> None:
    """Save scraped profile data and mark the creator as scraped."""
    with get_conn(db_path) as conn:
        conn.execute(
            """
            UPDATE creators
            SET pk = ?,
                followers = ?,
                email = ?,
                external_url = ?,
                full_name = COALESCE(?, full_name),
                status = 'scraped'
            WHERE username = ?
            """,
            (
                str(pk) if pk is not None else None,
                followers,
                email.strip() if email else None,
                external_url.strip() if external_url else None,
                full_name.strip() if full_name else None,
                normalize_username(username),
            ),
        )


def list_leads(
    status: str | None = None,
    has_email: bool = False,
    limit: int = 500,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> list[dict[str, Any]]:
    """Query creators with optional status and email filters."""
    clauses: list[str] = []
    params: list[Any] = []

    if status and status in VALID_STATUSES:
        clauses.append("status = ?")
        params.append(status)

    if has_email:
        clauses.append("email IS NOT NULL AND TRIM(email) != ''")

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    order_sql = (
        "ORDER BY reply_received_at DESC, created_at DESC"
        if status == "replied"
        else "ORDER BY created_at DESC, rowid DESC"
    )
    params.append(limit)

    with get_conn(db_path) as conn:
        rows = conn.execute(
            f"SELECT * FROM creators {where_sql} {order_sql} LIMIT ?",
            params,
        ).fetchall()
        return [dict(r) for r in rows]


def update_creator_decision(
    username: str,
    decision: str,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> bool:
    """Set a creator's status to 'accepted' or 'rejected'."""
    if decision not in ("accepted", "rejected"):
        raise ValueError("decision must be 'accepted' or 'rejected'")
    with get_conn(db_path) as conn:
        cur = conn.execute(
            "UPDATE creators SET status = ? WHERE username = ?",
            (decision, normalize_username(username)),
        )
        return cur.rowcount > 0


def mark_creators_emailed(
    usernames: list[str] | None = None,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> int:
    """Mark selected usernames (or all scraped leads with emails) as 'emailed'."""
    with get_conn(db_path) as conn:
        if usernames:
            cleaned = [normalize_username(u) for u in usernames if normalize_username(u)]
            if not cleaned:
                return 0
            placeholders = ",".join("?" for _ in cleaned)
            cur = conn.execute(
                f"""
                UPDATE creators
                SET status = 'emailed'
                WHERE username IN ({placeholders})
                  AND status = 'scraped'
                """,
                cleaned,
            )
            return cur.rowcount

        cur = conn.execute(
            """
            UPDATE creators
            SET status = 'emailed'
            WHERE status = 'scraped'
              AND email IS NOT NULL
              AND TRIM(email) != ''
            """
        )
        return cur.rowcount


def get_exportable_leads(db_path: Path | str = DEFAULT_DB_PATH) -> list[dict[str, Any]]:
    """Return all scraped leads that have a non-empty email."""
    with get_conn(db_path) as conn:
        rows = conn.execute(
            """
            SELECT username, full_name, email, followers, source_seed
            FROM creators
            WHERE status = 'scraped'
              AND email IS NOT NULL
              AND TRIM(email) != ''
            ORDER BY followers DESC
            """
        ).fetchall()
        return [dict(r) for r in rows]


def get_leads_by_usernames(
    usernames: list[str],
    status: str | None = "scraped",
    db_path: Path | str = DEFAULT_DB_PATH,
) -> list[dict[str, Any]]:
    """Fetch creators matching usernames (with optional status filter and non-empty email)."""
    cleaned = [normalize_username(u) for u in usernames if normalize_username(u)]
    if not cleaned:
        return []
    placeholders = ",".join("?" for _ in cleaned)
    params: list[Any] = [*cleaned]
    status_clause = ""
    if status:
        status_clause = "AND status = ?"
        params.append(status)
    with get_conn(db_path) as conn:
        rows = conn.execute(
            f"""
            SELECT username, full_name, email, followers, status, source_seed
            FROM creators
            WHERE username IN ({placeholders})
              AND email IS NOT NULL
              AND TRIM(email) != ''
              {status_clause}
            ORDER BY followers DESC
            """,
            params,
        ).fetchall()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Key-value settings (email template persistence)
# ---------------------------------------------------------------------------

def get_setting(key: str, default: str | None = None, db_path: Path | str = DEFAULT_DB_PATH) -> str | None:
    with get_conn(db_path) as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default


def set_setting(key: str, value: str, db_path: Path | str = DEFAULT_DB_PATH) -> None:
    with get_conn(db_path) as conn:
        conn.execute(
            """
            INSERT INTO settings (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, value),
        )


# ---------------------------------------------------------------------------
# Daily outbound email quota tracking (auto-resets every UTC day)
# ---------------------------------------------------------------------------

def _email_quota_keys() -> tuple[str, str]:
    return "emails_sent_today", "emails_last_reset_date"


def get_emails_sent_today(db_path: Path | str = DEFAULT_DB_PATH) -> int:
    """Return how many outreach emails have been sent today (UTC), resetting on a new day."""
    cnt_key, date_key = _email_quota_keys()
    today = today_utc()
    saved_date = get_setting(date_key, "", db_path=db_path)
    if saved_date != today:
        set_setting(date_key, today, db_path=db_path)
        set_setting(cnt_key, "0", db_path=db_path)
        return 0
    raw = get_setting(cnt_key, "0", db_path=db_path) or "0"
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


def increment_emails_sent_today(amount: int = 1, db_path: Path | str = DEFAULT_DB_PATH) -> int:
    """Increment today's sent-email count and return the updated total."""
    current = get_emails_sent_today(db_path=db_path)
    new_total = current + max(0, amount)
    cnt_key, date_key = _email_quota_keys()
    set_setting(date_key, today_utc(), db_path=db_path)
    set_setting(cnt_key, str(new_total), db_path=db_path)
    return new_total


# ---------------------------------------------------------------------------
# Unauthenticated pre-filter cache (avoids re-checking the same username)
# ---------------------------------------------------------------------------

def get_unseen_usernames(
    usernames: Iterable[str],
    db_path: Path | str = DEFAULT_DB_PATH,
) -> list[str]:
    """Filter out usernames already present in creators or seen_usernames."""
    cleaned: list[str] = []
    seen_local: set[str] = set()
    for raw in usernames:
        u = normalize_username(raw)
        if u and u not in seen_local:
            seen_local.add(u)
            cleaned.append(u)
    if not cleaned:
        return []

    with get_conn(db_path) as conn:
        existing: set[str] = set()
        # Query in chunks to stay well under SQLite's variable limit
        for i in range(0, len(cleaned), 500):
            chunk = cleaned[i : i + 500]
            placeholders = ",".join("?" for _ in chunk)
            for row in conn.execute(
                f"SELECT username FROM creators WHERE username IN ({placeholders})", chunk
            ).fetchall():
                existing.add(row["username"])
            for row in conn.execute(
                f"SELECT username FROM seen_usernames WHERE username IN ({placeholders})", chunk
            ).fetchall():
                existing.add(row["username"])

    return [u for u in cleaned if u not in existing]


def mark_username_seen(
    username: str,
    followers_approx: int | None,
    in_range: bool,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> None:
    """Record a username checked by the unauthenticated follower-count pre-filter."""
    u = normalize_username(username)
    if not u:
        return
    with get_conn(db_path) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO seen_usernames (username, followers_approx, in_range, checked_at)
            VALUES (?, ?, ?, ?)
            """,
            (u, followers_approx, 1 if in_range else 0, utc_now_iso()),
        )


def match_and_mark_reply(
    sender_email: str,
    snippet: str,
    received_at: str,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> list[str]:
    """Match an incoming email against scraped/emailed creators (case-insensitive)."""
    cleaned_email = sender_email.strip().lower()
    if not cleaned_email:
        return []

    short_snippet = (snippet or "").strip()[:250]
    with get_conn(db_path) as conn:
        rows = conn.execute(
            """
            SELECT username FROM creators
            WHERE LOWER(TRIM(email)) = ?
              AND status IN ('scraped', 'emailed')
            """,
            (cleaned_email,),
        ).fetchall()

        matched = [r["username"] for r in rows]
        if matched:
            placeholders = ",".join("?" for _ in matched)
            conn.execute(
                f"""
                UPDATE creators
                SET status = 'replied',
                    reply_snippet = ?,
                    reply_received_at = ?
                WHERE username IN ({placeholders})
                """,
                [short_snippet, received_at, *matched],
            )
        return matched


# ---------------------------------------------------------------------------
# Burner account helpers
# ---------------------------------------------------------------------------

def upsert_ig_account(
    account_id: str,
    session_file: str,
    proxy_url: str | None = None,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> None:
    """Insert or update a burner Instagram account record."""
    acct = normalize_username(account_id)
    with get_conn(db_path) as conn:
        conn.execute(
            """
            INSERT INTO ig_accounts (account_id, session_file, proxy_url, daily_requests, last_reset_date, cooldown_until)
            VALUES (?, ?, ?, 0, ?, NULL)
            ON CONFLICT(account_id) DO UPDATE SET
                session_file = excluded.session_file,
                proxy_url = COALESCE(excluded.proxy_url, ig_accounts.proxy_url)
            """,
            (acct, session_file, proxy_url, today_utc()),
        )


def reset_stale_daily_counts(db_path: Path | str = DEFAULT_DB_PATH) -> None:
    """Reset daily_requests to 0 for accounts whose last_reset_date is not today (UTC)."""
    today = today_utc()
    with get_conn(db_path) as conn:
        conn.execute(
            """
            UPDATE ig_accounts
            SET daily_requests = 0,
                last_reset_date = ?
            WHERE last_reset_date IS NULL OR last_reset_date != ?
            """,
            (today, today),
        )


def get_active_accounts(
    max_daily_requests: int = 200,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> list[dict[str, Any]]:
    """Return accounts under the daily request cap and not currently on cooldown."""
    reset_stale_daily_counts(db_path)
    now_iso = utc_now_iso()
    with get_conn(db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM ig_accounts
            WHERE daily_requests < ?
              AND (cooldown_until IS NULL OR cooldown_until < ?)
            ORDER BY daily_requests ASC, account_id ASC
            """,
            (max_daily_requests, now_iso),
        ).fetchall()
        return [dict(r) for r in rows]


def increment_account_requests(
    account_id: str,
    amount: int = 1,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> None:
    """Increment daily_requests for a burner account."""
    reset_stale_daily_counts(db_path)
    with get_conn(db_path) as conn:
        conn.execute(
            """
            UPDATE ig_accounts
            SET daily_requests = daily_requests + ?,
                last_reset_date = ?
            WHERE account_id = ?
            """,
            (amount, today_utc(), normalize_username(account_id)),
        )


def set_account_cooldown(
    account_id: str,
    hours: int = 24,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> str:
    """Place an account on cooldown for the given number of hours."""
    until_iso = (utc_now() + timedelta(hours=hours)).replace(microsecond=0).isoformat()
    with get_conn(db_path) as conn:
        conn.execute(
            "UPDATE ig_accounts SET cooldown_until = ? WHERE account_id = ?",
            (until_iso, normalize_username(account_id)),
        )
    return until_iso


def get_all_accounts(db_path: Path | str = DEFAULT_DB_PATH) -> list[dict[str, Any]]:
    """Return all burner accounts with an extra computed is_cooling_down flag."""
    reset_stale_daily_counts(db_path)
    now_iso = utc_now_iso()
    with get_conn(db_path) as conn:
        rows = conn.execute("SELECT * FROM ig_accounts ORDER BY account_id ASC").fetchall()
        result = []
        for row in rows:
            item = dict(row)
            cooldown = item.get("cooldown_until")
            item["is_cooling_down"] = bool(cooldown and cooldown > now_iso)
            result.append(item)
        return result


def get_stats(db_path: Path | str = DEFAULT_DB_PATH) -> dict[str, Any]:
    """Return status counts, scraped-with-email count, and burner account health."""
    with get_conn(db_path) as conn:
        status_rows = conn.execute(
            "SELECT status, COUNT(*) AS cnt FROM creators GROUP BY status"
        ).fetchall()
        counts = {s: 0 for s in VALID_STATUSES}
        for row in status_rows:
            if row["status"] in counts:
                counts[row["status"]] = row["cnt"]

        scraped_with_email = conn.execute(
            """
            SELECT COUNT(*) AS cnt FROM creators
            WHERE status = 'scraped'
              AND email IS NOT NULL
              AND TRIM(email) != ''
            """
        ).fetchone()["cnt"]

        total = sum(counts.values())

    return {
        "counts": counts,
        "total_creators": total,
        "scraped_with_email": scraped_with_email,
        "accounts": get_all_accounts(db_path),
    }


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    init_db()
    print("Initialized database:", DEFAULT_DB_PATH)

