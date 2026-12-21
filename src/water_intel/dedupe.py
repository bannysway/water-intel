"""内容级查重：标准号 / 文号 / 标题相似度，跨信源、跨批次判重。

背景：fetch 的去重键是 normalize_url(url) 与 sha(url)[:16]，同一条消息被不同栏目、
不同站点转载时 URL 不同，会漏判。本模块只看「内容特征」：

1. 标题中出现的标准号（GB/T、HJ、CJJ、DB 等）或文件文号（〔年份〕号）任一相同 → 判重；
2. 标题规范化（去空白、去标点、全角转半角、转小写）后的字符二元组 Jaccard ≥ 0.72，
   且数字集合完全相同 → 判重（防止「12月15日/12月16日」「590元/吨/598元/吨」这类
   日报式条目因句式相同被误杀：数字不同即不算重复）。
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

# 标准号：GB 47945—2026 / HJ 945.4—2026 / GB/T 14848—2017 / DB51/ 1234—2024
_STD_RE = re.compile(
    r"(?<![A-Z])[A-Z]{2,4}(?:/[A-Z]+)?\s*\d+(?:\.\d+)*\s*[—–\-]\s*(?:19|20)\d{2}(?!\d)"
)
# 文件文号：环办水体〔2026〕13号 / 国办发〔2026〕5号
_DOC_RE = re.compile(r"〔\s*(?:19|20)\d{2}\s*〕\s*\d+\s*号")
# 《文件/规划/标准名称》（≥6个字符），用于跨媒体报道同一份文件时判重
_QUOTED_TITLE_RE = re.compile(r"《([^《》]{6,})》")
# 显著金额/规模锚点（排除元/吨日报报价和日期，防止生意社日报误杀）
_ANCHOR_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(亿元|亿|万元|万\s*m[³3]/d|万吨(?:/[日天d])?|万立方米|%|％)"
)
_NUM_RE = re.compile(r"\d+(?:\.\d+)?")
_STRIP_RE = re.compile(r"[\s\u3000《》<>“”\"'‘’（）()【】\[\]，,。.、：:；;·—–\-/\\|｜%％]+")

# 相似度阈值：在现有 feed 标题上标定，0.72 能命中改写稿（如「三部门『联合』印发…」0.82），
# 同时低于同题不同事的水平。
TITLE_SIM_THRESHOLD = 0.72
ANCHOR_SIM_THRESHOLD = 0.42


def _norm_title(title: str) -> str:
    s = unicodedata.normalize("NFKC", title or "").lower()
    return _STRIP_RE.sub("", s)


def _bigrams(normed: str) -> frozenset[str]:
    if len(normed) < 2:
        return frozenset([normed]) if normed else frozenset()
    return frozenset(normed[i : i + 2] for i in range(len(normed) - 1))


def _std_keys(text: str) -> frozenset[str]:
    out = set()
    for m in _STD_RE.findall(text or ""):
        k = re.sub(r"[\s—–]", "-", m.upper())
        out.add(k)
    return frozenset(out)


def _doc_keys(text: str) -> frozenset[str]:
    out = set()
    for m in _DOC_RE.findall(text or ""):
        out.add(re.sub(r"\s+", "", m))
    return frozenset(out)


def _quoted_title_keys(text: str) -> frozenset[str]:
    out = set()
    for m in _QUOTED_TITLE_RE.findall(text or ""):
        normed = _norm_title(m)
        if len(normed) >= 6:
            out.add(normed)
    return frozenset(out)


def _salient_anchors(text: str) -> frozenset[str]:
    s = unicodedata.normalize("NFKC", text or "").lower()
    out = set()
    for num, unit in _ANCHOR_RE.findall(s):
        u = unit.replace(" ", "").replace("％", "%").replace("m3", "m³")
        out.add(f"{num}{u}")
    return frozenset(out)


def signature(item: dict[str, Any]) -> tuple[Any, ...]:
    """提取用于判重的标题特征（只看标题，避免正文引用他项标准造成误杀）。"""
    title = str(item.get("title") or "")
    normed = _norm_title(title)
    return (
        normed,
        _bigrams(normed),
        _std_keys(title),
        _doc_keys(title),
        frozenset(_NUM_RE.findall(unicodedata.normalize("NFKC", title))),
        _quoted_title_keys(title),
        _salient_anchors(title),
    )


def similarity(sig_a: tuple[Any, ...], sig_b: tuple[Any, ...]) -> float:
    a, b = sig_a[1], sig_b[1]
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def is_duplicate(sig_a: tuple[Any, ...], sig_b: tuple[Any, ...]) -> tuple[bool, str]:
    """返回 (是否重复, 命中原因)。"""
    # 1) 同一标准号 / 同一文号
    std_a, std_b = sig_a[2], sig_b[2]
    if std_a and std_b and (std_a & std_b):
        return True, f"标准号相同 {sorted(std_a & std_b)[0]}"
    doc_a, doc_b = sig_a[3], sig_b[3]
    if doc_a and doc_b and (doc_a & doc_b):
        return True, f"文号相同 {sorted(doc_a & doc_b)[0]}"
    # 1.5) 同一《文件/规划/方案名称》
    q_a, q_b = sig_a[5], sig_b[5]
    if q_a and q_b and (q_a & q_b):
        return True, f"同名文件 《{sorted(q_a & q_b)[0][:18]}》"
    # 2) 标题高度相似，且数字集合完全一致（防止日报式句式误杀）
    sim = similarity(sig_a, sig_b)
    if sig_a[4] == sig_b[4] and sim >= TITLE_SIM_THRESHOLD:
        return True, f"标题相似度 {sim:.2f}"
    # 3) 跨媒体报道同一笔中标/涨跌幅：共享显著金额/规模锚点且主题相似
    anc_a, anc_b = sig_a[6], sig_b[6]
    if anc_a and anc_b and (anc_a & anc_b) and sim >= ANCHOR_SIM_THRESHOLD:
        return True, f"同金额/规模锚点 {sorted(anc_a & anc_b)[0]} (sim={sim:.2f})"
    return False, ""


def find_duplicate(item: dict[str, Any], pool: list[tuple[str, tuple[Any, ...]]]) -> tuple[str | None, str]:
    """在 pool[(id, sig), ...] 中找第一条与 item 重复的条目。"""
    sig = signature(item)
    for other_id, other_sig in pool:
        dup, why = is_duplicate(sig, other_sig)
        if dup:
            return other_id, why
    return None, ""
