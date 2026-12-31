# IG Lead Engine

Local Python tool to find mid-range Instagram creators (**50k–200k followers**), grab their emails, send styled outreach emails from your Gmail, track replies over IMAP, and review/manage everything from a simple web dashboard.

---

## Project Structure

```text
ig_lead_engine/
├── .env.example          # Template for Instagram cookie, Gmail, and scraper limits
├── .env                  # Your private config (ignored by git)
├── .gitignore            # Protects .env, proxies.txt, sessions, and leads.db
├── requirements.txt      # Python packages
├── proxies.txt           # Optional rotating proxies for unauth checks (1 per line)
├── leads.db              # Auto-created SQLite database
├── sessions/             # Saved instagrapi session JSONs (auto-created)
├── db.py                 # SQLite tables & helper functions
├── scraper.py            # Two-phase scraper (verify emails + discover followings)
├── email_sender.py       # Styled HTML email renderer + Gmail SMTP sender w/ daily cap
├── inbox_tracker.py      # IMAP reply tracker
├── app.py                # FastAPI backend & background scraper manager
└── static/
    └── index.html        # Single-page Tailwind dashboard
```

---

## Quick Setup (Windows PowerShell)

Run these commands step by step inside PowerShell:

### 1. Open the project folder
```powershell
cd c:\Users\anshr\Documents\Code\LeadsIO\ig_lead_engine
```

### 2. Create a virtual environment (recommended)
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```
> If PowerShell blocks activation, run this once:
> ```powershell
> Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
> ```

### 3. Install dependencies
```powershell
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

### 4. Create your `.env` file
```powershell
Copy-Item .env.example .env
notepad .env
```

### 5. Add your Instagram `sessionid` cookie (no password needed)
1. Log into a **burner/spare** Instagram account on `https://www.instagram.com` in Chrome.
2. Press `F12` → **Application** tab → **Cookies** → `https://www.instagram.com`.
3. Copy the **Value** of the row named `sessionid`.
4. Paste it into `.env`:
   ```env
   IG_SESSION_ID=paste_your_sessionid_here
   IG_ACCOUNT_USERNAME=your_burner_username
   ```
   *(You can leave `IG_ACCOUNT_USERNAME` blank — the scraper detects it automatically. For multiple burners, use `IG_SESSION_IDS=sid1,sid2,sid3`.)*

### 6. Connect your Gmail (for sending emails + tracking replies)
Google does not accept normal passwords in scripts — create a 16-character App Password:
1. Go to **https://myaccount.google.com/security** → turn **ON** **2-Step Verification**.
2. Go to **https://myaccount.google.com/apppasswords**.
3. Create an app password named `IG Lead Engine` and copy the 16 characters (remove spaces).
4. In Gmail web: **Settings → See all settings → Forwarding and POP/IMAP → Enable IMAP** → Save.
5. Fill these lines in `.env`:
   ```env
   IMAP_HOST=imap.gmail.com
   IMAP_PORT=993
   IMAP_USER=youremail@gmail.com
   IMAP_PASS=your16charapppassword

   SMTP_HOST=smtp.gmail.com
   SMTP_PORT=587
   SMTP_FROM_NAME=Ansh
   DAILY_EMAIL_LIMIT=50
   ```
   > Leave `SMTP_USER` and `SMTP_PASS` blank — sending automatically reuses `IMAP_USER` and `IMAP_PASS`.
   > Personal Gmail allows **500/day total**; start at **`50/day`** for cold outreach and slowly raise up to `450`.

### 7. Optional: Add rotating proxies for unauth follower checks
Open `proxies.txt` and paste **1 proxy per line** in either format:
- Webshare: `ip:port:username:password`
- Standard URL: `http://username:password@ip:port`

If `proxies.txt` is empty — or if all proxies temporarily hit a wall — the scraper automatically falls back to your own IP so it never stalls.

