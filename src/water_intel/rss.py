"""RSS 2.0 feed generator using feedgen."""

from __future__ import annotations

import html
import os
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

from feedgen.feed import FeedGenerator

from .config import FEED_PATH


def _parse_dt(value: str | None) -> datetime:
    if not value:
        return datetime.now(timezone.utc)
    s = value.strip()
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return datetime.now(timezone.utc)


def _format_score(score: float) -> str:
    if float(score).is_integer():
        return str(int(score))
    return f"{score:.1f}"


def generate_feed(
    items: list[dict[str, Any]],
    output_path: Path = FEED_PATH,
    max_items: int = 50,
) -> tuple[bool, int]:
    """Generate RSS 2.0 XML from qualifying items.

    Returns (changed, item_count).
    """
    selected = items[:max_items]

    fg = FeedGenerator()
    feed_url = os.getenv(
        "WATER_INTEL_FEED_LINK",
        "https://bannysway.github.io/water-intel/feed.xml",
    )
    site_url = os.getenv(
        "WATER_INTEL_SITE_LINK",
        "https://bannysway.github.io/water-intel/",
    )
    fg.title(os.getenv("WATER_INTEL_FEED_TITLE", "Water-Intel 水处理行业情报"))
    fg.link(href=feed_url, rel="self", type="application/rss+xml")
    fg.link(href=site_url, rel="alternate")
    fg.description(
        os.getenv(
            "WATER_INTEL_FEED_DESC",
            "聚焦部委政策、工艺参数、对标企业中标业绩与水处理药剂原料波动的精选情报源（仅保留 ≥7 分）",
        )
    )
    fg.language("zh-CN")

    # feedgen outputs entries in reverse order of add_entry, so iterate reversed
    # to keep newest entries at the top of the generated XML.
    # Use scored_at as RSS pubDate so newly discovered items are never aged out
    # by RSS readers with short retention windows (e.g. Folo free plan 7-day cap);
    # original document dates remain explicitly stated inside 【时间口径】.
    used_timestamps: set[int] = set()
    for item in reversed(selected):
        fe = fg.add_entry()
        score_str = _format_score(float(item["score"]))
        category = str(item["category"]).strip()
        raw_title = str(item["title"]).strip()
        fe.title(f"[{score_str}分 | {category}] {raw_title}")
        fe.guid(str(item["url"]), permalink=True)
        fe.link(href=str(item["url"]))
        fe.category(term=category)

        pub_dt = _parse_dt(item.get("scored_at") or item.get("published_at"))
        while int(pub_dt.timestamp()) in used_timestamps:
            pub_dt = pub_dt - timedelta(minutes=1)
        used_timestamps.add(int(pub_dt.timestamp()))
        fe.pubDate(pub_dt)

        summary_raw = str(item.get("summary") or "").strip()
        summary_lines = [html.escape(ln.strip()) for ln in summary_raw.splitlines() if ln.strip()]
        summary_html = "".join(f"<p>{ln}</p>" for ln in summary_lines) if summary_lines else ""
        reason = html.escape(str(item.get("reason") or ""))
        source = html.escape(str(item.get("source_name") or ""))
        item_url = html.escape(str(item["url"]), quote=True)
        metrics = item.get("key_metrics") or []
        parts = [summary_html] if summary_html else []
        if metrics:
            m_text = html.escape("、".join(str(m) for m in metrics))
            parts.append(f"<p><strong>关键指标：</strong>{m_text}</p>")
        if reason:
            parts.append(f"<p><strong>评分依据：</strong>{reason}</p>")
        parts.append(f"<p><a href=\"{item_url}\">原文链接</a></p>")
        meta = f"评分：{score_str}/10 | 分类：{html.escape(category)}"
        if source:
            meta += f" | 来源：{source}"
        parts.append(f"<p style='color:#666;font-size:12px;'>{meta}</p>")
        fe.description("\n".join(parts))

    output_path.parent.mkdir(parents=True, exist_ok=True)
    new_xml = fg.rss_str(pretty=True)

    # Compare ignoring dynamic <lastBuildDate> to avoid spurious git commits
    def _strip_build_date(xml_bytes: bytes) -> bytes:
        import re

        return re.sub(rb"<lastBuildDate>.*?</lastBuildDate>", b"", xml_bytes)

    if output_path.exists():
        old_xml = output_path.read_bytes()
        if _strip_build_date(old_xml) == _strip_build_date(new_xml):
            return False, len(selected)

    output_path.write_bytes(new_xml)
    return True, len(selected)
