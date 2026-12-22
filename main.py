"""Entry point for the WT Live Discord Scraper bot."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from bot import WTLiveBot
from config import Settings
from rest_runner import run_once


def main() -> None:
    parser = argparse.ArgumentParser(description="WT Live to Discord thread scraper")
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single scrape/post pass via Discord REST API and exit (for cron / GitHub Actions).",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
    )

    settings = Settings.from_env()
    if args.once:
        asyncio.run(run_once(settings))
    else:
        bot = WTLiveBot(settings)
        bot.run(settings.discord_token, log_handler=None)


if __name__ == "__main__":
    main()