### 8. Start the dashboard
```powershell
python -m uvicorn app:app --reload --port 8000
```
Open **http://127.0.0.1:8000** in your browser. *(Always keep `--reload` so edits apply immediately.)*

---

## How to Run (Dashboard — Recommended)

Everything runs directly from **http://127.0.0.1:8000**:

1. **Add Seeds:** Paste Instagram usernames (newline or comma-separated) in **Add Seed Usernames** → click **Add Seeds**.
2. **Scraper Control tab:**
   - **Verify Queue Emails** — checks queued creators for follower count, full name, and email (does **not** fetch new accounts).
   - **Discover New Accounts** — grabs followings from verified `50k–200k` creators, skips private ones, checks follower count without login (proxies first → direct IP fallback), and queues **only** accounts in `50k–200k`.
   - **Verify All → Then Discover** — verifies the whole queue first, then discovers from 1 creator once `queued = 0`.
   - **One-click switching:** While one mode is running, click the other mode button to switch immediately.
   - **Stop Scraper:** Stops the background process cleanly anytime.
3. **Send Emails & Template tab:**
   - Check the green **SMTP Ready** banner and the **Daily Email Quota** bar.
   - Edit Subject & Body (auto-saved when sending).
     - `{NAME}` → creator's full name (or username if blank)
     - `{FOLLOWER_COUNT}` → formatted follower count (e.g. `199,129`)
     - `**bold**` → **Bold text**
     - `==highlight==` → green highlight badge
     - `- item` lines → styled indigo bullet card
   - Click **Send Test Email** to preview it in your own inbox first.
   - Click **Send to Selected** or **Send to All Ready** → confirm in the inline amber bar.
   - If more leads are ready than your remaining daily quota, the app **auto-cuts off** and leaves the rest for tomorrow.
4. **Check Replies:** Click **Sync Inbox Replies** anytime → matched replies appear in **Replies to Review** with clickable IG links and **Accept** / **Reject** buttons.
5. **All Leads tab:** Filter by status or `Has Email Only`.
6. **Burner Accounts tab:** Check daily request counts and 24-hour cooldown status.

---

## How to Run (CLI — Optional)

Run from inside `ig_lead_engine`:

```powershell
# Verify queued creators for emails ONLY (no new accounts fetched)
python scraper.py --mode verify

# Limit to 20 profiles
python scraper.py --mode verify --max-profiles 20

# Discover new 50k–200k accounts from followings (works anytime, even if queued > 0)
python scraper.py --mode discover --max-profiles 1 --following-limit 300 --unauth-max-checks 150

# Verify all queued creators first, then discover from 1 creator
python scraper.py --mode auto

# Poll IMAP inbox manually
python inbox_tracker.py

# Initialize/check the SQLite database manually
python db.py
```

---

## What Every Option Does

### `.env` Settings

