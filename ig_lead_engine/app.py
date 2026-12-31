"""FastAPI backend and review dashboard server for ig_lead_engine."""

from __future__ import annotations

import csv
import io
import logging
import os
import re
import subprocess
import sys
import threading
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

import db
import email_sender
import inbox_tracker

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
load_dotenv(BASE_DIR / ".env")

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    try:
        yield
    finally:
        scraper_manager.stop_if_running()


app = FastAPI(title="IG Lead Engine", version="1.0.0", lifespan=lifespan)


class ScraperStartRequest(BaseModel):
    mode: Literal["verify", "discover", "auto"] = "verify"
    max_profiles: int | None = Field(default=None, ge=1, le=5000)
    min_followers: int = Field(default=50000, ge=0, le=50_000_000)
    max_followers: int = Field(default=200000, ge=1, le=500_000_000)
    following_limit: int = Field(default=1000, ge=0, le=10000)
    unauth_max_checks: int = Field(default=150, ge=0, le=10000)
    batch_size: int = Field(default=25, ge=1, le=200)
    daily_limit: int = Field(default=200, ge=1, le=1000)
    delay_min: int = Field(default=15, ge=1, le=300)
    delay_max: int = Field(default=40, ge=1, le=600)
    unauth_delay_min: float = Field(default=4.0, ge=0.0, le=60.0)
    unauth_delay_max: float = Field(default=10.0, ge=0.0, le=120.0)


def _scraper_defaults() -> dict[str, Any]:
    load_dotenv(BASE_DIR / ".env", override=False)
    return {
        "mode": "verify",
        "max_profiles": None,
        "min_followers": int(os.getenv("MIN_FOLLOWERS", "50000")),
        "max_followers": int(os.getenv("MAX_FOLLOWERS", "200000")),
        "following_limit": int(os.getenv("FOLLOWING_FETCH_LIMIT", "1000")),
        "unauth_max_checks": int(os.getenv("UNAUTH_MAX_CHECKS_PER_CREATOR", "150")),
        "batch_size": int(os.getenv("BATCH_SIZE", "25")),
        "daily_limit": int(os.getenv("MAX_DAILY_REQUESTS", "200")),
        "delay_min": int(os.getenv("DELAY_MIN", "15")),
        "delay_max": int(os.getenv("DELAY_MAX", "40")),
        "unauth_delay_min": float(os.getenv("UNAUTH_DELAY_MIN", "4.0")),
        "unauth_delay_max": float(os.getenv("UNAUTH_DELAY_MAX", "10.0")),
    }


def _count_loaded_proxies() -> int:
    proxies_file = os.getenv("UNAUTH_PROXIES_FILE", "proxies.txt").strip() or "proxies.txt"
    path = Path(proxies_file)
    if not path.is_absolute():
        path = BASE_DIR / path
    if not path.exists():
        return 0
    return sum(
        1 for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    )


