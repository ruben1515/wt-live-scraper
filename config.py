"""Configuration and category definitions for WT Live Discord Scraper."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime
from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class CategorySpec:
    """Represents a live.warthunder.com feed category and its Discord channel slug."""

    key: str
    api_content: str
    channel_prefix: str  # Used to match channels like "images-картинки"


CATEGORIES: tuple[CategorySpec, ...] = (
    CategorySpec(key="images", api_content="image", channel_prefix="images"),
    CategorySpec(key="videos", api_content="video", channel_prefix="videos"),
    CategorySpec(key="quotes", api_content="quote", channel_prefix="quotes"),
    CategorySpec(key="camouflages", api_content="camouflage", channel_prefix="camouflages"),
    CategorySpec(key="sights", api_content="sight", channel_prefix="sights"),
    CategorySpec(key="missions", api_content="mission", channel_prefix="missions"),
    CategorySpec(key="locations", api_content="location", channel_prefix="locations"),
    CategorySpec(key="models", api_content="model", channel_prefix="models"),
    CategorySpec(key="sounds", api_content="sound", channel_prefix="sounds"),
    CategorySpec(key="controls", api_content="controls", channel_prefix="controls"),
)


@dataclass(frozen=True)
class Settings:
    discord_token: str
    guild_id: int
    poll_interval_seconds: int
    category_delay_seconds: float
    seed_on_first_run: bool
    scrape_since_ts: int
    max_pages_per_category: int
    normal_category_name: str
    anime_category_name: str
    anime_hashtags: tuple[str, ...]
    anime_keywords: tuple[str, ...]
    database_path: str
    seed_db_url: str
    wt_live_base_url: str
    wt_live_cookie: str
    wt_live_languages: tuple[str, ...]

    @classmethod
    def from_env(cls) -> "Settings":
        token = os.getenv("DISCORD_TOKEN", "").strip()
        if not token:
            raise ValueError("DISCORD_TOKEN is required in .env or environment variables.")

        guild_id_raw = os.getenv("DISCORD_GUILD_ID", "").strip()
        if not guild_id_raw.isdigit():
            raise ValueError("DISCORD_GUILD_ID must be a valid integer Discord server ID.")

        hashtags_raw = os.getenv("ANIME_HASHTAGS", "#anime,#furry")
        hashtags = tuple(
            tag.strip().lower()
            for tag in hashtags_raw.split(",")
            if tag.strip()
        )

        keywords_raw = os.getenv("ANIME_KEYWORDS", "anime,furry,#animeskin,#itasha,#furry")
        keywords = tuple(
            kw.strip().lower()
            for kw in keywords_raw.split(",")
            if kw.strip()
        )

        langs_raw = os.getenv("WT_LIVE_LANGUAGES", "en,ru")
        languages = tuple(
            lang.strip().lower()
            for lang in langs_raw.split(",")
            if lang.strip()
        )

        return cls(
            discord_token=token,
            guild_id=int(guild_id_raw),
            poll_interval_seconds=max(15, int(os.getenv("POLL_INTERVAL_SECONDS", "120"))),
            category_delay_seconds=max(0.2, float(os.getenv("CATEGORY_DELAY_SECONDS", "1.5"))),
            seed_on_first_run=os.getenv("SEED_ON_FIRST_RUN", "false").lower() in ("1", "true", "yes"),
            scrape_since_ts=_parse_scrape_since(os.getenv("SCRAPE_SINCE", "")),
            max_pages_per_category=max(1, int(os.getenv("MAX_PAGES_PER_CATEGORY", "50"))),
            normal_category_name=os.getenv("NORMAL_CATEGORY_NAME", "live.warthunder").strip(),
            anime_category_name=os.getenv("ANIME_CATEGORY_NAME", "live.wt (Anime - Аниме - 二次元)").strip(),
            anime_hashtags=hashtags or ("#anime",),
            anime_keywords=keywords,
            database_path=os.getenv("DATABASE_PATH", "data/posted.db").strip(),
            seed_db_url=os.getenv("SEED_DB_URL", "").strip(),
            wt_live_base_url=os.getenv("WT_LIVE_BASE_URL", "https://live.warthunder.com").rstrip("/"),
            wt_live_cookie=os.getenv("WT_LIVE_COOKIE", "").strip(),
            wt_live_languages=languages or ("en",),
        )


def _parse_scrape_since(raw: str) -> int:
    """Parse SCRAPE_SINCE as a Unix timestamp or ISO-8601 datetime (0 = no limit)."""
    value = raw.strip()
    if not value:
        return 0
    if value.isdigit():
        return int(value)
    dt = datetime.fromisoformat(value)
    return max(0, int(dt.timestamp()))
