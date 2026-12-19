"""Stage 1: fetch feeds and normalise entries into Items."""

from __future__ import annotations

import logging
import re
import statistics
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from typing import Optional

import feedparser

from . import http
from .config import Source
from .models import Item

log = logging.getLogger(__name__)

_POINTS_RE = re.compile(r"Points:\s*(\d+)", re.I)


@dataclass
class FeedResult:
    source: Source
    items: list[Item] = field(default_factory=list)
    error: Optional[str] = None
    feed_title: Optional[str] = None
    final_url: Optional[str] = None

    @property
    def ok(self) -> bool:
        return self.error is None

    @property
    def last_post(self) -> Optional[datetime]:
        dates = [i.published for i in self.items if i.published]
        return max(dates) if dates else None


def _entry_date(entry) -> Optional[datetime]:
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        t = entry.get(key)
        if t:
            return datetime(*t[:6], tzinfo=timezone.utc)
    return None


def _entry_content(entry) -> Optional[str]:
    contents = entry.get("content") or []
    best = max((c.get("value", "") for c in contents), key=len, default="")
    return best or None


def parse_entries(source: Source, parsed) -> list[Item]:
    items = []
    for entry in parsed.entries:
        url = entry.get("link")
        title = (entry.get("title") or "").strip()
        if not url or not title:
            continue
        summary = entry.get("summary")
        points = None
        if summary:
            m = _POINTS_RE.search(summary)
            if m:
                points = int(m.group(1))
        items.append(
            Item(
                source=source,
                title=title,
                url=url,
                published=_entry_date(entry),
                author=entry.get("author"),
                content_html=_entry_content(entry),
                summary_html=summary,
                points=points,
            )
        )
    return items


def fetch_source(source: Source) -> FeedResult:
    """Fetch one feed, trying fallback URLs in order. Never raises: errors are
    reported on the result."""
    result = FeedResult(source=source)
    urls = [u for u in [source.url, *source.fallback_urls] if u]
    if not urls:
        result.error = "no feed URL configured"
        return result
    errors = []
    for url in urls:
        try:
            resp = http.get(url)
        except Exception as e:  # noqa: BLE001 - fail soft on any network error
            errors.append(f"{url}: {e}")
            continue
        parsed = feedparser.parse(resp.content)
        if parsed.bozo and not parsed.entries:
            errors.append(f"{url}: not a feed: {parsed.get('bozo_exception', 'parse error')}")
            continue
        result.final_url = resp.url
        result.feed_title = parsed.feed.get("title")
        result.items = parse_entries(source, parsed)
        if source.popularity == "substack" and result.items:
            result.items = apply_substack_popularity(source, result.items, resp.url)
        if url != source.url:
            log.info("%s: used fallback %s", source.name, url)
        if not result.items:
            result.error = "feed has 0 items"
        return result
    result.error = "fetch failed: " + " | ".join(errors)
    return result


def _post_key(url: str) -> str:
    parts = urlsplit(url)
    return parts.netloc.lower().removeprefix("www.") + parts.path.rstrip("/")


def substack_likes(feed_url: str) -> tuple[dict[str, int], list[int]]:
    """Likes (reactions + restacks) per post URL from a Substack publication's
    archive, plus a baseline: likes of posts old enough to have settled."""
    parts = urlsplit(feed_url)
    resp = http.get(f"{parts.scheme}://{parts.netloc}/api/v1/archive?sort=new&limit=25",
                    headers={**http.HEADERS, "Accept": "application/json"})
    data = resp.json()
    posts = data.get("posts", data) if isinstance(data, dict) else data
    likes, settled = {}, []
    cutoff = datetime.now(timezone.utc) - timedelta(days=3)
    for p in posts:
        n = int(p.get("reaction_count") or 0) + int(p.get("restacks") or 0)
        if p.get("canonical_url"):
            likes[_post_key(p["canonical_url"])] = n
        try:
            when = datetime.fromisoformat(p["post_date"].replace("Z", "+00:00"))
        except (KeyError, ValueError, AttributeError):
            continue
        if when < cutoff and p.get("type", "newsletter") == "newsletter":
            settled.append(n)
    return likes, settled


def apply_substack_popularity(source: Source, items: list[Item], feed_url: str) -> list[Item]:
    """Set item.points to the post's likes; with popular_factor, keep only posts
    well above the publication's usual (median) likes. Fails open on errors."""
    try:
        likes, settled = substack_likes(feed_url)
    except Exception as e:  # noqa: BLE001 - the feed still works without likes
        log.warning("%s: no like counts (%s)", source.name, e)
        return [] if source.popular_factor else items
    for item in items:
        item.points = likes.get(_post_key(item.url))
    if not source.popular_factor:
        return items
    usual = statistics.median(settled) if len(settled) >= 5 else None
    if usual is None:
        log.warning("%s: too few posts to judge popularity", source.name)
        return []
    bar = max(1, source.popular_factor * usual)
    kept = [i for i in items if i.points is not None and i.points >= bar]
    log.info("%s: %d of %d posts popular (>= %d likes, usual %d)",
             source.name, len(kept), len(items), bar, usual)
    return kept
