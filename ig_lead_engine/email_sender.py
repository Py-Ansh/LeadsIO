"""SMTP outreach sender & polished inline-CSS HTML email renderer for ig_lead_engine.

Uses only the Python standard library (smtplib + email.mime).
Note: Email clients (Gmail, Outlook, Apple Mail) strip <script> tags and Tailwind CDN,
so the HTML email uses clean, modern, inline CSS with a plain-text fallback.
"""

from __future__ import annotations

import html
import logging
import os
import re
import smtplib
import ssl
import time
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

import db

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

TEMPLATE_SUBJECT_KEY = "email_template_subject"
TEMPLATE_BODY_KEY = "email_template_body"

DEFAULT_SUBJECT = "Your own SaaS product ($0 investment, 70/30 split)"

DEFAULT_BODY = """Hi {NAME},

With {FOLLOWER_COUNT} followers, you are sitting on a recurring software business—most creators just never build one because developers cost **$15k+ upfront** and are a headache to manage.

Here is the offer: my team builds, deploys, updates, and scales a custom SaaS product for your niche with ==$0 investment from you==. We cover hosting, APIs, and every other cost.

All you do is advertise it on your account, put the link in your bio, and take **70% of the net profit** from every subscriber. We take 30% and handle all support and engineering.

The math on a $25/month subscription:
- Subscription price: **$25/user**
- Hosting & reinvestments: **$7/user** (deducted from revenue)
- Net profit: **$18/user**
- Your 70% cut: ==$12.60/month per subscriber== (we take $5.40)

**We don't profit until you profit.**

Converting just **400 people** out of your {FOLLOWER_COUNT} audience puts ==$5,040/month in recurring profit== in your pocket—with zero financial risk and zero tech headaches.

Because we carry 100% of the upfront cost and engineering, we only take on **2–3 creator partners at a time**. If you want to lock in a spot, **reply to this email**—we will connect, finalize the right SaaS idea for your niche, and start building.

Best,
Ansh"""

BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
HIGHLIGHT_RE = re.compile(r"==(.+?)==")
PLACEHOLDER_NAME_RE = re.compile(r"\{NAME\}", re.IGNORECASE)
PLACEHOLDER_FOLLOWER_RE = re.compile(r"\{FOLLOWER_COUNT\}", re.IGNORECASE)


def get_template(db_path: Path | str = db.DEFAULT_DB_PATH) -> dict[str, str]:
    """Load the saved email template from SQLite (falling back to defaults)."""
    subject = db.get_setting(TEMPLATE_SUBJECT_KEY, DEFAULT_SUBJECT, db_path=db_path)
    body = db.get_setting(TEMPLATE_BODY_KEY, DEFAULT_BODY, db_path=db_path)
    return {
        "subject": subject if subject is not None else DEFAULT_SUBJECT,
        "body": body if body is not None else DEFAULT_BODY,
    }


def save_template(subject: str, body: str, db_path: Path | str = db.DEFAULT_DB_PATH) -> dict[str, str]:
    """Persist subject and body template in SQLite."""
    clean_subject = subject.strip()
    clean_body = body.strip()
    if not clean_subject:
        raise ValueError("Email subject cannot be empty.")
    if not clean_body:
        raise ValueError("Email body cannot be empty.")
    db.set_setting(TEMPLATE_SUBJECT_KEY, clean_subject, db_path=db_path)
    db.set_setting(TEMPLATE_BODY_KEY, clean_body, db_path=db_path)
    return {"subject": clean_subject, "body": clean_body}


def reset_template(db_path: Path | str = db.DEFAULT_DB_PATH) -> dict[str, str]:
    """Reset the stored template back to the default offer email."""
    return save_template(DEFAULT_SUBJECT, DEFAULT_BODY, db_path=db_path)


def _format_inline_html(text: str) -> str:
    """Escape HTML, then render **bold** and ==highlight== markers safely."""
    safe = html.escape(text)
    safe = HIGHLIGHT_RE.sub(
        r'<span style="background-color:#dcfce7;color:#14532d;font-weight:700;padding:1px 6px;border-radius:5px;white-space:nowrap;">\1</span>',
        safe,
    )
    safe = BOLD_RE.sub(
        r'<strong style="color:#0f172a;font-weight:700;">\1</strong>',
        safe,
    )
    return safe


def _strip_markup(text: str) -> str:
    """Convert **bold** and ==highlight== markers into clean plain text."""
    plain = BOLD_RE.sub(r"\1", text)
    plain = HIGHLIGHT_RE.sub(r"\1", plain)
    return plain


