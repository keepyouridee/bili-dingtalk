#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""B站扫码登录辅助工具。

用法：
    python tools/bili_qr_login.py start --out .login/qr-login.png
    # 用 B站 App 扫描二维码并在手机上确认
    python tools/bili_qr_login.py poll --config config.json

也可以一条命令完成（终端里会等待扫码）：
    python tools/bili_qr_login.py login --config config.json

依赖：
    - 生成二维码需要 segno：pip install segno
    - poll 成功后会直接把 Cookie 写入 config.json 的 bilibili.cookie，不会把
      Cookie 打印到终端。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

API_GENERATE = "https://passport.bilibili.com/x/passport-login/web/qrcode/generate"
API_POLL = "https://passport.bilibili.com/x/passport-login/web/qrcode/poll"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Referer": "https://www.bilibili.com/",
    "Origin": "https://www.bilibili.com",
}
DEFAULT_STATE = os.path.join(".login", "qr-state.json")
DEFAULT_QR = os.path.join(".login", "qr-login.png")
DEFAULT_CONFIG = "config.json"
STATUS_TEXT = {
    86101: "尚未扫码",
    86090: "已扫码，请在手机上确认登录",
    86038: "二维码已过期",
}


class LoginError(Exception):
    pass


def _request_json(
    url: str,
    params: Optional[Dict[str, Any]] = None,
    cookie_header: str = "",
) -> Tuple[Dict[str, Any], List[str]]:
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    headers = dict(HEADERS)
    if cookie_header:
        headers["Cookie"] = cookie_header
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            body = response.read().decode("utf-8", "replace")
            set_cookies = response.headers.get_all("Set-Cookie") or []
    except urllib.error.HTTPError as exc:
        raise LoginError("HTTP {}：{}".format(exc.code, url.rsplit("/", 1)[-1])) from exc
    except urllib.error.URLError as exc:
        raise LoginError("网络错误：{}".format(exc.reason)) from exc
    except (TimeoutError, OSError) as exc:
        raise LoginError("网络错误：{}".format(exc)) from exc
    try:
        data = json.loads(body)
    except ValueError as exc:
        raise LoginError("接口返回非 JSON 内容") from exc
    if not isinstance(data, dict):
        raise LoginError("接口返回格式异常")
    return data, list(set_cookies)


def _merge_cookies(lines: List[str], existing: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    jar = dict(existing or {})
    for line in lines:
        first = line.split(";", 1)[0].strip()
        if "=" not in first:
            continue
        name, value = first.split("=", 1)
        name = name.strip()
        value = value.strip()
        if name and value:
            jar[name] = value
    return jar


def _write_json(path: str, payload: Any, private: bool = False) -> None:
    directory = os.path.dirname(os.path.abspath(path))
    if directory:
        os.makedirs(directory, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    if private:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def _read_state(path: str) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            state = json.load(fh)
    except FileNotFoundError:
        raise LoginError("找不到扫码状态文件，请先执行 start")
    if not isinstance(state, dict) or not state.get("qrcode_key"):
        raise LoginError("扫码状态文件无效，请重新执行 start")
    return state


def _save_qr(login_url: str, out_path: str) -> None:
    try:
        import segno
    except ImportError as exc:
        raise LoginError(
            "缺少 segno，无法在本地生成二维码。请先执行 pip install segno，"
            "或改用浏览器复制 Cookie 的方式。"
        ) from exc
    directory = os.path.dirname(os.path.abspath(out_path))
    if directory:
        os.makedirs(directory, exist_ok=True)
    qr = segno.make(login_url, error="m")
    qr.save(out_path, scale=6, border=2)


def start(out_path: str, state_path: str) -> int:
    data, set_cookies = _request_json(API_GENERATE)
    if data.get("code") != 0:
        print("生成二维码失败：code={} message={}".format(data.get("code"), data.get("message")))
        return 1
    payload = data.get("data") or {}
    key = payload.get("qrcode_key")
    login_url = payload.get("url")
    if not key or not login_url:
        print("生成二维码失败：接口没有返回 qrcode_key/url")
        return 1
    state = {
        "qrcode_key": str(key),
        "created_at": int(time.time()),
        "cookies": _merge_cookies(set_cookies),
    }
    _write_json(state_path, state, private=True)
    try:
        _save_qr(str(login_url), out_path)
    except LoginError as exc:
        print(str(exc))
        return 1
    print("二维码已生成：{}（约 3 分钟内有效）".format(os.path.abspath(out_path)))
    return 0


def _poll_once(state_path: str) -> Tuple[str, str, Optional[Dict[str, str]]]:
    state = _read_state(state_path)
    jar = dict(state.get("cookies") or {})
    cookie_header = "; ".join("{}={}".format(k, v) for k, v in sorted(jar.items()))
    data, set_cookies = _request_json(
        API_POLL, {"qrcode_key": state["qrcode_key"]}, cookie_header
    )
    if data.get("code") != 0:
        return "error", "接口错误 code={} message={}".format(data.get("code"), data.get("message")), None
    payload = data.get("data") or {}
    code = payload.get("code")
    jar = _merge_cookies(set_cookies, jar)
    state["cookies"] = jar
    if code == 0:
        return "success", "登录成功", jar
    if code in (86101, 86090):
        _write_json(state_path, state, private=True)
        return "pending", STATUS_TEXT.get(code, "等待扫码"), jar
    if code == 86038:
        return "expired", STATUS_TEXT.get(code, "二维码已过期"), jar
    message = payload.get("message") or ""
    return "error", "未知状态 data.code={} {}".format(code, message), None


def _update_config_cookie(config_path: str, jar: Dict[str, str]) -> None:
    if not jar:
        raise LoginError("登录成功但响应里没有 Cookie")
    try:
        with open(config_path, "r", encoding="utf-8-sig") as fh:
            cfg = json.load(fh)
    except FileNotFoundError:
        raise LoginError("找不到配置文件 {}，请先创建 config.json".format(config_path))
    except json.JSONDecodeError as exc:
        raise LoginError("config.json 不是合法 JSON：{}".format(exc))
    if not isinstance(cfg, dict):
        raise LoginError("config.json 顶层必须是对象")
    bili = cfg.get("bilibili")
    if not isinstance(bili, dict):
        bili = {}
        cfg["bilibili"] = bili
    bili["cookie"] = "; ".join("{}={}".format(k, v) for k, v in sorted(jar.items()))
    _write_json(config_path, cfg, private=True)


def poll(config_path: str, state_path: str) -> int:
    try:
        status, message, jar = _poll_once(state_path)
    except LoginError as exc:
        print(str(exc))
        return 1
    if status == "success":
        try:
            _update_config_cookie(config_path, jar or {})
        except LoginError as exc:
            print(str(exc))
            return 1
        try:
            os.remove(state_path)
        except OSError:
            pass
        print("登录成功，Cookie 已写入 {} 的 bilibili.cookie".format(config_path))
        return 0
    print(message)
    if status == "pending":
        return 2
    if status == "expired":
        return 3
    return 1


def login(config_path: str, out_path: str, state_path: str, timeout: int = 180) -> int:
    rc = start(out_path, state_path)
    if rc != 0:
        return rc
    print(
        "请打开二维码图片 {}，用 B站 App 扫码并在手机上确认；正在等待扫码...".format(
            os.path.abspath(out_path)
        )
    )
    deadline = time.time() + max(30, timeout)
    last_message = ""
    while time.time() < deadline:
        try:
            status, message, jar = _poll_once(state_path)
        except LoginError as exc:
            print(str(exc))
            return 1
        if message != last_message:
            print(message)
            last_message = message
        if status == "success":
            try:
                _update_config_cookie(config_path, jar or {})
            except LoginError as exc:
                print(str(exc))
                return 1
            try:
                os.remove(state_path)
            except OSError:
                pass
            print("登录成功，Cookie 已写入 {} 的 bilibili.cookie".format(config_path))
            return 0
        if status == "expired":
            return 3
        time.sleep(3)
    print("等待超时，二维码可能已过期，请重新执行 start 或 login。")
    return 4


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="B站扫码登录并保存 Cookie 到 config.json")
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_start = subparsers.add_parser("start", help="生成登录二维码")
    p_start.add_argument("--out", default=DEFAULT_QR, help="二维码图片输出路径")
    p_start.add_argument("--state", default=DEFAULT_STATE, help="扫码状态文件路径")

    p_poll = subparsers.add_parser("poll", help="检查一次扫码状态")
    p_poll.add_argument("--state", default=DEFAULT_STATE, help="扫码状态文件路径")
    p_poll.add_argument("--config", default=DEFAULT_CONFIG, help="要写入 Cookie 的配置文件")

    p_login = subparsers.add_parser("login", help="生成二维码并等待扫码完成")
    p_login.add_argument("--out", default=DEFAULT_QR, help="二维码图片输出路径")
    p_login.add_argument("--state", default=DEFAULT_STATE, help="扫码状态文件路径")
    p_login.add_argument("--config", default=DEFAULT_CONFIG, help="要写入 Cookie 的配置文件")
    p_login.add_argument("--timeout", type=int, default=180, help="等待扫码的秒数，默认 180")

    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    try:
        if args.command == "start":
            return start(args.out, args.state)
        if args.command == "poll":
            return poll(args.config, args.state)
        if args.command == "login":
            return login(args.config, args.out, args.state, args.timeout)
    except LoginError as exc:
        print(str(exc))
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
