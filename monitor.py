#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""监控 B 站指定 UP 主的动态与投稿，并通过钉钉机器人推送文字内容。

只依赖 Python 标准库，兼容 Python 3.8+。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import html
import json
import logging
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

LOG = logging.getLogger("bilipush")

SHANGHAI_TZ = timezone(timedelta(hours=8))
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
WBI_MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
    33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40, 61,
    26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36,
    20, 34, 44, 52,
]
SKIP_DYNAMIC_TYPES = {
    "DYNAMIC_TYPE_LIVE_RCMD",
    "DYNAMIC_TYPE_LIVE",
    "DYNAMIC_TYPE_ADS",
    "DYNAMIC_TYPE_BANNER",
}
KIND_LABELS = {"video": "视频", "dynamic": "动态"}
SOURCE_LABELS = {"dynamics": "动态", "videos": "投稿"}
SAFE_UPDATE_COOKIE_NAMES = {"buvid3", "buvid4", "b_nut", "b_lsid", "_uuid"}
MAX_MARKDOWN_CHARS = 18000

DEFAULT_BILIBILI = {
    "cookie": "",
    "pull_videos": True,
    "pull_dynamics": True,
    "max_items_per_up": 5,
    "request_interval_seconds": 1.5,
    "timeout_seconds": 15,
}
DEFAULT_DINGTALK = {"webhook": "", "secret": "", "keyword": ""}
DEFAULT_CONFIG = {
    "ups": [],
    "poll_interval_seconds": 300,
    "push_on_first_run": False,
    "max_text_chars": 400,
    "db_path": "data/seen.sqlite3",
    "log_level": "INFO",
}


class ConfigError(Exception):
    pass


class BiliError(Exception):
    pass


class BiliApiError(BiliError):
    def __init__(self, code: Any, message: str = "", url: str = "") -> None:
        self.code = code
        self.message = str(message or "")
        self.url = url
        text = "B站接口错误 code={}".format(code)
        if self.message:
            text += " message={}".format(self.message)
        if code in (-352, -412):
            text += "（B站风控：请确认 Cookie 有效、降低轮询频率）"
        elif code == -101:
            text += "（账号未登录：Cookie 中的 SESSDATA 可能已失效）"
        super().__init__(text)


@dataclass
class FeedItem:
    key: str
    uid: int
    uname: str
    kind: str
    title: str
    text: str
    url: str
    pub_ts: int


@dataclass
class SourceFetch:
    source: str
    items: List[FeedItem]
    error: str = ""


def load_config(path: str) -> Dict[str, Any]:
    config_path = os.path.abspath(path)
    try:
        with open(config_path, "r", encoding="utf-8-sig") as fh:
            raw = json.load(fh)
    except FileNotFoundError:
        raise ConfigError(
            "找不到配置文件 {}，请参考 config.example.json 创建 config.json".format(config_path)
        )
    except json.JSONDecodeError as exc:
        raise ConfigError("配置文件 {} 不是合法 JSON：{}".format(config_path, exc))
    if not isinstance(raw, dict):
        raise ConfigError("配置文件顶层必须是 JSON 对象")

    cfg: Dict[str, Any] = dict(DEFAULT_CONFIG)
    for key in ("poll_interval_seconds", "push_on_first_run", "max_text_chars", "db_path", "log_level"):
        if key in raw:
            cfg[key] = raw[key]

    raw_bilibili = raw.get("bilibili") or {}
    raw_dingtalk = raw.get("dingtalk") or {}
    if not isinstance(raw_bilibili, dict):
        raise ConfigError("bilibili 必须是 JSON 对象")
    if not isinstance(raw_dingtalk, dict):
        raise ConfigError("dingtalk 必须是 JSON 对象")
    cfg["bilibili"] = dict(DEFAULT_BILIBILI)
    cfg["bilibili"].update(raw_bilibili)
    cfg["dingtalk"] = dict(DEFAULT_DINGTALK)
    cfg["dingtalk"].update(raw_dingtalk)

    # 环境变量优先于配置文件，便于把凭据留在 systemd/服务器环境中。
    if "BILI_COOKIE" in os.environ:
        cfg["bilibili"]["cookie"] = os.environ["BILI_COOKIE"]
    if "DINGTALK_WEBHOOK" in os.environ:
        cfg["dingtalk"]["webhook"] = os.environ["DINGTALK_WEBHOOK"]
    if "DINGTALK_SECRET" in os.environ:
        cfg["dingtalk"]["secret"] = os.environ["DINGTALK_SECRET"]
    if "DINGTALK_KEYWORD" in os.environ:
        cfg["dingtalk"]["keyword"] = os.environ["DINGTALK_KEYWORD"]
    if os.environ.get("BILI_PUSH_DB"):
        cfg["db_path"] = os.environ["BILI_PUSH_DB"]

    try:
        cfg["poll_interval_seconds"] = max(30, int(cfg["poll_interval_seconds"]))
        cfg["max_text_chars"] = max(0, int(cfg["max_text_chars"]))
        cfg["push_on_first_run"] = bool(cfg["push_on_first_run"])
        cfg["bilibili"]["max_items_per_up"] = max(1, int(cfg["bilibili"]["max_items_per_up"]))
        cfg["bilibili"]["pull_videos"] = bool(cfg["bilibili"]["pull_videos"])
        cfg["bilibili"]["pull_dynamics"] = bool(cfg["bilibili"]["pull_dynamics"])
        if not cfg["bilibili"]["pull_videos"] and not cfg["bilibili"]["pull_dynamics"]:
            raise ConfigError("pull_videos 和 pull_dynamics 不能同时为 false")
        cfg["bilibili"]["request_interval_seconds"] = max(
            0.0, float(cfg["bilibili"]["request_interval_seconds"])
        )
        cfg["bilibili"]["timeout_seconds"] = max(1.0, float(cfg["bilibili"]["timeout_seconds"]))
    except (TypeError, ValueError) as exc:
        raise ConfigError("数值配置有误：{}".format(exc))

    db_path = str(cfg.get("db_path") or "data/seen.sqlite3")
    if not os.path.isabs(db_path):
        db_path = os.path.join(os.path.dirname(config_path), db_path)
    cfg["db_path"] = db_path

    ups_raw = raw.get("ups") or []
    if not isinstance(ups_raw, list):
        raise ConfigError('ups 必须是数组，例如 [{"mid": 123456}]')
    ups: List[Dict[str, Any]] = []
    seen_mids = set()
    for index, entry in enumerate(ups_raw):
        if isinstance(entry, dict):
            mid_value = entry.get("mid")
            name = str(entry.get("name") or "").strip()
        elif isinstance(entry, (int, str)):
            mid_value = entry
            name = ""
        else:
            raise ConfigError("ups[{}] 格式无效".format(index))
        try:
            mid = int(str(mid_value).strip())
        except (TypeError, ValueError):
            raise ConfigError("ups[{}] 的 mid 无效：{!r}".format(index, mid_value))
        if mid <= 0:
            raise ConfigError("ups[{}] 的 mid 必须是正整数".format(index))
        if mid in seen_mids:
            LOG.warning("ups 中 mid=%s 重复，已忽略重复项", mid)
            continue
        seen_mids.add(mid)
        ups.append({"mid": mid, "name": name})
    if not ups:
        raise ConfigError("ups 不能为空，请至少配置一个要监控的 UP 主 mid")
    cfg["ups"] = ups
    return cfg


