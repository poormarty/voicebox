"""
RSS feed fetching, discovery, and article storage.

Uses Python's built-in xml.etree.ElementTree to parse RSS 2.0 and Atom 1.0
feeds — no external feedparser dependency needed.
"""

import xml.etree.ElementTree as ET
import requests
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Optional
from urllib.parse import quote_plus, urlparse
from sqlalchemy.orm import Session

from .database import Feed, Article

# XML namespaces used in feeds
_NS = {
    "atom":    "http://www.w3.org/2005/Atom",
    "content": "http://purl.org/rss/1.0/modules/content/",
    "dc":      "http://purl.org/dc/elements/1.1/",
    "media":   "http://search.yahoo.com/mrss/",
}


# --------------------------------------------------------------------------- #
# Common RSS path suffixes to probe when discovering feeds for a domain
# --------------------------------------------------------------------------- #
_FEED_PATHS = [
    "/feed", "/feed/", "/rss", "/rss/", "/atom.xml", "/feed.xml",
    "/rss.xml", "/index.xml", "/feeds/all.atom.xml", "/blog/feed",
]

# Pre-curated RSS feeds organised by topic keyword
_CURATED: dict[str, list[dict]] = {
    "technology": [
        {"url": "https://feeds.feedburner.com/TechCrunch",
         "title": "TechCrunch", "description": "Startup and technology news"},
        {"url": "https://www.theverge.com/rss/index.xml",
         "title": "The Verge", "description": "Technology, science, art and culture"},
        {"url": "https://www.wired.com/feed/rss",
         "title": "Wired", "description": "In-depth tech and culture coverage"},
    ],
    "ai": [
        {"url": "https://www.artificialintelligence-news.com/feed/",
         "title": "AI News", "description": "Artificial intelligence industry news"},
        {"url": "https://feeds.feedburner.com/TechCrunch",
         "title": "TechCrunch (AI)", "description": "AI-related TechCrunch stories"},
    ],
    "science": [
        {"url": "https://rss.nytimes.com/services/xml/rss/nyt/Science.xml",
         "title": "NYT Science", "description": "Science news from the New York Times"},
        {"url": "https://www.newscientist.com/feed/home/",
         "title": "New Scientist", "description": "Science and technology news"},
    ],
    "world": [
        {"url": "https://feeds.bbci.co.uk/news/world/rss.xml",
         "title": "BBC World News", "description": "International news from BBC"},
        {"url": "https://rss.nytimes.com/services/xml/rss/nyt/World.xml",
         "title": "NYT World", "description": "World news from The New York Times"},
    ],
    "business": [
        {"url": "https://rss.nytimes.com/services/xml/rss/nyt/Business.xml",
         "title": "NYT Business", "description": "Business and finance from NYT"},
        {"url": "https://feeds.bbci.co.uk/news/business/rss.xml",
         "title": "BBC Business", "description": "Business news from BBC"},
    ],
    "health": [
        {"url": "https://rss.nytimes.com/services/xml/rss/nyt/Health.xml",
         "title": "NYT Health", "description": "Health and wellness from NYT"},
        {"url": "https://feeds.bbci.co.uk/news/health/rss.xml",
         "title": "BBC Health", "description": "Health news from BBC"},
    ],
    "sports": [
        {"url": "https://feeds.bbci.co.uk/sport/rss.xml",
         "title": "BBC Sport", "description": "Sports news from BBC"},
    ],
    "politics": [
        {"url": "https://rss.nytimes.com/services/xml/rss/nyt/Politics.xml",
         "title": "NYT Politics", "description": "US politics from New York Times"},
        {"url": "https://feeds.bbci.co.uk/news/politics/rss.xml",
         "title": "BBC Politics", "description": "Political news from BBC"},
    ],
}


# --------------------------------------------------------------------------- #
# Date parsing
# --------------------------------------------------------------------------- #