class ScraperManager:
    """Runs scraper.py as a managed background subprocess with live log buffering."""

    def __init__(self, max_log_lines: int = 400):
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._logs: deque[str] = deque(maxlen=max_log_lines)
        self._total_lines = 0
        self._started_at: str | None = None
        self._ended_at: str | None = None
        self._exit_code: int | None = None
        self._params: dict[str, Any] = {}
        self._was_stopped = False

    def _is_running_unlocked(self) -> bool:
        if self._proc is None:
            return False
        rc = self._proc.poll()
        if rc is not None:
            if self._ended_at is None:
                self._ended_at = db.utc_now_iso()
            self._exit_code = rc
            self._proc = None
            return False
        return True

    def _reader_loop(self, proc: subprocess.Popen[str]) -> None:
        try:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                line = raw_line.rstrip("\r\n")
                with self._lock:
                    self._logs.append(line)
                    self._total_lines += 1
        except Exception as exc:
            with self._lock:
                self._logs.append(f"[dashboard] log reader error: {exc}")
                self._total_lines += 1
        finally:
            rc = proc.wait()
            with self._lock:
                self._exit_code = rc
                if self._ended_at is None:
                    self._ended_at = db.utc_now_iso()
                if self._proc is proc:
                    self._proc = None
                msg = "[dashboard] Scraper stopped by user." if self._was_stopped else f"[dashboard] Scraper exited (code {rc})."
                self._logs.append(msg)
                self._total_lines += 1

    def start(self, params: ScraperStartRequest) -> dict[str, Any]:
        if params.min_followers > params.max_followers:
            raise ValueError("min_followers cannot be greater than max_followers.")
        if params.delay_min > params.delay_max:
            raise ValueError("delay_min cannot be greater than delay_max.")
        if params.unauth_delay_min > params.unauth_delay_max:
            raise ValueError("unauth_delay_min cannot be greater than unauth_delay_max.")

        with self._lock:
            if self._is_running_unlocked():
                raise RuntimeError("Scraper is already running.")

            cmd = [
                sys.executable,
                "-u",
                str(BASE_DIR / "scraper.py"),
                "--mode", params.mode,
                "--min-followers", str(params.min_followers),
                "--max-followers", str(params.max_followers),
                "--following-limit", str(params.following_limit),
                "--unauth-max-checks", str(params.unauth_max_checks),
                "--batch-size", str(params.batch_size),
                "--daily-limit", str(params.daily_limit),
                "--delay-min", str(params.delay_min),
                "--delay-max", str(params.delay_max),
                "--unauth-delay-min", str(params.unauth_delay_min),
                "--unauth-delay-max", str(params.unauth_delay_max),
            ]
            if params.max_profiles is not None:
                cmd.extend(["--max-profiles", str(params.max_profiles)])

            env = os.environ.copy()
            env["PYTHONUNBUFFERED"] = "1"

            self._was_stopped = False
            self._ended_at = None
            self._exit_code = None
            self._started_at = db.utc_now_iso()
            self._params = params.model_dump()
            self._logs.append(f"[dashboard] Starting: {' '.join(cmd[2:])}")
            self._total_lines += 1

            proc = subprocess.Popen(
                cmd,
                cwd=str(BASE_DIR),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env=env,
            )
            self._proc = proc
            t = threading.Thread(target=self._reader_loop, args=(proc,), daemon=True)
            t.start()

        return self.status()

    def stop(self) -> dict[str, Any]:
        with self._lock:
            proc = self._proc
            if not self._is_running_unlocked() or proc is None:
                raise RuntimeError("Scraper is not currently running.")
            self._was_stopped = True
            self._logs.append("[dashboard] Sending stop signal...")
            self._total_lines += 1

        try:
            proc.terminate()
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)

        with self._lock:
            self._exit_code = proc.returncode
            self._ended_at = db.utc_now_iso()
            if self._proc is proc:
                self._proc = None

        return self.status()

    def stop_if_running(self) -> None:
        try:
            self.stop()
        except RuntimeError:
            pass

    def clear_logs(self) -> dict[str, Any]:
        with self._lock:
            self._logs.clear()
            self._total_lines = 0
        return self.status()

    def status(self) -> dict[str, Any]:
        defaults = _scraper_defaults()
        with self._lock:
            running = self._is_running_unlocked()
            pid = self._proc.pid if running and self._proc else None
            queued = db.get_queued_count()
            expandable = db.get_expandable_count(
                min_followers=defaults["min_followers"],
                max_followers=defaults["max_followers"],
            )
            return {
                "running": running,
                "pid": pid,
                "started_at": self._started_at,
                "ended_at": self._ended_at,
                "exit_code": self._exit_code,
                "was_stopped": self._was_stopped,
                "params": self._params,
                "defaults": defaults,
                "queued_count": queued,
                "expandable_count": expandable,
                "can_discover": expandable > 0,
                "proxies_count": _count_loaded_proxies(),
                "logs": list(self._logs),
                "total_log_lines": self._total_lines,
            }


scraper_manager = ScraperManager()


class SeedRequest(BaseModel):
    usernames: list[str] | str = Field(
        ..., description="List of usernames, or newline/comma-separated text."
    )


