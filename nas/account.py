#!/usr/bin/env python3
"""已绑定网盘的账号资料：昵称与头像。

只读取网盘自己的账号资料，失败时静默返回空，不影响授权状态、搜索和转存。
结果短时缓存，避免每次打开设置页都请求网盘。
"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import core

CACHE: dict[str, tuple[float, dict]] = {}
LOCKS: dict[str, threading.Lock] = {}
CACHE_LOCK = threading.Lock()
OK_TTL = 1800
FAIL_TTL = 300
REQUEST_TIMEOUT = 6

EMPTY = {"name": "", "avatar": ""}


def _clean_name(value) -> str:
    text = "".join(ch for ch in str(value or "").strip() if ch.isprintable())
    return text[:40]


def _clean_avatar(value) -> str:
    url = str(value or "").strip()
    if not url.startswith(("http://", "https://")) or len(url) > 600:
        return ""
    # 设置页可能通过 HTTPS 反向代理访问，统一把夸克/百度头像升级到 HTTPS，避免混合内容拦截。
    if url.startswith("http://") and any(h in url for h in ("image.quark.cn/", "bdimg.com/", "bdstatic.com/")):
        url = "https://" + url[len("http://"):]
    return url


def _profile(name="", avatar="") -> dict:
    return {"name": _clean_name(name), "avatar": _clean_avatar(avatar)}


def _fetch_quark(cookie=None) -> dict:
    from drives.quark_cli import QuarkClient
    cookie = cookie if cookie is not None else (core.load_auth().get("quark") or {}).get("cookie")
    if not cookie:
        return dict(EMPTY)
    client = QuarkClient(cookie=cookie, timeout=REQUEST_TIMEOUT)
    data = (client.get_user_info() or {}).get("data") or {}
    return _profile(data.get("nickname"), data.get("avatarUri"))


def _fetch_baidu(cookie=None) -> dict:
    from baidu_share import Baidu
    cookie = cookie if cookie is not None else (core.load_auth().get("baidu") or {}).get("cookie")
    if not cookie:
        return dict(EMPTY)
    client = Baidu(cookie)
    name = ""
    try:
        result = client.req("/api/gettemplatevariable", {"fields": '["username"]'}, timeout=REQUEST_TIMEOUT)
        name = (result.get("result") or {}).get("username") or ""
    except Exception:
        pass
    avatar = ""
    try:
        result = client.req("/rest/2.0/xpan/nas", {"method": "uinfo"}, timeout=REQUEST_TIMEOUT)
        avatar = result.get("avatar_url") or ""
        name = name or result.get("netdisk_name") or result.get("baidu_name") or ""
    except Exception:
        pass
    return _profile(name, avatar)


def _fetch_guangya() -> dict:
    # 光鸭官方 CLI 目前只返回账号 ID 和容量，不返回昵称、头像。
    return dict(EMPTY)


FETCHERS = {"quark": _fetch_quark, "baidu": _fetch_baidu, "guangya": _fetch_guangya}


def validate_cookie(drive: str, cookie: str) -> dict:
    """Validate a candidate credential without replacing the working account."""
    if "=" not in cookie or (drive == "baidu" and "BDUSS=" not in cookie):
        return dict(EMPTY)
    try:
        return (_fetch_quark if drive == "quark" else _fetch_baidu)(cookie)
    except Exception:
        return dict(EMPTY)


def fetch_profile(drive: str) -> dict:
    fetcher = FETCHERS.get(drive)
    if not fetcher:
        return dict(EMPTY)
    try:
        value = fetcher() or {}
        return _profile(value.get("name"), value.get("avatar"))
    except Exception:
        return dict(EMPTY)


def profile(drive: str, configured: bool) -> dict:
    if not configured:
        return dict(EMPTY)
    now = time.time()
    with CACHE_LOCK:
        cached = CACHE.get(drive)
    if cached:
        age = now - cached[0]
        ttl = FAIL_TTL if not cached[1].get("name") and not cached[1].get("avatar") else OK_TTL
        if age < ttl:
            return dict(cached[1])
    with CACHE_LOCK:
        lock = LOCKS.setdefault(drive, threading.Lock())
    with lock:
        with CACHE_LOCK:
            cached = CACHE.get(drive)
        if cached:
            age = now - cached[0]
            ttl = FAIL_TTL if not cached[1].get("name") and not cached[1].get("avatar") else OK_TTL
            if age < ttl:
                return dict(cached[1])
        value = fetch_profile(drive)
        with CACHE_LOCK:
            CACHE[drive] = (time.time(), value)
        return dict(value)


def profiles(configured: dict[str, bool]) -> dict[str, dict]:
    drives = [drive for drive, ok in configured.items() if ok]
    if not drives:
        return {}
    with ThreadPoolExecutor(max_workers=min(3, len(drives))) as pool:
        values = list(pool.map(lambda drive: profile(drive, True), drives))
    return {drive: value for drive, value in zip(drives, values)}


def forget(drive: str | None = None) -> None:
    with CACHE_LOCK:
        if drive:
            CACHE.pop(drive, None)
        else:
            CACHE.clear()