def _parse_date_str(date_str: str) -> Optional[datetime]:
    """Parse an RFC-2822 or ISO-8601 date string into a datetime."""
    if not date_str:
        return None
    date_str = date_str.strip()
    # RFC-2822 (common in RSS)
    try:
        return parsedate_to_datetime(date_str).replace(tzinfo=None)
    except Exception:
        pass
    # ISO-8601 / Atom (strip timezone for simplicity)
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S",
                "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(date_str[:19], fmt)
        except ValueError:
            pass
    return None


def _xml_text(el, *tags) -> str:
    """Return text of the first matching sub-element, or ''."""
    for tag in tags:
        child = el.find(tag, _NS)
        if child is not None and child.text:
            return child.text.strip()
    return ""


def _parse_feed_xml(xml_bytes: bytes, url: str) -> dict:
    """
    Parse raw RSS 2.0 or Atom 1.0 XML bytes into a normalised dict.
    Returns: {url, title, description, entry_count, entries}
    Each entry is a dict: {title, link, summary, published}
    """
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise ValueError(f"XML parse error: {exc}")

    entries: list[dict] = []

    # ---- Atom 1.0 --------------------------------------------------------- #
    atom_ns = _NS["atom"]
    if root.tag == f"{{{atom_ns}}}feed" or root.tag == "feed":
        ns = f"{{{atom_ns}}}" if root.tag.startswith("{") else ""
        title = _xml_text(root, f"{ns}title") or url
        desc  = _xml_text(root, f"{ns}subtitle")
        for entry in root.findall(f"{ns}entry"):
            link_el = entry.find(f"{ns}link")
            link = ""
            if link_el is not None:
                link = link_el.get("href", "") or link_el.text or ""
            content = (
                _xml_text(entry, f"{ns}content")
                or _xml_text(entry, f"{ns}summary")
            )
            entries.append({
                "title":     _xml_text(entry, f"{ns}title") or "Untitled",
                "link":      link.strip(),
                "summary":   content,
                "published": _xml_text(entry, f"{ns}updated", f"{ns}published"),
            })

    # ---- RSS 2.0 ---------------------------------------------------------- #
    else:
        channel = root.find("channel") or root
        title = _xml_text(channel, "title") or url
        desc  = _xml_text(channel, "description")
        content_ns = _NS["content"]
        for item in channel.findall("item"):
            content = (
                _xml_text(item, f"{{{content_ns}}}encoded")
                or _xml_text(item, "description")
            )
            entries.append({
                "title":     _xml_text(item, "title") or "Untitled",
                "link":      _xml_text(item, "link"),
                "summary":   content,
                "published": _xml_text(item, "pubDate"),
            })

    if not entries:
        raise ValueError(f"No entries found in feed: {url}")

    return {
        "url":         url,
        "title":       title,
        "description": desc,
        "entry_count": len(entries),
        "entries":     entries,
    }


# --------------------------------------------------------------------------- #
# Feed info / validation
# --------------------------------------------------------------------------- #

_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; NewsletterBot/1.0)"}


def fetch_feed_info(url: str, timeout: int = 10) -> dict:
    """
    Fetch and parse a URL as an RSS/Atom feed.
    Returns dict with keys: url, title, description, entry_count, entries.
    Raises ValueError if the URL cannot be parsed as a valid feed.
    """
    try:
        resp = requests.get(url, timeout=timeout, headers=_HEADERS)
        resp.raise_for_status()
    except requests.RequestException as exc:
        raise ValueError(f"Could not fetch feed: {exc}")

    content_type = resp.headers.get("Content-Type", "")
    raw = resp.content

    # Reject obvious HTML pages that aren't feeds
    if b"<html" in raw[:500].lower() and b"<rss" not in raw[:500].lower() and b"<feed" not in raw[:500].lower():
        raise ValueError(f"URL returned an HTML page, not a feed: {url}")

    return _parse_feed_xml(raw, url)


# --------------------------------------------------------------------------- #
# Article storage
# --------------------------------------------------------------------------- #

