# TDS 2026-09 Project 2 Autonomous Agent

An always-on Telegram userbot + tool-calling AI agent built for IIT Madras **Tools in Data Science (Sep 2026) — Project 2** (`@tdsiitmbot`).

## Features
- **Checks `/games` every 5 minutes** (configurable via `POLL_INTERVAL_SECONDS=300`) and skips redundant LLM calls when the `/games` menu hasn't changed.
- **Real-time event listener** on both `@tdsiitmbot` DMs and the `IITM TDS P2` group so short-deadline odd-hour tasks are handled immediately.
- **Full Telegram Client actions (Telethon)**: reads messages & URLs, clicks inline keyboard buttons, downloads attachments, and replies to specific message IDs as your Telegram account.
- **Code & Web tools**: fetches task URLs (`http_fetch`) and executes Python in an isolated `workspace/` directory (secrets stripped from env; `.env`/`.session` blocked).
- **Verifies submissions**: reads `@tdsiitmbot`'s response after answering and retries if formatting/validation feedback requires it.
- **Team `Split the Marks` rotation built-in** (`AGENTS.md` + deterministic `split_marks_next_share` tool):
  - Round 1 (done): Karthik `1`, Rishab `0.5`, Varshini `0`
  - Round 2: Karthik `0`, Rishab `1`, Varshini `0.5`
  - Round 3: Rishab `0`, Varshini `1`, Karthik `0.5`
  - Repeats from Round 1.

---

## Quick Setup

### 1. Create `.env`
Copy `.env.example` to `.env`:
```powershell
Copy-Item .env.example .env
```
Fill in:
- `TELEGRAM_API_ID` & `TELEGRAM_API_HASH` from [https://my.telegram.org](https://my.telegram.org) -> **API development tools**
- `LLM_PROVIDER` (`openai`, `gemini`, or `anthropic`), `LLM_BASE_URL`, `LLM_MODEL`, and `LLM_API_KEY`

### 2. Sign in to Telegram once (generates session)
```powershell
uv run tds-auth
```
Enter your phone number and Telegram login code when prompted.
Copy the printed `TELEGRAM_SESSION=...` line into `.env` (keep it strictly private!).

### 3. Test safely
```powershell
# Safe dry-run check of /games (does not send answers or click buttons)
uv run tds-agent --dry-run --once

# Run the official @tdsiitmbot /test_agent verification (no marks)
uv run tds-agent --test-agent
```

### 4. Run continuously
```powershell
uv run tds-agent
```

---

## Keeping It Running While You Sleep (Laptop Closed)

If your Windows laptop goes to sleep or the lid is closed, Windows suspends background processes. To satisfy *"continues to work when you close your laptop or go to sleep"*, run this agent on an always-on host:

### Option A: Cloud VM / VPS (Recommended — e.g. Oracle Cloud Free Tier, AWS EC2, GCP, DigitalOcean)
1. Copy the project (`pyproject.toml`, `src/`, `AGENTS.md`, `Dockerfile`, `.env`) to the VM (never commit `.env` or `*.session` to a public repo!).
2. Run with Docker:
   ```bash
   docker build -t tds-p2-agent .
   docker run -d --restart unless-stopped --name tds-p2-agent --env-file .env -v $(pwd)/data:/app/data tds-p2-agent
   ```
   Or with `systemd` using `deploy/tds-p2-agent.service`.

### Option B: PaaS Background Worker (Railway / Fly.io / Render)
Deploy the `Dockerfile` as a **Worker** (not a web service) with your `.env` variables (including `TELEGRAM_SESSION`) configured as secret environment variables.

### Option C: Temporary Laptop-Only Mode
If running on your laptop overnight, set Windows Power Options to **Never sleep when plugged in** and **"Do nothing" when closing the lid** (plugged in).
