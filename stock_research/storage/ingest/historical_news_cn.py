"""Find dated A-share news for an explicitly requested historical window."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import httpx

from stock_research.storage.ingest import make_event_id, make_keys
from stock_research.storage.ingest.akshare_cn import lookup_cn_stock_name

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_NEWS_FEED_URL = "https://news.google.com/rss/search"
HistoricalNewsRow = tuple[str, str, datetime, str, str, str, str, str, list[str]]


def _google_news(query: str) -> list[dict[str, str]]:
    response = httpx.get(
        _NEWS_FEED_URL,
        params={"q": query, "hl": "zh-CN", "gl": "CN", "ceid": "CN:zh-Hans"},
        timeout=httpx.Timeout(10, connect=5),
    )
    response.raise_for_status()
    channel = ElementTree.fromstring(response.content).find("channel")
    if channel is None:
        raise ValueError("Invalid news feed")
    return [
        {
            "title": item.findtext("title", ""),
            "url": item.findtext("link", ""),
            "published_at": item.findtext("pubDate", ""),
            "source": item.findtext("source", "") or "Google News",
        }
        for item in channel.findall("item")
    ]


def _publication_time(value: str) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        try:
            stamp = parsedate_to_datetime(value)
        except (ValueError, OverflowError):
            return None
    if stamp.tzinfo is not None:
        try:
            return stamp.astimezone(_SHANGHAI).replace(tzinfo=None)
        except OverflowError:
            return None
    return stamp


def fetch_historical_cn_news(
    symbol: str, name: str | None, start: date, end: date,
) -> tuple[list[HistoricalNewsRow], bool]:
    """Return rows for DuckDB and whether the primary source failed without a usable fallback."""
    if not name or name == symbol:
        try:
            name = lookup_cn_stock_name(symbol)
        except Exception:
            name = None
    keyword = (name or symbol).replace('"', " ").strip() or symbol
    # Search with a buffer for source time zones, then enforce Shanghai dates on every result.
    after = start - timedelta(days=1) if start > date.min else start
    before = end + timedelta(days=min(2, (date.max - end).days))
    query = f'"{keyword}" after:{after} before:{before}'
    source_failed = False
    try:
        results = _google_news(query)
    except (httpx.HTTPError, ElementTree.ParseError, ValueError):
        from stock_research.mcp_server.web_tools import web_search

        source_failed = True
        results = web_search(query, max_results=25, search_type="news")

    keys = make_keys("CN", symbol, name)
    keywords_json = json.dumps(keys, ensure_ascii=False)
    rows = []
    seen_titles = set()
    seen_urls = set()
    for result in results:
        published = _publication_time(result.get("published_at", "").strip())
        title = result["title"].strip()
        url = result["url"].strip()
        source = result.get("source", "").strip()
        if source and title.endswith(f" - {source}"):
            title = title[: -(len(source) + 3)].strip()
        if published is None or not start <= published.date() <= end or not title:
            continue
        if not url.startswith(("https://", "http://")) or title in seen_titles or url in seen_urls:
            continue
        seen_titles.add(title)
        seen_urls.add(url)
        event_id = make_event_id("historical_cn_news", f"{symbol}:{url}")
        rows.append((event_id, symbol, published, title, result.get("snippet", "").strip(), url,
                     f"historical_news:{source or 'web'}", keywords_json, keys))
    return rows, source_failed and not rows