def store_articles(db: Session, feed: Feed, entries: list) -> int:
    """
    Persist new articles from parsed feed entries (list of dicts).
    Returns the number of new articles stored.
    """
    new_count = 0
    for entry in entries:
        url = (entry.get("link") or "").strip()
        if not url:
            continue

        if db.query(Article).filter(Article.url == url).first():
            continue

        raw_content = entry.get("summary") or entry.get("description") or ""

        # Strip HTML to plain text for later summarisation
        plain = _strip_html(raw_content)

        article = Article(
            feed_id=feed.id,
            title=(entry.get("title") or "Untitled").strip(),
            url=url,
            published_at=_parse_date_str(entry.get("published") or ""),
            content=plain[:12_000],
        )
        db.add(article)
        new_count += 1

    feed.last_fetched = datetime.utcnow()
    db.commit()
    return new_count


def _strip_html(html: str) -> str:
    """Remove HTML tags, returning plain text."""
    try:
        from bs4 import BeautifulSoup
        return BeautifulSoup(html, "html.parser").get_text(separator=" ")
    except Exception:
        import re
        return re.sub(r"<[^>]+>", " ", html)


# --------------------------------------------------------------------------- #
# Feed updates
# --------------------------------------------------------------------------- #

def update_feed(db: Session, feed: Feed) -> dict:
    """Fetch and store the latest articles for a single feed."""
    info = fetch_feed_info(feed.url)
    new_count = store_articles(db, feed, info["entries"])

    # Refresh title / description from live feed
    if info["title"] and info["title"] != feed.url:
        feed.title = info["title"]
    if info["description"]:
        feed.description = info["description"]
    db.commit()

    return {"new_articles": new_count, "title": feed.title or feed.url}


def update_all_feeds(db: Session) -> dict[str, int]:
    """Refresh every active feed. Returns {feed_title: new_article_count}."""
    feeds = db.query(Feed).filter(Feed.is_active == True).all()
    results: dict[str, int] = {}
    for feed in feeds:
        try:
            res = update_feed(db, feed)
            results[res["title"]] = res["new_articles"]
        except Exception as exc:
            results[feed.title or feed.url] = 0
            print(f"[feeds] Error updating {feed.url}: {exc}")
    return results


# --------------------------------------------------------------------------- #
# Article retrieval
# --------------------------------------------------------------------------- #

def get_articles(
    db: Session,
    period_hours: int = 168,        # default: 7 days
    topics: Optional[list] = None,  # None / [] = all topics
    max_articles: int = 10,
) -> list[Article]:
    """
    Return recent articles ordered by published_at (newest first).
    Optionally filter by topic tags of the parent feed.
    """
    cutoff = datetime.utcnow() - timedelta(hours=period_hours)
    q = db.query(Article).filter(Article.fetched_at >= cutoff)

    if topics:
        feed_ids = [
            f.id for f in db.query(Feed).filter(Feed.topic.in_(topics)).all()
        ]
        if feed_ids:
            q = q.filter(Article.feed_id.in_(feed_ids))

    return q.order_by(Article.published_at.desc()).limit(max_articles).all()


# --------------------------------------------------------------------------- #
# Feed discovery
# --------------------------------------------------------------------------- #

def discover_feeds_for_query(query: str) -> list[dict]:
    """
    Search for RSS feeds about a topic/keyword.

    Strategy:
      1. Google News RSS (subscribed as a live feed)
      2. Curated list matched by keyword
    """
    results: list[dict] = []

    # ---- Google News RSS -------------------------------------------------- #
    gn_url = (
        f"https://news.google.com/rss/search"
        f"?q={quote_plus(query)}&hl=en-US&gl=US&ceid=US:en"
    )
    try:
        info = fetch_feed_info(gn_url, timeout=8)
        info["source"] = "Google News"
        results.append(info)
    except Exception:
        pass

    # ---- Curated feeds ---------------------------------------------------- #
    q_lower = query.lower()
    for topic, feeds in _CURATED.items():
        if topic in q_lower or q_lower in topic or any(
            word in topic for word in q_lower.split()
        ):
            for feed_info in feeds:
                entry = dict(feed_info)
                entry["source"] = "Curated"
                entry["entry_count"] = "—"
                results.append(entry)

    return results


