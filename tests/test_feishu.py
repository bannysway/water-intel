"""Water-Intel 飞书推送与 RSS 解析的本地单元测试（不触网）。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

from water_intel import feishu
from water_intel.cli import _parse_rss_for_card
from water_intel.config import FEED_PATH, PROJECT_ROOT
from water_intel.state import StateDB


def _sample_items(n: int = 2) -> list[dict]:
    return [
        {
            "score": 9 if i == 0 else 7,
            "category": "政策与产业" if i == 0 else "药剂与原料",
            "title": f"示例标题 {i + 1}",
            "summary": (
                "【核心要点与量化指标】要点一；【时间口径】2026-12-22；"
                "【对水务运营的实际影响】影响说明。"
            ),
            "url": f"https://example.com/a{i + 1}",
        }
        for i in range(n)
    ]


class _FakeResp:
    def __init__(self, status_code: int = 200, data=None):
        self.status_code = status_code
        self._data = data if data is not None else {"code": 0, "msg": "success"}

    def json(self):
        return self._data


class TestSign(unittest.TestCase):
    def test_sign_matches_feishu_formula(self):
        ts, secret = "1700000000", "demo-secret"
        expected = base64.b64encode(
            hmac.new(f"{ts}\n{secret}".encode("utf-8"), digestmod=hashlib.sha256).digest()
        ).decode("utf-8")
        self.assertEqual(feishu.gen_sign(ts, secret), expected)
        self.assertEqual(len(feishu.gen_sign(ts, secret)), 44)


class TestBuildCard(unittest.TestCase):
    def test_card_layout(self):
        card = feishu.build_card(_sample_items(2), batch_date="2026-12-22")
        self.assertEqual(card["msg_type"], "interactive")
        title = card["card"]["header"]["title"]["content"]
        self.assertEqual(title, "Water-Intel 水处理情报（2026-12-22 · 新增 2 条）")
        blob = json.dumps(card, ensure_ascii=False)
        self.assertIn("[9分 | 政策与产业] 示例标题 1", blob)
        self.assertIn("[7分 | 药剂与原料] 示例标题 2", blob)
        for tag in ("【核心要点与量化指标】", "【时间口径】", "【对水务运营的实际影响】"):
            self.assertIn(tag, blob)
        self.assertIn("https://bannysway.github.io/water-intel/rss.xml", blob)
        self.assertIn("https://example.com/a1", blob)

    def test_oversized_card_is_trimmed_under_limit(self):
        items = _sample_items(10)
        for it in items:
            it["summary"] = "【核心要点与量化指标】" + "数据" * 3000
        card = feishu.build_card(items, batch_date="2026-12-22")
        size = len(json.dumps(card, ensure_ascii=False).encode("utf-8"))
        self.assertLessEqual(size, feishu.MAX_CARD_BYTES)
        self.assertEqual(card["msg_type"], "interactive")


class TestSendCard(unittest.TestCase):
    def test_no_webhook_skips_silently(self):
        with mock.patch.dict("os.environ", {"FEISHU_WEBHOOK_URL": ""}, clear=False):
            status, msg = feishu.send_card({"msg_type": "interactive", "card": {}})
        self.assertEqual(status, "skipped")
        self.assertIn("FEISHU_WEBHOOK_URL", msg)

    def test_success_with_signature(self):
        captured = {}

        def fake_post(url, json=None, timeout=None, headers=None):
            captured["url"] = url
            captured["json"] = json
            return _FakeResp(200, {"code": 0, "msg": "success"})

        with mock.patch.object(httpx, "post", fake_post):
            status, _ = feishu.send_card(
                {"msg_type": "interactive", "card": {}},
                webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/xxx",
                secret="my-secret",
            )
        self.assertEqual(status, "sent")
        body = captured["json"]
        self.assertIn("timestamp", body)
        self.assertEqual(body["sign"], feishu.gen_sign(body["timestamp"], "my-secret"))

    def test_without_secret_has_no_sign_fields(self):
        captured = {}

        def fake_post(url, json=None, timeout=None, headers=None):
            captured["json"] = json
            return _FakeResp(200, {"StatusCode": 0, "StatusMessage": "success"})

        with mock.patch.object(httpx, "post", fake_post):
            status, _ = feishu.send_card(
                {"msg_type": "interactive", "card": {}},
                webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/xxx",
                secret="",
            )
        self.assertEqual(status, "sent")
        self.assertNotIn("sign", captured["json"])

    def test_timeout_and_api_error_only_warn(self):
        def timeout_post(*a, **k):
            raise httpx.ReadTimeout("timeout")

        with mock.patch.object(httpx, "post", timeout_post):
            status, msg = feishu.send_card(
                {"msg_type": "interactive"}, webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/secret-token"
            )
        self.assertEqual(status, "failed")
        self.assertNotIn("secret-token", msg)

        with mock.patch.object(
            httpx, "post", lambda *a, **k: _FakeResp(200, {"code": 19021, "msg": "sign match fail"})
        ):
            status, msg = feishu.send_card(
                {"msg_type": "interactive"}, webhook_url="https://open.feishu.cn/hook/x"
            )
        self.assertEqual(status, "failed")
        self.assertIn("19021", msg)


class TestRssParseAndState(unittest.TestCase):
    def test_parse_real_feed_latest_3(self):
        self.assertTrue(Path(FEED_PATH).exists())
        items = _parse_rss_for_card(FEED_PATH, limit=3)
        self.assertEqual(len(items), 3)
        for it in items:
            self.assertGreaterEqual(it["score"], 7)
            self.assertTrue(it["category"])
            self.assertTrue(it["title"])
            self.assertTrue(it["url"].startswith("http"))
            self.assertIn("【对水务运营的实际影响】", it["summary"])

    def test_only_new_in_feed_items_selected(self):
        with tempfile.TemporaryDirectory() as td:
            db = StateDB(Path(td) / "t.db")
            base = {
                "url": "https://example.com/1",
                "title": "条目一",
                "source_name": "测试",
                "category": "政策与产业",
                "summary": "s",
                "reason": "r",
            }
            db.upsert_scored_item({**base, "id": "a", "score": 9}, "2026-12-22T00:00:00+08:00", "t")
            db.upsert_scored_item({**base, "id": "b", "url": "https://example.com/2", "score": 5}, "2026-12-22T00:00:00+08:00", "t")
            db.upsert_scored_item({**base, "id": "c", "url": "https://example.com/3", "score": 8}, "2026-12-22T00:00:00+08:00", "t")
            # 模拟 c 被查重剔除
            db.conn.execute("UPDATE items SET in_feed = 0, dup_of = 'a' WHERE id = 'c'")
            db.conn.commit()
            got = db.get_feed_items_by_ids(["a", "b", "c"], min_score=7.0)
            self.assertEqual([x["id"] for x in got], ["a"])
            db.close()


if __name__ == "__main__":
    unittest.main()
