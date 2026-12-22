"""Discord bot that polls WT Live and creates threads for new posts."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timezone

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks

from config import CATEGORIES, CategorySpec, Settings
from parser import ParsedPost
from scraper import WTLiveScraper
from storage import PostStore

logger = logging.getLogger(__name__)
_FOOTER_POST_ID_RE = re.compile(r"Post #(\d+)")


def _format_size(num_bytes: int | None) -> str:
    if num_bytes is None or num_bytes < 0:
        return "Unknown"
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024.0 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024.0
    return f"{num_bytes} B"


def build_post_embed(post: ParsedPost) -> discord.Embed:
    """Create a rich Discord embed for a WT Live post."""
    description = post.description_text
    if len(description) > 1800:
        description = description[:1797].rstrip() + "..."

    color = discord.Color.from_rgb(255, 105, 180) if post.is_anime else discord.Color.from_rgb(224, 90, 43)

    embed = discord.Embed(
        title=post.title,
        url=post.post_url,
        description=description or "*No description provided.*",
        color=color,
    )

    if post.created > 0:
        try:
            embed.timestamp = datetime.fromtimestamp(post.created, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            pass

    embed.set_author(
        name=post.author_name,
        icon_url=post.author_avatar if post.author_avatar else None,
    )

    if post.image_urls:
        embed.set_image(url=post.image_urls[0])

    if post.file_link:
        file_label = post.file_name or "Download"
        size_str = _format_size(post.file_size_bytes)
        embed.add_field(
            name="Download",
            value=f"[{file_label}]({post.file_link}) ({size_str})",
            inline=False,
        )

    embed.add_field(
        name="Stats",
        value=f"❤️ {post.likes}  |  👁️ {post.views}  |  ⬇️ {post.downloads}",
        inline=True,
    )
    embed.add_field(
        name="Info",
        value=f"Type: `{post.post_type}`  |  Lang: `{post.language}`",
        inline=True,
    )
    embed.set_footer(text=f"WT Live • Post #{post.post_id}")
    return embed


class WTLiveBot(discord.Client):
    """Discord client that routes WT Live posts into category channels and creates threads."""

    def __init__(self, settings: Settings) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(intents=intents)
        self.settings = settings
        self.store = PostStore(settings.database_path)
        self.scraper = WTLiveScraper(
            base_url=settings.wt_live_base_url,
            cookie=settings.wt_live_cookie,
            languages=settings.wt_live_languages,
            anime_hashtags=settings.anime_hashtags,
            anime_keywords=settings.anime_keywords,
            scrape_since_ts=settings.scrape_since_ts,
            max_pages=settings.max_pages_per_category,
        )
        self.http_session: aiohttp.ClientSession | None = None
        # Maps (category_key, is_anime) -> TextChannel | ForumChannel
        self.channel_map: dict[tuple[str, bool], discord.TextChannel | discord.ForumChannel] = {}
        self.tree = app_commands.CommandTree(self)
        self._register_commands()

    def _register_commands(self) -> None:
        @self.tree.command(
            name="move-anime",
            description="Move this bot-created thread to the Anime category",
        )
        @app_commands.default_permissions(manage_threads=True)
        async def move_anime(interaction: discord.Interaction) -> None:
            await self._handle_move_anime(interaction)

        @self.tree.command(
            name="rescrape",
            description="Re-scrape this post from WT Live and repost it cleanly",
        )
        @app_commands.default_permissions(manage_threads=True)
        async def rescrape(interaction: discord.Interaction) -> None:
            await self._handle_rescrape(interaction)

    async def _handle_rescrape(self, interaction: discord.Interaction) -> None:
        if not isinstance(interaction.channel, discord.Thread):
            await interaction.response.send_message(
                "Run `/rescrape` inside a post thread created by the bot.",
                ephemeral=True,
            )
            return

        old_thread = interaction.channel
        record = self.store.get_by_thread_id(old_thread.id)
        if record is None:
            await interaction.response.send_message(
                "This thread was not found in the bot's database.",
                ephemeral=True,
            )
            return

        if not self.channel_map:
            self._resolve_channels()

        category_key = str(record["category_key"])
        spec = next((c for c in CATEGORIES if c.key == category_key), None)
        if spec is None:
            await interaction.response.send_message(
                f"Unknown category `{category_key}`.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        if self.http_session is None:
            self.http_session = aiohttp.ClientSession()

        post = await self.scraper.fetch_single_post(
            self.http_session,
            spec,
            int(record["post_id"]),
        )
        if post is None:
            await interaction.followup.send(
                f"Could not find post `{record['post_id']}` in recent WT Live pages.",
                ephemeral=True,
            )
            return

        is_anime = bool(record["is_anime"]) or post.is_anime
        old_parent = old_thread.parent
        old_message_id = record["discord_message_id"]

        # Prefer editing the starter message in-place so the forum post, comments, and reactions stay intact
        if old_message_id and isinstance(old_parent, (discord.TextChannel, discord.ForumChannel)):
            msg_container = old_thread if isinstance(old_parent, discord.ForumChannel) else old_parent
            try:
                starter_msg = await msg_container.fetch_message(int(old_message_id))
                new_embed = build_post_embed(post)
                if is_anime:
                    new_embed.color = discord.Color.from_rgb(255, 105, 180)
                if post.image_urls:
                    sep = "&" if "?" in post.image_urls[0] else "?"
                    new_embed.set_image(url=f"{post.image_urls[0]}{sep}r={int(time.time())}")

                edit_kwargs: dict[str, object] = {"embed": new_embed}
                if isinstance(old_parent, discord.ForumChannel):
                    preview: str | None = None
                    if not post.image_urls and post.description_text:
                        preview = post.description_text.strip()
                        if len(preview) > 500:
                            preview = preview[:497].rstrip() + "..."
                    edit_kwargs["content"] = preview

                await starter_msg.edit(**edit_kwargs)  # type: ignore[arg-type]
                await interaction.followup.send(
                    "Updated this post in-place (comments and reactions kept).",
                    ephemeral=True,
                )
                return
            except discord.HTTPException:
                logger.warning("Could not edit starter message %s in-place; falling back to repost.", old_message_id)

        target_channel = self.channel_map.get((category_key, is_anime))
        if target_channel is None:
            await interaction.followup.send(
                f"No channel mapped for (`{category_key}`, anime={is_anime}).",
                ephemeral=True,
            )
            return

        new_msg_id, new_thread_id = await self._publish_post(target_channel, post)
        if new_msg_id is None and new_thread_id is None:
            await interaction.followup.send("Failed to repost to Discord.", ephemeral=True)
            return

        self.store.update_location(
            post_id=post.post_id,
            is_anime=is_anime,
            discord_message_id=new_msg_id,
            discord_thread_id=new_thread_id,
        )

        new_mention = f"<#{new_thread_id}>" if new_thread_id else "the channel"
        await interaction.followup.send(f"Re-scraped and reposted to {new_mention}.", ephemeral=True)

        try:
            await old_thread.delete()
            if old_message_id and isinstance(old_parent, discord.TextChannel):
                old_msg = await old_parent.fetch_message(int(old_message_id))
                await old_msg.delete()
        except discord.HTTPException:
            logger.warning("Re-scraped post %s, but could not delete old thread/message.", post.post_id)

    async def _handle_move_anime(self, interaction: discord.Interaction) -> None:
        if not isinstance(interaction.channel, discord.Thread):
            await interaction.response.send_message(
                "Run `/move-anime` inside a post thread created by the bot.",
                ephemeral=True,
            )
            return

        old_thread = interaction.channel
        record = self.store.get_by_thread_id(old_thread.id)
        if record is None:
            await interaction.response.send_message(
                "This thread was not found in the bot's database.",
                ephemeral=True,
            )
            return

        if record["is_anime"]:
            await interaction.response.send_message(
                "This post is already in the Anime category.",
                ephemeral=True,
            )
            return

        if not self.channel_map:
            self._resolve_channels()

        category_key = str(record["category_key"])
        target_channel = self.channel_map.get((category_key, True))
        if target_channel is None:
            await interaction.response.send_message(
                f"No Anime channel mapped for category `{category_key}`.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)

        old_parent = old_thread.parent
        old_message_id = record["discord_message_id"]
        old_message: discord.Message | None = None
        embed: discord.Embed | None = None

        if isinstance(old_parent, (discord.TextChannel, discord.ForumChannel)) and old_message_id:
            msg_container = old_thread if isinstance(old_parent, discord.ForumChannel) else old_parent
            try:
                old_message = await msg_container.fetch_message(int(old_message_id))
                if old_message.embeds:
                    embed = old_message.embeds[0].copy()
                    embed.color = discord.Color.from_rgb(255, 105, 180)
            except discord.HTTPException:
                logger.warning("Could not fetch starter message %s for thread %s", old_message_id, old_thread.id)

        if embed is None:
            embed = discord.Embed(
                title=old_thread.name,
                description=f"Moved from {old_thread.mention}",
                color=discord.Color.from_rgb(255, 105, 180),
            )

        bot_contents: list[str] = []
        user_comments: list[tuple[str, str | None, str]] = []
        member_cache: dict[int, discord.Member | None] = {}
        async for msg in old_thread.history(limit=100, oldest_first=True):
            if old_message_id and msg.id == int(old_message_id):
                continue
            if msg.type not in (discord.MessageType.default, discord.MessageType.reply):
                continue
            if self.user and msg.author.id == self.user.id:
                if msg.content:
                    bot_contents.append(msg.content)
                continue

            parts: list[str] = []
            if msg.content:
                parts.append(msg.content)
            for att in msg.attachments:
                parts.append(att.url)
            body = "\n".join(parts).strip()
            if body:
                author_obj: discord.User | discord.Member = msg.author
                if not isinstance(author_obj, discord.Member) and old_thread.guild is not None:
                    uid = author_obj.id
                    if uid not in member_cache:
                        cached = old_thread.guild.get_member(uid)
                        if cached is None:
                            try:
                                cached = await old_thread.guild.fetch_member(uid)
                            except discord.HTTPException:
                                cached = None
                        member_cache[uid] = cached
                    if member_cache[uid] is not None:
                        author_obj = member_cache[uid]  # type: ignore[assignment]

                user_comments.append(
                    (
                        author_obj.display_name,
                        author_obj.display_avatar.url if author_obj.display_avatar else None,
                        body[:1900],
                    )
                )

        try:
            if isinstance(target_channel, discord.ForumChannel):
                created = await target_channel.create_thread(
                    name=old_thread.name,
                    auto_archive_duration=4320,
                    embed=embed,
                )
                new_thread = created.thread
                new_message = created.message
            else:
                new_message = await target_channel.send(embed=embed)
                new_thread = await new_message.create_thread(
                    name=old_thread.name,
                    auto_archive_duration=4320,
                )

            for content in bot_contents:
                await new_thread.send(content)

            if user_comments:
                webhook: discord.Webhook | None = None
                try:
                    existing = await target_channel.webhooks()
                    webhook = discord.utils.get(existing, name="WT-Live-Comment-Mover")
                    if webhook is None:
                        webhook = await target_channel.create_webhook(name="WT-Live-Comment-Mover")
                except discord.HTTPException:
                    webhook = None

                for author_name, avatar_url, body in user_comments:
                    if webhook is not None:
                        try:
                            await webhook.send(
                                content=body,
                                username=author_name[:80],
                                avatar_url=avatar_url,
                                thread=new_thread,
                                allowed_mentions=discord.AllowedMentions.none(),
                            )
                            continue
                        except discord.HTTPException:
                            pass
                    await new_thread.send(
                        f"💬 **{author_name}**: {body}"[:2000],
                        allowed_mentions=discord.AllowedMentions.none(),
                    )

            self.store.update_location(
                post_id=int(record["post_id"]),
                is_anime=True,
                discord_message_id=new_message.id,
                discord_thread_id=new_thread.id,
            )

            await interaction.followup.send(
                f"Moved post to {new_thread.mention}.",
                ephemeral=True,
            )

            try:
                await old_thread.delete()
                if old_message is not None and not isinstance(old_parent, discord.ForumChannel):
                    await old_message.delete()
            except discord.HTTPException:
                logger.warning("Moved post %s, but lacked permissions to delete old thread/message.", record["post_id"])
        except discord.HTTPException as exc:
            logger.exception("Failed moving thread %s to Anime channel", old_thread.id)
            await interaction.followup.send(f"Failed to move post: {exc}", ephemeral=True)

    async def setup_hook(self) -> None:
        self.http_session = aiohttp.ClientSession()
        guild_obj = discord.Object(id=self.settings.guild_id)
        self.tree.copy_global_to(guild=guild_obj)
        await self.tree.sync(guild=guild_obj)
        self.poll_loop.change_interval(seconds=self.settings.poll_interval_seconds)
        self.poll_loop.start()

    async def close(self) -> None:
        self.poll_loop.cancel()
        if self.http_session and not self.http_session.closed:
            await self.http_session.close()
        self.store.close()
        await super().close()

    async def on_ready(self) -> None:
        logger.info("Logged in to Discord as %s (ID: %s)", self.user, self.user.id if self.user else "?")
        self._resolve_channels()

    def _resolve_channels(self) -> None:
        guild = self.get_guild(self.settings.guild_id)
        if guild is None:
            logger.error("Guild ID %s not found. Is the bot in the server?", self.settings.guild_id)
            return

        normal_cat = discord.utils.find(
            lambda c: self.settings.normal_category_name.lower() in c.name.lower(),
            guild.categories,
        )
        anime_cat = discord.utils.find(
            lambda c: self.settings.anime_category_name.lower() in c.name.lower(),
            guild.categories,
        )

        if normal_cat is None:
            logger.error("Normal Discord category %r not found.", self.settings.normal_category_name)
        if anime_cat is None:
            logger.error("Anime Discord category %r not found.", self.settings.anime_category_name)

        self.channel_map.clear()
        for spec in CATEGORIES:
            if normal_cat is not None:
                ch = self._find_channel_in_category(normal_cat, spec)
                if ch is not None:
                    self.channel_map[(spec.key, False)] = ch
                else:
                    logger.warning("Missing normal channel for %r in %r", spec.key, normal_cat.name)

            if anime_cat is not None:
                ch = self._find_channel_in_category(anime_cat, spec)
                if ch is not None:
                    self.channel_map[(spec.key, True)] = ch
                else:
                    logger.warning("Missing anime channel for %r in %r", spec.key, anime_cat.name)

        logger.info("Resolved %d / %d target Discord channels.", len(self.channel_map), len(CATEGORIES) * 2)

    @staticmethod
    def _find_channel_in_category(
        category: discord.CategoryChannel,
        spec: CategorySpec,
    ) -> discord.TextChannel | discord.ForumChannel | None:
        prefix = spec.channel_prefix.lower()
        for channel in category.channels:
            if isinstance(channel, (discord.TextChannel, discord.ForumChannel)):
                if prefix in channel.name.lower():
                    return channel
        return None

    @tasks.loop(seconds=120)
    async def poll_loop(self) -> None:
        if not self.channel_map:
            self._resolve_channels()
        if not self.channel_map or self.http_session is None:
            return

        for spec in CATEGORIES:
            try:
                await self._process_category(spec)
            except Exception:
                logger.exception("Error processing category %s", spec.key)
            await asyncio.sleep(self.settings.category_delay_seconds)

    @poll_loop.before_loop
    async def before_poll_loop(self) -> None:
        await self.wait_until_ready()
        if not self.channel_map:
            self._resolve_channels()
        await self._sync_existing_threads_to_db()

    async def _sync_existing_threads_to_db(self) -> None:
        """Record any existing Discord threads missing from posted.db so they are never duplicated."""
        guild = self.get_guild(self.settings.guild_id)
        if guild is None or not self.channel_map:
            return

        channel_meta: dict[int, tuple[str, bool, discord.TextChannel | discord.ForumChannel]] = {
            ch.id: (cat_key, is_anime, ch)
            for (cat_key, is_anime), ch in self.channel_map.items()
        }

        candidates: list[discord.Thread] = [
            th for th in guild.threads if th.parent_id in channel_meta
        ]
        for _, _, ch in channel_meta.values():
            try:
                async for th in ch.archived_threads(limit=50):
                    candidates.append(th)
            except discord.HTTPException:
                pass

        synced = 0
        for th in candidates:
            if th.parent_id is None or self.store.get_by_thread_id(th.id) is not None:
                continue
            cat_key, is_anime, parent_ch = channel_meta[th.parent_id]
            try:
                msg_container = th if isinstance(parent_ch, discord.ForumChannel) else parent_ch
                starter = await msg_container.fetch_message(th.id)
                if not starter.embeds:
                    continue
                footer_text = (starter.embeds[0].footer.text or "") if starter.embeds[0].footer else ""
                match = _FOOTER_POST_ID_RE.search(footer_text)
                if not match:
                    continue
                post_id = int(match.group(1))
                self.store.mark_seen(
                    post_id=post_id,
                    category_key=cat_key,
                    is_anime=is_anime,
                    discord_message_id=starter.id,
                    discord_thread_id=th.id,
                )
                synced += 1
            except discord.HTTPException:
                continue

        if synced:
            logger.info("Startup scan synced %d existing Discord threads into posted.db.", synced)

    async def _check_quotes_cookie_status(self) -> None:
        raw_count = self.scraper.last_page0_counts.pop("quotes", None)
        if raw_count is None:
            return

        alert_sent = self.store.get_state("quotes_cookie_alert_sent") == "1"
        if raw_count == 0 and not alert_sent:
            target = self.channel_map.get(("quotes", False))
            if target is not None:
                warning_text = (
                    "⚠️ Could not scrape **Quotes** — your `WT_LIVE_COOKIE` may be missing or expired. "
                    "Update `WT_LIVE_COOKIE` to resume scraping quotes."
                )
                try:
                    if isinstance(target, discord.ForumChannel):
                        await target.create_thread(name="WT Live Cookie Expired", content=warning_text)
                    else:
                        await target.send(warning_text)
                    self.store.set_state("quotes_cookie_alert_sent", "1")
                    logger.warning("Posted one-time quotes cookie-expired alert in #%s.", target.name)
                except discord.HTTPException:
                    logger.exception("Failed to send quotes cookie-expired alert.")
        elif raw_count > 0 and alert_sent:
            self.store.set_state("quotes_cookie_alert_sent", "0")

    async def _process_category(self, spec: CategorySpec) -> None:
        assert self.http_session is not None
        posts = await self.scraper.fetch_category(
            self.http_session,
            spec,
            is_seen=self.store.is_seen,
        )
        if spec.key == "quotes":
            await self._check_quotes_cookie_status()
        if not posts:
            return

        is_first_seed = (
            self.settings.seed_on_first_run
            and not self.store.category_has_posts(spec.key)
        )
        if is_first_seed:
            for post in posts:
                self.store.mark_seen(post.post_id, spec.key, post.is_anime, lang_group=post.lang_group)
            logger.info(
                "Seeded %d existing posts for %r without posting (SEED_ON_FIRST_RUN=true).",
                len(posts),
                spec.key,
            )
            return

        for post in posts:
            if self.store.is_seen(post.post_id, post.lang_group):
                continue

            target_channel = self.channel_map.get((spec.key, post.is_anime))
            if target_channel is None:
                logger.warning(
                    "No channel mapped for (%s, anime=%s); skipping post %s.",
                    spec.key,
                    post.is_anime,
                    post.post_id,
                )
                continue

            msg_id, thread_id = await self._publish_post(target_channel, post)
            if msg_id is not None or thread_id is not None:
                self.store.mark_seen(
                    post_id=post.post_id,
                    category_key=spec.key,
                    is_anime=post.is_anime,
                    discord_message_id=msg_id,
                    discord_thread_id=thread_id,
                    lang_group=post.lang_group,
                )

    async def _publish_post(
        self,
        channel: discord.TextChannel | discord.ForumChannel,
        post: ParsedPost,
    ) -> tuple[int | None, int | None]:
        embed = build_post_embed(post)
        try:
            if isinstance(channel, discord.ForumChannel):
                preview: str | None = None
                if not post.image_urls and post.description_text:
                    preview = post.description_text.strip()
                    if len(preview) > 500:
                        preview = preview[:497].rstrip() + "..."
                created = await channel.create_thread(
                    name=post.title,
                    content=preview,
                    auto_archive_duration=4320,
                    embed=embed,
                )
                thread = created.thread
                message = created.message
            else:
                message = await channel.send(embed=embed)
                thread = await message.create_thread(
                    name=post.title,
                    auto_archive_duration=4320,
                )

            if not isinstance(channel, discord.ForumChannel):
                try:
                    await message.add_reaction("👍")
                except discord.HTTPException:
                    logger.warning("Could not add 👍 reaction to message %s (check Add Reactions permission).", message.id)

            # Post hashtags + extra preview images (or WT Live link) inside the thread
            tags_line = " ".join(post.hashtags)
            if len(tags_line) > 1800:
                tags_line = tags_line[:1797].rstrip() + "..."

            if len(post.image_urls) > 1:
                if tags_line:
                    await thread.send(tags_line)
                for img_url in post.image_urls[1:10]:
                    await thread.send(img_url)
            else:
                starter = f"🔗 View on WT Live: <{post.post_url}>"
                if tags_line:
                    starter = f"{starter}\n{tags_line}"
                await thread.send(starter)

            logger.info(
                "Created thread %r (%s) in #%s for post %s (anime=%s)",
                thread.name,
                thread.id,
                channel.name,
                post.post_id,
                post.is_anime,
            )
            return message.id, thread.id
        except discord.HTTPException:
            logger.exception(
                "Discord API error posting %s to #%s",
                post.post_id,
                channel.name,
            )
            return None, None
