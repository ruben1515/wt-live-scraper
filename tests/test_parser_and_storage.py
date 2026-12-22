"""Unit tests for WT Live post parsing, anime routing, and SQLite deduplication."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from config import CategorySpec
from parser import parse_post
from scraper import WTLiveScraper
from storage import PostStore


SAMPLE_NORMAL_POST = {
    "lang_group": 1200771,
    "id": 1253918,
    "language": "en",
    "type": "camouflage",
    "created": 1797893177,
    "visible": True,
    "author": {
        "id": 90604378,
        "nickname": "TestAuthor",
        "avatar": "https://cdn-live.warthunder.com/uploads/avatar.jpg",
    },
    "likes": 6,
    "views": 55,
    "downloads": 6,
    "description": (
        '<p>F-35 skins inspired by Transformers.</p>'
        '<p><a href="//live.warthunder.com/?q=%23camouflage" class="WTL-Embed-Hashtag">#camouflage</a>'
        '<a href="//live.warthunder.com/?q=%23f35" class="WTL-Embed-Hashtag">#f35</a></p>'
    ),
    "images": [
        {"id": 1, "src": "https://cdn-live.warthunder.com/img1.png"},
        {"id": 2, "src": "https://cdn-live.warthunder.com/img2.png"},
    ],
    "file": {
        "id": 3,
        "name": "TFP_F35.zip",
        "link": "https://live.warthunder.com/dl/abc/",
        "size": 116931412,
    },
}

SAMPLE_ANIME_POST = {
    "id": 1253881,
    "language": "en",
    "type": "camouflage",
    "created": 1797884778,
    "visible": True,
    "author": {"id": 87058164, "nickname": "AnimeCreator"},
    "likes": 9,
    "views": 88,
    "downloads": 9,
    "description": (
        "<p><b>T-90M Custom Skin</b></p>"
        '<p><a href="//live.warthunder.com/?q=%23T90M" class="WTL-Embed-Hashtag">#T90M</a> '
        '<a href="//live.warthunder.com/?q=%23Anime" class="WTL-Embed-Hashtag">#Anime</a></p>'
    ),
    "images": [{"id": 10, "src": "https://cdn-live.warthunder.com/anime1.png"}],
}


class ParserAndStorageTests(unittest.TestCase):
    def test_normal_post_not_marked_anime(self) -> None:
        parsed = parse_post(SAMPLE_NORMAL_POST)
        self.assertEqual(parsed.post_id, 1253918)
        self.assertFalse(parsed.is_anime)
        self.assertEqual(parsed.title, "F-35 skins inspired by Transformers.")
        self.assertEqual(parsed.post_url, "https://live.warthunder.com/post/1200771/en/")
        self.assertEqual(len(parsed.image_urls), 2)
        self.assertEqual(parsed.file_name, "TFP_F35.zip")
        self.assertIn("#camouflage", parsed.hashtags)

    def test_lq_image_upgraded_to_mq(self) -> None:
        raw = {
            "id": 555,
            "images": [{"src": "https://cdn-live.warthunder.com/uploads/a8/ba/22/hash_lq/cover.png"}],
        }
        parsed = parse_post(raw)
        self.assertEqual(
            parsed.image_urls[0],
            "https://cdn-live.warthunder.com/uploads/a8/ba/22/hash_mq/cover.png",
        )

    def test_anime_hashtag_case_insensitive(self) -> None:
        parsed = parse_post(SAMPLE_ANIME_POST)
        self.assertTrue(parsed.is_anime)
        self.assertEqual(parsed.title, "T-90M Custom Skin")
        self.assertIsNone(parsed.file_link)

    def test_thread_title_truncation(self) -> None:
        long_post = {
            "id": 999,
            "description": "<p>" + ("A" * 150) + "</p>",
            "author": {"nickname": "Tester"},
        }
        parsed = parse_post(long_post)
        self.assertLessEqual(len(parsed.title), 100)
        self.assertTrue(parsed.title.endswith("…"))

    def test_post_store_deduplication(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "posted.db"
            store = PostStore(str(db_path))
            try:
                self.assertFalse(store.is_seen(1253918))
                self.assertFalse(store.category_has_posts("camouflages"))

                store.mark_seen(1253918, "camouflages", is_anime=False, discord_message_id=111, discord_thread_id=222)
                self.assertTrue(store.is_seen(1253918))
                self.assertTrue(store.category_has_posts("camouflages"))
                self.assertFalse(store.category_has_posts("images"))
            finally:
                store.close()

    def test_scrape_since_cutoff_filter(self) -> None:
        cutoff = 1_800_000_000
        scraper = WTLiveScraper(scrape_since_ts=cutoff)
        after = parse_post({"id": 1, "created": cutoff + 300})
        exact = parse_post({"id": 2, "created": cutoff})
        before = parse_post({"id": 3, "created": cutoff - 1})

        self.assertTrue(scraper.is_after_cutoff(after))
        self.assertTrue(scraper.is_after_cutoff(exact))
        self.assertFalse(scraper.is_after_cutoff(before))

        unlimited = WTLiveScraper(scrape_since_ts=0)
        self.assertTrue(unlimited.is_after_cutoff(before))

    def test_pagination_orders_oldest_to_newest_and_stops_at_cutoff(self) -> None:
        cutoff = 1_800_000_000
        scraper = WTLiveScraper(scrape_since_ts=cutoff, max_pages=5, page_delay_seconds=0)
        cat = CategorySpec(key="camouflages", api_content="camouflage", channel_prefix="camouflages")

        page0 = [
            {"id": 103, "created": cutoff + 300, "visible": True, "description": "<p>Newest</p>"},
            {"id": 102, "created": cutoff + 200, "visible": True, "description": "<p>Middle</p>"},
        ]
        page1 = [
            {"id": 101, "created": cutoff + 100, "visible": True, "description": "<p>Oldest in range</p>"},
            {"id": 100, "created": cutoff - 10, "visible": True, "description": "<p>Before cutoff</p>"},
        ]
        anime_page0 = [{"id": 102, "created": cutoff + 200}]

        async def fake_fetch(session, category, page=0, search_string=None, lang="en"):
            if search_string == "#anime":
                return anime_page0 if page == 0 else []
            if lang != "en":
                return []
            return page0 if page == 0 else (page1 if page == 1 else [])

        scraper._fetch_raw_list = AsyncMock(side_effect=fake_fetch)  # type: ignore[method-assign]
        posts = asyncio.run(scraper.fetch_category(None, cat))  # type: ignore[arg-type]

        self.assertEqual([p.post_id for p in posts], [101, 102, 103])
        self.assertFalse(posts[0].is_anime)
        self.assertTrue(posts[1].is_anime)
        self.assertFalse(posts[2].is_anime)

    def test_pagination_stops_when_seen(self) -> None:
        cutoff = 1_800_000_000
        scraper = WTLiveScraper(scrape_since_ts=cutoff, max_pages=5, page_delay_seconds=0)
        cat = CategorySpec(key="camouflages", api_content="camouflage", channel_prefix="camouflages")

        page0 = [
            {"id": 203, "created": cutoff + 300, "visible": True, "description": "<p>New</p>"},
            {"id": 202, "created": cutoff + 200, "visible": True, "description": "<p>Already seen</p>"},
        ]
        page1_called = False

        async def fake_fetch(session, category, page=0, search_string=None, lang="en"):
            nonlocal page1_called
            if search_string == "#anime":
                return []
            if lang != "en":
                return []
            if page == 0:
                return page0
            page1_called = True
            return [{"id": 201, "created": cutoff + 100, "visible": True, "description": "<p>Should not fetch</p>"}]

        scraper._fetch_raw_list = AsyncMock(side_effect=fake_fetch)  # type: ignore[method-assign]
        posts = asyncio.run(scraper.fetch_category(None, cat, is_seen=lambda pid, lg=None: pid == 202))  # type: ignore[arg-type]

        self.assertFalse(page1_called)
        self.assertEqual([p.post_id for p in posts], [203])

    def test_multi_language_dedups_by_lang_group(self) -> None:
        cutoff = 1_800_000_000
        scraper = WTLiveScraper(
            languages=("en", "ru"),
            scrape_since_ts=cutoff,
            max_pages=2,
            page_delay_seconds=0,
        )
        cat = CategorySpec(key="quotes", api_content="quote", channel_prefix="quotes")

        async def fake_fetch(session, category, page=0, search_string=None, lang="en"):
            if search_string == "#anime" or page > 0:
                return []
            if lang == "en":
                return [{"id": 301, "lang_group": 9001, "language": "en", "created": cutoff + 100, "visible": True}]
            if lang == "ru":
                return [
                    {"id": 302, "lang_group": 9001, "language": "ru", "created": cutoff + 100, "visible": True},
                    {"id": 303, "lang_group": 9002, "language": "ru", "created": cutoff + 200, "visible": True},
                ]
            return []

        scraper._fetch_raw_list = AsyncMock(side_effect=fake_fetch)  # type: ignore[method-assign]
        posts = asyncio.run(scraper.fetch_category(None, cat))  # type: ignore[arg-type]

        self.assertEqual([(p.post_id, p.language) for p in posts], [(301, "en"), (303, "ru")])

    def test_fetch_single_post_finds_target_id(self) -> None:
        scraper = WTLiveScraper(languages=("en",), max_pages=3, page_delay_seconds=0)
        cat = CategorySpec(key="camouflages", api_content="camouflage", channel_prefix="camouflages")

        async def fake_fetch(session, category, page=0, search_string=None, lang="en"):
            if search_string:
                return []
            if page == 0:
                return [{"id": 501, "created": 1000}]
            if page == 1:
                return [{"id": 502, "created": 900, "description": "<p>Maus.</p>"}]
            return []

        scraper._fetch_raw_list = AsyncMock(side_effect=fake_fetch)  # type: ignore[method-assign]
        found = asyncio.run(scraper.fetch_single_post(None, cat, 502))  # type: ignore[arg-type]
        self.assertIsNotNone(found)
        assert found is not None
        self.assertEqual(found.post_id, 502)
        self.assertEqual(found.title, "Maus.")

    def test_video_info_thumbnail_extracted_and_upgraded(self) -> None:
        raw = {
            "id": 1254063,
            "type": "video",
            "images": [],
            "video_info": {
                "type": "youtube",
                "image": "https://i.ytimg.com/vi/xkKBRKhCUPo/mqdefault.jpg",
            },
        }
        parsed = parse_post(raw)
        self.assertEqual(
            parsed.image_urls,
            ("https://i.ytimg.com/vi/xkKBRKhCUPo/hqdefault.jpg",),
        )

    def test_anime_keywords_and_db_move(self) -> None:
        raw = {
            "id": 1253930,
            "lang_group": 1200783,
            "description": '<p>Super AMX-30 "Scarlett" — a 4K anime livery.</p>',
        }
        without_kw = parse_post(raw, anime_keywords=())
        self.assertFalse(without_kw.is_anime)

        with_kw = parse_post(raw, anime_keywords=("anime", "#animeskin"))
        self.assertTrue(with_kw.is_anime)

        with tempfile.TemporaryDirectory() as tmpdir:
            store = PostStore(str(Path(tmpdir) / "posted.db"))
            try:
                store.mark_seen(1253930, "camouflages", is_anime=False, discord_message_id=10, discord_thread_id=20)
                rec = store.get_by_thread_id(20)
                self.assertIsNotNone(rec)
                assert rec is not None
                self.assertFalse(rec["is_anime"])

                store.update_location(1253930, is_anime=True, discord_message_id=30, discord_thread_id=40)
                self.assertIsNone(store.get_by_thread_id(20))
                moved = store.get_by_thread_id(40)
                self.assertIsNotNone(moved)
                assert moved is not None
                self.assertTrue(moved["is_anime"])
                self.assertEqual(moved["discord_message_id"], 30)

                self.assertIsNone(store.get_state("quotes_cookie_alert_sent"))
                store.set_state("quotes_cookie_alert_sent", "1")
                self.assertEqual(store.get_state("quotes_cookie_alert_sent"), "1")
                store.set_state("quotes_cookie_alert_sent", "0")
                self.assertEqual(store.get_state("quotes_cookie_alert_sent"), "0")
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
