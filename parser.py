"""HTML parsing, hashtag extraction, and post normalization for WT Live."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from bs4 import BeautifulSoup, NavigableString, Tag


DISCORD_THREAD_NAME_LIMIT = 100
_HASHTAG_RE = re.compile(r"#[\w\u0080-\uffff]+", re.UNICODE)


@dataclass(frozen=True)
class ParsedPost:
    post_id: int
    lang_group: int | None
    language: str
    post_type: str
    created: int
    author_name: str
    author_avatar: str | None
    post_url: str
    title: str
    description_text: str
    hashtags: tuple[str, ...]
    is_anime: bool
    image_urls: tuple[str, ...]
    file_name: str | None
    file_link: str | None
    file_size_bytes: int | None
    likes: int
    views: int
    downloads: int


def _html_to_discord_text(html: str) -> tuple[str, list[str]]:
    """Convert WT Live HTML description to clean text and collect hashtags."""
    if not html:
        return "", []

    soup = BeautifulSoup(html, "html.parser")
    hashtags: list[str] = []

    for anchor in soup.find_all("a"):
        classes = anchor.get("class") or []
        text = anchor.get_text(strip=True)
        if "WTL-Embed-Hashtag" in classes and text.startswith("#"):
            hashtags.append(text.lower())
            anchor.replace_with(f"{text} ")
            continue

        href = anchor.get("href") or ""
        if href.startswith("//"):
            href = f"https:{href}"
        if text and href and text != href and "WTL-Embed-Mention" not in classes:
            anchor.replace_with(f"[{text}]({href})")
        else:
            anchor.replace_with(text)

    for br in soup.find_all("br"):
        br.replace_with("\n")

    paragraphs: list[str] = []
    top_blocks = soup.find_all("p", recursive=False)
    if top_blocks:
        for p in top_blocks:
            chunk = _render_inline(p).strip()
            if chunk:
                paragraphs.append(chunk)
        text_out = "\n\n".join(paragraphs)
    else:
        text_out = _render_inline(soup).strip()

    # Also capture any plain-text hashtags not wrapped in <a>
    for match in _HASHTAG_RE.findall(text_out):
        lowered = match.lower()
        if lowered not in hashtags:
            hashtags.append(lowered)

    # Collapse excessive blank lines
    text_out = re.sub(r"\n{3,}", "\n\n", text_out).strip()
    return text_out, hashtags


def _render_inline(node: Tag | NavigableString) -> str:
    if isinstance(node, NavigableString):
        return str(node)

    parts: list[str] = []
    for child in node.children:
        parts.append(_render_inline(child))
    inner = "".join(parts)

    tag_name = (node.name or "").lower()
    if tag_name in ("b", "strong") and inner.strip():
        return f"**{inner.strip()}**"
    if tag_name in ("i", "em") and inner.strip():
        return f"*{inner.strip()}*"
    if tag_name == "u" and inner.strip():
        return f"__{inner.strip()}__"
    return inner


def _build_thread_title(description_text: str, author_name: str, post_id: int) -> str:
    """Build a clean Discord thread title (max 100 chars)."""
    for raw_line in description_text.splitlines():
        # Strip markdown emphasis and hashtags to check if line has meaningful title text
        cleaned = re.sub(r"[*_`~]", "", raw_line).strip()
        without_tags = _HASHTAG_RE.sub("", cleaned).strip(" -|•·:")
        if without_tags:
            candidate = cleaned
            if len(candidate) > DISCORD_THREAD_NAME_LIMIT:
                return candidate[: DISCORD_THREAD_NAME_LIMIT - 1].rstrip() + "…"
            return candidate

    fallback = f"{author_name} — Post #{post_id}"
    if len(fallback) > DISCORD_THREAD_NAME_LIMIT:
        return fallback[: DISCORD_THREAD_NAME_LIMIT - 1].rstrip() + "…"
    return fallback


def _matches_anime_keyword(
    description_text: str,
    hashtags: list[str],
    anime_keywords: tuple[str, ...],
) -> bool:
    """Return True if any configured anime keyword or extra hashtag matches."""
    if not anime_keywords:
        return False
    hashtag_set = set(hashtags)
    for kw in anime_keywords:
        lowered = kw.strip().lower()
        if not lowered:
            continue
        if lowered.startswith("#"):
            if lowered in hashtag_set:
                return True
        elif re.search(rf"(?i)\b{re.escape(lowered)}\b", description_text):
            return True
    return False


def parse_post(
    raw: dict[str, Any],
    base_url: str = "https://live.warthunder.com",
    anime_hashtags: tuple[str, ...] = ("#anime",),
    anime_keywords: tuple[str, ...] = (),
    force_anime: bool = False,
) -> ParsedPost:
    """Normalize a single post item from `get_regular/` into a ParsedPost."""
    post_id = int(raw["id"])
    lang_group = int(raw["lang_group"]) if raw.get("lang_group") is not None else None
    language = str(raw.get("language") or "en")
    post_type = str(raw.get("type") or "unknown")
    created = int(raw.get("created") or 0)

    author = raw.get("author") or {}
    author_name = str(author.get("nickname") or "Unknown")
    author_avatar = author.get("avatar") or None

    description_html = str(raw.get("description") or "")
    description_text, hashtags = _html_to_discord_text(description_html)

    anime_set = {tag.lower() for tag in anime_hashtags}
    is_anime = (
        force_anime
        or any(tag in anime_set for tag in hashtags)
        or _matches_anime_keyword(description_text, hashtags, anime_keywords)
    )

    images_raw = raw.get("images") or []
    image_urls_list = [
        str(img["src"]).replace("_lq/", "_mq/")
        for img in images_raw
        if isinstance(img, dict) and img.get("src")
    ]
    if not image_urls_list:
        video_info = raw.get("video_info")
        if isinstance(video_info, dict) and video_info.get("image"):
            v_img = str(video_info["image"]).replace("mqdefault.jpg", "hqdefault.jpg")
            image_urls_list.append(v_img)
    image_urls = tuple(image_urls_list)

    file_raw = raw.get("file") if isinstance(raw.get("file"), dict) else None
    file_name = str(file_raw["name"]) if file_raw and file_raw.get("name") else None
    file_link = str(file_raw["link"]) if file_raw and file_raw.get("link") else None
    file_size_bytes = int(file_raw["size"]) if file_raw and file_raw.get("size") is not None else None

    url_id = lang_group if lang_group is not None else post_id
    post_url = f"{base_url.rstrip('/')}/post/{url_id}/{language}/"
    title = _build_thread_title(description_text, author_name, post_id)

    return ParsedPost(
        post_id=post_id,
        lang_group=lang_group,
        language=language,
        post_type=post_type,
        created=created,
        author_name=author_name,
        author_avatar=author_avatar,
        post_url=post_url,
        title=title,
        description_text=description_text,
        hashtags=tuple(hashtags),
        is_anime=is_anime,
        image_urls=image_urls,
        file_name=file_name,
        file_link=file_link,
        file_size_bytes=file_size_bytes,
        likes=int(raw.get("likes") or 0),
        views=int(raw.get("views") or 0),
        downloads=int(raw.get("downloads") or 0),
    )
