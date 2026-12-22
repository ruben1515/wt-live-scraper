"""HTTP client for fetching posts from live.warthunder.com `get_regular/` endpoints."""

from __future__ import annotations

from dataclasses import replace
import asyncio
import logging
import re
from typing import Any, Callable

import aiohttp

from config import CategorySpec
from parser import ParsedPost, parse_post

logger = logging.getLogger(__name__)


class WTLiveScraper:
    """Fetches and parses posts from live.warthunder.com."""

    def __init__(
        self,
        base_url: str = "https://live.warthunder.com",
        cookie: str = "",
        languages: tuple[str, ...] = ("en", "ru"),
        anime_hashtags: tuple[str, ...] = ("#anime",),
        anime_keywords: tuple[str, ...] = (),
        scrape_since_ts: int = 0,
        max_pages: int = 50,
        page_delay_seconds: float = 0.3,
        timeout_seconds: int = 20,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.cookie = cookie
        self.languages = tuple(lang.strip().lower() for lang in languages if lang.strip()) or ("en",)
        self.anime_hashtags = anime_hashtags
        self.anime_keywords = anime_keywords
        self.scrape_since_ts = max(0, scrape_since_ts)
        self.max_pages = max(1, max_pages)
        self.page_delay_seconds = max(0.0, page_delay_seconds)
        self.timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        self.last_page0_counts: dict[str, int] = {}

    def is_after_cutoff(self, post: ParsedPost) -> bool:
        """Return True if the post was created at or after `scrape_since_ts`."""
        if self.scrape_since_ts <= 0 or post.created <= 0:
            return True
        return post.created >= self.scrape_since_ts

    def _cookie_for_lang(self, lang: str) -> str:
        if not self.cookie:
            return f"lang={lang}"
        if re.search(r"(?:^|;\s*)lang=[^;]*", self.cookie):
            return re.sub(r"(^|;\s*)lang=[^;]*", rf"\1lang={lang}", self.cookie)
        return f"lang={lang}; {self.cookie}"

    def _build_headers(self, category: CategorySpec, lang: str = "en") -> dict[str, str]:
        return {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": f"{self.base_url}/feed/{category.key}/",
            "Cookie": self._cookie_for_lang(lang),
        }

    async def _fetch_raw_list(
        self,
        session: aiohttp.ClientSession,
        category: CategorySpec,
        page: int = 0,
        search_string: str | None = None,
        lang: str = "en",
    ) -> list[dict[str, Any]]:
        url = f"{self.base_url}/api/feed/get_regular/"
        headers = self._build_headers(category, lang=lang)
        form_data: dict[str, str] = {
            "content": category.api_content,
            "page": str(page),
        }
        if search_string:
            form_data["searchString"] = search_string

        async with session.post(
            url,
            headers=headers,
            data=form_data,
            timeout=self.timeout,
        ) as resp:
            if resp.status != 200:
                logger.warning(
                    "WT Live returned HTTP %s for %s (lang=%s, page=%s)",
                    resp.status,
                    category.key,
                    lang,
                    page,
                )
                return []

            payload: dict[str, Any] = await resp.json(content_type=None)

        if payload.get("status") != "OK":
            logger.warning(
                "Unexpected API status for %s (lang=%s, page=%s): %r",
                category.key,
                lang,
                page,
                payload.get("status"),
            )
            return []

        raw_list = (payload.get("data") or {}).get("list") or []
        items = [item for item in raw_list if isinstance(item, dict)]
        if page == 0 and not search_string:
            prev = self.last_page0_counts.get(category.key, 0)
            self.last_page0_counts[category.key] = max(prev, len(items))
        return items

    async def _fetch_anime_ids(
        self,
        session: aiohttp.ClientSession,
        category: CategorySpec,
        min_created_ts: int,
        lang: str,
    ) -> set[int]:
        """Collect post IDs matching anime hashtags back to `min_created_ts` for a language."""
        anime_ids: set[int] = set()
        pages_limit = self.max_pages if self.scrape_since_ts > 0 else 1

        for tag in self.anime_hashtags:
            for page in range(pages_limit):
                items = await self._fetch_raw_list(
                    session,
                    category,
                    page=page,
                    search_string=tag,
                    lang=lang,
                )
                if not items:
                    break

                reached_older = False
                for item in items:
                    if item.get("id") is not None:
                        anime_ids.add(int(item["id"]))
                    created = int(item.get("created") or 0)
                    if min_created_ts > 0 and created > 0 and created < min_created_ts and not item.get("isPinned"):
                        reached_older = True

                if reached_older:
                    break
                if page + 1 < pages_limit and self.page_delay_seconds > 0:
                    await asyncio.sleep(self.page_delay_seconds)

        return anime_ids

    async def _upgrade_video_thumbnail(
        self,
        session: aiohttp.ClientSession,
        post: ParsedPost,
    ) -> ParsedPost:
        """Upgrade YouTube hqdefault.jpg to maxresdefault.jpg when available."""
        if not post.image_urls:
            return post
        first = post.image_urls[0]
        if "i.ytimg.com/" not in first or "hqdefault.jpg" not in first:
            return post
        maxres = first.replace("hqdefault.jpg", "maxresdefault.jpg")
        try:
            async with session.head(maxres, timeout=self.timeout) as resp:
                if resp.status == 200:
                    return replace(post, image_urls=(maxres,) + post.image_urls[1:])
        except Exception:
            pass
        return post

    async def fetch_category(
        self,
        session: aiohttp.ClientSession,
        category: CategorySpec,
        is_seen: Callable[[int, int | None], bool] | None = None,
    ) -> list[ParsedPost]:
        """Fetch unseen posts for a category across all configured languages, oldest-first."""
        pages_limit = self.max_pages if self.scrape_since_ts > 0 else 1
        self.last_page0_counts.pop(category.key, None)

        # Keyed by lang_group (falling back to post_id) so bilingual posts aren't duplicated
        selected_by_dedup_key: dict[int, tuple[dict[str, Any], bool]] = {}

        for lang in self.languages:
            lang_raw_by_id: dict[int, dict[str, Any]] = {}
            for page in range(pages_limit):
                page_items = await self._fetch_raw_list(session, category, page=page, lang=lang)
                if not page_items:
                    break

                reached_cutoff = False
                for raw in page_items:
                    if raw.get("visible") is False or raw.get("id") is None:
                        continue
                    raw_id = int(raw["id"])
                    lang_group = int(raw["lang_group"]) if raw.get("lang_group") is not None else None
                    created = int(raw.get("created") or 0)
                    is_pinned = bool(raw.get("isPinned"))

                    if self.scrape_since_ts > 0 and created > 0 and created < self.scrape_since_ts:
                        if not is_pinned:
                            reached_cutoff = True
                        continue

                    if is_seen is not None and is_seen(raw_id, lang_group):
                        if not is_pinned:
                            reached_cutoff = True
                        continue

                    lang_raw_by_id.setdefault(raw_id, raw)

                if reached_cutoff:
                    break
                if page + 1 < pages_limit and self.page_delay_seconds > 0:
                    await asyncio.sleep(self.page_delay_seconds)

            if not lang_raw_by_id:
                continue

            created_values = [
                int(r.get("created") or 0)
                for r in lang_raw_by_id.values()
                if int(r.get("created") or 0) > 0
            ]
            min_created_ts = min(created_values) if created_values else self.scrape_since_ts
            anime_ids = await self._fetch_anime_ids(session, category, min_created_ts, lang=lang)

            for raw_id, raw in lang_raw_by_id.items():
                dedup_key = int(raw["lang_group"]) if raw.get("lang_group") is not None else raw_id
                if dedup_key not in selected_by_dedup_key:
                    selected_by_dedup_key[dedup_key] = (raw, raw_id in anime_ids)

        posts: list[ParsedPost] = []
        for raw, is_anime_match in selected_by_dedup_key.values():
            try:
                parsed = parse_post(
                    raw,
                    base_url=self.base_url,
                    anime_hashtags=self.anime_hashtags,
                    anime_keywords=self.anime_keywords,
                    force_anime=is_anime_match,
                )
                if self.is_after_cutoff(parsed):
                    parsed = await self._upgrade_video_thumbnail(session, parsed)
                    posts.append(parsed)
            except Exception:
                logger.exception("Failed to parse post in %s: %r", category.key, raw.get("id"))

        # Sort chronologically (oldest first, newest last)
        posts.sort(key=lambda p: (p.created, p.post_id))
        return posts

    async def fetch_single_post(
        self,
        session: aiohttp.ClientSession,
        category: CategorySpec,
        post_id: int,
    ) -> ParsedPost | None:
        """Find and parse a single post by ID across configured languages."""
        for lang in self.languages:
            for page in range(self.max_pages):
                page_items = await self._fetch_raw_list(session, category, page=page, lang=lang)
                if not page_items:
                    break
                for raw in page_items:
                    if raw.get("id") is not None and int(raw["id"]) == post_id:
                        anime_ids = await self._fetch_anime_ids(
                            session,
                            category,
                            int(raw.get("created") or 0),
                            lang=lang,
                        )
                        parsed = parse_post(
                            raw,
                            base_url=self.base_url,
                            anime_hashtags=self.anime_hashtags,
                            anime_keywords=self.anime_keywords,
                            force_anime=(post_id in anime_ids),
                        )
                        return await self._upgrade_video_thumbnail(session, parsed)
                if page + 1 < self.max_pages and self.page_delay_seconds > 0:
                    await asyncio.sleep(self.page_delay_seconds)
        return None
