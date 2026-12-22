"""飞书群自定义机器人 Webhook 推送（interactive 卡片）。

配置来自项目根目录 `.env`（由 config.load_env() 载入）：
- FEISHU_WEBHOOK_URL：群机器人 Webhook 地址；未配置时静默跳过，不报错。
- FEISHU_WEBHOOK_SECRET（可选）：若机器人开启了签名校验，按飞书规范附带
  timestamp + HMAC-SHA256 + Base64 的 sign 字段。

本模块所有网络异常都转为返回值，绝不向上抛出，避免影响 publish / git push。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

DEFAULT_RSS_URL = "https://bannysway.github.io/water-intel/rss.xml"
# 飞书自定义机器人请求体上限 30KB，留出余量做尺寸保护
MAX_CARD_BYTES = 28000


def get_webhook_config() -> tuple[str, str]:
    """读取 (webhook_url, secret)，未配置返回空字符串。"""
    url = (os.getenv("FEISHU_WEBHOOK_URL") or "").strip()
    secret = (os.getenv("FEISHU_WEBHOOK_SECRET") or "").strip()
    return url, secret


def _rss_url() -> str:
    return (os.getenv("WATER_INTEL_FEED_LINK") or DEFAULT_RSS_URL).strip()


def _mask_url(url: str) -> str:
    """日志脱敏：只保留协议与域名，不泄露 Webhook Token。"""
    parts = urlsplit(url)
    if not parts.netloc:
        return "****"
    return f"{parts.scheme}://{parts.netloc}/.../****"


def gen_sign(timestamp: str, secret: str) -> str:
    """飞书自定义机器人签名：HmacSHA256(key=f"{timestamp}\\n{secret}", msg="") -> Base64。"""
    string_to_sign = f"{timestamp}\n{secret}"
    hmac_code = hmac.new(
        string_to_sign.encode("utf-8"), digestmod=hashlib.sha256
    ).digest()
    return base64.b64encode(hmac_code).decode("utf-8")


def _fmt_score(score: Any) -> str:
    try:
        val = float(score)
    except (TypeError, ValueError):
        return str(score)
    return str(int(val)) if val.is_integer() else f"{val:.1f}"


def _item_markdown(item: dict[str, Any], summary_limit: int | None = None) -> str:
    score = _fmt_score(item.get("score", ""))
    category = str(item.get("category") or "").strip()
    title = " ".join(str(item.get("title") or "").split())
    summary = str(item.get("summary") or "").strip()
    # 摘要三段标签各自换行，卡片里更好读
    for tag in ("【核心要点与量化指标】", "【时间口径】", "【对水务运营的实际影响】"):
        summary = summary.replace(tag, "\n" + tag)
    summary = "\n".join(ln.strip() for ln in summary.splitlines() if ln.strip())
    if summary_limit is not None and len(summary) > summary_limit:
        summary = summary[:summary_limit].rstrip() + "…"

    lines = [f"**[{score}分 | {category}] {title}**"]
    if summary:
        lines.append(summary)
    url = str(item.get("url") or "").strip()
    if url:
        lines.append(f"[查看原文]({url})")
    return "\n".join(lines)


def _assemble_card(
    items: list[dict[str, Any]],
    card_title: str,
    note: str | None = None,
    summary_limit: int | None = None,
    extra_note: str | None = None,
) -> dict[str, Any]:
    elements: list[dict[str, Any]] = []
    if note:
        elements.append(
            {"tag": "div", "text": {"tag": "lark_md", "content": note}}
        )
    for idx, item in enumerate(items):
        elements.append(
            {
                "tag": "div",
                "text": {"tag": "lark_md", "content": _item_markdown(item, summary_limit)},
            }
        )
        if idx < len(items) - 1:
            elements.append({"tag": "hr"})
    if extra_note:
        elements.append({"tag": "hr"})
        elements.append(
            {"tag": "div", "text": {"tag": "lark_md", "content": extra_note}}
        )
    elements.append({"tag": "hr"})
    rss_url = _rss_url()
    elements.append(
        {
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": f"**完整 RSS 订阅地址：** [{rss_url}]({rss_url})",
            },
        }
    )
    return {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": "blue",
                "title": {"tag": "plain_text", "content": card_title},
            },
            "elements": elements,
        },
    }


def _payload_bytes(payload: dict[str, Any]) -> int:
    return len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def build_card(
    items: list[dict[str, Any]],
    *,
    batch_date: str | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """把入围条目拼成一张飞书交互卡片（超过 30KB 上限时自动截断摘要/条目兜底）。"""
    date_str = batch_date or datetime.now().strftime("%Y-%m-%d")
    card_title = f"Water-Intel 水处理情报（{date_str} · 新增 {len(items)} 条）"

    for summary_limit in (None, 900, 500, 260):
        payload = _assemble_card(items, card_title, note=note, summary_limit=summary_limit)
        if _payload_bytes(payload) <= MAX_CARD_BYTES:
            return payload
        for keep in range(len(items) - 1, 0, -1):
            extra = f"…另有 {len(items) - keep} 条未展开，请查看 RSS。"
            payload = _assemble_card(
                items[:keep],
                card_title,
                note=note,
                summary_limit=summary_limit,
                extra_note=extra,
            )
            if _payload_bytes(payload) <= MAX_CARD_BYTES:
                return payload

    # 极端兜底：仅保留 1 条且截断到 120 字
    extra = f"…另有 {max(len(items) - 1, 0)} 条未展开，请查看 RSS。" if len(items) > 1 else None
    return _assemble_card(
        items[:1], card_title, note=note, summary_limit=120, extra_note=extra
    )


def send_card(
    payload: dict[str, Any],
    *,
    webhook_url: str | None = None,
    secret: str | None = None,
    timeout: float = 10.0,
) -> tuple[str, str]:
    """发送卡片。返回 (status, message)，status ∈ {'sent', 'skipped', 'failed'}。

    永不抛异常：未配置返回 skipped；超时 / 网络异常 / 接口错误返回 failed。
    """
    url = (webhook_url if webhook_url is not None else get_webhook_config()[0]).strip()
    if not url:
        return "skipped", "未配置 FEISHU_WEBHOOK_URL，跳过飞书推送"

    sec = (secret if secret is not None else get_webhook_config()[1]).strip()
    body: dict[str, Any] = dict(payload)
    if sec:
        timestamp = str(int(time.time()))
        body["timestamp"] = timestamp
        body["sign"] = gen_sign(timestamp, sec)

    try:
        resp = httpx.post(
            url,
            json=body,
            timeout=timeout,
            headers={"Content-Type": "application/json; charset=utf-8"},
        )
    except httpx.TimeoutException:
        return "failed", f"飞书推送超时（>{timeout:g}s，{_mask_url(url)}），不影响入库与 Git 推送"
    except Exception as exc:  # noqa: BLE001 - 任何网络异常都只告警
        return "failed", f"飞书推送网络异常（{type(exc).__name__}，{_mask_url(url)}），不影响入库与 Git 推送"

    try:
        data = resp.json()
    except Exception:  # noqa: BLE001
        data = {}
    if resp.status_code != 200:
        return "failed", f"飞书接口 HTTP {resp.status_code}，不影响入库与 Git 推送"
    if isinstance(data, dict):
        code = data.get("code", data.get("StatusCode", 0))
        if code != 0:
            detail = data.get("msg") or data.get("StatusMessage") or "unknown error"
            return "failed", f"飞书接口返回错误（code={code}，{detail}），不影响入库与 Git 推送"
    return "sent", "飞书卡片已推送"
