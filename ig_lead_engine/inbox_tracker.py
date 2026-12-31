"""IMAP inbox reply tracker for ig_lead_engine.

Polls recent or unseen inbox emails using standard library imaplib + email,
and matches senders (case-insensitive) against creators with status
'scraped' or 'emailed'.
"""

from __future__ import annotations

import email
import imaplib
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from email.header import decode_header
from email.message import Message
from email.utils import parseaddr, parsedate_to_datetime
from html import unescape
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

import db

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

HTML_TAG_RE = re.compile(r"<[^>]+>")
WHITESPACE_RE = re.compile(r"\s+")


def _decode_mime_header(value: str | None) -> str:
    """Decode RFC 2047 encoded email headers safely."""
    if not value:
        return ""
    parts: list[str] = []
    for chunk, charset in decode_header(value):
        if isinstance(chunk, bytes):
            enc = charset or "utf-8"
            try:
                parts.append(chunk.decode(enc, errors="replace"))
            except LookupError:
                parts.append(chunk.decode("utf-8", errors="replace"))
        else:
            parts.append(chunk)
    return "".join(parts).strip()


def _html_to_text(html_body: str) -> str:
    """Strip HTML tags and collapse whitespace into a short readable string."""
    no_scripts = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html_body, flags=re.IGNORECASE | re.DOTALL)
    text = HTML_TAG_RE.sub(" ", no_scripts)
    return WHITESPACE_RE.sub(" ", unescape(text)).strip()


def _extract_body_snippet(msg: Message, max_chars: int = 250) -> str:
    """Return the first plain-text snippet (up to max_chars) from an email message."""
    plain_text = ""
    html_fallback = ""

    if msg.is_multipart():
        for part in msg.walk():
            content_type = part.get_content_type()
            disposition = str(part.get("Content-Disposition") or "").lower()
            if "attachment" in disposition:
                continue

            payload = part.get_payload(decode=True)
            if not payload:
                continue
            charset = part.get_content_charset() or "utf-8"
            try:
                decoded = payload.decode(charset, errors="replace")
            except LookupError:
                decoded = payload.decode("utf-8", errors="replace")

            if content_type == "text/plain" and not plain_text:
                plain_text = decoded
            elif content_type == "text/html" and not html_fallback:
                html_fallback = decoded
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            try:
                decoded = payload.decode(charset, errors="replace")
            except LookupError:
                decoded = payload.decode("utf-8", errors="replace")
            if msg.get_content_type() == "text/html":
                html_fallback = decoded
            else:
                plain_text = decoded

    raw = plain_text if plain_text.strip() else _html_to_text(html_fallback)
    clean = WHITESPACE_RE.sub(" ", raw).strip()
    return clean[:max_chars]


def _parse_received_date(date_header: str | None) -> str:
    """Convert an email Date header into an ISO-8601 UTC timestamp string."""
    if date_header:
        try:
            dt = parsedate_to_datetime(date_header)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()
        except Exception:
            pass
    return db.utc_now_iso()


def sync_inbox(db_path: Path | str = db.DEFAULT_DB_PATH) -> dict[str, Any]:
    """Connect to IMAP, scan recent/unseen messages, and mark matching creator replies."""
    load_dotenv(BASE_DIR / ".env", override=False)

    host = os.getenv("IMAP_HOST", "").strip()
    port = int(os.getenv("IMAP_PORT", "993"))
    user = os.getenv("IMAP_USER", "").strip()
    password = os.getenv("IMAP_PASS", "")
    folder = os.getenv("IMAP_FOLDER", "INBOX").strip() or "INBOX"
    lookback_days = int(os.getenv("IMAP_LOOKBACK_DAYS", "7"))

    if not host or not user or not password:
        raise ValueError(
            "Missing IMAP configuration. Set IMAP_HOST, IMAP_USER, and IMAP_PASS in .env."
        )

    db.init_db(db_path)

    since_date = (datetime.now(timezone.utc) - timedelta(days=lookback_days)).strftime("%d-%b-%Y")
    matched_count = 0
    scanned_count = 0
    matches: list[dict[str, Any]] = []

    mail = imaplib.IMAP4_SSL(host, port)
    try:
        mail.login(user, password)
        status, _ = mail.select(folder, readonly=True)
        if status != "OK":
            raise RuntimeError(f"Failed to select IMAP folder '{folder}'")

        # Combine messages from the last N days and any UNSEEN messages.
        msg_ids: set[bytes] = set()
        for criteria in (f'(SINCE "{since_date}")', "(UNSEEN)"):
            res, data = mail.search(None, criteria)
            if res == "OK" and data and data[0]:
                msg_ids.update(data[0].split())

        sorted_ids = sorted(msg_ids, key=lambda x: int(x) if x.isdigit() else 0)
        logger.info("Found %d recent/unseen email(s) to scan in %s", len(sorted_ids), folder)

        for msg_id in sorted_ids:
            scanned_count += 1
            res, msg_data = mail.fetch(msg_id, "(RFC822)")
            if res != "OK" or not msg_data:
                continue

            raw_bytes = None
            for part in msg_data:
                if isinstance(part, tuple) and len(part) >= 2:
                    raw_bytes = part[1]
                    break
            if not raw_bytes:
                continue

            msg = email.message_from_bytes(raw_bytes)
            _, sender_email = parseaddr(msg.get("From", ""))
            sender_email = sender_email.strip().lower()
            if not sender_email:
                continue

            subject = _decode_mime_header(msg.get("Subject"))
            received_at = _parse_received_date(msg.get("Date"))
            body_snippet = _extract_body_snippet(msg, max_chars=250)
            snippet = f"[{subject}] {body_snippet}" if subject else body_snippet
            snippet = snippet[:250]

            matched_usernames = db.match_and_mark_reply(
                sender_email=sender_email,
                snippet=snippet,
                received_at=received_at,
                db_path=db_path,
            )
            if matched_usernames:
                matched_count += len(matched_usernames)
                for username in matched_usernames:
                    matches.append(
                        {
                            "username": username,
                            "email": sender_email,
                            "received_at": received_at,
                            "snippet": snippet,
                        }
                    )
                    logger.info("Matched reply from %s (@%s)", sender_email, username)
    finally:
        try:
            mail.logout()
        except Exception:
            pass

    return {
        "scanned": scanned_count,
        "matched": matched_count,
        "matches": matches,
    }


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    summary = sync_inbox()
    print(f"Scanned {summary['scanned']} message(s), matched {summary['matched']} new repl(ies).")

