"""Entry point for the WT Live Discord Scraper bot."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import urllib.request
from pathlib import Path

from bot import WTLiveBot
from config import Settings
from rest_runner import backfill_reactions, run_once


def _maybe_seed_database(settings: Settings) -> None:
    """Download initial posted.db from SEED_DB_URL once if local DB does not exist yet."""
    db_path = Path(settings.database_path)
    if db_path.exists() or not settings.seed_db_url:
        return
    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = db_path.with_suffix(".db.tmp")
    logging.getLogger(__name__).info("Seeding database from %s -> %s", settings.seed_db_url, db_path)
    urllib.request.urlretrieve(settings.seed_db_url, tmp_path)
    tmp_path.replace(db_path)


def main() -> None:
    parser = argparse.ArgumentParser(description="WT Live to Discord thread scraper")
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single scrape/post pass via Discord REST API and exit (for cron / GitHub Actions).",
    )
    parser.add_argument(
        "--backfill-reactions",
        action="store_true",
        help="Add 👍 reaction to existing bot posts that don't have one yet, then exit.",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
    )

    settings = Settings.from_env()
    _maybe_seed_database(settings)
    if args.backfill_reactions:
        asyncio.run(backfill_reactions(settings))
    elif args.once:
        asyncio.run(run_once(settings))
    else:
        bot = WTLiveBot(settings)
        bot.run(settings.discord_token, log_handler=None)


if __name__ == "__main__":
    main()