def discover_feeds_for_domain(url: str) -> list[dict]:
    """
    Attempt to discover RSS feeds for a given website URL.
    Tries the URL directly, then common /feed paths, then HTML <link> tags.
    """
    results: list[dict] = []

    # Direct attempt
    try:
        info = fetch_feed_info(url, timeout=6)
        info["source"] = "Direct URL"
        results.append(info)
        return results
    except Exception:
        pass

    parsed = urlparse(url)
    base = f"{parsed.scheme}://{parsed.netloc}"

    # Common feed paths
    for path in _FEED_PATHS:
        candidate = base + path
        try:
            info = fetch_feed_info(candidate, timeout=5)
            if info["entry_count"] > 0:
                info["source"] = "Auto-detected"
                results.append(info)
        except Exception:
            pass

    # HTML <link> tag discovery
    try:
        resp = requests.get(
            url, timeout=6,
            headers={"User-Agent": "Mozilla/5.0 (compatible; RSSBot/1.0)"},
        )
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(resp.text, "html.parser")
        for link in soup.find_all(
            "link",
            type=["application/rss+xml", "application/atom+xml"],
        ):
            href = link.get("href", "").strip()
            if not href:
                continue
            if not href.startswith("http"):
                href = base.rstrip("/") + "/" + href.lstrip("/")
            try:
                info = fetch_feed_info(href, timeout=5)
                if info["entry_count"] > 0:
                    info["source"] = "HTML meta"
                    results.append(info)
            except Exception:
                pass
    except Exception:
        pass

    return results


def get_topics(db: Session) -> list[str]:
    """Return sorted list of distinct topic tags in the feeds table."""
    rows = db.query(Feed.topic).distinct().all()
    return sorted({r.topic for r in rows if r.topic})


# --------------------------------------------------------------------------- #
# Full article content fetching
# --------------------------------------------------------------------------- #

# CSS-selector priority list for extracting body text from article pages.
_CONTENT_SELECTORS = [
    "article",
    "main",
    "[role='main']",
    ".article-body",
    ".article-content",
    ".post-content",
    ".entry-content",
    ".story-body",
    ".content-body",
    "#article-body",
    "#main-content",
    ".post-body",
]

# Tags to strip before extracting text (noise / chrome elements)
_NOISE_TAGS = [
    "script", "style", "nav", "header", "footer",
    "aside", "figure", "figcaption", "noscript",
    "button", "form", "iframe",
]


def fetch_full_article(url: str, timeout: int = 12) -> str:
    """
    Fetch the full plain-text body of an article URL.

    Uses a cascade of CSS selectors to find the main content block.
    Returns an empty string on any error (caller falls back to RSS summary).
    """
    try:
        resp = requests.get(url, timeout=timeout, headers=_HEADERS)
        resp.raise_for_status()
    except Exception:
        return ""

    try:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(resp.content, "html.parser")

        # Strip noisy elements in-place
        for tag in soup.find_all(_NOISE_TAGS):
            tag.decompose()

        # Try semantic selectors first
        for sel in _CONTENT_SELECTORS:
            el = soup.select_one(sel)
            if el:
                text = el.get_text(separator=" ")
                words = text.split()
                if len(words) > 80:      # must contain meaningful content
                    return " ".join(words)[:15_000]

        # Fallback: entire body
        body = soup.find("body")
        if body:
            text = body.get_text(separator=" ")
            return " ".join(text.split())[:15_000]

    except Exception:
        pass

    return ""


