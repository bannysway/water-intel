"""RSS (feedparser) and web (crawl4ai with httpx fallback) fetching module."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urljoin, urlsplit

import feedparser
import httpx
from bs4 import BeautifulSoup
from markdownify import markdownify as md

from .config import SourceConfig, ensure_runtime_dirs, make_item_id, normalize_url
from .dedupe import find_duplicate, signature
from .state import StateDB

logger = logging.getLogger(__name__)

_DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

_NOISE_TITLE_RE = re.compile(
    r"^(首页|更多|返回|上一页|下一页|登录|注册|关于我们|联系我们|网站声明|版权声明|隐私政策|English|中文|有色金属期现价格指数)$"
    r"|生意社关于BPI指数和行业指数的样本调整公告",
    re.I,
)


def _clean_markdown(text: str, max_chars: int = 3000) -> str:
    """Collapse excessive whitespace and truncate to max_chars."""
    if not text:
        return ""
    # Drop markdown image tags to save tokens
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
    # Collapse repeated blank lines and trailing spaces
    lines = [ln.strip() for ln in text.splitlines()]
    cleaned: list[str] = []
    blank_run = 0
    for ln in lines:
        if not ln:
            blank_run += 1
            if blank_run <= 1:
                cleaned.append("")
            continue
        blank_run = 0
        cleaned.append(ln)
    result = "\n".join(cleaned).strip()
    if len(result) > max_chars:
        result = result[:max_chars].rstrip() + "\n...(truncated)"
    return result


def _html_to_markdown(html_text: str, max_chars: int = 3000) -> str:
    soup = BeautifulSoup(html_text, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "header", "footer", "nav", "aside"]):
        tag.decompose()
    # Drop common navigation/menu containers before extracting body
    for sel in (".nav", ".navbar", ".header", ".footer", ".sidebar", ".top-nav", ".breadcrumb", "#nav", "#header", "#footer"):
        for node in soup.select(sel):
            node.decompose()
    main = (
        soup.find("article")
        or soup.select_one(".article-content, .news-content, .detail-content, .content_text, .TRS_Editor, #content, .main-content")
        or soup.find("main")
        or soup.body
        or soup
    )
    raw_md = md(str(main), heading_style="ATX", strip=["img"])
    return _clean_markdown(raw_md, max_chars=max_chars)


def _parse_entry_date(entry: Any) -> str | None:
    for key in ("published", "updated", "created"):
        val = entry.get(key)
        if not val:
            continue
        try:
            dt = parsedate_to_datetime(str(val))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone().isoformat(timespec="seconds")
        except (ValueError, TypeError):
            pass
    for key in ("published_parsed", "updated_parsed"):
        tp = entry.get(key)
        if tp:
            try:
                dt = datetime(*tp[:6], tzinfo=timezone.utc)
                return dt.astimezone().isoformat(timespec="seconds")
            except (ValueError, TypeError):
                pass
    return None


async def _fetch_html_httpx(url: str, timeout: int) -> str:
    async with httpx.AsyncClient(
        headers=_DEFAULT_HEADERS,
        timeout=httpx.Timeout(timeout),
        follow_redirects=True,
    ) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        # Handle legacy GBK/GB2312 Chinese government/industry sites
        content_type = resp.headers.get("content-type", "").lower()
        if "gb" in content_type or (
            resp.encoding and resp.encoding.lower() in ("iso-8859-1", "latin-1")
        ):
            raw = resp.content
            for enc in ("utf-8", "gb18030", "gbk"):
                try:
                    return raw.decode(enc)
                except UnicodeDecodeError:
                    continue
        return resp.text


async def _crawl_url_crawl4ai(url: str, timeout: int) -> tuple[str | None, str | None]:
    """Fetch URL with crawl4ai, returning (html, markdown). Raises on failure."""
    ensure_runtime_dirs()
    from crawl4ai import AsyncWebCrawler, BrowserConfig, CacheMode, CrawlerRunConfig

    browser_cfg = BrowserConfig(headless=True, verbose=False)
    run_cfg = CrawlerRunConfig(
        cache_mode=CacheMode.BYPASS,
        page_timeout=timeout * 1000,
        verbose=False,
    )
    async with AsyncWebCrawler(config=browser_cfg) as crawler:
        result = await asyncio.wait_for(
            crawler.arun(url=url, config=run_cfg),
            timeout=timeout + 5,
        )
        if not result.success:
            raise RuntimeError(result.error_message or "crawl4ai returned success=False")
        md_obj = result.markdown
        md_text = getattr(md_obj, "raw_markdown", None) or (str(md_obj) if md_obj else "")
        return result.html, md_text


async def _fetch_page(
    url: str,
    timeout: int,
    use_crawl4ai: bool = True,
) -> tuple[str, str, str]:
    """Fetch a webpage and return (html, markdown, engine_used)."""
    if use_crawl4ai:
        try:
            html_text, md_text = await _crawl_url_crawl4ai(url, timeout)
            if html_text:
                return html_text, md_text or "", "crawl4ai"
        except Exception as exc:
            logger.warning("crawl4ai failed for %s (%s); falling back to httpx", url, exc)
    html_text = await _fetch_html_httpx(url, timeout)
    return html_text, "", "httpx"


def _extract_links_from_listing(
    html_text: str,
    base_url: str,
    max_items: int,
) -> list[dict[str, str]]:
    """Extract plausible news/article links from a listing page."""
    soup = BeautifulSoup(html_text, "html.parser")
    for tag in soup(["script", "style", "noscript", "footer", "nav"]):
        tag.decompose()

    base_host = urlsplit(base_url).netloc.lower()
    seen: set[str] = set()
    candidates: list[dict[str, str]] = []

    for a in soup.find_all("a", href=True):
        href = str(a["href"]).strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        title = " ".join(a.get_text(" ", strip=True).split())
        if len(title) < 10 or len(title) > 120:
            continue
        if _NOISE_TITLE_RE.match(title):
            continue
        abs_url = urljoin(base_url, href)
        parts = urlsplit(abs_url)
        if parts.scheme not in ("http", "https"):
            continue
        norm = normalize_url(abs_url)
        if norm == normalize_url(base_url) or norm in seen:
            continue

        # Prefer links pointing to same host or containing article-like paths/dates
        is_same_host = parts.netloc.lower() == base_host
        has_article_hint = bool(
            re.search(r"(\d{4}[-/]?\d{2}|\d{5,}|/news/\d+|detail-\d+|\.s?html?$)", parts.path, re.I)
        )
        if not (is_same_host and has_article_hint):
            continue

        seen.add(norm)
        candidates.append({"title": title, "url": norm})
        if len(candidates) >= max_items:
            break

    return candidates


async def fetch_rss_source(
    source: SourceConfig,
    db: StateDB,
    use_crawl4ai: bool = True,
    dup_pool: list[tuple[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Fetch a single RSS/Atom source via httpx + feedparser."""
    stat: dict[str, Any] = {
        "source_id": source.id,
        "source_name": source.name,
        "type": "rss",
        "fetched": 0,
        "new": 0,
        "skipped_seen": 0,
        "skipped_dup": 0,
        "error": None,
    }
    try:
        async with httpx.AsyncClient(
            headers=_DEFAULT_HEADERS,
            timeout=httpx.Timeout(source.timeout_seconds),
            follow_redirects=True,
        ) as client:
            resp = await client.get(source.url)
            resp.raise_for_status()
            feed_bytes = resp.content
    except Exception as exc:
        stat["error"] = str(exc)
        return [], stat

    parsed = feedparser.parse(feed_bytes)
    entries = parsed.entries or []
    stat["fetched"] = len(entries)
    new_items: list[dict[str, Any]] = []

    for entry in entries:
        if len(new_items) >= source.max_items:
            break
        raw_url = str(entry.get("link") or "").strip()
        title = " ".join(str(entry.get("title") or "").split())
        if not raw_url or not title:
            continue
        norm_url = normalize_url(raw_url)
        item_id = make_item_id(norm_url, title)
        if db.is_seen(item_id, norm_url):
            stat["skipped_seen"] += 1
            continue
        if dup_pool is not None and find_duplicate({"title": title}, dup_pool)[0]:
            stat["skipped_dup"] += 1
            continue

        raw_summary = ""
        if entry.get("content"):
            raw_summary = str(entry["content"][0].get("value") or "")
        if not raw_summary:
            raw_summary = str(entry.get("summary") or entry.get("description") or "")
        content_md = _html_to_markdown(raw_summary, max_chars=source.max_content_chars)
        engine = "feedparser"

        if (
            source.fetch_article_content
            and len(content_md) < source.min_summary_length
        ):
            try:
                html_text, md_text, page_engine = await _fetch_page(
                    norm_url, source.timeout_seconds, use_crawl4ai=use_crawl4ai
                )
                enriched = (
                    _clean_markdown(md_text, max_chars=source.max_content_chars)
                    if md_text
                    else _html_to_markdown(html_text, max_chars=source.max_content_chars)
                )
                if len(enriched) > len(content_md):
                    content_md = enriched
                    engine = f"feedparser+{page_engine}"
            except Exception as exc:
                logger.warning("Article enrichment failed for %s: %s", norm_url, exc)

        new_items.append(
            {
                "id": item_id,
                "url": norm_url,
                "title": title,
                "category_hint": source.category,
                "source_id": source.id,
                "source_name": source.name,
                "published_at": _parse_entry_date(entry),
                "content_md": content_md,
                "fetch_engine": engine,
            }
        )

    stat["new"] = len(new_items)
    return new_items, stat


