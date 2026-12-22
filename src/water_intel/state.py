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
                in_feed INTEGER DEFAULT 0,
                dup_of TEXT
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
        # 迁移：老库没有 dup_of 列
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(items)")}
        if "dup_of" not in cols:
            self.conn.execute("ALTER TABLE items ADD COLUMN dup_of TEXT")
            self.conn.commit()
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
        dup_of: str | None = None,
    ) -> bool:
        """Insert or update a scored item. Returns True if newly inserted.

        dup_of 不为空表示该条被内容查重判定为已有条目的重复（in_feed 强制为 0）。
        """
        norm_url = normalize_url(str(item["url"]))
        score = float(item["score"])
        in_feed = 0 if dup_of else (1 if score >= min_score else 0)
        key_metrics = json.dumps(item.get("key_metrics") or [], ensure_ascii=False)
        existing = self.conn.execute(
            "SELECT 1 FROM items WHERE id = ? OR url = ? LIMIT 1",
            (item["id"], norm_url),
        ).fetchone()
        self.conn.execute(
            """
            INSERT INTO items (
                id, url, title, source_name, category, score, summary,
                reason, key_metrics, published_at, scored_at, scored_by, in_feed, dup_of
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                in_feed = excluded.in_feed,
                dup_of = excluded.dup_of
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
                dup_of,
            ),
        )
        self.conn.commit()
        return existing is None

    def get_feed_titles(self) -> list[dict[str, str]]:
        """已入围条目（in_feed=1）的 id 与标题，供抓取阶段做内容级查重。"""
        rows = self.conn.execute(
            "SELECT id, title FROM items WHERE in_feed = 1"
        ).fetchall()
        return [{"id": str(r["id"]), "title": str(r["title"])} for r in rows]

    def reconcile_feed(self, min_score: float = 7.0) -> list[dict[str, Any]]:
        """对已入库的入围条目做内容级查重：同题多留一。

        排序规则：高分优先保留；同分保留先入库者（scored_at 早、再按写入顺序）。
        被剔除者 in_feed 置 0，dup_of 记保留条目的 id。
        """
        from .dedupe import find_duplicate, signature

        rows = self.conn.execute(
            "SELECT id, title, score, scored_at, in_feed FROM items WHERE score >= ? "
            "ORDER BY score DESC, scored_at ASC, rowid ASC",
            (min_score,),
        ).fetchall()
        kept: list[tuple[str, tuple[Any, ...]]] = []
        dropped: list[dict[str, Any]] = []
        for r in rows:
            item_id, title = str(r["id"]), str(r["title"])
            kept_id, why = find_duplicate({"title": title}, kept)
            if kept_id:
                self.conn.execute(
                    "UPDATE items SET in_feed = 0, dup_of = ? WHERE id = ?",
                    (kept_id, item_id),
                )
                # 只回报本次由「入围」变「剔除」的，避免每次 publish 重复刷旧记录
                if int(r["in_feed"] or 0) == 1:
                    dropped.append(
                        {"id": item_id, "title": title, "dup_of": kept_id, "why": why}
                    )
            else:
                kept.append((item_id, signature({"title": title})))
                self.conn.execute(
                    "UPDATE items SET in_feed = 1, dup_of = NULL WHERE id = ?",
                    (item_id,),
                )
        self.conn.commit()
        return dropped

    @staticmethod
    def _row_to_item(r: sqlite3.Row) -> dict[str, Any]:
        d = dict(r)
        try:
            d["key_metrics"] = json.loads(d.get("key_metrics") or "[]")
        except json.JSONDecodeError:
            d["key_metrics"] = []
        return d

    def get_feed_items(self, min_score: float = 7.0, limit: int = 50) -> list[dict[str, Any]]:
        """Return latest items qualifying for the RSS feed (score >= min_score)."""
        rows = self.conn.execute(
            """
            SELECT * FROM items
            WHERE score >= ? AND in_feed = 1
            ORDER BY COALESCE(published_at, scored_at) DESC, scored_at DESC
            LIMIT ?
            """,
            (min_score, limit),
        ).fetchall()
        return [self._row_to_item(r) for r in rows]

    def get_feed_items_by_ids(
        self, ids: list[str], min_score: float = 7.0
    ) -> list[dict[str, Any]]:
        """按 id 集合取当前仍在 feed 中（in_feed=1、未被查重剔除）的入围条目。

        用于飞书推送：只取本批新入库且最终保留在 RSS 里的条目。
        """
        if not ids:
            return []
        marks = ",".join("?" for _ in ids)
        rows = self.conn.execute(
            f"""
            SELECT * FROM items
            WHERE id IN ({marks}) AND score >= ? AND in_feed = 1
            ORDER BY score DESC, COALESCE(published_at, scored_at) DESC, scored_at DESC
            """,
            (*ids, min_score),
        ).fetchall()
        return [self._row_to_item(r) for r in rows]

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