| Option | Default | What it does |
|---|---|---|
| `IG_SESSION_ID` | *(blank)* | Browser `sessionid` cookie for your burner IG account (single account). |
| `IG_ACCOUNT_USERNAME` | *(blank)* | Optional label for `IG_SESSION_ID`. Auto-detected if blank. |
| `IG_SESSION_IDS` | *(blank)* | Comma-separated `sessionid` values for rotating multiple burner accounts. |
| `IG_PROXY_URL` | *(blank)* | Optional sticky proxy for logged-in `instagrapi` requests. |
| `IMAP_HOST` / `IMAP_PORT` | `imap.gmail.com` / `993` | Mail server used to scan replies. |
| `IMAP_USER` / `IMAP_PASS` | — | Gmail address + 16-char App Password (shared by SMTP if SMTP fields are blank). |
| `IMAP_FOLDER` | `INBOX` | Inbox folder to scan. |
| `IMAP_LOOKBACK_DAYS` | `7` | Scan emails from the last N days (plus any `UNSEEN` emails). |
| `SMTP_HOST` / `SMTP_PORT` | `smtp.gmail.com` / `587` | Outgoing mail server (`587` STARTTLS or `465` SSL). |
| `SMTP_USER` / `SMTP_PASS` | *(reuses IMAP)* | Optional separate sending login. |
| `SMTP_FROM_NAME` | `Ansh` | Display name shown in the creator's inbox. |
| `SMTP_FROM_EMAIL` | *(reuses SMTP/IMAP user)* | Optional `From` / `Reply-To` address. |
| `EMAIL_SEND_DELAY_SECONDS` | `2` | Gap between outgoing emails to avoid rapid bursts. |
| `DAILY_EMAIL_LIMIT` | `450` | Hard daily send cutoff (auto-resets every UTC day). Start at `50` on personal Gmail. |
| `MIN_FOLLOWERS` | `50000` | Lower bound of target follower range. |
| `MAX_FOLLOWERS` | `200000` | Upper bound of target follower range. |
| `MAX_DAILY_REQUESTS` | `200` | Max logged-in IG requests per burner per day. |
| `BATCH_SIZE` | `25` | Profiles processed per burner before rotating to the next burner. |
| `COOLDOWN_HOURS` | `24` | Cooldown length when Instagram triggers a rate limit / challenge / login error. |
| `DELAY_MIN` / `DELAY_MAX` | `15` / `40` | Random seconds to wait between logged-in IG requests. |
| `FOLLOWING_FETCH_LIMIT` | `1000` | **Step 1 (logged-in):** max usernames to download from a creator's Following list (`~25` names per request; `0` = unlimited). |
| `UNAUTH_MAX_CHECKS_PER_CREATOR` | `150` | **Step 2 (no-login):** max unseen public followings to visit and check for `50k–200k` followers (`0` = check all returned). |
| `UNAUTH_DELAY_MIN` / `UNAUTH_DELAY_MAX` | `4.0` / `10.0` | Human-like random wait between unauth checks (plus a `25–55s` break every `15–25` checks). |
| `UNAUTH_PROXIES_FILE` | `proxies.txt` | File of rotating proxies for unauth checks (falls back to direct IP if all fail). |

> **Tip:** `FOLLOWING_FETCH_LIMIT` downloads the list; `UNAUTH_MAX_CHECKS_PER_CREATOR` controls how many names from that list get checked. If `UNAUTH_MAX_CHECKS_PER_CREATOR=150`, lowering `FOLLOWING_FETCH_LIMIT` to `250–300` saves burner requests.

---

### Creator Statuses in `leads.db`

| Status | Meaning |
|---|---|
| `queued` | Waiting for `verify` mode to check profile info & email. |
| `scraped` | Verified! Ready to email (if it has an email address) or export to CSV. |
| `emailed` | Outreach email was sent (or manually marked emailed). |
| `replied` | Matched an incoming reply in your IMAP inbox — waiting in **Replies to Review**. |
| `accepted` | You clicked **Accept** after reviewing the creator manually. |
| `rejected` | You clicked **Reject** — or a discovered account was outside `50k–200k`. |

*(Also: `seen_usernames` caches every username already checked by the unauth filter so you never check the same person twice.)*

---

## Troubleshooting

- **`GET /api/scraper/status 404 Not Found`:** You are running an old server process. Stop it (`Ctrl+C`) and restart with `python -m uvicorn app:app --reload --port 8000`, then hard-refresh (`Ctrl+Shift+R`).
- **`SMTP not configured` banner:** Check `.env` has your real Gmail + 16-char App Password (no spaces) and restart `uvicorn`.
- **Unauth checks hit `login_wall`:** Normal on busy IPs or shared datacenter proxies. Proxies cool down for `15` minutes and the scraper falls back to your direct IP automatically. Try raising `UNAUTH_DELAY_MIN`/`UNAUTH_DELAY_MAX` or lowering `UNAUTH_MAX_CHECKS_PER_CREATOR`.
- **Never commit secrets:** `.gitignore` already excludes `.env`, `proxies.txt`, `sessions/*.json`, and `leads.db`.

