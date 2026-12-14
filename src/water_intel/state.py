"""SQLite state management for deduplication and RSS history."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import STATE_DB_PATH, normalize_url


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class StateDB:
    """Thin SQLite wrapper storing processed items for deduplication and RSS export."""

    def __init__(self, db_path: Path = STATE_DB_PATH) -> None:
        self.db_path = db_path
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS items (
                id TEXT PRIMARY KEY,
                url TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL,
                source_name TEXT,
                category TEXT,
                score REAL,
                summary TEXT,
                reason TEXT,
                key_metrics TEXT,
                published_at TEXT,
                scored_at TEXT,
                scored_by TEXT,
                in_feed INTEGER DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_items_feed
                ON items (in_feed, score, scored_at DESC);

            CREATE TABLE IF NOT EXISTS runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                stage TEXT NOT NULL,
                ran_at TEXT NOT NULL,
                details TEXT
            );
            """
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "StateDB":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def is_seen(self, item_id: str, url: str) -> bool:
        norm = normalize_url(url)
        row = self.conn.execute(
            "SELECT 1 FROM items WHERE id = ? OR url = ? LIMIT 1",
            (item_id, norm),
        ).fetchone()
        return row is not None

    def upsert_scored_item(
        self,
        item: dict[str, Any],
        scored_at: str,
        scored_by: str,
        min_score: float = 7.0,
    ) -> bool:
        """Insert or update a scored item. Returns True if newly inserted."""
        norm_url = normalize_url(str(item["url"]))
        score = float(item["score"])
        in_feed = 1 if score >= min_score else 0
        key_metrics = json.dumps(item.get("key_metrics") or [], ensure_ascii=False)
        existing = self.conn.execute(
            "SELECT 1 FROM items WHERE id = ? OR url = ? LIMIT 1",
            (item["id"], norm_url),
        ).fetchone()
        self.conn.execute(
            """
            INSERT INTO items (
                id, url, title, source_name, category, score, summary,
                reason, key_metrics, published_at, scored_at, scored_by, in_feed
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                title = excluded.title,
                source_name = excluded.source_name,
                category = excluded.category,
                score = excluded.score,
                summary = excluded.summary,
                reason = excluded.reason,
                key_metrics = excluded.key_metrics,
                published_at = excluded.published_at,
                scored_at = excluded.scored_at,
                scored_by = excluded.scored_by,
                in_feed = excluded.in_feed
            """,
            (
                str(item["id"]),
                norm_url,
                str(item["title"]).strip(),
                str(item.get("source_name") or "").strip(),
                str(item["category"]).strip(),
                score,
                str(item.get("summary") or "").strip(),
                str(item.get("reason") or "").strip(),
                key_metrics,
                item.get("published_at"),
                scored_at,
                scored_by,
                in_feed,
            ),
        )
        self.conn.commit()
        return existing is None

    def get_feed_items(self, min_score: float = 7.0, limit: int = 50) -> list[dict[str, Any]]:
        """Return latest items qualifying for the RSS feed (score >= min_score)."""
        rows = self.conn.execute(
            """
            SELECT * FROM items
            WHERE score >= ?
            ORDER BY COALESCE(published_at, scored_at) DESC, scored_at DESC
            LIMIT ?
            """,
            (min_score, limit),
        ).fetchall()
        results: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                d["key_metrics"] = json.loads(d.get("key_metrics") or "[]")
            except json.JSONDecodeError:
                d["key_metrics"] = []
            results.append(d)
        return results

    def log_run(self, stage: str, details: dict[str, Any]) -> None:
        self.conn.execute(
            "INSERT INTO runs (stage, ran_at, details) VALUES (?, ?, ?)",
            (stage, _utc_now_iso(), json.dumps(details, ensure_ascii=False)),
        )
        self.conn.commit()

    def stats(self) -> dict[str, Any]:
        total = self.conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        in_feed = self.conn.execute("SELECT COUNT(*) FROM items WHERE in_feed = 1").fetchone()[0]
        last_run = self.conn.execute(
            "SELECT stage, ran_at, details FROM runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        by_cat = self.conn.execute(
            "SELECT category, COUNT(*) AS cnt, SUM(in_feed) AS feed_cnt "
            "FROM items GROUP BY category ORDER BY cnt DESC"
        ).fetchall()
        return {
            "total_items": total,
            "feed_items": in_feed,
            "by_category": [dict(r) for r in by_cat],
            "last_run": dict(last_run) if last_run else None,
        }
