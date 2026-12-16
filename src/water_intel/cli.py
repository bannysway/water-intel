"""Typer CLI entry point for Water-Intel."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import typer

from .api_runner import score_with_api
from .config import (
    FEED_PATH,
    PENDING_PATH,
    RULES_PATH,
    SCORED_PATH,
    SOURCES_PATH,
    STATE_DB_PATH,
    VALID_CATEGORIES,
    ensure_runtime_dirs,
    load_env,
    load_sources,
)
from .fetcher import fetch_all_sources
from .git_ops import commit_and_push_feed
from .rss import generate_feed
from .state import StateDB

app = typer.Typer(
    name="water-intel",
    help="Water-Intel 水处理行业情报管线（兼容 Antigravity & Workbuddy 双端调度）",
    no_args_is_help=True,
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _load_scored_payload(path: Path) -> tuple[str, str, list[dict[str, Any]]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, list):
        return _now_iso(), "agent", raw
    if isinstance(raw, dict):
        return (
            str(raw.get("scored_at") or _now_iso()),
            str(raw.get("scored_by") or "agent"),
            list(raw.get("items") or []),
        )
    raise ValueError("scored.json 必须是 JSON 对象（含 items 数组）或 JSON 数组。")


def _validate_scored_item(
    item: dict[str, Any],
    pending_map: dict[str, str] | None = None,
) -> tuple[bool, str]:
    required = ("id", "url", "title", "category", "score")
    for field in required:
        if field not in item or item[field] in (None, ""):
            return False, f"缺少必填字段 {field}"
    if str(item["category"]).strip() not in VALID_CATEGORIES:
        return False, f"非法分类 '{item['category']}'，允许值: {VALID_CATEGORIES}"
    try:
        score = float(item["score"])
    except (ValueError, TypeError):
        return False, f"score 不是合法数字: {item['score']}"
    if not (0.0 <= score <= 10.0):
        return False, f"score 超出范围 [0, 10]: {score}"
    if pending_map is not None:
        item_id = str(item["id"])
        if item_id in pending_map and pending_map[item_id] != str(item["url"]):
            return False, f"id={item_id} 的 url 与 pending.json 不一致"
    return True, ""


@app.command()
def fetch(
    sources_file: Path = typer.Option(SOURCES_PATH, "--sources", help="信源配置文件路径"),
    output: Path = typer.Option(PENDING_PATH, "--output", help="待打分输出 JSON 路径"),
    no_crawl4ai: bool = typer.Option(False, "--no-crawl4ai", help="跳过 crawl4ai，直接使用 httpx 抓取"),
) -> None:
    """抓取所有启用信源，对照 state.db 去重，将新条目写入 workspace/pending.json。"""
    ensure_runtime_dirs()
    load_env()
    _, sources = load_sources(sources_file)
    enabled_sources = [s for s in sources if s.enabled]

    if not enabled_sources:
        typer.echo("未发现已启用的信源，请检查 sources.yaml。")
        raise typer.Exit(code=1)

    with StateDB(STATE_DB_PATH) as db:
        items, stats = asyncio.run(
            fetch_all_sources(enabled_sources, db, use_crawl4ai=not no_crawl4ai)
        )
        payload = {
            "fetched_at": _now_iso(),
            "total_new": len(items),
            "source_stats": stats,
            "items": items,
        }
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        db.log_run("fetch", {"total_new": len(items), "sources": stats})

    typer.echo(f"抓取完成：共启用 {len(enabled_sources)} 个信源，新增待打分条目 {len(items)} 条 -> {output}")
    for st in stats:
        if st.get("error"):
            typer.echo(f"  [异常] {st['source_name']}: {st['error']}")
        else:
            eng = f" ({st['engine']})" if st.get("engine") else ""
            dup = f"，内容查重跳过 {st['skipped_dup']} 条" if st.get("skipped_dup") else ""
            typer.echo(
                f"  [正常] {st['source_name']}{eng}: 抓到 {st['fetched']} 条，去重跳过 {st['skipped_seen']} 条{dup}，新增 {st['new']} 条"
            )


@app.command()
def publish(
    scored_file: Path = typer.Option(SCORED_PATH, "--input", help="已打分 JSON 路径"),
    pending_file: Path = typer.Option(PENDING_PATH, "--pending", help="用于交叉校验 id/url 的 pending.json"),
    feed_file: Path = typer.Option(FEED_PATH, "--feed", help="输出的 RSS 2.0 XML 路径"),
    min_score: float = typer.Option(7.0, "--min-score", help="进入 RSS 的最低分数阈值"),
    max_items: int = typer.Option(50, "--max-items", help="RSS 最大保留条数"),
    no_push: bool = typer.Option(False, "--no-push", help="仅生成 feed.xml，不执行 git commit/push"),
) -> None:
    """读取 scored.json，更新 state.db，生成 docs/feed.xml 并按需推送 Git。"""
    ensure_runtime_dirs()
    load_env()
    if not scored_file.exists():
        typer.echo(f"未找到打分结果文件: {scored_file}")
        raise typer.Exit(code=1)

    pending_map: dict[str, str] | None = None
    if pending_file.exists():
        try:
            p_raw = json.loads(pending_file.read_text(encoding="utf-8"))
            pending_map = {
                str(x["id"]): str(x["url"]) for x in (p_raw.get("items") or []) if "id" in x and "url" in x
            }
        except Exception:
            pending_map = None

    scored_at, scored_by, items = _load_scored_payload(scored_file)
    inserted = 0
    updated = 0
    skipped_invalid = 0
    qualified_this_run = 0

    with StateDB(STATE_DB_PATH) as db:
        for item in items:
            ok, err = _validate_scored_item(item, pending_map=pending_map)
            if not ok:
                skipped_invalid += 1
                typer.echo(f"  [跳过非法条目] {err} -> {item.get('title', item.get('id'))}")
                continue
            is_new = db.upsert_scored_item(item, scored_at=scored_at, scored_by=scored_by, min_score=min_score)
            if is_new:
                inserted += 1
            else:
                updated += 1
            if float(item["score"]) >= min_score:
                qualified_this_run += 1

        # 内容级查重：同题多留一（高分优先，同分留先入库者），重复条目置 in_feed=0
        dropped = db.reconcile_feed(min_score=min_score)
        for d in dropped:
            typer.echo(f"  [查重剔除] {d['title']}  ←  {d['why']}")

        feed_items = db.get_feed_items(min_score=min_score, limit=max_items)
        changed, feed_count = generate_feed(feed_items, output_path=feed_file, max_items=max_items)

        git_msg = "已按 --no-push 跳过 git 操作。"
        pushed = False
        if not no_push and changed:
            pushed, git_msg = commit_and_push_feed(feed_path=feed_file)
        elif not no_push and not changed:
            git_msg = "docs/feed.xml 内容未变化，跳过 git commit/push。"

        db.log_run(
            "publish",
            {
                "scored_by": scored_by,
                "inserted": inserted,
                "updated": updated,
                "skipped_invalid": skipped_invalid,
                "qualified_this_run": qualified_this_run,
                "deduped": len(dropped),
                "feed_count": feed_count,
                "feed_changed": changed,
                "pushed": pushed,
            },
        )

    typer.echo(
        f"发布完成：入库新增 {inserted} 条，更新 {updated} 条，非法跳过 {skipped_invalid} 条，"
        f"本批 ≥{min_score:g} 分 {qualified_this_run} 条，查重剔除 {len(dropped)} 条。"
    )
    typer.echo(
        f"RSS 文件：{feed_file}（当前共 {feed_count} 条，变更={'是' if changed else '否'}）"
    )
    typer.echo(f"Git 状态：{git_msg}")


@app.command("run-api")
def run_api(
    sources_file: Path = typer.Option(SOURCES_PATH, "--sources", help="信源配置文件路径"),
    rules_file: Path = typer.Option(RULES_PATH, "--rules", help="打分规则路径"),
    min_score: float = typer.Option(7.0, "--min-score", help="进入 RSS 的最低分数阈值"),
    max_items: int = typer.Option(50, "--max-items", help="RSS 最大保留条数"),
    no_crawl4ai: bool = typer.Option(False, "--no-crawl4ai", help="跳过 crawl4ai，直接使用 httpx 抓取"),
    no_push: bool = typer.Option(False, "--no-push", help="仅生成 feed.xml，不执行 git commit/push"),
) -> None:
    """一键全自动兜底模式：fetch -> OpenAI 兼容 API 打分 -> publish。"""
    fetch(sources_file=sources_file, output=PENDING_PATH, no_crawl4ai=no_crawl4ai)
    typer.echo("开始调用 OpenAI 兼容 API 打分...")
    score_with_api(pending_path=PENDING_PATH, rules_path=rules_file, output_path=SCORED_PATH)
    publish(
        scored_file=SCORED_PATH,
        pending_file=PENDING_PATH,
        feed_file=FEED_PATH,
        min_score=min_score,
        max_items=max_items,
        no_push=no_push,
    )


@app.command()
def status() -> None:
    """查看 state.db 当前统计与最近一次运行记录。"""
    ensure_runtime_dirs()
    with StateDB(STATE_DB_PATH) as db:
        st = db.stats()
    typer.echo(f"累计已处理条目：{st['total_items']} 条（其中入围 RSS ≥7 分：{st['feed_items']} 条）")
    for row in st["by_category"]:
        typer.echo(f"  - {row['category']}: 共 {row['cnt']} 条 / 入围 {row['feed_cnt'] or 0} 条")
    if st["last_run"]:
        lr = st["last_run"]
        typer.echo(f"最近运行：[{lr['stage']}] {lr['ran_at']}")
    else:
        typer.echo("最近运行：暂无记录")