def _substitute_placeholders(text: str, name: str, follower_count: int | str | None) -> str:
    """Replace {NAME} and {FOLLOWER_COUNT} with real creator values."""
    if isinstance(follower_count, (int, float)):
        formatted_followers = f"{int(follower_count):,}"
    elif follower_count and str(follower_count).strip().isdigit():
        formatted_followers = f"{int(str(follower_count).strip()):,}"
    elif follower_count:
        formatted_followers = str(follower_count).strip()
    else:
        formatted_followers = "growing"

    result = PLACEHOLDER_NAME_RE.sub(name.strip() or "there", text)
    result = PLACEHOLDER_FOLLOWER_RE.sub(formatted_followers, result)
    return result


def render_email(
    subject_tpl: str,
    body_tpl: str,
    name: str,
    follower_count: int | str | None,
) -> dict[str, str]:
    """Render subject, plain-text body, and styled inline-CSS HTML email."""
    subject = _strip_markup(_substitute_placeholders(subject_tpl, name, follower_count)).strip()
    filled_body = _substitute_placeholders(body_tpl, name, follower_count).strip()
    plain_text = _strip_markup(filled_body)

    # Convert paragraphs & bullet lists into clean styled HTML blocks
    blocks = re.split(r"\n\s*\n", filled_body)
    html_blocks: list[str] = []

    for idx, block in enumerate(blocks):
        lines = [line.rstrip() for line in block.splitlines() if line.strip()]
        if not lines:
            continue

        # Detect a heading line followed by "- bullet" items (e.g. "The math on a $25/month subscription:")
        bullet_start = next((i for i, l in enumerate(lines) if re.match(r"^\s*[-*•]\s+", l)), None)
        if bullet_start is not None:
            heading_lines = lines[:bullet_start]
            bullet_lines = [re.sub(r"^\s*[-*•]\s+", "", l) for l in lines[bullet_start:]]

            heading_html = ""
            if heading_lines:
                heading_text = "<br />".join(_format_inline_html(l) for l in heading_lines)
                heading_html = (
                    f'<div style="font-size:14px;font-weight:700;color:#312e81;'
                    f'text-transform:uppercase;letter-spacing:0.04em;margin-bottom:10px;">'
                    f"{heading_text}</div>"
                )

            items_html = "".join(
                f'<tr>'
                f'<td style="padding:5px 0;font-size:15px;line-height:1.55;color:#1e293b;border-bottom:1px solid #e0e7ff;">'
                f'<span style="color:#4f46e5;font-weight:700;margin-right:8px;">&#8226;</span>'
                f"{_format_inline_html(item)}"
                f"</td></tr>"
                for item in bullet_lines
            )
            html_blocks.append(
                f'<div style="background-color:#eef2ff;border:1px solid #c7d2fe;border-left:4px solid #4f46e5;'
                f'border-radius:10px;padding:16px 18px;margin:20px 0;">'
                f"{heading_html}"
                f'<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%">{items_html}</table>'
                f"</div>"
            )
            continue

        joined = "<br />".join(_format_inline_html(l) for l in lines)
        plain_block = _strip_markup(block).strip()

        # Emphasize short standalone punchline lines like "We don't profit until you profit."
        if len(lines) == 1 and len(plain_block) <= 55 and "**" in lines[0] and idx > 0 and idx < len(blocks) - 1:
            html_blocks.append(
                f'<div style="background-color:#f0fdf4;border:1px solid #bbf7d0;border-radius:8px;'
                f'padding:12px 16px;margin:18px 0;text-align:center;font-size:16px;color:#14532d;">'
                f"{joined}</div>"
            )
        elif idx == 0 and plain_block.lower().startswith("hi "):
            html_blocks.append(
                f'<p style="margin:0 0 16px 0;font-size:17px;line-height:1.5;color:#0f172a;font-weight:600;">{joined}</p>'
            )
        elif idx == len(blocks) - 1 and (plain_block.lower().startswith("best") or plain_block.lower().startswith("cheers")):
            html_blocks.append(
                f'<p style="margin:24px 0 0 0;font-size:15px;line-height:1.6;color:#334155;">{joined}</p>'
            )
        else:
            html_blocks.append(
                f'<p style="margin:0 0 16px 0;font-size:15px;line-height:1.68;color:#334155;">{joined}</p>'
            )

    body_inner = "\n".join(html_blocks)
    safe_subject = html.escape(subject)

    html_doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{safe_subject}</title>
