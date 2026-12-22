"""SQLite persistence for tracking already-scraped WT Live posts."""

from __future__ import annotations

import sqlite3
from pathlib import Path


class PostStore:
    """Tracks seen post IDs per category to prevent duplicate Discord threads."""

    def __init__(self, db_path: str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path)
        self._init_schema()

    def _init_schema(self) -> None:
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS seen_posts (
                post_id INTEGER PRIMARY KEY,
                lang_group INTEGER,
                category_key TEXT NOT NULL,
                is_anime INTEGER NOT NULL DEFAULT 0,
                discord_message_id INTEGER,
                discord_thread_id INTEGER,
                seen_at INTEGER NOT NULL DEFAULT (strftime('%s', 'now'))
            )
            """
        )
        # Migrate existing DBs that were created before lang_group existed
        cols = {row[1] for row in self._conn.execute("PRAGMA table_info(seen_posts)").fetchall()}
        if "lang_group" not in cols:
            self._conn.execute("ALTER TABLE seen_posts ADD COLUMN lang_group INTEGER")

        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_seen_posts_category ON seen_posts(category_key)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_seen_posts_thread ON seen_posts(discord_thread_id)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_seen_posts_lang_group ON seen_posts(lang_group)"
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bot_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        self._conn.commit()

    def is_seen(self, post_id: int, lang_group: int | None = None) -> bool:
        if lang_group is not None:
            cur = self._conn.execute(
                "SELECT 1 FROM seen_posts WHERE post_id = ? OR lang_group = ? LIMIT 1",
                (post_id, lang_group),
            )
        else:
            cur = self._conn.execute(
                "SELECT 1 FROM seen_posts WHERE post_id = ? LIMIT 1",
                (post_id,),
            )
        return cur.fetchone() is not None

    def category_has_posts(self, category_key: str) -> bool:
        cur = self._conn.execute(
            "SELECT 1 FROM seen_posts WHERE category_key = ? LIMIT 1",
            (category_key,),
        )
        return cur.fetchone() is not None

    def mark_seen(
        self,
        post_id: int,
        category_key: str,
        is_anime: bool,
        discord_message_id: int | None = None,
        discord_thread_id: int | None = None,
        lang_group: int | None = None,
    ) -> None:
        self._conn.execute(
            """
            INSERT OR IGNORE INTO seen_posts (
                post_id, lang_group, category_key, is_anime, discord_message_id, discord_thread_id
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (post_id, lang_group, category_key, int(is_anime), discord_message_id, discord_thread_id),
        )
        self._conn.commit()

    def get_by_thread_id(self, thread_id: int) -> dict[str, int | str | bool | None] | None:
        cur = self._conn.execute(
            """
            SELECT post_id, category_key, is_anime, discord_message_id, discord_thread_id
            FROM seen_posts
            WHERE discord_thread_id = ?
            LIMIT 1
            """,
            (thread_id,),
        )
        row = cur.fetchone()
        if row is None:
            return None
        return {
            "post_id": int(row[0]),
            "category_key": str(row[1]),
            "is_anime": bool(row[2]),
            "discord_message_id": int(row[3]) if row[3] is not None else None,
            "discord_thread_id": int(row[4]) if row[4] is not None else None,
        }

    def update_location(
        self,
        post_id: int,
        is_anime: bool,
        discord_message_id: int | None,
        discord_thread_id: int | None,
    ) -> None:
        self._conn.execute(
            """
            UPDATE seen_posts
            SET is_anime = ?, discord_message_id = ?, discord_thread_id = ?
            WHERE post_id = ?
            """,
            (int(is_anime), discord_message_id, discord_thread_id, post_id),
        )
        self._conn.commit()

    def get_state(self, key: str) -> str | None:
        cur = self._conn.execute(
            "SELECT value FROM bot_state WHERE key = ? LIMIT 1",
            (key,),
        )
        row = cur.fetchone()
        return str(row[0]) if row is not None else None

    def set_state(self, key: str, value: str) -> None:
        self._conn.execute(
            """
            INSERT INTO bot_state (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, value),
        )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()
