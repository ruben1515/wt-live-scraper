# WT Live Discord Scraper

Scrapes new posts from `live.warthunder.com` (`get_regular/` endpoints) across all 10 categories and automatically creates a Discord thread for each new post, routing posts with `#anime` into the separate Anime category channels.

## Features
- Polls all 10 WT Live categories: `images`, `videos`, `quotes`, `camouflages`, `sights`, `missions`, `locations`, `models`, `sounds`, `controls`.
- Automatically detects `#anime` (case-insensitive) in post descriptions/hashtags and routes to `live.wt (Anime - Аниме - 二次元)` instead of `live.warthunder`.
- Auto-discovers your Discord channels by category name and channel slug (e.g. `🎨camouflages-камуфляжи`).
- Posts a rich embed (author, description, preview image, download link + file size, stats, post link) and creates a Discord thread on it, posting any extra screenshots inside the thread.
- Deduplicates using SQLite (`data/posted.db`) and supports `SEED_ON_FIRST_RUN=true` so the first run doesn't spam existing posts.

## Setup

1. **Create a Discord Bot**
   - Go to the [Discord Developer Portal](https://discord.com/developers/applications) → **New Application** → **Bot**.
   - Copy the Bot Token.
   - Invite the bot to your server with scopes **`bot`** + **`applications.commands`** and permissions:
     - `View Channels`
     - `Send Messages`
     - `Send Messages in Threads`
     - `Create Public Threads`
     - `Embed Links`
     - `Add Reactions`
     - `Manage Threads` *(needed for `/move-anime`)*
     - `Manage Messages` *(needed for `/move-anime`)*

2. **Install dependencies** (Python 3.10+):
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```

3. **Configure `.env`**:
   ```powershell
   Copy-Item .env.example .env
   ```
   Edit `.env` and set `DISCORD_TOKEN` and `DISCORD_GUILD_ID`.

4. **Run the bot locally**:
   ```powershell
   python main.py
   ```

## External Hosting

### Option A: Free on GitHub Actions (No server needed)
A workflow is already included at `.github/workflows/scrape.yml` that runs every 5 minutes using `python main.py --once` and persists `data/posted.db` in GitHub Actions cache.

1. Push this repository to GitHub (private or public).
2. In your GitHub repo, go to **Settings → Secrets and variables → Actions → New repository secret**.
3. Add two secrets:
   - `DISCORD_TOKEN` — your Discord bot token
   - `DISCORD_GUILD_ID` — your Discord server ID
4. Go to the **Actions** tab, enable workflows if prompted, and click **Run workflow** on **WT Live Scraper** to test it immediately.

> **Note:** On the very first run with `SEED_ON_FIRST_RUN=true`, it records the current posts without posting them so your channels aren't flooded. Any new posts after that will automatically get Discord threads.

### Option B: 24/7 Cloud Hosting (Railway, Render, Fly.io, or VPS with Docker)
A `Dockerfile` is included for 24/7 hosting:
1. Deploy the repo to Railway / Fly.io / Render (or run `docker build -t wt-live-scraper . && docker run -d --env-file .env -v ./data:/app/data wt-live-scraper`).
2. Set `DISCORD_TOKEN` and `DISCORD_GUILD_ID` as environment variables in your host's dashboard.
3. Attach a persistent volume to `/app/data` so `posted.db` survives restarts.
