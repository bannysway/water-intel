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
from .feishu import build_card, get_webhook_config, send_card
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
    no_feishu: bool = typer.Option(False, "--no-feishu", help="不推送飞书群机器人卡片"),
) -> None:
    """读取 scored.json，更新 state.db，生成 docs/feed.xml 并按需推送 Git 与飞书群。"""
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
    inserted_ids: list[str] = []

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
                inserted_ids.append(str(item["id"]))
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

        # 飞书推送对象：本批新入库、且查重后仍留在 feed 中（in_feed=1）的 ≥min_score 条目
        feishu_items = (
            []
            if no_feishu
            else db.get_feed_items_by_ids(inserted_ids, min_score=min_score)
        )

        git_msg = "已按 --no-push 跳过 git 操作。"
        pushed = False
        if not no_push and changed:
            pushed, git_msg = commit_and_push_feed(feed_path=feed_file)
        elif not no_push and not changed:
            git_msg = "docs/feed.xml 内容未变化，跳过 git commit/push。"

        # Git 之后推送飞书：任何超时/接口报错只告警，不影响已完成的入库与推送
        feishu_status = "skipped"
        feishu_msg = "本批无新入库的入围条目，未推送飞书。"
        if no_feishu:
            feishu_msg = "已按 --no-feishu 跳过飞书推送。"
        elif feishu_items:
            card = build_card(
                [
                    {
                        "score": x["score"],
                        "category": x["category"],
                        "title": x["title"],
                        "summary": x["summary"],
                        "url": x["url"],
                    }
                    for x in feishu_items
                ]
            )
            try:
                feishu_status, feishu_msg = send_card(card)
            except Exception as exc:  # noqa: BLE001 - 飞书异常不得中断发布流程
                feishu_status, feishu_msg = "failed", f"飞书推送异常（{type(exc).__name__}），不影响入库与 Git 推送"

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
                "feishu_status": feishu_status,
                "feishu_items": len(feishu_items),
                "feishu_msg": feishu_msg,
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
    if feishu_status == "sent":
        typer.echo(f"飞书推送：成功，已推送 {len(feishu_items)} 条入围情报。")
    elif feishu_status == "failed":
        typer.echo(f"[警告] {feishu_msg}")
    elif no_feishu or feishu_items:
        typer.echo(f"飞书推送：{feishu_msg}")


def _parse_rss_for_card(rss_path: Path, limit: int = 3) -> list[dict[str, Any]]:
    """从 docs/rss.xml 读取最新若干条，解析成飞书卡片条目（供 test-feishu 验收排版）。"""
    import re
    import xml.etree.ElementTree as ET

    from bs4 import BeautifulSoup

    tree = ET.parse(rss_path)
    out: list[dict[str, Any]] = []
    for node in tree.getroot().iter("item"):
        if len(out) >= limit:
            break
        raw_title = (node.findtext("title") or "").strip()
        score: float = 0.0
        category = ""
        title = raw_title
        m = re.match(r"^\[(\d+(?:\.\d+)?)分\s*\|\s*(.+?)\]\s*(.*)$", raw_title)
        if m:
            score = float(m.group(1))
            category = m.group(2).strip()
            title = m.group(3).strip()
        link = (node.findtext("link") or "").strip()
        desc = node.findtext("description") or ""
        summary_parts: list[str] = []
        if desc:
            soup = BeautifulSoup(desc, "html.parser")
            for p in soup.find_all("p"):
                text = p.get_text(" ", strip=True)
                if not text:
                    continue
                a = p.find("a")
                if a is not None and "原文链接" in text:
                    if not link:
                        link = str(a.get("href") or "").strip()
                    continue
                if text.startswith(("关键指标：", "评分依据：", "评分：")):
                    continue
                summary_parts.append(text)
        out.append(
            {
                "score": score,
                "category": category,
                "title": title or raw_title,
                "summary": "\n".join(summary_parts),
                "url": link,
            }
        )
    return out


@app.command("test-feishu")
def test_feishu(
    feed_file: Path = typer.Option(FEED_PATH, "--feed", help="要读取的 RSS 文件路径"),
    count: int = typer.Option(3, "--count", min=1, max=10, help="取最新几条发送"),
) -> None:
    """读取 docs/rss.xml 最新 3 条，发一张测试卡片到飞书群以验收排版。"""
    ensure_runtime_dirs()
    load_env()
    if not feed_file.exists():
        typer.echo(f"未找到 RSS 文件: {feed_file}")
        raise typer.Exit(code=1)
    webhook_url, secret = get_webhook_config()
    if not webhook_url:
        typer.echo(
            "未配置 FEISHU_WEBHOOK_URL：请在项目根目录把 .env.example 复制为 .env，"
            "填入飞书群机器人 Webhook 地址后再运行本命令。"
        )
        raise typer.Exit(code=1)
    items = _parse_rss_for_card(feed_file, limit=count)
    if not items:
        typer.echo(f"RSS 文件里没有可发送的条目: {feed_file}")
        raise typer.Exit(code=1)

    card = build_card(
        items,
        note=f"测试消息：取自 {feed_file.name} 最新 {len(items)} 条，用于验收卡片排版。",
    )
    status, msg = send_card(card, webhook_url=webhook_url, secret=secret)
    if status == "sent":
        typer.echo(f"测试卡片已发送到飞书群（取自 {feed_file.name} 最新 {len(items)} 条）。")
    else:
        typer.echo(f"[警告] {msg}")
        raise typer.Exit(code=1)


@app.command("run-api")
def run_api(
    sources_file: Path = typer.Option(SOURCES_PATH, "--sources", help="信源配置文件路径"),
    rules_file: Path = typer.Option(RULES_PATH, "--rules", help="打分规则路径"),
    min_score: float = typer.Option(7.0, "--min-score", help="进入 RSS 的最低分数阈值"),
    max_items: int = typer.Option(50, "--max-items", help="RSS 最大保留条数"),
    no_crawl4ai: bool = typer.Option(False, "--no-crawl4ai", help="跳过 crawl4ai，直接使用 httpx 抓取"),
    no_push: bool = typer.Option(False, "--no-push", help="仅生成 feed.xml，不执行 git commit/push"),
    no_feishu: bool = typer.Option(False, "--no-feishu", help="不推送飞书群机器人卡片"),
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
        no_feishu=no_feishu,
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