class DecisionRequest(BaseModel):
    decision: Literal["accepted", "rejected"]


class MarkEmailedRequest(BaseModel):
    usernames: list[str] | None = None


class EmailTemplateRequest(BaseModel):
    subject: str
    body: str


class EmailPreviewRequest(BaseModel):
    subject: str | None = None
    body: str | None = None
    name: str | None = None
    follower_count: int | str | None = None


class SendEmailsRequest(BaseModel):
    usernames: list[str] | None = None
    limit: int | None = Field(default=None, ge=1, le=500)


class SendTestEmailRequest(BaseModel):
    to_email: str
    subject: str | None = None
    body: str | None = None
    name: str | None = None
    follower_count: int | str | None = None


def _parse_seed_input(raw: list[str] | str) -> list[str]:
    if isinstance(raw, str):
        tokens = re.split(r"[\s,;]+", raw)
    else:
        tokens = []
        for item in raw:
            tokens.extend(re.split(r"[\s,;]+", str(item)))
    return [db.normalize_username(t) for t in tokens if db.normalize_username(t)]


@app.get("/")
def serve_dashboard():
    index_path = STATIC_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="Dashboard index.html not found.")
    return FileResponse(str(index_path))


@app.get("/api/stats")
def api_stats():
    stats = db.get_stats()
    stats["email_quota"] = email_sender.get_daily_quota()
    return stats


@app.post("/api/seeds")
def api_add_seeds(payload: SeedRequest):
    usernames = _parse_seed_input(payload.usernames)
    if not usernames:
        raise HTTPException(status_code=400, detail="No valid usernames provided.")
    added = db.insert_seed_usernames(usernames, source_seed="manual")
    return {
        "submitted": len(usernames),
        "added": added,
        "skipped_duplicates": max(0, len(set(usernames)) - added),
    }


@app.get("/api/leads")
def api_list_leads(
    status: str | None = Query(default=None),
    has_email: bool = Query(default=False),
    limit: int = Query(default=500, ge=1, le=5000),
):
    if status and status not in db.VALID_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid status '{status}'. Must be one of: {', '.join(db.VALID_STATUSES)}",
        )
    leads = db.list_leads(status=status, has_email=has_email, limit=limit)
    return {"leads": leads, "count": len(leads)}


@app.post("/api/leads/{username}/decision")
def api_lead_decision(username: str, payload: DecisionRequest):
    updated = db.update_creator_decision(username, payload.decision)
    if not updated:
        raise HTTPException(status_code=404, detail=f"Creator '{username}' not found.")
    return {"username": db.normalize_username(username), "status": payload.decision}


@app.post("/api/leads/mark-emailed")
def api_mark_emailed(payload: MarkEmailedRequest | None = None):
    usernames = payload.usernames if payload else None
    updated = db.mark_creators_emailed(usernames)
    return {"updated": updated}


