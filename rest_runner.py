"""One-shot REST runner for serverless/cron hosting (e.g. GitHub Actions)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import aiohttp

from bot import build_post_embed
from config import CATEGORIES, CategorySpec, Settings
from parser import ParsedPost
from scraper import WTLiveScraper
from storage import PostStore

logger = logging.getLogger(__name__)
DISCORD_API_BASE = "https://discord.com/api/v10"


class DiscordRestClient:
    """Minimal Discord REST v10 client for posting embeds and creating threads."""

    def __init__(self, session: aiohttp.ClientSession, token: str) -> None:
        self.session = session
        self.headers = {
            "Authorization": f"Bot {token}",
            "Content-Type": "application/json",
            "User-Agent": "WTLiveScraper (https://github.com, 1.0)",
        }

    async def _request(self, method: str, path: str, json_body: dict[str, Any] | None = None) -> Any:
        url = f"{DISCORD_API_BASE}{path}"
        for attempt in range(3):
            async with self.session.request(method, url, headers=self.headers, json=json_body) as resp:
                if resp.status == 429:
                    data = await resp.json()
                    retry_after = float(data.get("retry_after", 2.0))
                    logger.warning("Discord rate-limited on %s; sleeping %.2fs", path, retry_after)
                    await asyncio.sleep(retry_after + 0.1)
                    continue
                if resp.status >= 400:
                    text = await resp.text()
                    raise RuntimeError(f"Discord API {method} {path} failed ({resp.status}): {text}")
                if resp.status == 204:
                    return None
                return await resp.json()
        raise RuntimeError(f"Discord API {method} {path} exceeded retries")

    async def get_guild_channels(self, guild_id: int) -> list[dict[str, Any]]:
        return await self._request("GET", f"/guilds/{guild_id}/channels")

    async def publish_post(
        self,
        channel: dict[str, Any],
        post: ParsedPost,
    ) -> tuple[int | None, int | None]:
        channel_id = int(channel["id"])
        channel_type = int(channel.get("type", 0))
        embed_dict = build_post_embed(post).to_dict()

        if channel_type == 15:  # Guild Forum channel
            msg_payload: dict[str, Any] = {"embeds": [embed_dict]}
            if not post.image_urls and post.description_text:
                preview = post.description_text.strip()
                if len(preview) > 500:
                    preview = preview[:497].rstrip() + "..."
                msg_payload["content"] = preview
            res = await self._request(
                "POST",
                f"/channels/{channel_id}/threads",
                {
                    "name": post.title,
                    "auto_archive_duration": 4320,
                    "message": msg_payload,
                },
            )
            thread_id = int(res["id"])
            msg_id = int(res["message"]["id"]) if isinstance(res.get("message"), dict) else None
        else:
            msg = await self._request(
                "POST",
                f"/channels/{channel_id}/messages",
                {"embeds": [embed_dict]},
            )
            msg_id = int(msg["id"])
            thread = await self._request(
                "POST",
                f"/channels/{channel_id}/messages/{msg_id}/threads",
                {
                    "name": post.title,
                    "auto_archive_duration": 4320,
                },
            )
            thread_id = int(thread["id"])

        if msg_id is not None and channel_type != 15:
            try:
                await self._request(
                    "PUT",
                    f"/channels/{channel_id}/messages/{msg_id}/reactions/%F0%9F%91%8D/@me",
                )
            except Exception:
                logger.warning("Could not add 👍 reaction to message %s (check Add Reactions permission).", msg_id)

        tags_line = " ".join(post.hashtags)
        if len(tags_line) > 1800:
            tags_line = tags_line[:1797].rstrip() + "..."

        if len(post.image_urls) > 1:
            if tags_line:
                await self._request(
                    "POST",
                    f"/channels/{thread_id}/messages",
                    {"content": tags_line},
                )
            for img_url in post.image_urls[1:10]:
                await self._request(
                    "POST",
                    f"/channels/{thread_id}/messages",
                    {"content": img_url},
                )
        else:
            starter = f"🔗 View on WT Live: <{post.post_url}>"
            if tags_line:
                starter = f"{starter}\n{tags_line}"
            await self._request(
                "POST",
                f"/channels/{thread_id}/messages",
                {"content": starter},
            )

        return msg_id, thread_id


def _resolve_channels_rest(
    channels: list[dict[str, Any]],
    settings: Settings,
) -> dict[tuple[str, bool], dict[str, Any]]:
    categories_by_id: dict[str, str] = {
        str(c["id"]): str(c.get("name", "")).lower()
        for c in channels
        if int(c.get("type", -1)) == 4  # Guild Category
    }

    normal_name = settings.normal_category_name.lower()
    anime_name = settings.anime_category_name.lower()

    normal_cat_id = next((cid for cid, name in categories_by_id.items() if normal_name in name), None)
    anime_cat_id = next((cid for cid, name in categories_by_id.items() if anime_name in name), None)

    if normal_cat_id is None:
        logger.error("Normal Discord category %r not found.", settings.normal_category_name)
    if anime_cat_id is None:
        logger.error("Anime Discord category %r not found.", settings.anime_category_name)

    resolved: dict[tuple[str, bool], dict[str, Any]] = {}
    for spec in CATEGORIES:
        prefix = spec.channel_prefix.lower()
        for ch in channels:
            if int(ch.get("type", -1)) not in (0, 5, 15):  # Text, Announcement, Forum
                continue
            parent_id = str(ch.get("parent_id") or "")
            name = str(ch.get("name") or "").lower()
            if prefix not in name:
                continue
            if normal_cat_id and parent_id == normal_cat_id:
                resolved[(spec.key, False)] = ch
            elif anime_cat_id and parent_id == anime_cat_id:
                resolved[(spec.key, True)] = ch

    logger.info("Resolved %d / %d target Discord channels.", len(resolved), len(CATEGORIES) * 2)
    return resolved


async def run_once(settings: Settings) -> None:
    """Poll all categories once using Discord REST API and exit."""
    store = PostStore(settings.database_path)
    scraper = WTLiveScraper(
        base_url=settings.wt_live_base_url,
        cookie=settings.wt_live_cookie,
        languages=settings.wt_live_languages,
        anime_hashtags=settings.anime_hashtags,
        anime_keywords=settings.anime_keywords,
        scrape_since_ts=settings.scrape_since_ts,
        max_pages=settings.max_pages_per_category,
    )

    try:
        async with aiohttp.ClientSession() as session:
            discord_rest = DiscordRestClient(session, settings.discord_token)
            raw_channels = await discord_rest.get_guild_channels(settings.guild_id)
            channel_map = _resolve_channels_rest(raw_channels, settings)
            if not channel_map:
                logger.error("No target channels resolved; aborting.")
                return

            for spec in CATEGORIES:
                try:
                    posts = await scraper.fetch_category(
                        session,
                        spec,
                        is_seen=store.is_seen,
                    )
                    if spec.key == "quotes":
                        raw_count = scraper.last_page0_counts.pop("quotes", None)
                        if raw_count is not None:
                            alert_sent = store.get_state("quotes_cookie_alert_sent") == "1"
                            if raw_count == 0 and not alert_sent:
                                quotes_ch = channel_map.get(("quotes", False))
                                if quotes_ch is not None:
                                    warning_text = (
                                        "⚠️ Could not scrape **Quotes** — your `WT_LIVE_COOKIE` may be missing or expired. "
                                        "Update `WT_LIVE_COOKIE` to resume scraping quotes."
                                    )
                                    ch_id = int(quotes_ch["id"])
                                    if int(quotes_ch.get("type", 0)) == 15:
                                        await discord_rest._request(
                                            "POST",
                                            f"/channels/{ch_id}/threads",
                                            {"name": "WT Live Cookie Expired", "message": {"content": warning_text}},
                                        )
                                    else:
                                        await discord_rest._request(
                                            "POST",
                                            f"/channels/{ch_id}/messages",
                                            {"content": warning_text},
                                        )
                                    store.set_state("quotes_cookie_alert_sent", "1")
                                    logger.warning("Posted one-time quotes cookie-expired alert in #%s.", quotes_ch.get("name"))
                            elif raw_count > 0 and alert_sent:
                                store.set_state("quotes_cookie_alert_sent", "0")
                    if not posts:
                        continue

                    if settings.seed_on_first_run and not store.category_has_posts(spec.key):
                        for post in posts:
                            store.mark_seen(post.post_id, spec.key, post.is_anime, lang_group=post.lang_group)
                        logger.info("Seeded %d existing posts for %r.", len(posts), spec.key)
                        continue

                    for post in posts:
                        if store.is_seen(post.post_id, post.lang_group):
                            continue
                        target = channel_map.get((spec.key, post.is_anime))
                        if target is None:
                            logger.warning(
                                "No channel mapped for (%s, anime=%s); skipping post %s.",
                                spec.key,
                                post.is_anime,
                                post.post_id,
                            )
                            continue
                        msg_id, thread_id = await discord_rest.publish_post(target, post)
                        if msg_id is not None or thread_id is not None:
                            store.mark_seen(
                                post_id=post.post_id,
                                category_key=spec.key,
                                is_anime=post.is_anime,
                                discord_message_id=msg_id,
                                discord_thread_id=thread_id,
                                lang_group=post.lang_group,
                            )
                        logger.info(
                            "Created thread %r (%s) in #%s for post %s (anime=%s)",
                            post.title,
                            thread_id,
                            target.get("name"),
                            post.post_id,
                            post.is_anime,
                        )
                except Exception:
                    logger.exception("Error processing category %s", spec.key)

                await asyncio.sleep(settings.category_delay_seconds)

            if store.get_state("reactions_backfilled") != "1":
                logger.info("Running one-time 👍 reaction backfill for existing posts...")
                await backfill_reactions(settings)
                store.set_state("reactions_backfilled", "1")
    finally:
        store.close()


async def backfill_reactions(settings: Settings) -> None:
    """Add 👍 reaction to any existing bot post in the 20 channels missing it."""
    async with aiohttp.ClientSession() as session:
        discord_rest = DiscordRestClient(session, settings.discord_token)
        me = await discord_rest._request("GET", "/users/@me")
        bot_id = str(me["id"])
        raw_channels = await discord_rest.get_guild_channels(settings.guild_id)
        channel_map = _resolve_channels_rest(raw_channels, settings)

        added = 0
        for ch in channel_map.values():
            ch_id = int(ch["id"])
            before: str | None = None
            while True:
                path = f"/channels/{ch_id}/messages?limit=100"
                if before:
                    path += f"&before={before}"
                msgs = await discord_rest._request("GET", path)
                if not msgs:
                    break

                for msg in msgs:
                    if str((msg.get("author") or {}).get("id")) != bot_id:
                        continue
                    if not msg.get("embeds"):
                        continue
                    has_thumbs_up = any(
                        (r.get("emoji") or {}).get("name") == "👍" and r.get("me")
                        for r in (msg.get("reactions") or [])
                    )
                    if has_thumbs_up:
                        continue
                    await discord_rest._request(
                        "PUT",
                        f"/channels/{ch_id}/messages/{msg['id']}/reactions/%F0%9F%91%8D/@me",
                    )
                    added += 1
                    await asyncio.sleep(0.3)

                if len(msgs) < 100:
                    break
                before = str(msgs[-1]["id"])

        logger.info("Backfilled 👍 reaction on %d existing messages.", added)