async def fetch_web_source(
    source: SourceConfig,
    db: StateDB,
    use_crawl4ai: bool = True,
    seen_batch: set[str] | None = None,
    dup_pool: list[tuple[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Fetch a web listing page via crawl4ai (fallback httpx) and extract new articles."""
    stat: dict[str, Any] = {
        "source_id": source.id,
        "source_name": source.name,
        "type": "web",
        "fetched": 0,
        "new": 0,
        "skipped_seen": 0,
        "skipped_dup": 0,
        "engine": None,
        "error": None,
    }
    try:
        listing_html, _listing_md, engine = await _fetch_page(
            source.url, source.timeout_seconds, use_crawl4ai=use_crawl4ai
        )
        stat["engine"] = engine
    except Exception as exc:
        stat["error"] = str(exc)
        return [], stat

    links = _extract_links_from_listing(listing_html, source.url, max_items=source.max_items * 5)
    stat["fetched"] = len(links)
    new_items: list[dict[str, Any]] = []

    for link in links:
        if len(new_items) >= source.max_items:
            break
        norm_url = link["url"]
        title = link["title"]
        item_id = make_item_id(norm_url, title)
        if db.is_seen(item_id, norm_url) or (seen_batch is not None and item_id in seen_batch):
            stat["skipped_seen"] += 1
            continue
        if dup_pool is not None and find_duplicate({"title": title}, dup_pool)[0]:
            stat["skipped_dup"] += 1
            continue

        content_md = ""
        art_engine = engine
        if source.fetch_article_content:
            try:
                art_html, art_md, art_engine = await _fetch_page(
                    norm_url, source.timeout_seconds, use_crawl4ai=use_crawl4ai
                )
                # Prefer cleaned HTML main-body extraction to drop navbar boilerplate
                cleaned_html_md = _html_to_markdown(art_html, max_chars=source.max_content_chars)
                if len(cleaned_html_md) >= 60:
                    content_md = cleaned_html_md
                elif art_md:
                    content_md = _clean_markdown(art_md, max_chars=source.max_content_chars)
                else:
                    content_md = cleaned_html_md
            except Exception as exc:
                logger.warning("Article fetch failed for %s: %s", norm_url, exc)
                content_md = f"（正文抓取失败：{exc}）"

        if seen_batch is not None:
            seen_batch.add(item_id)
        new_items.append(
            {
                "id": item_id,
                "url": norm_url,
                "title": title,
                "category_hint": source.category,
                "source_id": source.id,
                "source_name": source.name,
                "published_at": None,
                "content_md": content_md,
                "fetch_engine": art_engine,
            }
        )

    stat["new"] = len(new_items)
    return new_items, stat


async def fetch_all_sources(
    sources: list[SourceConfig],
    db: StateDB,
    use_crawl4ai: bool = True,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Fetch all enabled sources sequentially with strict per-source error isolation."""
    all_items: list[dict[str, Any]] = []
    stats: list[dict[str, Any]] = []
    seen_batch: set[str] = set()
    # 内容级查重池：已入围条目 + 本批已接受条目（跨信源同题只留一条）
    dup_pool: list[tuple[str, Any]] = [
        (r["id"], signature({"title": r["title"]})) for r in db.get_feed_titles()
    ]

    for source in sources:
        if not source.enabled:
            continue
        if source.type == "rss":
            items, st = await fetch_rss_source(
                source, db, use_crawl4ai=use_crawl4ai, dup_pool=dup_pool
            )
        else:
            items, st = await fetch_web_source(
                source,
                db,
                use_crawl4ai=use_crawl4ai,
                seen_batch=seen_batch,
                dup_pool=dup_pool,
            )

        deduped_items: list[dict[str, Any]] = []
        for it in items:
            if source.type == "rss":
                if it["id"] in seen_batch:
                    continue
                seen_batch.add(it["id"])
            deduped_items.append(it)
            dup_pool.append((it["id"], signature({"title": it["title"]})))
        st["new"] = len(deduped_items)
        all_items.extend(deduped_items)
        stats.append(st)

    return all_items, stats