</head>
<body style="margin:0;padding:0;background-color:#f1f5f9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;">
  <table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" style="background-color:#f1f5f9;padding:28px 14px;">
    <tr>
      <td align="center">
        <table role="presentation" cellpadding="0" cellspacing="0" border="0" width="600" style="max-width:600px;width:100%;background-color:#ffffff;border-radius:14px;overflow:hidden;border:1px solid #e2e8f0;box-shadow:0 4px 14px rgba(15,23,42,0.06);">
          <!-- Accent Header Bar -->
          <tr>
            <td style="background:linear-gradient(135deg,#0f172a 0%,#312e81 100%);background-color:#1e1b4b;padding:20px 28px;">
              <table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%">
                <tr>
                  <td>
                    <span style="display:inline-block;background-color:#4f46e5;color:#ffffff;font-size:11px;font-weight:700;letter-spacing:0.08em;text-transform:uppercase;padding:4px 10px;border-radius:999px;">Creator Partnership</span>
                  </td>
                  <td align="right">
                    <span style="font-size:12px;font-weight:600;color:#c7d2fe;">$0 Upfront &middot; 70/30 Split</span>
                  </td>
                </tr>
              </table>
            </td>
          </tr>
          <!-- Email Content -->
          <tr>
            <td style="padding:28px 30px 24px 30px;">
              {body_inner}
              <!-- Soft Reply CTA -->
              <table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" style="margin-top:22px;border-top:1px solid #e2e8f0;">
                <tr>
                  <td style="padding-top:16px;font-size:12px;color:#64748b;line-height:1.5;">
                    Simply <strong style="color:#334155;">hit reply</strong> to this email to reserve one of the 2–3 partner spots.
                  </td>
                </tr>
              </table>
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""

    return {
        "subject": subject,
        "text": plain_text,
        "html": html_doc,
    }


def get_smtp_config() -> dict[str, Any]:
    """Load SMTP settings from .env (falling back to IMAP_USER/IMAP_PASS when convenient)."""
    load_dotenv(BASE_DIR / ".env", override=False)
    host = os.getenv("SMTP_HOST", "smtp.gmail.com").strip() or "smtp.gmail.com"
    port = int(os.getenv("SMTP_PORT", "587"))
    user = os.getenv("SMTP_USER", "").strip() or os.getenv("IMAP_USER", "").strip()
    password = os.getenv("SMTP_PASS", "") or os.getenv("IMAP_PASS", "")
    from_email = os.getenv("SMTP_FROM_EMAIL", "").strip() or user
    from_name = os.getenv("SMTP_FROM_NAME", "Ansh").strip() or "Ansh"
    delay_sec = float(os.getenv("EMAIL_SEND_DELAY_SECONDS", "2"))
    # Personal Gmail hard limit is 500/day; default 450 leaves a 50-email buffer for replies.
    daily_limit = max(1, int(os.getenv("DAILY_EMAIL_LIMIT", "450")))

    # Treat placeholder .env.example credentials as unconfigured
    is_placeholder = user in ("", "your_email@gmail.com") or password in ("", "your_app_password")
    return {
        "host": host,
        "port": port,
        "user": user,
        "password": password,
        "from_email": from_email,
        "from_name": from_name,
        "delay_sec": max(0.0, delay_sec),
        "daily_limit": daily_limit,
        "configured": bool(host and not is_placeholder),
    }


def get_daily_quota(db_path: Path | str = db.DEFAULT_DB_PATH) -> dict[str, int]:
    """Return daily email limit, how many sent today, and remaining slots."""
    cfg = get_smtp_config()
    sent_today = db.get_emails_sent_today(db_path=db_path)
    limit = cfg["daily_limit"]
    return {
        "daily_limit": limit,
        "sent_today": sent_today,
        "remaining_today": max(0, limit - sent_today),
    }


def _open_smtp_connection(cfg: dict[str, Any]) -> smtplib.SMTP:
    """Open an authenticated SMTP connection (supports SSL on 465 or STARTTLS on 587)."""
    if cfg["port"] == 465:
        context = ssl.create_default_context()
        server: smtplib.SMTP = smtplib.SMTP_SSL(cfg["host"], cfg["port"], context=context, timeout=20)
    else:
        server = smtplib.SMTP(cfg["host"], cfg["port"], timeout=20)
        server.ehlo()
        server.starttls(context=ssl.create_default_context())
        server.ehlo()
    server.login(cfg["user"], cfg["password"])
    return server


def _build_mime_message(
    cfg: dict[str, Any],
    to_email: str,
    rendered: dict[str, str],
) -> MIMEMultipart:
    msg = MIMEMultipart("alternative")
    msg["Subject"] = rendered["subject"]
    msg["From"] = formataddr((cfg["from_name"], cfg["from_email"]))
    msg["To"] = to_email
    msg["Reply-To"] = cfg["from_email"]
    msg.attach(MIMEText(rendered["text"], "plain", "utf-8"))
    msg.attach(MIMEText(rendered["html"], "html", "utf-8"))
    return msg


