"""Optional OpenAI-compatible API scoring runner for `water-intel run-api`."""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from openai import OpenAI

from .config import PENDING_PATH, RULES_PATH, SCORED_PATH, load_env


def _extract_json_block(text: str) -> dict[str, Any]:
    raw = text.strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", raw)
    if fence:
        raw = fence.group(1).strip()
    parsed = json.loads(raw)
    if isinstance(parsed, list):
        return {"items": parsed}
    if isinstance(parsed, dict):
        return parsed
    raise ValueError("LLM response did not contain a JSON object or array.")


def score_with_api(
    pending_path: Path = PENDING_PATH,
    rules_path: Path = RULES_PATH,
    output_path: Path = SCORED_PATH,
    batch_size: int = 8,
) -> dict[str, Any]:
    """Score pending items via an OpenAI-compatible API configured in .env."""
    load_env()
    api_key = os.getenv("WATER_INTEL_API_KEY", "").strip()
    api_base = os.getenv("WATER_INTEL_API_BASE", "https://api.openai.com/v1").strip()
    model = os.getenv("WATER_INTEL_MODEL", "gpt-4o-mini").strip()

    if not api_key or api_key == "your_api_key_here":
        raise RuntimeError(
            "未配置 WATER_INTEL_API_KEY。请复制 .env.example 为 .env 并填入有效的 API Key。"
        )

    pending = json.loads(pending_path.read_text(encoding="utf-8"))
    items: list[dict[str, Any]] = pending.get("items") or []
    if not items:
        payload = {
            "scored_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
            "scored_by": f"api:{model}",
            "items": [],
        }
        output_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return payload

    rules_text = rules_path.read_text(encoding="utf-8")
    client = OpenAI(api_key=api_key, base_url=api_base)
    scored_items: list[dict[str, Any]] = []

    for i in range(0, len(items), batch_size):
        batch = items[i : i + batch_size]
        user_prompt = (
            "请严格按照打分规则，对以下待处理情报条目逐条打分并生成摘要。"
            "仅输出符合 Schema 的纯 JSON 对象（含 items 数组），不要附加任何解释文字。\n\n"
            + json.dumps(batch, ensure_ascii=False, indent=2)
        )
        resp = client.chat.completions.create(
            model=model,
            temperature=0.1,
            messages=[
                {"role": "system", "content": rules_text},
                {"role": "user", "content": user_prompt},
            ],
        )
        content = resp.choices[0].message.content or ""
        result = _extract_json_block(content)
        scored_items.extend(result.get("items") or [])

    payload = {
        "scored_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "scored_by": f"api:{model}",
        "items": scored_items,
    }
    output_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload
