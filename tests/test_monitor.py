#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线单元测试：不访问 B站和钉钉，不需要真实 Cookie。"""

import base64
import hashlib
import hmac
import json
import os
import shutil
import sys
import time
import unittest
import urllib.parse
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import monitor  # noqa: E402


class WorkDir:
    """测试用工作目录。

    某些受限环境（例如 Windows 沙箱）会给 tempfile 创建的深层目录套用
    额外 ACL，导致后续文件写入失败。这里直接在工作区下的固定目录里
    创建一级子目录，兼容性更好。
    """

    def __init__(self):
        base = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".work")
        os.makedirs(base, exist_ok=True)
        self.path = os.path.join(base, "case-{}".format(uuid.uuid4().hex))
        os.makedirs(self.path)

    def __enter__(self):
        return self.path

    def __exit__(self, exc_type, exc, traceback):
        shutil.rmtree(self.path, ignore_errors=True)


def make_dynamic(
    id_str,
    text,
    pub_ts=1700000000,
    dtype="DYNAMIC_TYPE_WORD",
    major=None,
    orig=None,
    author_name="UP",
):
    return {
        "id_str": id_str,
        "type": dtype,
        "modules": {
            "module_author": {"name": author_name, "pub_ts": pub_ts},
            "module_dynamic": {
                "desc": {"text": text} if text is not None else None,
                "major": major,
                "orig": orig,
            },
        },
    }


def make_cfg(**overrides):
    cfg = {
        "ups": [{"mid": 1, "name": "测试UP"}],
        "bilibili": {
            "pull_videos": False,
            "pull_dynamics": True,
            "max_items_per_up": 5,
            "request_interval_seconds": 0,
            "timeout_seconds": 5,
        },
        "dingtalk": {"webhook": "", "secret": "", "keyword": ""},
        "push_on_first_run": False,
        "max_text_chars": 400,
        "poll_interval_seconds": 300,
        "log_level": "INFO",
        "db_path": "",
    }
    for key, value in overrides.items():
        if key == "bilibili":
            merged = dict(cfg["bilibili"])
            merged.update(value)
            cfg[key] = merged
        else:
            cfg[key] = value
    return cfg


class FakeClient:
    def __init__(self, dynamics=None, videos=None):
        self.dynamics = list(dynamics or [])
        self.videos = list(videos or [])

    def get_uname(self, mid, fallback=""):
        return fallback or "测试UP"

    def fetch_dynamics(self, mid):
        return list(self.dynamics)

    def fetch_videos(self, mid, limit):
        return list(self.videos)


class FlakyVideoClient(FakeClient):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fail_videos = True

    def fetch_videos(self, mid, limit):
        if self.fail_videos:
            raise monitor.BiliError("HTTP 412（模拟投稿接口被风控）")
        return super().fetch_videos(mid, limit)


class FakeNotifier:
    def __init__(self):
        self.messages = []

    def send_markdown(self, title, text):
        self.messages.append((title, text))


class ParseTests(unittest.TestCase):
    def test_word_dynamic(self):
        raw = make_dynamic("100", "这是一条纯文字动态")
        item = monitor.parse_dynamic(raw, 42, "测试UP")
        self.assertIsNotNone(item)
        self.assertEqual(item.kind, "dynamic")
        self.assertEqual(item.key, "dynamic:42:100")
        self.assertEqual(item.text, "这是一条纯文字动态")
        self.assertEqual(item.url, "https://t.bilibili.com/100")

    def test_video_dynamic(self):
        major = {
            "type": "MAJOR_TYPE_ARCHIVE",
            "archive": {
                "bvid": "BV1test",
                "title": "视频标题",
                "desc": "视频简介内容",
            },
        }
        raw = make_dynamic(
            "200", "UP 主配文", dtype="DYNAMIC_TYPE_AV", major=major
        )
        item = monitor.parse_dynamic(raw, 42, "测试UP")
        self.assertIsNotNone(item)
        self.assertEqual(item.kind, "video")
        self.assertEqual(item.key, "video:42:BV1test")
        self.assertEqual(item.title, "视频标题")
        self.assertIn("UP 主配文", item.text)
        self.assertIn("视频简介内容", item.text)
        self.assertEqual(item.url, "https://www.bilibili.com/video/BV1test")

    def test_opus_dynamic(self):
        major = {
            "type": "MAJOR_TYPE_OPUS",
            "opus": {"title": "", "summary": {"text": "长文动态正文"}},
        }
        raw = make_dynamic(
            "300", None, dtype="DYNAMIC_TYPE_OPUS", major=major
        )
        item = monitor.parse_dynamic(raw, 42, "测试UP")
        self.assertIsNotNone(item)
        self.assertEqual(item.text, "长文动态正文")

    def test_forward_dynamic(self):
        orig = make_dynamic(
            "301", "被转发的原文", author_name="原作者"
        )
        raw = make_dynamic(
            "302",
            "转发时写的评论",
            dtype="DYNAMIC_TYPE_FORWARD",
            orig=orig,
        )
        item = monitor.parse_dynamic(raw, 42, "测试UP")
        self.assertIsNotNone(item)
        self.assertIn("转发时写的评论", item.text)
        self.assertIn("转发自 @原作者", item.text)
        self.assertIn("被转发的原文", item.text)
        self.assertEqual(item.key, "dynamic:42:302")

    def test_live_rcmd_skipped(self):
        raw = make_dynamic("400", "直播推荐", dtype="DYNAMIC_TYPE_LIVE_RCMD")
        self.assertIsNone(monitor.parse_dynamic(raw, 42, "测试UP"))

    def test_video_parse(self):
        raw = {
            "bvid": "BV2test",
            "title": "投稿标题",
            "description": "投稿简介",
            "created": 1700000300,
        }
        item = monitor.parse_video(raw, 7, "测试UP")
        self.assertIsNotNone(item)
        self.assertEqual(item.key, "video:7:BV2test")
        self.assertEqual(item.title, "投稿标题")
        self.assertIn("投稿简介", item.text)
        self.assertEqual(item.pub_ts, 1700000300)


class ConfigTests(unittest.TestCase):
    def test_load_config_accepts_list_form_and_resolves_db(self):
        with WorkDir() as tmp:
            path = os.path.join(tmp, "config.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "ups": [{"mid": 123, "name": "甲"}, 456, {"mid": 123}],
                        "db_path": "data/seen.sqlite3",
                    },
                    fh,
                )
            cfg = monitor.load_config(path)
            self.assertEqual([up["mid"] for up in cfg["ups"]], [123, 456])
            self.assertTrue(os.path.isabs(cfg["db_path"]))
            self.assertTrue(
                cfg["db_path"].startswith(os.path.dirname(os.path.abspath(path)))
            )
            self.assertEqual(cfg["bilibili"]["max_items_per_up"], 5)
            self.assertTrue(cfg["push_on_first_run"] is False)

    def test_missing_config_raises(self):
        with self.assertRaises(monitor.ConfigError):
            monitor.load_config(os.path.join(os.path.dirname(__file__), "no-such-config.json"))


class DingTalkTests(unittest.TestCase):
    def test_signed_url(self):
        notifier = monitor.DingTalkNotifier(
            "https://oapi.dingtalk.com/robot/send?access_token=abc",
            secret="SECtest",
        )
        url = notifier._signed_url(1700000000000)
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        self.assertEqual(query["access_token"], ["abc"])
        self.assertEqual(query["timestamp"], ["1700000000000"])
        expected = base64.b64encode(
            hmac.new(
                b"SECtest", b"1700000000000\nSECtest", hashlib.sha256
            ).digest()
        ).decode("ascii")
        self.assertEqual(query["sign"][0], expected)

    def test_keyword_is_added(self):
        notifier = monitor.DingTalkNotifier(
            "https://oapi.dingtalk.com/robot/send?access_token=abc",
            keyword="B站监控",
        )
        title, text = notifier._prepare("测试标题", "正文内容")
        self.assertIn("B站监控", title)
        self.assertIn("B站监控", text)


