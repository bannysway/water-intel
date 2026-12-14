"""Configuration, paths, and URL normalization helpers."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import yaml
from dotenv import load_dotenv

# Resolve project root relative to this package (<project>/src/water_intel/config.py)
PROJECT_ROOT = Path(__file__).resolve().parents[2]
SOURCES_PATH = PROJECT_ROOT / "sources.yaml"
RULES_PATH = PROJECT_ROOT / "rules" / "scoring.md"
WORKSPACE_DIR = PROJECT_ROOT / "workspace"
PENDING_PATH = WORKSPACE_DIR / "pending.json"
SCORED_PATH = WORKSPACE_DIR / "scored.json"
DOCS_DIR = PROJECT_ROOT / "docs"
FEED_PATH = DOCS_DIR / "feed.xml"
STATE_DB_PATH = PROJECT_ROOT / "state.db"
ENV_PATH = PROJECT_ROOT / ".env"

VALID_CATEGORIES = ("政策与产业", "工艺与装备", "企业与业绩", "药剂与原料")

_TRACKING_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "spm",
    "from",
    "isappinstalled",
}


def ensure_runtime_dirs() -> None:
    """Create runtime directories and isolate crawl4ai cache inside workspace/."""
    WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("CRAWL4_AI_BASE_DIRECTORY", str(WORKSPACE_DIR / ".crawl4ai"))
    os.environ.setdefault("CRAWL4AI_NO_CLOUD_NOTICE", "1")


def load_env() -> None:
    """Load optional .env file from project root without overriding explicit env vars."""
    if ENV_PATH.exists():
        load_dotenv(ENV_PATH, override=False)


def normalize_url(url: str) -> str:
    """Normalize URL for consistent deduplication."""
    raw = (url or "").strip()
    if not raw:
        return ""
    parts = urlsplit(raw)
    scheme = parts.scheme.lower() or "https"
    netloc = parts.netloc.lower()
    path = parts.path.rstrip("/") or "/"
    query_items = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=False)
        if k.lower() not in _TRACKING_PARAMS
    ]
    query_items.sort()
    query = urlencode(query_items)
    return urlunsplit((scheme, netloc, path, query, ""))


def make_item_id(url: str, title: str = "") -> str:
    """Generate a deterministic short ID from normalized URL (or title fallback)."""
    basis = normalize_url(url) or title.strip()
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:16]


@dataclass
class SourceConfig:
    id: str
    name: str
    category: str
    type: str  # "rss" | "web"
    url: str
    enabled: bool = True
    max_items: int = 10
    timeout_seconds: int = 20
    fetch_article_content: bool = True
    min_summary_length: int = 120
    max_content_chars: int = 3000
    note: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class DefaultsConfig:
    timeout_seconds: int = 20
    max_items_per_source: int = 10
    fetch_article_content: bool = True
    min_summary_length: int = 120
    max_content_chars: int = 3000


def load_sources(path: Path = SOURCES_PATH) -> tuple[DefaultsConfig, list[SourceConfig]]:
    """Load and validate sources.yaml."""
    if not path.exists():
        raise FileNotFoundError(f"Sources config not found: {path}")
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    d_raw = data.get("defaults") or {}
    defaults = DefaultsConfig(
        timeout_seconds=int(d_raw.get("timeout_seconds", 20)),
        max_items_per_source=int(d_raw.get("max_items_per_source", 10)),
        fetch_article_content=bool(d_raw.get("fetch_article_content", True)),
        min_summary_length=int(d_raw.get("min_summary_length", 120)),
        max_content_chars=int(d_raw.get("max_content_chars", 3000)),
    )
    sources: list[SourceConfig] = []
    for entry in data.get("sources") or []:
        if not isinstance(entry, dict):
            continue
        category = str(entry.get("category", "")).strip()
        if category not in VALID_CATEGORIES:
            raise ValueError(
                f"Invalid category '{category}' in source '{entry.get('id')}'. "
                f"Allowed: {VALID_CATEGORIES}"
            )
        src_type = str(entry.get("type", "rss")).strip().lower()
        if src_type not in ("rss", "web"):
            raise ValueError(
                f"Invalid type '{src_type}' in source '{entry.get('id')}'. Allowed: rss, web"
            )
        sources.append(
            SourceConfig(
                id=str(entry.get("id", "")).strip(),
                name=str(entry.get("name", "")).strip(),
                category=category,
                type=src_type,
                url=str(entry.get("url", "")).strip(),
                enabled=bool(entry.get("enabled", True)),
                max_items=int(entry.get("max_items", defaults.max_items_per_source)),
                timeout_seconds=int(entry.get("timeout_seconds", defaults.timeout_seconds)),
                fetch_article_content=bool(
                    entry.get("fetch_article_content", defaults.fetch_article_content)
                ),
                min_summary_length=int(
                    entry.get("min_summary_length", defaults.min_summary_length)
                ),
                max_content_chars=int(
                    entry.get("max_content_chars", defaults.max_content_chars)
                ),
                note=str(entry.get("note", "")).strip(),
            )
        )
    return defaults, sources