def creator_display_name(lead: dict[str, Any]) -> str:
    """Best display name for {NAME}: full_name (if present) else username."""
    full_name = (lead.get("full_name") or "").strip()
    if full_name:
        return full_name
    return (lead.get("username") or "there").strip()


def send_test_email(
    to_email: str,
    subject_tpl: str | None = None,
    body_tpl: str | None = None,
    sample_name: str = "Ankita Bali",
    sample_followers: int = 199129,
) -> dict[str, Any]:
    """Send a single rendered preview email to verify layout and SMTP config."""
    cfg = get_smtp_config()
    if not cfg["configured"]:
        raise ValueError(
            "SMTP is not configured. Set SMTP_HOST, SMTP_USER (or IMAP_USER), and SMTP_PASS (or IMAP_PASS) in .env."
        )

    tpl = get_template()
    rendered = render_email(
        subject_tpl if subject_tpl is not None else tpl["subject"],
        body_tpl if body_tpl is not None else tpl["body"],
        name=sample_name,
        follower_count=sample_followers,
    )

    msg = _build_mime_message(cfg, to_email.strip(), rendered)
    with _open_smtp_connection(cfg) as server:
        server.send_message(msg)
    db.increment_emails_sent_today(1)

    logger.info("Sent test email to %s", to_email)
    return {"to": to_email.strip(), "subject": rendered["subject"], "status": "sent", **get_daily_quota()}


def send_outreach_emails(
    usernames: list[str] | None = None,
    limit: int | None = None,
    db_path: Path | str = db.DEFAULT_DB_PATH,
) -> dict[str, Any]:
    """Send the saved email template to selected (or all) scraped leads, enforcing daily cutoff."""
    cfg = get_smtp_config()
    if not cfg["configured"]:
        raise ValueError(
            "SMTP is not configured. Set SMTP_HOST, SMTP_USER (or IMAP_USER), and SMTP_PASS (or IMAP_PASS) in .env."
        )

    if usernames:
        leads = db.get_leads_by_usernames(usernames, status="scraped", db_path=db_path)
    else:
        leads = db.get_exportable_leads(db_path=db_path)

    if limit and limit > 0:
        leads = leads[:limit]

    quota = get_daily_quota(db_path=db_path)
    remaining = quota["remaining_today"]

    if not leads:
        return {"sent": 0, "failed": 0, "skipped_limit": 0, "limit_reached": remaining == 0, **quota, "results": []}

    # Hard cutoff: only select as many leads as fit inside today's remaining Gmail quota.
    if remaining <= 0:
        return {
            "sent": 0,
            "failed": 0,
            "skipped_limit": len(leads),
            "limit_reached": True,
            **quota,
            "results": [],
        }

    skipped_limit = 0
    if len(leads) > remaining:
        skipped_limit = len(leads) - remaining
        leads = leads[:remaining]
        logger.info(
            "Daily email limit cutoff applied: sending %d now, deferring %d until tomorrow (limit=%d, sent_today=%d).",
            len(leads),
            skipped_limit,
            quota["daily_limit"],
            quota["sent_today"],
        )

    tpl = get_template(db_path=db_path)
    sent_count = 0
    failed_count = 0
    results: list[dict[str, Any]] = []

    with _open_smtp_connection(cfg) as server:
        for idx, lead in enumerate(leads):
            username = lead["username"]
            to_email = (lead.get("email") or "").strip()
            name = creator_display_name(lead)
            followers = lead.get("followers")

            try:
                rendered = render_email(tpl["subject"], tpl["body"], name=name, follower_count=followers)
                msg = _build_mime_message(cfg, to_email, rendered)
                server.send_message(msg)
                db.mark_creators_emailed([username], db_path=db_path)
                db.increment_emails_sent_today(1, db_path=db_path)
                sent_count += 1
                results.append({"username": username, "email": to_email, "status": "sent"})
                logger.info("Sent email to @%s (%s)", username, to_email)
            except Exception as exc:
                failed_count += 1
                results.append({"username": username, "email": to_email, "status": "failed", "error": str(exc)})
                logger.error("Failed sending email to @%s (%s): %s", username, to_email, exc)

            if cfg["delay_sec"] > 0 and idx < len(leads) - 1:
                time.sleep(cfg["delay_sec"])

    updated_quota = get_daily_quota(db_path=db_path)
    return {
        "sent": sent_count,
        "failed": failed_count,
        "skipped_limit": skipped_limit,
        "limit_reached": updated_quota["remaining_today"] == 0,
        **updated_quota,
        "results": results,
    }