def enrich_articles(
    db: Session,
    articles: list,
    max_workers: int = 3,
) -> int:
    """
    Fetch full article content for articles whose stored text is thin
    (shorter than 120 words, which is typical for RSS-only summaries).

    Returns the count of articles that were enriched.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    to_fetch = [a for a in articles if len((a.content or "").split()) < 120]
    if not to_fetch:
        return 0

    updated = 0
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        future_to_article = {
            pool.submit(fetch_full_article, a.url): a for a in to_fetch
        }
        for future in as_completed(future_to_article):
            article = future_to_article[future]
            try:
                content = future.result()
                if content and len(content.split()) > 80:
                    article.content = content
                    updated += 1
            except Exception:
                pass

    if updated:
        db.commit()
    return updated


# --------------------------------------------------------------------------- #
# OPML import / export
# --------------------------------------------------------------------------- #

def _xml_escape(s: str) -> str:
    return (
        s.replace("&", "&amp;")
         .replace('"', "&quot;")
         .replace("<", "&lt;")
         .replace(">", "&gt;")
    )


def export_opml(db: Session) -> str:
    """
    Serialise all active subscribed feeds to an OPML 2.0 XML string,
    grouped by topic folder.
    """
    from collections import defaultdict

    feeds = (
        db.query(Feed)
        .filter(Feed.is_active == True)
        .order_by(Feed.topic, Feed.title)
        .all()
    )

    by_topic: dict[str, list] = defaultdict(list)
    for feed in feeds:
        by_topic[feed.topic or "General"].append(feed)

    date_str = datetime.utcnow().strftime("%a, %d %b %Y %H:%M:%S +0000")
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<opml version="2.0">',
        "  <head>",
        "    <title>Newsletter Feeds</title>",
        f"    <dateCreated>{date_str}</dateCreated>",
        "  </head>",
        "  <body>",
    ]

    for topic, topic_feeds in sorted(by_topic.items()):
        t = _xml_escape(topic)
        lines.append(f'    <outline title="{t}" text="{t}">')
        for feed in topic_feeds:
            title = _xml_escape(feed.title or feed.url)
            url = _xml_escape(feed.url)
            lines.append(
                f'      <outline type="rss" title="{title}" text="{title}"'
                f' xmlUrl="{url}"/>'
            )
        lines.append("    </outline>")

    lines += ["  </body>", "</opml>"]
    return "\n".join(lines)


def import_opml(content: bytes, db: Session) -> tuple[int, int, list[str]]:
    """
    Parse an OPML file and subscribe to each RSS feed found.

    Handles both flat feeds and category-folder nesting.
    Returns (added_count, skipped_count, error_messages).
    """
    import xml.etree.ElementTree as ET

    try:
        root = ET.fromstring(content)
    except ET.ParseError as exc:
        raise ValueError(f"Invalid OPML XML: {exc}")

    body = root.find("body")
    if body is None:
        raise ValueError("OPML file has no <body> element.")

    added = 0
    skipped = 0
    errors: list[str] = []

    def _process(outline, category: str = "General") -> None:
        nonlocal added, skipped

        xml_url = (outline.get("xmlUrl") or outline.get("url") or "").strip()

        if xml_url:
            # This is a feed entry
            if db.query(Feed).filter(Feed.url == xml_url).first():
                skipped += 1
                return

            title = (
                outline.get("title") or outline.get("text") or xml_url
            )
            feed = Feed(url=xml_url, title=title, topic=category)
            db.add(feed)
            try:
                db.flush()
                # Best-effort: pre-fetch articles
                try:
                    info = fetch_feed_info(xml_url, timeout=10)
                    if info.get("title"):
                        feed.title = info["title"]
                    if info.get("description"):
                        feed.description = info["description"]
                    store_articles(db, feed, info.get("entries", []))
                except Exception:
                    pass
                added += 1
            except Exception as exc:
                db.rollback()
                errors.append(f"{xml_url}: {exc}")
        else:
            # Category folder — recurse into children
            cat = (
                outline.get("title") or outline.get("text") or category
            )
            for child in outline.findall("outline"):
                _process(child, category=cat)

    for outline in body.findall("outline"):
        _process(outline)

    try:
        db.commit()
    except Exception as exc:
        db.rollback()
        errors.append(f"Commit failed: {exc}")

    return added, skipped, errors