@app.get("/api/export/csv")
def api_export_csv():
    rows = db.get_exportable_leads()
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["username", "email", "followers", "instagram_url"])
    for row in rows:
        username = row["username"]
        writer.writerow(
            [
                username,
                row["email"],
                row["followers"] if row["followers"] is not None else "",
                f"https://instagram.com/{username}",
            ]
        )
    buffer.seek(0)
    return StreamingResponse(
        iter([buffer.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="ig_ready_emails.csv"'},
    )


@app.post("/api/sync-inbox")
def api_sync_inbox():
    try:
        result = inbox_tracker.sync_inbox()
        return result
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        logger.exception("Inbox sync failed")
        raise HTTPException(status_code=500, detail=f"IMAP sync error: {exc}")


# ---------------------------------------------------------------------------
# Email template & direct outreach sending
# ---------------------------------------------------------------------------

@app.get("/api/email-template")
def api_get_email_template():
    tpl = email_sender.get_template()
    smtp = email_sender.get_smtp_config()
    quota = email_sender.get_daily_quota()
    return {
        "subject": tpl["subject"],
        "body": tpl["body"],
        "default_subject": email_sender.DEFAULT_SUBJECT,
        "default_body": email_sender.DEFAULT_BODY,
        "smtp_configured": smtp["configured"],
        "smtp_host": smtp["host"],
        "smtp_port": smtp["port"],
        "smtp_from": smtp["from_email"] if smtp["configured"] else "",
        "smtp_from_name": smtp["from_name"],
        **quota,
    }


@app.post("/api/email-template")
def api_save_email_template(payload: EmailTemplateRequest):
    try:
        saved = email_sender.save_template(payload.subject, payload.body)
        return {"saved": True, **saved}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/email-template/reset")
def api_reset_email_template():
    saved = email_sender.reset_template()
    return {"reset": True, **saved}


@app.post("/api/email-template/preview")
def api_preview_email_template(payload: EmailPreviewRequest | None = None):
    tpl = email_sender.get_template()
    subject_tpl = (payload.subject if payload and payload.subject is not None else tpl["subject"])
    body_tpl = (payload.body if payload and payload.body is not None else tpl["body"])

    sample_name = payload.name if payload and payload.name else None
    sample_followers = payload.follower_count if payload and payload.follower_count is not None else None

    if not sample_name or sample_followers is None:
        ready = db.get_exportable_leads()
        if ready:
            sample = ready[0]
            sample_name = sample_name or email_sender.creator_display_name(sample)
            if sample_followers is None:
                sample_followers = sample.get("followers") or 199129
        else:
            sample_name = sample_name or "Ankita Bali"
            if sample_followers is None:
                sample_followers = 199129

    rendered = email_sender.render_email(subject_tpl, body_tpl, sample_name, sample_followers)
    return {
        **rendered,
        "sample_name": sample_name,
        "sample_followers": sample_followers,
    }


@app.post("/api/send-test-email")
def api_send_test_email(payload: SendTestEmailRequest):
    to_email = payload.to_email.strip()
    if not to_email or "@" not in to_email:
        raise HTTPException(status_code=400, detail="Please enter a valid recipient email address.")
    try:
        ready = db.get_exportable_leads()
        sample_name = payload.name or (email_sender.creator_display_name(ready[0]) if ready else "Ankita Bali")
        sample_followers = (
            payload.follower_count
            if payload.follower_count is not None
            else (ready[0].get("followers") if ready else 199129)
        )
        return email_sender.send_test_email(
            to_email=to_email,
            subject_tpl=payload.subject,
            body_tpl=payload.body,
            sample_name=sample_name,
            sample_followers=int(sample_followers) if str(sample_followers).isdigit() else 199129,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        logger.exception("Test email failed")
        raise HTTPException(status_code=500, detail=f"SMTP error: {exc}")


@app.post("/api/send-emails")
def api_send_emails(payload: SendEmailsRequest | None = None):
    usernames = payload.usernames if payload else None
    limit = payload.limit if payload else None
    try:
        return email_sender.send_outreach_emails(usernames=usernames, limit=limit)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        logger.exception("Outreach batch send failed")
        raise HTTPException(status_code=500, detail=f"SMTP error: {exc}")


# ---------------------------------------------------------------------------
# Scraper control & live monitoring
# ---------------------------------------------------------------------------

@app.get("/api/scraper/status")
def api_scraper_status():
    return scraper_manager.status()


@app.post("/api/scraper/start")
def api_scraper_start(payload: ScraperStartRequest):
    try:
        return scraper_manager.start(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except Exception as exc:
        logger.exception("Failed to start scraper")
        raise HTTPException(status_code=500, detail=f"Start error: {exc}")


@app.post("/api/scraper/stop")
def api_scraper_stop():
    try:
        return scraper_manager.stop()
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/scraper/switch")
def api_scraper_switch(payload: ScraperStartRequest):
    """Stop any currently running mode cleanly and immediately start the requested mode."""
    try:
        scraper_manager.stop_if_running()
        return scraper_manager.start(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        logger.exception("Failed to switch scraper mode")
        raise HTTPException(status_code=500, detail=f"Switch error: {exc}")


@app.post("/api/scraper/clear-logs")
def api_scraper_clear_logs():
    return scraper_manager.clear_logs()

