"""BFS Instagram creator scraper for ig_lead_engine.

Collects:
- Profile info (pk, followers, public_email, biography, external_url, full_name)
- Email (bio regex fallback + off-platform curl_cffi link-in-bio fallback)
- Up to 1,000 followings via user_following() for in-range creators [50k, 200k],
  then pre-checks each public following's follower count using UNAUTHENTICATED
  Chrome HTML requests (0 burner IG requests) and queues ONLY accounts inside
  [min_followers, max_followers].
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import random
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from dotenv import load_dotenv

import db

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,15}")

# Common false-positive domains or extensions found in scraped HTML
IGNORED_EMAIL_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js", ".woff", ".woff2")
IGNORED_EMAIL_SUBSTRINGS = (
    "example.com",
    "sentry.io",
    "wixpress.com",
    "linktr.ee",
    "beacons.ai",
    "instagram.com",
    "facebook.com",
    "noreply@",
    "no-reply@",
    "privacy@",
    "support@wix",
    "email@email",
)

MIN_FOLLOWERS = int(os.getenv("MIN_FOLLOWERS", "50000"))
MAX_FOLLOWERS = int(os.getenv("MAX_FOLLOWERS", "200000"))
MAX_DAILY_REQUESTS = int(os.getenv("MAX_DAILY_REQUESTS", "200"))
BATCH_SIZE = int(os.getenv("BATCH_SIZE", "25"))
COOLDOWN_HOURS = int(os.getenv("COOLDOWN_HOURS", "24"))
DELAY_MIN = int(os.getenv("DELAY_MIN", "15"))
DELAY_MAX = int(os.getenv("DELAY_MAX", "40"))
FOLLOWING_FETCH_LIMIT = int(os.getenv("FOLLOWING_FETCH_LIMIT", "1000"))
UNAUTH_DELAY_MIN = float(os.getenv("UNAUTH_DELAY_MIN", "4.0"))
UNAUTH_DELAY_MAX = float(os.getenv("UNAUTH_DELAY_MAX", "10.0"))
UNAUTH_MAX_CHECKS_PER_CREATOR = int(os.getenv("UNAUTH_MAX_CHECKS_PER_CREATOR", "150"))
UNAUTH_PROXIES_FILE = os.getenv("UNAUTH_PROXIES_FILE", "proxies.txt").strip()
UNAUTH_PROXY_COOLDOWN_SEC = int(os.getenv("UNAUTH_PROXY_COOLDOWN_SEC", "900"))  # 15 min per blocked proxy
# Occasional longer human-like reading pause during unauth checks
UNAUTH_PAUSE_EVERY_MIN = 15
UNAUTH_PAUSE_EVERY_MAX = 25
UNAUTH_PAUSE_SEC_MIN = 25.0
UNAUTH_PAUSE_SEC_MAX = 55.0


def _parse_proxy_line(raw: str) -> str | None:
    """Parse Webshare (ip:port:user:pass) or standard URL (http://user:pass@ip:port) proxy lines."""
    line = raw.strip()
    if not line or line.startswith("#"):
        return None
    if "://" in line:
        return line
    parts = line.split(":")
    if len(parts) == 4:
        host, port, user, password = parts
        return f"http://{user}:{password}@{host}:{port}"
    if len(parts) == 2:
        host, port = parts
        return f"http://{host}:{port}"
    return None


class RotatingProxyPool:
    """Round-robin proxy pool with per-proxy cooldown on 429 / login_wall / errors."""

    def __init__(self, proxies_file: str | Path = UNAUTH_PROXIES_FILE):
        path = Path(proxies_file)
        if not path.is_absolute():
            path = BASE_DIR / path
        self.path = path
        self.proxies: list[str] = []
        self._cooldowns: dict[str, float] = {}
        self._idx = 0
        self.reload()

    def reload(self) -> None:
        self.proxies = []
        if not self.path.exists():
            return
        for line in self.path.read_text(encoding="utf-8").splitlines():
            parsed = _parse_proxy_line(line)
            if parsed:
                self.proxies.append(parsed)

    def __len__(self) -> int:
        return len(self.proxies)

    def next_proxy(self) -> str | None:
        """Return the next healthy proxy URL, or None if no proxies are loaded/healthy."""
        if not self.proxies:
            return None
        now = time.monotonic()
        n = len(self.proxies)
        for _ in range(n):
            candidate = self.proxies[self._idx % n]
            self._idx = (self._idx + 1) % n
            if self._cooldowns.get(candidate, 0.0) <= now:
                return candidate
        return None

    def mark_cooldown(self, proxy_url: str, seconds: int = UNAUTH_PROXY_COOLDOWN_SEC) -> None:
        self._cooldowns[proxy_url] = time.monotonic() + max(10, seconds)

    def healthy_count(self) -> int:
        now = time.monotonic()
        return sum(1 for p in self.proxies if self._cooldowns.get(p, 0.0) <= now)

    @staticmethod
    def mask(proxy_url: str) -> str:
        """Return ip:port only (hide username/password from logs)."""
        return proxy_url.split("@")[-1] if "@" in proxy_url else proxy_url

OG_DESC_RE = re.compile(
    r'property="og:description"\s+content="([^"]+)"|content="([^"]+)"\s+property="og:description"',
    re.IGNORECASE,
)
FOLLOWERS_COUNT_RE = re.compile(r"([\d,]+(?:\.\d+)?)\s*([KkMmBb]?)\s+Followers", re.IGNORECASE)


def parse_compact_count(num_str: str, suffix: str = "") -> int:
    """Convert compact IG follower strings like '199K', '1.2M', '12,345' into ints."""
    val = float(num_str.replace(",", ""))
    s = (suffix or "").lower()
    if s == "k":
        val *= 1_000
    elif s == "m":
        val *= 1_000_000
    elif s == "b":
        val *= 1_000_000_000
    return int(round(val))


def fetch_unauth_follower_count(
    username: str,
    timeout: int = 10,
    proxy_url: str | None = None,
) -> tuple[int | None, str]:
    """Fetch approximate follower count via unauthenticated Chrome HTML (0 burner IG requests).

    Returns (follower_count_or_None, status) where status is one of:
    'ok', 'not_found', 'rate_limited', 'login_wall', 'parse_error', 'network_error'.
    """
    from curl_cffi import requests as cffi_requests

    clean_user = db.normalize_username(username)
    headers = {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
    try:
        resp = cffi_requests.get(
            f"https://www.instagram.com/{clean_user}/",
            headers=headers,
            impersonate="chrome",
            timeout=timeout,
            allow_redirects=True,
            proxies=proxies,
        )
    except Exception as exc:
        logger.debug("Unauth network error for @%s: %s", clean_user, exc)
        return None, "network_error"

    if resp.status_code == 429:
        return None, "rate_limited"
    if resp.status_code == 404:
        return None, "not_found"
    if "/accounts/login" in str(resp.url):
        return None, "login_wall"
    if resp.status_code >= 400:
        return None, "network_error"

    html_text = resp.text or ""
    og_match = OG_DESC_RE.search(html_text)
    if not og_match:
        return None, "parse_error"
    og_desc = og_match.group(1) or og_match.group(2) or ""
    cnt_match = FOLLOWERS_COUNT_RE.search(og_desc)
    if not cnt_match:
        return None, "parse_error"

    return parse_compact_count(cnt_match.group(1), cnt_match.group(2)), "ok"


def filter_followings_unauth(
    usernames: list[str],
    source_seed: str,
    min_followers: int = MIN_FOLLOWERS,
    max_followers: int = MAX_FOLLOWERS,
    max_checks: int = UNAUTH_MAX_CHECKS_PER_CREATOR,
) -> dict[str, int]:
    """Check unseen followings via unauth HTML and queue ONLY accounts in [min_followers, max_followers]."""
    unseen = db.get_unseen_usernames(usernames)
    if max_checks and max_checks > 0:
        unseen = unseen[:max_checks]

    result = {
        "candidates": len(usernames),
        "unseen_checked": 0,
        "queued": 0,
        "skipped_out_of_range": 0,
        "skipped_errors": 0,
        "stopped_early": 0,
    }
    if not unseen:
        return result

    pool = RotatingProxyPool(UNAUTH_PROXIES_FILE)
    if len(pool) > 0:
        logger.info(
            "Unauth pre-filter: checking %d unseen public followings of @%s via %d rotating proxies (range %d–%d)...",
            len(unseen),
            source_seed,
            len(pool),
            min_followers,
            max_followers,
        )
    else:
        logger.info(
            "Unauth pre-filter: checking %d unseen public followings of @%s direct (no proxies loaded, range %d–%d)...",
            len(unseen),
            source_seed,
            min_followers,
            max_followers,
        )

    consecutive_blocks = 0
    using_direct_fallback = False
    next_pause_at = random.randint(UNAUTH_PAUSE_EVERY_MIN, UNAUTH_PAUSE_EVERY_MAX)
    for idx, uname in enumerate(unseen):
        approx_followers: int | None = None
        status = "network_error"

        if len(pool) > 0 and pool.healthy_count() > 0:
            # Try up to 3 different healthy proxies before falling back
            for _attempt in range(min(3, len(pool))):
                proxy = pool.next_proxy()
                if not proxy:
                    status = "rate_limited"
                    break
                approx_followers, status = fetch_unauth_follower_count(uname, proxy_url=proxy)
                if status in ("ok", "not_found"):
                    break
                if status in ("rate_limited", "login_wall", "network_error"):
                    pool.mark_cooldown(proxy)
                    logger.warning(
                        "Proxy %s hit %s on @%s -> cooling down 15m (%d healthy left)",
                        pool.mask(proxy),
                        status,
                        uname,
                        pool.healthy_count(),
                    )
                    if pool.healthy_count() == 0:
                        break
            # If the last healthy proxy just died, immediately retry this username on direct IP
            if status in ("rate_limited", "login_wall", "network_error") and pool.healthy_count() == 0:
                if not using_direct_fallback:
                    logger.warning("All proxies cooling down -> falling back to your direct IP.")
                    using_direct_fallback = True
                approx_followers, status = fetch_unauth_follower_count(uname)
        else:
            if len(pool) > 0 and not using_direct_fallback:
                logger.warning("All proxies cooling down -> falling back to your direct IP.")
                using_direct_fallback = True
            approx_followers, status = fetch_unauth_follower_count(uname)

        result["unseen_checked"] += 1

        if status == "ok" and approx_followers is not None:
            consecutive_blocks = 0
            in_range = min_followers <= approx_followers <= max_followers
            db.mark_username_seen(uname, approx_followers, in_range)
            if in_range:
                added = db.insert_seed_usernames([uname], source_seed=source_seed)
                result["queued"] += added
                logger.info(
                    "  [MATCH] @%s (~%s followers) -> queued!",
                    uname,
                    f"{approx_followers:,}",
                )
            else:
                result["skipped_out_of_range"] += 1
                logger.debug("  [SKIP] @%s (~%s followers) out of range", uname, f"{approx_followers:,}")
        elif status == "not_found":
            consecutive_blocks = 0
            db.mark_username_seen(uname, None, False)
            result["skipped_errors"] += 1
        elif status in ("rate_limited", "login_wall"):
            consecutive_blocks += 1
            result["skipped_errors"] += 1
            source_label = "direct IP" if (len(pool) == 0 or using_direct_fallback) else "proxies"
            logger.warning(
                "Unauth check hit %s on %s for @%s (%d/3).",
                status,
                source_label,
                uname,
                consecutive_blocks,
            )
            if consecutive_blocks >= 3:
                result["stopped_early"] = 1
                logger.warning(
                    "Stopping unauth pre-filter early after 3 %s blocks (already checked %d).",
                    source_label,
                    idx + 1,
                )
                break
            time.sleep(5)
        else:
            result["skipped_errors"] += 1

        if idx < len(unseen) - 1 and UNAUTH_DELAY_MAX > 0:
            checked_so_far = idx + 1
            if checked_so_far >= next_pause_at:
                pause_sec = random.uniform(UNAUTH_PAUSE_SEC_MIN, UNAUTH_PAUSE_SEC_MAX)
                logger.info("Human-like break: pausing %.0fs after %d unauth checks...", pause_sec, checked_so_far)
                time.sleep(pause_sec)
                next_pause_at = checked_so_far + random.randint(UNAUTH_PAUSE_EVERY_MIN, UNAUTH_PAUSE_EVERY_MAX)
            else:
                time.sleep(random.uniform(UNAUTH_DELAY_MIN, max(UNAUTH_DELAY_MIN, UNAUTH_DELAY_MAX)))

    return result


def _get_rate_limit_exceptions() -> tuple[type[BaseException], ...]:
    """Safely load instagrapi circuit-breaker exception classes across versions."""
    from instagrapi import exceptions as ig_exc

    names = ("PleaseWaitFewMinutes", "ChallengeRequired", "RateLimitError", "LoginRequired")
    found: list[type[BaseException]] = []
    for name in names:
        cls = getattr(ig_exc, name, None)
        if isinstance(cls, type) and issubclass(cls, BaseException):
            found.append(cls)
    return tuple(found)


def _is_valid_email(candidate: str) -> bool:
    email_str = candidate.strip().lower().strip(".,;:!?\"'()[]<>")
    if not email_str or "@" not in email_str or len(email_str) > 120:
        return False
    if any(email_str.endswith(ext) for ext in IGNORED_EMAIL_EXTENSIONS):
        return False
    if any(bad in email_str for bad in IGNORED_EMAIL_SUBSTRINGS):
        return False
    return True


def extract_email_from_text(text: str | None) -> str | None:
    """Return the first clean email address found in text."""
    if not text:
        return None
    for match in EMAIL_RE.findall(text):
        cleaned = match.strip().strip(".,;:!?\"'()[]<>")
        if _is_valid_email(cleaned):
            return cleaned.lower()
    return None


def extract_email_from_external_url(url: str | None, timeout: int = 8) -> str | None:
    """Fetch an external URL (Linktree / Beacons / site) via curl_cffi and scan for email."""
    if not url:
        return None
    clean_url = url.strip()
    if not clean_url.startswith(("http://", "https://")):
        clean_url = f"https://{clean_url}"

    try:
        from curl_cffi import requests as cffi_requests

        resp = cffi_requests.get(
            clean_url,
            timeout=timeout,
            impersonate="chrome",
            allow_redirects=True,
        )
        if resp.status_code >= 400:
            logger.debug("External URL %s returned status %s", clean_url, resp.status_code)
            return None
        html = resp.text or ""
        # Prioritize mailto: links before generic regex hits
        mailto_hits = re.findall(r"mailto:([a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,15})", html, re.I)
        for hit in mailto_hits:
            if _is_valid_email(hit):
                return hit.lower()
        return extract_email_from_text(html)
    except Exception as exc:
        logger.debug("Failed off-platform email fetch for %s: %s", clean_url, exc)
        return None


def find_creator_email(public_email: str | None, biography: str | None, external_url: str | None) -> str | None:
    """Email waterfall: public_email -> bio regex -> external_url curl_cffi fallback."""
    if public_email and _is_valid_email(public_email):
        return public_email.strip().lower()

    bio_email = extract_email_from_text(biography)
    if bio_email:
        return bio_email

    if external_url:
        return extract_email_from_external_url(external_url, timeout=8)

    return None


def _session_path(session_file: str) -> Path:
    path = Path(session_file)
    if not path.is_absolute():
        path = db.SESSIONS_DIR / path
    return path


def _build_client(account: dict[str, Any]):
    """Initialize an instagrapi Client from a saved session file with safe delays."""
    from instagrapi import Client

    cl = Client()
    cl.delay_range = [DELAY_MIN, DELAY_MAX]

    proxy_url = account.get("proxy_url")
    if proxy_url:
        cl.set_proxy(proxy_url)

    sess_path = _session_path(account["session_file"])
    if not sess_path.exists():
        raise FileNotFoundError(
            f"Session file not found for @{account['account_id']}: {sess_path}. "
            "Set IG_SESSION_ID in .env and re-run python scraper.py."
        )

    cl.load_settings(str(sess_path))
    return cl, sess_path


def _extract_following_usernames(following_map: Any) -> tuple[list[str], int]:
    """Pull public usernames from cl.user_following() dict, returning (usernames, skipped_private)."""
    if not isinstance(following_map, dict):
        return [], 0
    usernames: list[str] = []
    skipped_private = 0
    for user in following_map.values():
        if getattr(user, "is_private", False):
            skipped_private += 1
            continue
        uname = getattr(user, "username", None)
        if uname:
            usernames.append(str(uname))
    return usernames, skipped_private


def _read_env_sessions() -> list[tuple[str, str | None, str | None]]:
    """Read (sessionid, optional_username, optional_proxy) entries from .env."""
    load_dotenv(BASE_DIR / ".env", override=False)
    proxy_url = os.getenv("IG_PROXY_URL", "").strip() or None
    entries: list[tuple[str, str | None, str | None]] = []
    seen: set[str] = set()

    single = unquote(os.getenv("IG_SESSION_ID", "").strip().strip('"').strip("'"))
    if single:
        seen.add(single)
        label = os.getenv("IG_ACCOUNT_USERNAME", "").strip() or None
        entries.append((single, label, proxy_url))

    multi_raw = os.getenv("IG_SESSION_IDS", "").strip()
    if multi_raw:
        for part in multi_raw.split(","):
            sid = unquote(part.strip().strip('"').strip("'"))
            if sid and sid not in seen:
                seen.add(sid)
                entries.append((sid, None, proxy_url))

    return entries


def _session_file_has_sid(sess_path: Path, target_sid: str) -> bool:
    """Check if an existing saved session JSON already stores the same sessionid."""
    if not sess_path.exists():
        return False
    try:
        data = json.loads(sess_path.read_text(encoding="utf-8"))
        saved_sid = (
            data.get("cookies", {}).get("sessionid")
            or data.get("authorization_data", {}).get("sessionid")
            or ""
        )
        return unquote(str(saved_sid)) == target_sid
    except Exception:
        return False


def sync_accounts_from_env() -> int:
    """Register/refresh burner accounts using sessionid values from .env (no password login)."""
    entries = _read_env_sessions()
    if not entries:
        return 0

    from instagrapi import Client

    db.init_db()
    registered = 0
    existing_accounts = db.get_all_accounts()

    for sessionid, label, proxy_url in entries:
        # Skip hitting Instagram again if this exact sessionid is already saved on disk.
        already_saved = None
        for acct in existing_accounts:
            sess_path = _session_path(acct["session_file"])
            if _session_file_has_sid(sess_path, sessionid):
                already_saved = acct["account_id"]
                break

        if already_saved:
            logger.info("Using cached session for @%s (matches .env IG_SESSION_ID).", already_saved)
            registered += 1
            continue

        cl = Client()
        cl.delay_range = [DELAY_MIN, DELAY_MAX]
        if proxy_url:
            cl.set_proxy(proxy_url)

        logger.info("Authenticating sessionid from .env ...")
        try:
            cl.login_by_sessionid(sessionid)
        except Exception as exc:
            logger.error("Failed to login with IG_SESSION_ID from .env: %s", exc)
            continue

        acct = db.normalize_username(label or cl.username or "")
        if not acct:
            user_match = re.match(r"^(\d+)", sessionid)
            acct = f"ig_{user_match.group(1)}" if user_match else "burner"

        session_filename = f"{acct}.json"
        sess_path = db.SESSIONS_DIR / session_filename
        cl.dump_settings(str(sess_path))
        db.upsert_ig_account(account_id=acct, session_file=session_filename, proxy_url=proxy_url)
        existing_accounts = db.get_all_accounts()
        registered += 1
        logger.info("Saved session to %s and registered @%s in ig_accounts.", sess_path, acct)

    return registered


def _pick_next_account(active_accounts: list[dict[str, Any]], last_account_id: str | None) -> dict[str, Any]:
    """Pick the least-used active account, avoiding the account we just rotated off."""
    if len(active_accounts) > 1 and last_account_id:
        others = [a for a in active_accounts if a["account_id"] != last_account_id]
        if others:
            return others[0]
    return active_accounts[0]


def _verify_queued_phase(
    circuit_breaker_exc: tuple[type[BaseException], ...],
    max_profiles: int | None,
    min_followers: int,
    max_followers: int,
    stats: dict[str, int],
) -> int:
    """Phase 1: Verify existing queued creators for profile info & email ONLY (never fetches new accounts)."""
    processed = 0
    last_account_id: str | None = None

    while max_profiles is None or processed < max_profiles:
        active_accounts = db.get_active_accounts(max_daily_requests=MAX_DAILY_REQUESTS)
        if not active_accounts:
            logger.warning("No active burner accounts available (daily limit or cooldown). Stopping.")
            break

        account = _pick_next_account(active_accounts, last_account_id)
        account_id = account["account_id"]

        try:
            cl, sess_path = _build_client(account)
        except Exception as exc:
            logger.error("Could not load client for @%s: %s", account_id, exc)
            until = db.set_account_cooldown(account_id, hours=COOLDOWN_HOURS)
            logger.warning("Set @%s on cooldown until %s", account_id, until)
            stats["cooldowns"] += 1
            last_account_id = account_id
            continue

        batch_done = 0
        rotated_early = False

        while batch_done < BATCH_SIZE and (max_profiles is None or processed < max_profiles):
            current_active = {a["account_id"]: a for a in db.get_active_accounts(MAX_DAILY_REQUESTS)}
            if account_id not in current_active:
                logger.info("Account @%s hit daily limit or cooldown; rotating.", account_id)
                rotated_early = True
                break

            target = db.pop_next_queued()
            if not target:
                logger.info("Phase 1 complete: all queued accounts have been verified for emails.")
                return processed

            target_username = target["username"]
            is_manual_seed = (target.get("source_seed") or "") == "manual"
            logger.info("[VERIFY | @%s] Checking profile & email: @%s", account_id, target_username)

            try:
                info = cl.user_info_by_username(target_username)
                db.increment_account_requests(account_id, 1)
                cl.dump_settings(str(sess_path))
            except circuit_breaker_exc as exc:
                until = db.set_account_cooldown(account_id, hours=COOLDOWN_HOURS)
                logger.warning(
                    "Circuit breaker triggered on @%s (%s). Cooldown until %s.",
                    account_id,
                    type(exc).__name__,
                    until,
                )
                stats["cooldowns"] += 1
                rotated_early = True
                break
            except Exception as exc:
                logger.warning(
                    "Failed to fetch @%s (%s: %s). Marking scraped with empty fields.",
                    target_username,
                    type(exc).__name__,
                    exc,
                )
                db.update_creator_scraped(target_username, None, None, None, None)
                batch_done += 1
                processed += 1
                continue

            pk = str(getattr(info, "pk", "") or "") or None
            followers = int(getattr(info, "follower_count", 0) or 0)
            public_email = getattr(info, "public_email", None)
            biography = getattr(info, "biography", None)
            full_name = getattr(info, "full_name", None)
            external_url = str(getattr(info, "external_url", "") or "") or None

            in_range = bool(pk and min_followers <= followers <= max_followers)

            if not is_manual_seed and not in_range:
                db.update_creator_scraped(target_username, pk, followers, None, external_url, full_name=full_name)
                db.update_creator_decision(target_username, "rejected")
                stats["rejected"] += 1
                batch_done += 1
                processed += 1
                logger.info("Rejected @%s (out_of_range) | followers=%d", target_username, followers)
                continue

            found_email = find_creator_email(public_email, biography, external_url)
            if found_email:
                stats["emails_found"] += 1

            db.update_creator_scraped(target_username, pk, followers, found_email, external_url, full_name=full_name)
            stats["scraped"] += 1
            batch_done += 1
            processed += 1
            logger.info(
                "Verified @%s | followers=%d | email=%s",
                target_username,
                followers,
                found_email or "-",
            )

        if not rotated_early:
            logger.info("Completed verify batch of %d for @%s; rotating to next account.", batch_done, account_id)
        last_account_id = account_id
        time.sleep(1)

    return processed


def _discover_followings_phase(
    circuit_breaker_exc: tuple[type[BaseException], ...],
    max_expansions: int | None,
    min_followers: int,
    max_followers: int,
    following_limit: int,
    stats: dict[str, int],
) -> int:
    """Phase 2: Fetch followings & unauth-filter in-range creators (accessible anytime)."""
    expanded = 0
    last_account_id: str | None = None

    while max_expansions is None or expanded < max_expansions:
        active_accounts = db.get_active_accounts(max_daily_requests=MAX_DAILY_REQUESTS)
        if not active_accounts:
            logger.warning("No active burner accounts available (daily limit or cooldown). Stopping discovery.")
            break

        account = _pick_next_account(active_accounts, last_account_id)
        account_id = account["account_id"]

        try:
            cl, _sess_path = _build_client(account)
        except Exception as exc:
            logger.error("Could not load client for @%s: %s", account_id, exc)
            until = db.set_account_cooldown(account_id, hours=COOLDOWN_HOURS)
            logger.warning("Set @%s on cooldown until %s", account_id, until)
            stats["cooldowns"] += 1
            last_account_id = account_id
            continue

        batch_done = 0
        rotated_early = False

        while batch_done < BATCH_SIZE and (max_expansions is None or expanded < max_expansions):
            current_active = {a["account_id"]: a for a in db.get_active_accounts(MAX_DAILY_REQUESTS)}
            if account_id not in current_active:
                logger.info("Account @%s hit daily limit or cooldown; rotating.", account_id)
                rotated_early = True
                break

            target = db.get_next_expandable_creator(min_followers=min_followers, max_followers=max_followers)
            if not target:
                logger.info("Phase 2 complete: no more unexpanded in-range creators left.")
                return expanded

            target_username = target["username"]
            pk = str(target["pk"])
            followers = int(target.get("followers") or 0)

            try:
                logger.info(
                    "[DISCOVER | @%s] @%s (%d followers) -> fetching up to %s followings...",
                    account_id,
                    target_username,
                    followers,
                    "all" if following_limit == 0 else following_limit,
                )
                following_map = cl.user_following(pk, amount=following_limit)
                db.increment_account_requests(account_id, 1)
                following_usernames, skipped_private = _extract_following_usernames(following_map)
                logger.info(
                    "[DISCOVER | @%s] @%s -> fetched %d followings (%d public, %d private skipped)",
                    account_id,
                    target_username,
                    len(following_map) if isinstance(following_map, dict) else 0,
                    len(following_usernames),
                    skipped_private,
                )
                prefilter = filter_followings_unauth(
                    following_usernames,
                    source_seed=target_username,
                    min_followers=min_followers,
                    max_followers=max_followers,
                )
                db.mark_creator_expanded(target_username)
                stats["discovered"] += prefilter["queued"]
                stats["expanded"] += 1
                batch_done += 1
                expanded += 1
                logger.info(
                    "[DISCOVER | @%s] Unauth filter done for @%s -> queued=%d | checked=%d | out_of_range=%d | errors=%d",
                    account_id,
                    target_username,
                    prefilter["queued"],
                    prefilter["unseen_checked"],
                    prefilter["skipped_out_of_range"],
                    prefilter["skipped_errors"],
                )
            except circuit_breaker_exc as exc:
                until = db.set_account_cooldown(account_id, hours=COOLDOWN_HOURS)
                logger.warning(
                    "Circuit breaker on user_following for @%s (%s). Cooldown until %s.",
                    account_id,
                    type(exc).__name__,
                    until,
                )
                stats["cooldowns"] += 1
                rotated_early = True
                break
            except Exception as exc:
                logger.warning("user_following failed for @%s: %s (marking expanded to avoid retry loop)", target_username, exc)
                db.mark_creator_expanded(target_username)
                batch_done += 1
                expanded += 1

        if not rotated_early:
            logger.info("Completed discover batch of %d for @%s; rotating to next account.", batch_done, account_id)
        last_account_id = account_id
        time.sleep(1)

    return expanded


def run_bfs_scraper(
    mode: str = "verify",
    max_profiles: int | None = None,
    min_followers: int = MIN_FOLLOWERS,
    max_followers: int = MAX_FOLLOWERS,
    following_limit: int = FOLLOWING_FETCH_LIMIT,
) -> dict[str, int]:
    """Run controlled two-phase scraping:

    - mode='verify'   : Verify existing queued creators for emails ONLY (no new accounts fetched).
    - mode='discover' : Fetch followings & unauth-filter ONLY when queued == 0.
    - mode='auto'     : Verify all queued creators first, THEN run discovery once queued == 0.
    """
    db.init_db()
    sync_accounts_from_env()
    circuit_breaker_exc = _get_rate_limit_exceptions()

    stats = {
        "scraped": 0,
        "rejected": 0,
        "expanded": 0,
        "discovered": 0,
        "emails_found": 0,
        "cooldowns": 0,
    }

    if mode in ("verify", "auto"):
        logger.info("=== PHASE 1: Verify existing queued accounts for emails ===")
        _verify_queued_phase(
            circuit_breaker_exc=circuit_breaker_exc,
            max_profiles=max_profiles,
            min_followers=min_followers,
            max_followers=max_followers,
            stats=stats,
        )

    if mode in ("discover", "auto"):
        remaining = db.get_queued_count()
        if mode == "auto" and remaining > 0:
            logger.info(
                "Auto mode: stopping before Phase 2 because %d queued account(s) still need verification.",
                remaining,
            )
        else:
            logger.info("=== PHASE 2: Discover new 50k–200k accounts from verified followings ===")
            _discover_followings_phase(
                circuit_breaker_exc=circuit_breaker_exc,
                max_expansions=max_profiles if mode == "discover" else 1,
                min_followers=min_followers,
                max_followers=max_followers,
                following_limit=following_limit,
                stats=stats,
            )

    return stats


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Instagram mid-range creator BFS scraper")
    parser.add_argument(
        "--mode",
        choices=("verify", "discover", "auto"),
        default="verify",
        help="verify = check queued emails; discover = fetch new accounts anytime; auto = verify all then discover.",
    )
    parser.add_argument(
        "--max-profiles",
        type=int,
        default=None,
        help="Max profiles to verify (verify/auto) or creators to expand (discover).",
    )
    parser.add_argument(
        "--min-followers",
        type=int,
        default=MIN_FOLLOWERS,
        help=f"Minimum follower count for BFS expansion (default: {MIN_FOLLOWERS}).",
    )
    parser.add_argument(
        "--max-followers",
        type=int,
        default=MAX_FOLLOWERS,
        help=f"Maximum follower count for BFS expansion (default: {MAX_FOLLOWERS}).",
    )
    parser.add_argument(
        "--following-limit",
        type=int,
        default=FOLLOWING_FETCH_LIMIT,
        help=f"Max followings to fetch per in-range creator (0 = unlimited, default: {FOLLOWING_FETCH_LIMIT}).",
    )
    parser.add_argument(
        "--unauth-max-checks",
        type=int,
        default=UNAUTH_MAX_CHECKS_PER_CREATOR,
        help=f"Max unauthenticated follower-count checks per creator (0 = all, default: {UNAUTH_MAX_CHECKS_PER_CREATOR}).",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=BATCH_SIZE,
        help=f"Profiles per burner account before rotating (default: {BATCH_SIZE}).",
    )
    parser.add_argument(
        "--daily-limit",
        type=int,
        default=MAX_DAILY_REQUESTS,
        help=f"Max daily IG requests per burner account (default: {MAX_DAILY_REQUESTS}).",
    )
    parser.add_argument(
        "--delay-min",
        type=int,
        default=DELAY_MIN,
        help=f"Min delay in seconds between IG requests (default: {DELAY_MIN}).",
    )
    parser.add_argument(
        "--delay-max",
        type=int,
        default=DELAY_MAX,
        help=f"Max delay in seconds between IG requests (default: {DELAY_MAX}).",
    )
    parser.add_argument(
        "--unauth-delay-min",
        type=float,
        default=UNAUTH_DELAY_MIN,
        help=f"Min delay in seconds between unauth HTML checks (default: {UNAUTH_DELAY_MIN}).",
    )
    parser.add_argument(
        "--unauth-delay-max",
        type=float,
        default=UNAUTH_DELAY_MAX,
        help=f"Max delay in seconds between unauth HTML checks (default: {UNAUTH_DELAY_MAX}).",
    )
    return parser.parse_args()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    args = parse_args()

    global UNAUTH_MAX_CHECKS_PER_CREATOR, BATCH_SIZE, MAX_DAILY_REQUESTS
    global DELAY_MIN, DELAY_MAX, UNAUTH_DELAY_MIN, UNAUTH_DELAY_MAX
    UNAUTH_MAX_CHECKS_PER_CREATOR = max(0, args.unauth_max_checks)
    BATCH_SIZE = max(1, args.batch_size)
    MAX_DAILY_REQUESTS = max(1, args.daily_limit)
    DELAY_MIN = max(1, args.delay_min)
    DELAY_MAX = max(DELAY_MIN, args.delay_max)
    UNAUTH_DELAY_MIN = max(0.0, args.unauth_delay_min)
    UNAUTH_DELAY_MAX = max(UNAUTH_DELAY_MIN, args.unauth_delay_max)

    logger.info(
        "Starting scraper | mode=%s | max_profiles=%s | range=%d-%d | following_limit=%d | "
        "unauth_max=%d | batch=%d | daily_cap=%d | delay=%d-%ds | unauth_delay=%.1f-%.1fs",
        args.mode,
        args.max_profiles if args.max_profiles is not None else "unlimited",
        args.min_followers,
        args.max_followers,
        args.following_limit,
        UNAUTH_MAX_CHECKS_PER_CREATOR,
        BATCH_SIZE,
        MAX_DAILY_REQUESTS,
        DELAY_MIN,
        DELAY_MAX,
        UNAUTH_DELAY_MIN,
        UNAUTH_DELAY_MAX,
    )

    summary = run_bfs_scraper(
        mode=args.mode,
        max_profiles=args.max_profiles,
        min_followers=args.min_followers,
        max_followers=args.max_followers,
        following_limit=args.following_limit,
    )
    logger.info("Run finished: %s", summary)


if __name__ == "__main__":
    main()