def clean_text(value: Any) -> str:
    if value is None:
        return ""
    text = html.unescape(str(value))
    text = text.replace("\u200b", "").replace("\ufeff", "")
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text.strip()


def truncate(text: str, limit: int) -> str:
    if limit and limit > 0 and len(text) > limit:
        return text[: max(1, limit - 1)].rstrip() + "…"
    return text


def format_time(timestamp: Any) -> str:
    try:
        ts = int(timestamp)
    except (TypeError, ValueError):
        return "未知时间"
    if ts <= 0:
        return "未知时间"
    try:
        return datetime.fromtimestamp(ts, SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M")
    except (OverflowError, OSError, ValueError):
        return "未知时间"


def _nodes_plain(container: Any) -> str:
    if not isinstance(container, dict):
        return ""
    nodes = container.get("rich_text_nodes") or []
    parts: List[str] = []
    if isinstance(nodes, list):
        for node in nodes:
            if isinstance(node, dict) and node.get("text"):
                parts.append(str(node["text"]))
    return clean_text("".join(parts))


def _node_text(node: Any) -> str:
    if isinstance(node, str):
        return clean_text(node)
    if not isinstance(node, dict):
        return ""
    if node.get("text"):
        return clean_text(node["text"])
    return _nodes_plain(node)


def _absolute_url(url: Any) -> str:
    text = clean_text(url)
    if not text:
        return ""
    if text.startswith("//"):
        return "https:" + text
    if text.startswith("/"):
        return "https://www.bilibili.com" + text
    if text.startswith("http://") or text.startswith("https://"):
        return text
    return "https://" + text


def _extract_major(major: Any) -> Dict[str, str]:
    result = {"title": "", "text": "", "url": "", "kind": "dynamic", "bvid": ""}
    if not isinstance(major, dict):
        return result
    mtype = str(major.get("type") or "")

    archive = major.get("archive")
    if isinstance(archive, dict) or mtype == "MAJOR_TYPE_ARCHIVE":
        archive = archive if isinstance(archive, dict) else {}
        bvid = clean_text(archive.get("bvid"))
        result.update(
            {
                "title": clean_text(archive.get("title")),
                "text": clean_text(archive.get("desc")),
                "url": "https://www.bilibili.com/video/{}".format(bvid) if bvid else "",
                "kind": "video",
                "bvid": bvid,
            }
        )
        return result

    opus = major.get("opus")
    if isinstance(opus, dict) or mtype == "MAJOR_TYPE_OPUS":
        opus = opus if isinstance(opus, dict) else {}
        summary = opus.get("summary") or {}
        text = clean_text(summary.get("text")) or _nodes_plain(summary)
        result.update({"title": clean_text(opus.get("title")), "text": text})
        return result

    article = major.get("article")
    if isinstance(article, dict) or mtype == "MAJOR_TYPE_ARTICLE":
        article = article if isinstance(article, dict) else {}
        aid = clean_text(article.get("id"))
        url = _absolute_url(article.get("jump_url"))
        if not url and aid:
            url = "https://www.bilibili.com/read/cv{}".format(aid)
        result.update(
            {
                "title": clean_text(article.get("title")),
                "text": clean_text(article.get("desc")),
                "url": url,
            }
        )
        return result

    draw = major.get("draw")
    if isinstance(draw, dict) or mtype == "MAJOR_TYPE_DRAW":
        # 图文动态的正文一般在 module_dynamic.desc 里。
        return result

    season = major.get("ugc_season")
    if isinstance(season, dict) or mtype == "MAJOR_TYPE_UGC_SEASON":
        season = season if isinstance(season, dict) else {}
        result.update(
            {
                "title": clean_text(season.get("title")),
                "text": clean_text(season.get("desc")),
                "url": _absolute_url(season.get("jump_url")),
            }
        )
        return result

    common = major.get("common")
    if isinstance(common, dict) or mtype == "MAJOR_TYPE_COMMON":
        common = common if isinstance(common, dict) else {}
        result.update(
            {
                "title": clean_text(common.get("title")),
                "text": clean_text(common.get("desc")),
                "url": _absolute_url(common.get("jump_url")),
            }
        )
        return result

    pgc = major.get("pgc")
    if isinstance(pgc, dict) or mtype == "MAJOR_TYPE_PGC":
        pgc = pgc if isinstance(pgc, dict) else {}
        result.update(
            {
                "title": clean_text(pgc.get("title")),
                "url": _absolute_url(pgc.get("jump_url")),
            }
        )
        return result

    return result


def parse_dynamic(raw: Any, uid: int, uname: str) -> Optional[FeedItem]:
    if not isinstance(raw, dict):
        return None
    id_value = raw.get("id_str") or raw.get("id")
    if not id_value:
        return None
    id_str = str(id_value).strip()
    dtype = str(raw.get("type") or "")
    if dtype in SKIP_DYNAMIC_TYPES:
        return None

    modules = raw.get("modules") or {}
    author = modules.get("module_author") or {}
    try:
        pub_ts = int(author.get("pub_ts") or raw.get("pub_ts") or 0)
    except (TypeError, ValueError):
        pub_ts = 0
    if pub_ts <= 0:
        pub_ts = int(time.time())

    dyn = modules.get("module_dynamic") or {}
    desc = _node_text(dyn.get("desc"))
    major = _extract_major(dyn.get("major"))
    chunks: List[str] = []
    if desc:
        chunks.append(desc)
    if major["text"] and major["text"] not in chunks:
        chunks.append(major["text"])

    title = major["title"]
    if major["kind"] == "video" and major["bvid"]:
        kind = "video"
        key = "video:{}:{}".format(uid, major["bvid"])
        url = major["url"] or "https://www.bilibili.com/video/{}".format(major["bvid"])
    else:
        kind = "dynamic"
        key = "dynamic:{}:{}".format(uid, id_str)
        url = major["url"] or "https://t.bilibili.com/{}".format(id_str)

    orig = dyn.get("orig") or raw.get("orig")
    if isinstance(orig, dict):
        orig_modules = orig.get("modules") or {}
        orig_author = orig_modules.get("module_author") or {}
        orig_dyn = orig_modules.get("module_dynamic") or {}
        orig_desc = _node_text(orig_dyn.get("desc"))
        orig_major = _extract_major(orig_dyn.get("major"))
        orig_name = clean_text(orig_author.get("name")) or "原作者"
        marker = "转发自 @{}".format(orig_name)
        if orig_major["title"]:
            marker += "：{}".format(orig_major["title"])
        chunks.append(marker)
        orig_texts: List[str] = []
        for text in (orig_desc, orig_major["text"]):
            if text and text not in chunks and text not in orig_texts:
                orig_texts.append(text)
        if orig_texts:
            chunks.append("\n".join(orig_texts))
        if orig_major["url"]:
            chunks.append("原文链接：{}".format(orig_major["url"]))
        if not title and orig_major["title"]:
            title = orig_major["title"]

    text = "\n".join(chunks).strip()
    if not title and not text:
        return None
    return FeedItem(
        key=key,
        uid=int(uid),
        uname=uname,
        kind=kind,
        title=title,
        text=text,
        url=url,
        pub_ts=pub_ts,
    )


def parse_video(raw: Any, uid: int, uname: str) -> Optional[FeedItem]:
    if not isinstance(raw, dict):
        return None
    bvid = clean_text(raw.get("bvid"))
    if not bvid:
        return None
    title = clean_text(raw.get("title")) or bvid
    desc = clean_text(raw.get("description"))
    try:
        pub_ts = int(raw.get("created") or 0)
    except (TypeError, ValueError):
        pub_ts = 0
    if pub_ts <= 0:
        pub_ts = int(time.time())
    text = "简介：{}".format(desc) if desc else ""
    return FeedItem(
        key="video:{}:{}".format(uid, bvid),
        uid=int(uid),
        uname=uname,
        kind="video",
        title=title,
        text=text,
        url="https://www.bilibili.com/video/{}".format(bvid),
        pub_ts=pub_ts,
    )


class BilibiliClient:
    def __init__(self, cookie: str = "", timeout: float = 15.0, request_interval: float = 1.5) -> None:
        self.timeout = max(1.0, float(timeout))
        self.request_interval = max(0.0, float(request_interval))
        self._cookies = self._parse_cookie(cookie)
        self._last_request_at = 0.0
        self._mixin_key: Optional[str] = None
        self._mixin_key_at = 0.0
        self._name_cache: Dict[int, str] = {}
        self._ensure_fingerprint_cookies()

    @staticmethod
    def _parse_cookie(cookie: Any) -> Dict[str, str]:
        cookies: Dict[str, str] = {}
        text = str(cookie or "").strip()
        if text.lower().startswith("cookie:"):
            text = text[len("cookie:"):].strip()
        for part in text.replace("\n", ";").split(";"):
            part = part.strip()
            if not part or "=" not in part:
                continue
            name, value = part.split("=", 1)
            name = name.strip()
            value = value.strip()
            if name:
                cookies[name] = value
        return cookies

    def _cookie_header(self) -> str:
        return "; ".join("{}={}".format(key, value) for key, value in self._cookies.items())

    def _merge_set_cookie(self, headers: Any) -> None:
        try:
            values = headers.get_all("Set-Cookie") or []
        except AttributeError:
            return
        for line in values:
            first = line.split(";", 1)[0].strip()
            if "=" not in first:
                continue
            name, value = first.split("=", 1)
            name = name.strip()
            value = value.strip()
            if name in SAFE_UPDATE_COOKIE_NAMES and value:
                self._cookies[name] = value

    def _throttle(self) -> None:
        if self.request_interval > 0:
            wait = self.request_interval - (time.monotonic() - self._last_request_at)
            if wait > 0:
                time.sleep(wait)
        self._last_request_at = time.monotonic()

    def _http_get_json(
        self,
        url: str,
        params: Optional[Dict[str, Any]] = None,
        referer: str = "https://www.bilibili.com/",
        sign: bool = False,
        check: bool = True,
    ) -> Dict[str, Any]:
        params = dict(params or {})
        if sign:
            params = self._sign_params(params)
        final_url = url
        if params:
            final_url += ("&" if "?" in url else "?") + urllib.parse.urlencode(sorted(params.items()))
        parsed_referer = urllib.parse.urlparse(referer)
        origin = "https://www.bilibili.com"
        if parsed_referer.scheme and parsed_referer.netloc:
            origin = "{}://{}".format(parsed_referer.scheme, parsed_referer.netloc)
        headers = {
            "User-Agent": DEFAULT_UA,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Referer": referer,
            "Origin": origin,
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-site",
        }
        cookie_header = self._cookie_header()
        if cookie_header:
            headers["Cookie"] = cookie_header
        request = urllib.request.Request(final_url, headers=headers, method="GET")
        endpoint = url.rsplit("/", 1)[-1]
        self._throttle()
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                self._merge_set_cookie(response.headers)
                raw_body = response.read()
        except urllib.error.HTTPError as exc:
            snippet = ""
            try:
                snippet = exc.read().decode("utf-8", "replace")[:200]
            except Exception:  # noqa: BLE001
                pass
            detail = "HTTP {}（{}）".format(exc.code, endpoint)
            if snippet:
                detail += "：{}".format(snippet)
            raise BiliError(detail) from exc
        except urllib.error.URLError as exc:
            raise BiliError("网络错误（{}）：{}".format(endpoint, exc.reason)) from exc
        except (TimeoutError, OSError) as exc:
            raise BiliError("网络错误（{}）：{}".format(endpoint, exc)) from exc

        text = raw_body.decode("utf-8", "replace")
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise BiliError("B站返回非 JSON 内容（{}）：{!r}".format(endpoint, text[:120])) from exc
        if not isinstance(data, dict):
            raise BiliError("B站返回数据格式异常（{}）".format(endpoint))
        if check:
            code = data.get("code")
            if code != 0:
                raise BiliApiError(code, data.get("message") or data.get("msg") or "", url)
        return data

    def _ensure_fingerprint_cookies(self) -> None:
        if not self._cookies.get("buvid3") or not self._cookies.get("buvid4"):
            try:
                data = self._http_get_json(
                    "https://api.bilibili.com/x/frontend/finger/spi",
                    referer="https://www.bilibili.com/",
                    check=False,
                )
                payload = data.get("data") or {}
                if payload.get("b_3"):
                    self._cookies["buvid3"] = str(payload["b_3"])
                if payload.get("b_4"):
                    self._cookies["buvid4"] = str(payload["b_4"])
            except BiliError as exc:
                LOG.warning("自动获取 buvid 指纹失败（登录 Cookie 通常足够）：%s", exc)
        if "b_nut" not in self._cookies:
            self._cookies["b_nut"] = str(int(time.time()))

    def _get_mixin_key(self, force: bool = False) -> str:
        if not force and self._mixin_key and (time.time() - self._mixin_key_at) < 1800:
            return self._mixin_key
        data = self._http_get_json(
            "https://api.bilibili.com/x/web-interface/nav",
            referer="https://www.bilibili.com/",
            check=False,
        )
        wbi = (data.get("data") or {}).get("wbi_img") or {}
        img_url = str(wbi.get("img_url") or "")
        sub_url = str(wbi.get("sub_url") or "")
        img_key = img_url.rsplit("/", 1)[-1].split(".", 1)[0]
        sub_key = sub_url.rsplit("/", 1)[-1].split(".", 1)[0]
        if not img_key or not sub_key:
            code = data.get("code")
            message = data.get("message") or data.get("msg") or ""
            raise BiliError(
                "获取 WBI 密钥失败（code={} {}），通常是 Cookie 失效或被风控".format(code, message)
            )
        raw = img_key + sub_key
        if len(raw) < 64:
            raise BiliError("获取 WBI 密钥失败：密钥长度异常")
        mixin_key = "".join(raw[index] for index in WBI_MIXIN_KEY_ENC_TAB)[:32]
        self._mixin_key = mixin_key
        self._mixin_key_at = time.time()
        return mixin_key

    def _sign_params(self, params: Dict[str, Any]) -> Dict[str, str]:
        mixin_key = self._get_mixin_key()
        signed: Dict[str, str] = {}
        for key, value in params.items():
            text = str(value)
            signed[str(key)] = "".join(ch for ch in text if ch not in "!'()*")
        signed["wts"] = str(int(time.time()))
        query = urllib.parse.urlencode(sorted(signed.items()))
        signed["w_rid"] = hashlib.md5((query + mixin_key).encode("utf-8")).hexdigest()
        return signed

    def _signed_json(self, url: str, params: Dict[str, Any], referer: str) -> Dict[str, Any]:
        try:
            return self._http_get_json(url, params=params, referer=referer, sign=True)
        except BiliApiError as exc:
            if exc.code == -352:
                LOG.warning("B站接口返回 -352，刷新 WBI 密钥后重试一次")
                try:
                    self._get_mixin_key(force=True)
                except BiliError as refresh_exc:
                    LOG.warning("刷新 WBI 密钥失败：%s", refresh_exc)
                return self._http_get_json(url, params=params, referer=referer, sign=True)
            raise

    def get_uname(self, mid: int, fallback: str = "") -> str:
        mid = int(mid)
        fallback = clean_text(fallback)
        if mid in self._name_cache:
            return self._name_cache[mid]
        name = ""
        if not fallback:
            try:
                data = self._http_get_json(
                    "https://api.bilibili.com/x/web-interface/card",
                    params={"mid": mid},
                    referer="https://space.bilibili.com/{}".format(mid),
                    check=False,
                )
                card = (data.get("data") or {}).get("card") or {}
                name = clean_text(card.get("name"))
            except BiliError as exc:
                LOG.warning("获取 UP 主 %s 昵称失败，使用默认称呼：%s", mid, exc)
        name = name or fallback or "UP主{}".format(mid)
        self._name_cache[mid] = name
        return name

    def fetch_dynamics(self, mid: int) -> List[Dict[str, Any]]:
        data = self._signed_json(
            "https://api.bilibili.com/x/polymer/web-dynamic/v1/feed/space",
            params={"host_mid": int(mid), "timezone_offset": "-480"},
            referer="https://space.bilibili.com/{}/dynamic".format(int(mid)),
        )
        items = (data.get("data") or {}).get("items")
        if not isinstance(items, list):
            raise BiliError("动态接口返回结构异常：缺少 data.items")
        return items

    def fetch_videos(self, mid: int, limit: int) -> List[Dict[str, Any]]:
        data = self._signed_json(
            "https://api.bilibili.com/x/space/wbi/arc/search",
            params={
                "mid": int(mid),
                "tid": 0,
                "pn": 1,
                "ps": max(1, int(limit)),
                "order": "pubdate",
                "keyword": "",
            },
            referer="https://space.bilibili.com/{}/video".format(int(mid)),
        )
        vlist = (((data.get("data") or {}).get("list") or {}).get("vlist") or [])
        if not isinstance(vlist, list):
            raise BiliError("投稿接口返回结构异常：缺少 data.list.vlist")
        return vlist


class DingTalkNotifier:
    def __init__(
        self,
        webhook: str,
        secret: str = "",
        keyword: str = "",
        timeout: float = 15.0,
        max_retries: int = 3,
        min_send_interval: float = 3.2,
    ) -> None:
        self.webhook = webhook
        self.secret = secret
        self.keyword = keyword
        self.timeout = timeout
        self.max_retries = max(1, int(max_retries))
        self.min_send_interval = max(0.0, float(min_send_interval))
        self._last_send_at = 0.0

    def _signed_url(self, timestamp_ms: Optional[int] = None) -> str:
        timestamp = str(int(time.time() * 1000) if timestamp_ms is None else int(timestamp_ms))
        url = self.webhook
        if self.secret:
            string_to_sign = "{}\n{}".format(timestamp, self.secret)
            digest = hmac.new(
                self.secret.encode("utf-8"),
                string_to_sign.encode("utf-8"),
                hashlib.sha256,
            ).digest()
            sign = base64.b64encode(digest).decode("ascii")
            separator = "&" if "?" in url else "?"
            url = "{}{}timestamp={}&sign={}".format(
                url, separator, timestamp, urllib.parse.quote_plus(sign)
            )
        return url

    def _prepare(self, title: str, text: str) -> Tuple[str, str]:
        if self.keyword:
            if self.keyword not in title:
                title = "【{}】{}".format(self.keyword, title)
            if self.keyword not in text:
                text = "【{}】\n{}".format(self.keyword, text)
        if len(text) > MAX_MARKDOWN_CHARS:
            text = text[:MAX_MARKDOWN_CHARS] + "\n…（内容过长已截断）"
        return title, text

    def _throttle_send(self) -> None:
        if self.min_send_interval > 0:
            wait = self.min_send_interval - (time.monotonic() - self._last_send_at)
            if wait > 0:
                time.sleep(wait)
        self._last_send_at = time.monotonic()

    def send_markdown(self, title: str, text: str) -> None:
        title, text = self._prepare(str(title), str(text))
        payload = {"msgtype": "markdown", "markdown": {"title": title, "text": text}}
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        last_error: Optional[Exception] = None
        for attempt in range(1, self.max_retries + 1):
            try:
                self._throttle_send()
                request = urllib.request.Request(
                    self._signed_url(),
                    data=data,
                    headers={
                        "Content-Type": "application/json; charset=utf-8",
                        "User-Agent": DEFAULT_UA,
                    },
                    method="POST",
                )
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    body = response.read().decode("utf-8", "replace")
                try:
                    result = json.loads(body)
                except ValueError as exc:
                    raise BiliError("钉钉返回非 JSON 内容：{!r}".format(body[:200])) from exc
                if result.get("errcode") != 0:
                    raise BiliError(
                        "钉钉推送失败 errcode={} errmsg={}".format(
                            result.get("errcode"), result.get("errmsg")
                        )
                    )
                return
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                LOG.warning("钉钉推送失败（第 %d/%d 次）：%s", attempt, self.max_retries, exc)
                if attempt < self.max_retries:
                    time.sleep(2 ** attempt)
        raise BiliError("钉钉推送重试 {} 次后仍失败：{}".format(self.max_retries, last_error))


class SeenStore:
    def __init__(self, db_path: str) -> None:
        directory = os.path.dirname(os.path.abspath(db_path))
        os.makedirs(directory, exist_ok=True)
        self.db_path = db_path
        self.conn = sqlite3.connect(db_path, timeout=15)
        # 使用单文件日志模式，便于把状态库提交进 Git（GitHub Actions）。
        self.conn.execute("PRAGMA journal_mode=DELETE")
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS seen (
                key TEXT PRIMARY KEY,
                uid INTEGER NOT NULL,
                kind TEXT NOT NULL,
                title TEXT,
                url TEXT,
                pub_ts INTEGER,
                first_seen INTEGER NOT NULL,
                pushed INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_seen_uid ON seen(uid)")
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)"
        )
        self.conn.commit()

    def has_items(self, uid: int) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM seen WHERE uid = ? LIMIT 1", (int(uid),)
        ).fetchone()
        return row is not None

    @staticmethod
    def _baseline_key(uid: int, source: str) -> str:
        return "baseline:{}:{}".format(int(uid), source)

    def has_baseline(self, uid: int, source: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM meta WHERE key = ?",
            (self._baseline_key(uid, source),),
        ).fetchone()
        return row is not None

    def mark_baseline(self, uid: int, source: str) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                (self._baseline_key(uid, source), str(int(time.time()))),
            )

    def is_seen(self, key: str) -> bool:
        row = self.conn.execute("SELECT 1 FROM seen WHERE key = ? LIMIT 1", (key,)).fetchone()
        return row is not None

    def mark_many(self, items: List[FeedItem], pushed: bool) -> None:
        now = int(time.time())
        rows = [
            (
                item.key,
                item.uid,
                item.kind,
                item.title,
                item.url,
                item.pub_ts,
                now,
                1 if pushed else 0,
            )
            for item in items
        ]
        if not rows:
            return
        with self.conn:
            self.conn.executemany(
                "INSERT OR IGNORE INTO seen "
                "(key, uid, kind, title, url, pub_ts, first_seen, pushed) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:  # noqa: BLE001
            pass


def fetch_sources(
    client: BilibiliClient,
    cfg: Dict[str, Any],
    uid: int,
    uname: str,
) -> List[SourceFetch]:
    bcfg = cfg["bilibili"]
    limit = max(1, int(bcfg.get("max_items_per_up", 5)))
    sources: List[SourceFetch] = []

    if bcfg.get("pull_dynamics", True):
        try:
            raws = client.fetch_dynamics(uid)
            parsed: List[FeedItem] = []
            for raw in raws:
                item = parse_dynamic(raw, uid, uname)
                if item is not None:
                    parsed.append(item)
            parsed.sort(key=lambda it: it.pub_ts, reverse=True)
            sources.append(SourceFetch("dynamics", parsed[:limit]))
        except Exception as exc:  # noqa: BLE001
            sources.append(SourceFetch("dynamics", [], str(exc)))

    if bcfg.get("pull_videos", True):
        try:
            raws = client.fetch_videos(uid, limit)
            parsed = []
            for raw in raws[:limit]:
                item = parse_video(raw, uid, uname)
                if item is not None:
                    parsed.append(item)
            parsed.sort(key=lambda it: it.pub_ts, reverse=True)
            sources.append(SourceFetch("videos", parsed))
        except Exception as exc:  # noqa: BLE001
            sources.append(SourceFetch("videos", [], str(exc)))

    return sources


def render_batch(uname: str, items: List[FeedItem], cfg: Dict[str, Any]) -> Tuple[str, str]:
    count = len(items)
    max_chars = int(cfg.get("max_text_chars", 400))
    title = "{} 更新了 {} 条内容".format(uname, count)
    lines = ["### {} 更新了 {} 条内容".format(uname, count), ""]
    for index, item in enumerate(items):
        label = KIND_LABELS.get(item.kind, "内容")
        item_title = truncate(item.title, 80) if item.title else ""
        if item_title:
            lines.append("**{}｜{}**".format(label, item_title))
        else:
            lines.append("**{}**".format(label))
        lines.append("发布时间：{}".format(format_time(item.pub_ts)))
        body = truncate(item.text, max_chars)
        if body:
            lines.append(body)
        lines.append("[查看原文]({})".format(item.url))
        if index < count - 1:
            lines.append("")
    return title, "\n".join(lines).strip()


def run_cycle(
    cfg: Dict[str, Any],
    client: BilibiliClient,
    notifier: Optional[DingTalkNotifier],
    store: SeenStore,
    dry_run: bool = False,
) -> None:
    push_on_first_run = bool(cfg.get("push_on_first_run", False))
    for up in cfg["ups"]:
        uid = int(up["mid"])
        configured_name = str(up.get("name") or "").strip()
        try:
            uname = client.get_uname(uid, configured_name)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("获取 UP 主 %s 名称失败：%s", uid, exc)
            uname = configured_name or "UP主{}".format(uid)

        try:
            sources = fetch_sources(client, cfg, uid, uname)
        except Exception as exc:  # noqa: BLE001
            LOG.error("[%s] 抓取过程异常：%s", uname, exc)
            continue

        to_push: Dict[str, FeedItem] = {}
        baseline_counts: Dict[str, int] = {}

        for source in sources:
            label = SOURCE_LABELS.get(source.source, source.source)
            if source.error:
                LOG.error("[%s] %s抓取失败：%s", uname, label, source.error)
                continue
            baseline_done = store.has_baseline(uid, source.source)
            unseen = [item for item in source.items if not store.is_seen(item.key)]
            unseen.sort(key=lambda item: item.pub_ts, reverse=True)
            if baseline_done:
                for item in unseen:
                    to_push.setdefault(item.key, item)
                continue

            if push_on_first_run:
                for item in unseen:
                    to_push.setdefault(item.key, item)
                if not dry_run:
                    store.mark_baseline(uid, source.source)
                continue

            if dry_run:
                baseline_counts[source.source] = len(unseen)
                continue
            if unseen:
                store.mark_many(unseen, pushed=False)
            store.mark_baseline(uid, source.source)
            if unseen:
                LOG.info(
                    "[%s] %s首轮基线：已记录 %d 条，不补发历史内容",
                    uname, label, len(unseen),
                )
            else:
                LOG.info("[%s] %s首轮基线：当前没有可记录的文字内容", uname, label)
            continue

        if dry_run:
            if baseline_counts:
                parts = [
                    "{} {} 条".format(SOURCE_LABELS.get(key, key), count)
                    for key, count in baseline_counts.items()
                ]
                print(
                    "[dry-run] {}：以下来源将建立首轮基线（仅记录、不推送）：{}".format(
                        uname, "，".join(parts)
                    )
                )
            if to_push:
                preview_items = sorted(
                    to_push.values(), key=lambda item: item.pub_ts, reverse=True
                )
                title, text = render_batch(uname, preview_items, cfg)
                print("=" * 60)
                print(
                    "[dry-run] {}：发现 {} 条未处理内容，正式运行会推送如下消息：".format(
                        uname, len(preview_items)
                    )
                )
                print("标题：{}".format(title))
                print(text)
                print("=" * 60)
                sys.stdout.flush()
            continue

        if not to_push:
            LOG.debug("[%s] 没有新内容", uname)
            continue

        if notifier is None:
            raise RuntimeError("未配置钉钉推送渠道")
        items_to_push = sorted(
            to_push.values(), key=lambda item: item.pub_ts, reverse=True
        )
        title, text = render_batch(uname, items_to_push, cfg)
        try:
            notifier.send_markdown(title, text)
        except Exception as exc:  # noqa: BLE001
            LOG.error(
                "[%s] 钉钉推送失败，下一轮会重试（%d 条）：%s",
                uname, len(items_to_push), exc,
            )
            continue
        store.mark_many(items_to_push, pushed=True)
        LOG.info("[%s] 已推送 %d 条", uname, len(items_to_push))


def build_notifier(cfg: Dict[str, Any]) -> DingTalkNotifier:
    ding = cfg["dingtalk"]
    webhook = str(ding.get("webhook") or "").strip()
    if not webhook:
        raise ConfigError(
            "未配置钉钉 webhook：请填写 config.json 的 dingtalk.webhook，或设置环境变量 DINGTALK_WEBHOOK"
        )
    if not webhook.lower().startswith(("http://", "https://")):
        raise ConfigError("钉钉 webhook 必须以 http:// 或 https:// 开头")
    return DingTalkNotifier(
        webhook=webhook,
        secret=str(ding.get("secret") or "").strip(),
        keyword=str(ding.get("keyword") or "").strip(),
        timeout=float(cfg["bilibili"].get("timeout_seconds", 15)),
    )


def parse_args(argv: Optional[List[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="监控 B 站 UP 主动态/投稿，并通过钉钉机器人推送文字内容"
    )
    parser.add_argument(
        "--config",
        default=os.environ.get("BILI_PUSH_CONFIG") or "config.json",
        help="配置文件路径（默认 config.json，也可用环境变量 BILI_PUSH_CONFIG）",
    )
    parser.add_argument("--once", action="store_true", help="只检查一轮并退出，适合 cron")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只打印将要推送的内容：不发送钉钉、不写入去重状态",
    )
    parser.add_argument("--test-push", action="store_true", help="发送一条钉钉测试消息后退出")
    parser.add_argument(
        "--log-level",
        default=None,
        help="日志级别：DEBUG / INFO / WARNING / ERROR",
    )
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        LOG.error("%s", exc)
        return 2

    level_name = str(args.log_level or cfg.get("log_level") or "INFO").upper()
    logging.getLogger().setLevel(getattr(logging, level_name, logging.INFO))

    if args.test_push:
        try:
            notifier = build_notifier(cfg)
            title = "B站监控测试消息"
            text = "### B站监控测试消息\n\n钉钉机器人连通正常。\n\n发送时间：{}".format(
                format_time(time.time())
            )
            notifier.send_markdown(title, text)
        except (ConfigError, BiliError) as exc:
            LOG.error("%s", exc)
            return 1
        LOG.info("钉钉测试消息发送成功")
        return 0

    if not cfg["bilibili"].get("cookie"):
        LOG.warning(
            "未配置 B站 Cookie（bilibili.cookie / 环境变量 BILI_COOKIE）：接口可能被风控，建议填写登录态 Cookie"
        )

    notifier: Optional[DingTalkNotifier] = None
    if not args.dry_run:
        try:
            notifier = build_notifier(cfg)
        except ConfigError as exc:
            LOG.error("%s", exc)
            return 2

    try:
        store = SeenStore(cfg["db_path"])
    except Exception as exc:  # noqa: BLE001
        LOG.error("打开状态数据库失败（%s）：%s", cfg["db_path"], exc)
        return 2

    interval = int(cfg.get("poll_interval_seconds", 300))
    if interval < 120:
        LOG.warning("轮询间隔 %d 秒偏短，B站风控风险较高，建议 180 秒以上", interval)

    try:
        client = BilibiliClient(
            cookie=str(cfg["bilibili"].get("cookie") or ""),
            timeout=float(cfg["bilibili"].get("timeout_seconds", 15)),
            request_interval=float(cfg["bilibili"].get("request_interval_seconds", 1.5)),
        )
        if args.once:
            try:
                run_cycle(cfg, client, notifier, store, dry_run=args.dry_run)
            except Exception:
                LOG.exception("本轮执行出现异常")
                return 1
            return 0

        LOG.info("开始监控：%d 个 UP 主，每 %d 秒检查一次", len(cfg["ups"]), interval)
        while True:
            try:
                run_cycle(cfg, client, notifier, store, dry_run=args.dry_run)
            except KeyboardInterrupt:
                break
            except Exception:
                LOG.exception("本轮执行出现异常，稍后重试")
            try:
                time.sleep(interval)
            except KeyboardInterrupt:
                break
    finally:
        store.close()
    LOG.info("监控已停止")
    return 0


if __name__ == "__main__":
    sys.exit(main())