class WbiAndStoreTests(unittest.TestCase):
    def test_sign_params(self):
        client = monitor.BilibiliClient.__new__(monitor.BilibiliClient)
        client._mixin_key = "0123456789abcdef0123456789abcdef"
        client._mixin_key_at = time.time()
        params = client._sign_params({"mid": 2, "keyword": "a b!c"})
        self.assertEqual(params["keyword"], "a bc")
        self.assertIn("wts", params)
        self.assertIn("w_rid", params)
        items = sorted((key, value) for key, value in params.items() if key != "w_rid")
        expected = hashlib.md5(
            (urllib.parse.urlencode(items) + client._mixin_key).encode("utf-8")
        ).hexdigest()
        self.assertEqual(params["w_rid"], expected)

    def test_first_run_baseline_then_push_new_then_dedup(self):
        with WorkDir() as tmp:
            store = monitor.SeenStore(os.path.join(tmp, "seen.sqlite3"))
            try:
                cfg = make_cfg()
                client = FakeClient(
                    dynamics=[make_dynamic("100", "第一条动态", 1700000001)]
                )
                notifier = FakeNotifier()
                monitor.run_cycle(cfg, client, notifier, store)
                self.assertEqual(notifier.messages, [])
                self.assertTrue(store.has_items(1))
                self.assertTrue(store.is_seen("dynamic:1:100"))

                client.dynamics = [
                    make_dynamic("101", "新动态内容", 1700000100),
                    make_dynamic("100", "第一条动态", 1700000001),
                ]
                monitor.run_cycle(cfg, client, notifier, store)
                self.assertEqual(len(notifier.messages), 1)
                title, text = notifier.messages[0]
                self.assertIn("1 条内容", title)
                self.assertIn("新动态内容", text)
                self.assertIn("https://t.bilibili.com/101", text)
                self.assertTrue(store.is_seen("dynamic:1:101"))

                monitor.run_cycle(cfg, client, notifier, store)
                self.assertEqual(len(notifier.messages), 1)
            finally:
                store.close()

    def test_push_on_first_run(self):
        with WorkDir() as tmp:
            store = monitor.SeenStore(os.path.join(tmp, "seen.sqlite3"))
            try:
                cfg = make_cfg(push_on_first_run=True)
                client = FakeClient(
                    dynamics=[make_dynamic("100", "第一条动态", 1700000001)]
                )
                notifier = FakeNotifier()
                monitor.run_cycle(cfg, client, notifier, store)
                self.assertEqual(len(notifier.messages), 1)
                self.assertIn("第一条动态", notifier.messages[0][1])
            finally:
                store.close()

    def test_dry_run_does_not_write_or_send(self):
        with WorkDir() as tmp:
            store = monitor.SeenStore(os.path.join(tmp, "seen.sqlite3"))
            try:
                cfg = make_cfg()
                client = FakeClient(
                    dynamics=[
                        make_dynamic("100", "第一条动态", 1700000001),
                        make_dynamic("101", "第二条动态", 1700000002),
                    ]
                )
                notifier = FakeNotifier()
                monitor.run_cycle(cfg, client, notifier, store, dry_run=True)
                self.assertEqual(notifier.messages, [])
                self.assertFalse(store.has_items(1))
            finally:
                store.close()

    def test_empty_first_fetch_still_marks_baseline(self):
        with WorkDir() as tmp:
            store = monitor.SeenStore(os.path.join(tmp, "seen.sqlite3"))
            try:
                cfg = make_cfg()
                client = FakeClient()
                notifier = FakeNotifier()
                monitor.run_cycle(cfg, client, notifier, store)
                self.assertTrue(store.has_baseline(1, "dynamics"))
                self.assertFalse(store.has_items(1))

                # 基线建立后再出现第一条文字动态，应该正常推送
                client.dynamics = [
                    make_dynamic("100", "后来发布的第一条动态", 1700000001)
                ]
                monitor.run_cycle(cfg, client, notifier, store)
                self.assertEqual(len(notifier.messages), 1)
                self.assertIn("后来发布的第一条动态", notifier.messages[0][1])
            finally:
                store.close()

    def test_one_failing_source_does_not_block_the_other_source(self):
        with WorkDir() as tmp:
            store = monitor.SeenStore(os.path.join(tmp, "seen.sqlite3"))
            try:
                cfg = make_cfg(
                    bilibili={"pull_videos": True, "pull_dynamics": True}
                )
                client = FlakyVideoClient(
                    dynamics=[make_dynamic("100", "旧动态", 1700000001)],
                    videos=[
                        {
                            "bvid": "BVold",
                            "title": "旧视频",
                            "description": "旧简介",
                            "created": 1700000000,
                        }
                    ],
                )
                notifier = FakeNotifier()

                # 第一轮：投稿接口失败，但动态接口仍然成功建立基线
                monitor.run_cycle(cfg, client, notifier, store)
                self.assertEqual(notifier.messages, [])
                self.assertTrue(store.has_baseline(1, "dynamics"))
                self.assertFalse(store.has_baseline(1, "videos"))
                self.assertTrue(store.is_seen("dynamic:1:100"))

                # 第二轮：投稿接口恢复；它自己的首轮只建立基线，不补发旧投稿
                client.fail_videos = False
                monitor.run_cycle(cfg, client, notifier, store)
                self.assertEqual(notifier.messages, [])
                self.assertTrue(store.has_baseline(1, "videos"))
                self.assertTrue(store.is_seen("video:1:BVold"))

                # 第三轮：出现新动态，正常推送
                client.dynamics = [
                    make_dynamic("101", "新动态", 1700000100),
                    make_dynamic("100", "旧动态", 1700000001),
                ]
                monitor.run_cycle(cfg, client, notifier, store)
                self.assertEqual(len(notifier.messages), 1)
                self.assertIn("新动态", notifier.messages[0][1])
            finally:
                store.close()

    def test_video_overflow_does_not_duplicate_dynamic_video(self):
        with WorkDir() as tmp:
            store = monitor.SeenStore(os.path.join(tmp, "seen.sqlite3"))
            try:
                cfg = make_cfg(
                    bilibili={"pull_videos": True, "pull_dynamics": True}
                )
                major = {
                    "type": "MAJOR_TYPE_ARCHIVE",
                    "archive": {
                        "bvid": "BV1test",
                        "title": "视频标题",
                        "desc": "视频简介",
                    },
                }
                client = FakeClient(
                    dynamics=[
                        make_dynamic(
                            "200",
                            "UP 主配文",
                            1700000001,
                            dtype="DYNAMIC_TYPE_AV",
                            major=major,
                        )
                    ],
                    videos=[
                        {
                            "bvid": "BV1test",
                            "title": "视频标题",
                            "description": "视频简介",
                            "created": 1700000001,
                        }
                    ],
                )
                notifier = FakeNotifier()
                # 首轮基线：同一条视频在动态和投稿里都出现，只应记录一次
                monitor.run_cycle(cfg, client, notifier, store)
                self.assertEqual(notifier.messages, [])
                self.assertTrue(store.is_seen("video:1:BV1test"))

                # 第二轮：两个接口仍然返回它，不应重复推送
                monitor.run_cycle(cfg, client, notifier, store)
                self.assertEqual(notifier.messages, [])

                # 出现新投稿：两条渠道都有，也只推送一次
                client.videos.append(
                    {
                        "bvid": "BV3test",
                        "title": "新视频",
                        "description": "新简介",
                        "created": 1700000200,
                    }
                )
                monitor.run_cycle(cfg, client, notifier, store)
                self.assertEqual(len(notifier.messages), 1)
                self.assertIn("新视频", notifier.messages[0][1])
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
