#!/usr/bin/env python3
"""夸克网盘 Web 4.6.11 协议级真实浏览器模拟层（零外部依赖，纯 Python + httpx）。

基于真实 Windows Chrome 抓包与夸克前端 4.6.11 源码逐项对齐：
1. 域名隔离：分享页 token / detail(ver=2, _size=50) / save 全部走 https://drive-h.quark.cn；
   目录树 / 建目录 / task 轮询走 https://drive-pc.quark.cn；会员信息走 https://drive-member-h.quark.cn。
2. 完整 Chrome Client Hints 与导航头：模拟打开 https://pan.quark.cn/s/<pwd_id> 文档页、
   初始化 /api/computerinfo、/api/config、/api/client_version、/account/info、/clouddrive/config、/member。
3. 持久化会话与动态 Cookie 自动续期：自动接收并落盘 __puus、__sdid、ctoken、web-grey-id、grey-id、isQuark，
   以及固定设备指纹 b-user-id / __wpkreporterwid_ / xlly_s，告别无状态脚本特征。
4. 真实前端行为遥测与反作弊上报：完整对齐 dw-data-channel.quark.cn ACS 环境报告（SHA256+MD5 签名，wdr=false,hle=0）
   与 track.lc.quark.cn 页面曝光（pageview）、目录选择点击（function_savefolder）及真实停留时长（onlinetime/page_time）。
5. 拟人浏览节奏（默认 30–60 秒）+ 全局转存节流 + 风控码（41029/41030/41031/45058）自动熔断保护。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import random
import re
import sys
import threading
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

# 真实夸克 Web 4.6.11 生产域名矩阵
PAN_DOMAIN = "https://pan.quark.cn"
DRIVE_PC_DOMAIN = "https://drive-pc.quark.cn"
DRIVE_H_DOMAIN = "https://drive-h.quark.cn"
DRIVE_MEMBER_DOMAIN = "https://drive-member-h.quark.cn"
UOP_DOMAIN = "https://uop.quark.cn"
ACS_REPORT_DOMAIN = "https://dw-data-channel.quark.cn"
TRACK_DOMAIN = "https://track.lc.quark.cn"

WEB_BUNDLE_VERSION = "4.6.11"
BAXIA_VERSION = "2.5.38"

# 统一 Windows 10/11 64 位桌面 Chrome 指纹（全部字段内部自洽）
CHROME_MAJOR = "158"
CHROME_FULL_VERSION = "158.0.8127.108"
CHROME_UA = (
    f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    f"(KHTML, like Gecko) Chrome/{CHROME_MAJOR}.0.0.0 Safari/537.36"
)
SEC_CH_UA = f'"Chromium";v="{CHROME_MAJOR}", "Not.A/Brand";v="24", "Google Chrome";v="{CHROME_MAJOR}"'
SEC_CH_UA_FULL_LIST = (
    f'"Chromium";v="{CHROME_FULL_VERSION}", '
    f'"Not.A/Brand";v="24.0.0.0", '
    f'"Google Chrome";v="{CHROME_FULL_VERSION}"'
)

# 夸克风控/限制错误码（提取自 share.js / 25.js 枚举）
RISK_CONTROL_CODES = {
    41029: "夸克提示该账号分享功能受限（41029）",
    41030: "夸克提示该账号转存操作触发风控限制（41030），已自动暂停重试保护账号",
    41031: "夸克提示该账号访问受限（41031），已自动暂停重试保护账号",
    45058: "夸克提示分享访问过于频繁（45058），已自动进入冷却",
}

_ANON_LOCK = threading.Lock()
_ANON_COOKIES: Dict[str, str] = {}

# 真实 Windows 桌面 Chrome 158 抓包得到的默认设备环境指纹（供首次运行兜底；
# 生产建议用 tools/capture_windows_chrome_profile.py 在本机 Windows Chrome 重新生成并导入）。
# 真实 Windows Chrome 158 抓包字段模板（仅作为结构基准；首次运行会按本机随机安装标识生成唯一且稳定的
# 设备画像，避免大量用户共用同一 cfp/afp/GPU/umidtoken；Windows 真机采集导入的真实画像优先级最高）。
_DEVICE_SCREEN_POOL = [
    ("1920x1080", 1, "1440x820"),
    ("1920x1080", 1, "1600x900"),
    ("2560x1440", 1, "1920x1010"),
    ("2560x1440", 1, "1706x960"),
    ("1366x768", 1, "1100x650"),
    ("1536x864", 1.25, "1229x691"),
    ("1600x900", 1, "1366x768"),
    ("1920x1200", 1, "1440x900"),
    ("2560x1600", 1.5, "1706x1066"),
    ("2880x1800", 1.5, "1920x1200"),
    ("1920x1080", 1.25, "1536x864"),
    ("3840x2160", 1.5, "2560x1440"),
]
_DEVICE_GPU_POOL = [
    ("ANGLE (NVIDIA, NVIDIA GeForce GTX 750 (0x00001381) Direct3D11 vs_5_0 ps_5_0, D3D11)", "Google Inc. (NVIDIA)"),
    ("ANGLE (NVIDIA, NVIDIA GeForce GTX 1050 Ti (0x00001C82) Direct3D11 vs_5_0 ps_5_0, D3D11)", "Google Inc. (NVIDIA)"),
    ("ANGLE (NVIDIA, NVIDIA GeForce GTX 1060 6GB (0x00001C03) Direct3D11 vs_5_0 ps_5_0, D3D11)", "Google Inc. (NVIDIA)"),
    ("ANGLE (NVIDIA, NVIDIA GeForce GTX 1650 (0x00001F82) Direct3D11 vs_5_0 ps_5_0, D3D11)", "Google Inc. (NVIDIA)"),
    ("ANGLE (NVIDIA, NVIDIA GeForce RTX 2060 (0x00001F08) Direct3D11 vs_5_0 ps_5_0, D3D11)", "Google Inc. (NVIDIA)"),
    ("ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 (0x00002504) Direct3D11 vs_5_0 ps_5_0, D3D11)", "Google Inc. (NVIDIA)"),
    ("ANGLE (NVIDIA, NVIDIA GeForce RTX 4060 (0x00002882) Direct3D11 vs_5_0 ps_5_0, D3D11)", "Google Inc. (NVIDIA)"),
    ("ANGLE (Intel, Intel(R) UHD Graphics 620 (0x00003EA0) Direct3D11 vs_5_0 ps_5_0, D3D11)", "Google Inc. (Intel)"),
    ("ANGLE (Intel, Intel(R) UHD Graphics 630 (0x00003E92) Direct3D11 vs_5_0 ps_5_0, D3D11)", "Google Inc. (Intel)"),
    ("ANGLE (Intel, Intel(R) UHD Graphics 730 (0x00004692) Direct3D11 vs_5_0 ps_5_0, D3D11)", "Google Inc. (Intel)"),
    ("ANGLE (Intel, Intel(R) UHD Graphics 770 (0x00004680) Direct3D11 vs_5_0 ps_5_0, D3D11)", "Google Inc. (Intel)"),
    ("ANGLE (Intel, Intel(R) Iris(R) Xe Graphics (0x00009A49) Direct3D11 vs_5_0 ps_5_0, D3D11)", "Google Inc. (Intel)"),
    ("ANGLE (AMD, AMD Radeon(TM) Graphics (0x00001638) Direct3D11 vs_5_0 ps_5_0, D3D11)", "Google Inc. (AMD)"),
    ("ANGLE (AMD, AMD Radeon RX 6600 (0x000073FF) Direct3D11 vs_5_0 ps_5_0, D3D11)", "Google Inc. (AMD)"),
    ("ANGLE (AMD, AMD Radeon RX 580 Series (0x000067DF) Direct3D11 vs_5_0 ps_5_0, D3D11)", "Google Inc. (AMD)"),
]

DEFAULT_DEVICE_PROFILE: Dict[str, str] = {
    "uss": "1920x1080",
    "dpr": "1",
    "arch": "x64",
    "hcc": "8",
    "ubs": "true",
    "ubl": "1",
    "uts": "0",
    "udt": "null",
    "os": "Windows",
    "osv": "Windows 10/11",
    "language": "zh-CN",
    "timezone": "Asia/Shanghai",
    "online": "true",
    "ett": "4g",
    "dls": "1.5",
    "rtt": "100",
    "ua": CHROME_UA,
    "vdr": "Google Inc.",
    "pl": "Win32",
    "plg": "PDF Viewer,Chrome PDF Viewer,Chromium PDF Viewer,Microsoft Edge PDF Viewer,WebKit built-in PDF",
    "mtp": "0",
    "cfp": "2919ba949760834825897b1c9f45dde728256f47c716d368f50ac86c7f36fb60",
    "ppet": "",
    "ovrw": "",
    "chm": "true",
    "wglr": "ANGLE (NVIDIA, NVIDIA GeForce GTX 750 (0x00001381) Direct3D11 vs_5_0 ps_5_0, D3D11)",
    "wglv": "Google Inc. (NVIDIA)",
    "wglext": "064778936e7f75e99475e3b7fe8a97f66bee41eaa9b07c46d83cea1592908650",
    "wglmts": "16384",
    "wglmvs": "16",
    "wglmrbs": "16384",
    "wglaa": "true",
    "afp": "c40eda39b983616b10c8f993187109ac7e1988133371c5b8b86f11f7413a188f",
    "lngs": "zh-CN,zh",
    "scd": "24",
    "spd": "24",
    "owih": "1440,900,1440,757",
    "mfp": "c48b5eedabdb46cc88d64fea28a75d1049b228e052e2d5eb65d02593979d1f4c",
    "estr": "45227e1eba4141744eb4323780083eace1cabd1e2315e6a9035a509c1793795d",
    "lsa": "true",
    "ssa": "true",
    "idba": "true",
    "sqe": "10240",
    "pdf": "true",
    "tse": "false,0,false",
    "saw": "1920",
    "sah": "1032",
    "iw": "1440",
    "ih": "757",
    "sor": "landscape-primary",
    "fts": "06f5c116f56bf05deda749554f365bd0252e41edf43cf56f7e0f288717e39531",
    "tzo": "-480",
    "dtf": "71c967da1ad02ca96788547d741cd6e651e746a6782c2bc3d9792ff349a63b1a",
    "nfs": "1,234,567.89",
    "dnt": "null",
    "pcsm": "false",
    "prm": "false",
    "swa": "true",
    "wasm": "true",
    "cgm": "srgb",
    "ivc": "false",
    "fcc": "false",
    "mch": "false",
    "hdr": "false",
    "ctr": "no-preference",
    "fr": "pcweb",
    "umidtoken": "T2gAWYgJcy3teslAxf0o1pTz7MmRWZKjTkqDu_yPkYs-iDNbTSA-1_Xt6rVFYu2KXUY=",
}


class QuarkRiskControlError(RuntimeError):
    """触发夸克风控或频率限制，上层不应立即循环重试。"""

    def __init__(self, message: str, code: int = 0):
        super().__init__(message)
        self.code = code


def nav_headers(referer: str = "") -> Dict[str, str]:
    """打开分享网页 HTML 时的真实浏览器文档导航请求头。"""
    hdrs = {
        "Upgrade-Insecure-Requests": "1",
        "User-Agent": CHROME_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Sec-CH-UA": SEC_CH_UA,
        "Sec-CH-UA-Mobile": "?0",
        "Sec-CH-UA-Platform": '"Windows"',
        "Sec-Fetch-Site": "same-origin" if referer else "none",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-User": "?1",
        "Sec-Fetch-Dest": "document",
    }
    if referer:
        hdrs["Referer"] = referer
    return hdrs


def pan_same_origin_headers(share_url: str, with_baxia_ver: bool = False) -> Dict[str, str]:
    """访问 pan.quark.cn/api/* 与 /account/* 同源接口时的完整高熵 Client Hints 头。"""
    hdrs = {
        "User-Agent": CHROME_UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Referer": share_url,
        "Sec-CH-UA": SEC_CH_UA,
        "Sec-CH-UA-Full-Version-List": SEC_CH_UA_FULL_LIST,
        "Sec-CH-UA-Full-Version": f'"{CHROME_FULL_VERSION}"',
        "Sec-CH-UA-Platform": '"Windows"',
        "Sec-CH-UA-Platform-Version": '"19.0.0"',
        "Sec-CH-UA-Arch": '"x86"',
        "Sec-CH-UA-Bitness": '"64"',
        "Sec-CH-UA-Model": '""',
        "Sec-CH-UA-Mobile": "?0",
        "Sec-CH-UA-WoW64": "?0",
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
    }
    if with_baxia_ver:
        hdrs["bx-v"] = BAXIA_VERSION
    return hdrs


def drive_cors_headers(json_content: bool = True) -> Dict[str, str]:
    """访问 drive-h / drive-pc / drive-member-h 跨子域接口时的真实 CORS 头。"""
    hdrs = {
        "User-Agent": CHROME_UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Origin": PAN_DOMAIN,
        "Referer": f"{PAN_DOMAIN}/",
        "Priority": "u=1, i",
        "Sec-CH-UA": SEC_CH_UA,
        "Sec-CH-UA-Mobile": "?0",
        "Sec-CH-UA-Platform": '"Windows"',
        "Sec-Fetch-Site": "same-site",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
    }
    if json_content:
        hdrs["Content-Type"] = "application/json"
    return hdrs


def anonymous_probe_headers() -> Dict[str, str]:
    """供 core.py 无痕验活与探目录使用：绝不携带用户登录 Cookie，仅复用匿名访客 __sdid。"""
    hdrs = drive_cors_headers(json_content=True)
    with _ANON_LOCK:
        if _ANON_COOKIES:
            hdrs["Cookie"] = "; ".join(f"{k}={v}" for k, v in _ANON_COOKIES.items())
    return hdrs


def remember_anon_cookie(name: str, value: str) -> None:
    if name and value:
        with _ANON_LOCK:
            _ANON_COOKIES[name] = value


# ============================================================
# 认证目录与跨进程状态文件工具
# ============================================================

def _auth_dir() -> Optional[Path]:
    auth_file = os.environ.get("KUAIYING_AUTH_FILE", "").strip()
    if auth_file:
        return Path(auth_file).expanduser().parent
    data_dir = os.environ.get("KUAIYING_DATA_DIR", "").strip()
    if data_dir:
        return Path(data_dir).expanduser() / "auth"
    home_dir = os.environ.get("KUAIYING_HOME", "").strip()
    if home_dir:
        return Path(home_dir).expanduser() / "data" / "auth"
    return None


def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.03 * (attempt + 1))
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def _read_json(path: Path) -> dict:
    try:
        if path.exists():
            val = json.loads(path.read_text(encoding="utf-8"))
            return val if isinstance(val, dict) else {}
    except Exception:
        pass
    return {}


def generate_device_profile(seed: str) -> Dict[str, str]:
    """按本机安装随机标识生成唯一且稳定、内部自洽的 Windows Chrome 设备画像。

    - 屏幕分辨率/缩放/窗口尺寸、GPU 型号/显存参数从常见真实 Windows 设备池中抽取；
    - cfp/afp/mfp/estr/fts/dtf/wglext 等哈希类字段使用 seed + 字段名经 HMAC-SHA256 派生唯一 64 位十六进制值；
    - 同一 seed 每次生成结果完全一致（固化不变），不同安装 seed 不同（避免多用户共用同一指纹被批量关联）。
    """
    seed_text = str(seed or "")
    rng = random.Random(int(hashlib.sha256(seed_text.encode("utf-8")).hexdigest(), 16))
    profile = dict(DEFAULT_DEVICE_PROFILE)
    uss, dpr, win = rng.choice(_DEVICE_SCREEN_POOL)
    sw, sh = [int(x) for x in uss.split("x", 1)]
    ww, wh = [int(x) for x in win.split("x", 1)]
    # 浏览器内容区高度约为窗口高度减去标题栏/地址栏/书签栏（~80-120px）
    ih = max(480, wh - rng.randint(78, 118))
    taskbar = 40 if sh <= 1080 else 48
    sah = max(600, sh - taskbar)
    gpu = rng.choice(_DEVICE_GPU_POOL)
    profile.update({
        "uss": uss,
        "dpr": str(dpr),
        "saw": str(sw),
        "sah": str(sah),
        "iw": str(ww),
        "ih": str(ih),
        "owih": f"{ww},{wh},{ww},{ih}",
        "wglr": gpu[0],
        "wglv": gpu[1],
    })
    if rng.random() < 0.25:
        profile.update({"wglmts": "8192", "wglmrbs": "8192"})
    else:
        profile.update({"wglmts": "16384", "wglmrbs": "16384"})
    profile["wglmvs"] = "16" if rng.random() < 0.7 else "32"
    for field in ("cfp", "afp", "mfp", "estr", "fts", "dtf", "wglext"):
        profile[field] = hmac.new(
            seed_text.encode("utf-8"), f"quark-acs:{field}".encode("utf-8"), hashlib.sha256
        ).hexdigest()
    # umidtoken 在真实浏览器里也是每台设备独立的随机 token，不能全量共用同一个抓包值
    token_digest = hmac.new(
        seed_text.encode("utf-8"), b"quark-umidtoken-v1", hashlib.sha256
    ).hexdigest()
    raw_token = base64.urlsafe_b64encode(bytes.fromhex(token_digest[:48])).decode("ascii")
    profile["umidtoken"] = "T2gA" + raw_token.rstrip("=") + "="
    profile["_profile_variant"] = f"{uss}@{dpr}|{gpu[0][:40]}"
    return profile


def load_or_create_browser_device() -> dict:
    """加载或初始化本机唯一的持久化模拟浏览器设备画像。

    - 若通过 Windows 采集脚本导入过真实 Chrome 画像（profile_source=windows-chrome-capture / profile_imported_at），
      原样保留，不覆盖；
    - 否则（首次安装或旧版全局共用默认模板升级而来）：以本机随机 b_user_id 为种子生成
      `generate_device_profile()` 唯一画像并固化写入 `quark-web-state.json`；同一台 NAS 永久稳定，不同 NAS 组合不同。
    """
    adir = _auth_dir()
    state_file = (adir / "quark-web-state.json") if adir else None
    state = _read_json(state_file) if state_file else {}
    changed = False
    if not state.get("b_user_id"):
        state["b_user_id"] = str(uuid.uuid4())
        changed = True
    if not state.get("wpk_wid"):
        state["wpk_wid"] = str(uuid.uuid4())
        changed = True
    if not state.get("itrace_wid"):
        state["itrace_wid"] = str(uuid.uuid4())
        changed = True
    if not state.get("first_visit_ms"):
        state["first_visit_ms"] = int(time.time() * 1000) - random.randint(86400_000, 7 * 86400_000)
        changed = True

    imported = bool(
        state.get("profile_source") == "windows-chrome-capture"
        or state.get("profile_imported_at")
        or state.get("captured_by")
    )
    existing_profile = state.get("profile") if isinstance(state.get("profile"), dict) else {}
    if imported and existing_profile.get("cfp"):
        # 真机采集值优先，只补齐缺失结构字段
        profile = dict(DEFAULT_DEVICE_PROFILE)
        for k, v in existing_profile.items():
            if v not in (None, ""):
                profile[str(k)] = str(v)
    else:
        # 逐机唯一生成，兼容从旧版（所有安装共用同一 DEFAULT_DEVICE_PROFILE）升级过来的状态自动换发新画像
        profile = generate_device_profile(state["b_user_id"])
        if existing_profile.get("_profile_variant"):
            profile["_profile_variant"] = existing_profile["_profile_variant"]
    if state.get("profile") != profile:
        state["profile"] = profile
        changed = True
    if not state.get("profile_generated_at") and not imported:
        state["profile_generated_at"] = int(time.time())
        changed = True
    if not isinstance(state.get("web_cookies"), dict):
        state["web_cookies"] = {}
        changed = True
    if changed and state_file is not None:
        try:
            _atomic_write_json(state_file, state)
        except Exception:
            pass
    return state


def save_browser_web_cookies(extra_cookies: Dict[str, str]) -> None:
    adir = _auth_dir()
    if not adir or not extra_cookies:
        return
    state_file = adir / "quark-web-state.json"
    state = load_or_create_browser_device()
    merged = dict(state.get("web_cookies") or {})
    merged.update({k: v for k, v in extra_cookies.items() if k and v is not None})
    state["web_cookies"] = merged
    state["updated_at"] = int(time.time())
    try:
        _atomic_write_json(state_file, state)
    except Exception:
        pass


def persist_rotated_auth_cookies(jar_pairs: Dict[str, str], initial_pus: str) -> None:
    """将夸克服务端通过 Set-Cookie 滚动刷新的 __puus / ctoken / __sdid 等安全回写到 cookies.json。

    安全约束：仅当 cookies.json 仍存在 quark 授权且 __pus 未变（用户未解绑/未换号）时才合并更新。
    """
    if not jar_pairs or not initial_pus:
        return
    adir = _auth_dir()
    if not adir:
        return
    auth_file = Path(os.environ.get("KUAIYING_AUTH_FILE") or (adir / "cookies.json")).expanduser()
    if not auth_file.exists():
        return
    try:
        data = json.loads(auth_file.read_text(encoding="utf-8"))
        current_raw = str((data.get("quark") or {}).get("cookie") or "").strip()
        if not current_raw:
            return
        existing: Dict[str, str] = {}
        order: List[str] = []
        for part in current_raw.split(";"):
            part = part.strip()
            if "=" in part:
                k, v = part.split("=", 1)
                k, v = k.strip(), v.strip()
                if k:
                    if k not in existing:
                        order.append(k)
                    existing[k] = v
        if existing.get("__pus") != initial_pus:
            return
        keep_keys = ("__puus", "__pus", "ctoken", "__sdid", "b-user-id")
        updated = False
        for k in keep_keys:
            new_val = jar_pairs.get(k)
            if new_val and existing.get(k) != new_val:
                if k not in existing:
                    order.append(k)
                existing[k] = new_val
                updated = True
        if not updated:
            return
        new_cookie_str = "; ".join(f"{k}={existing[k]}" for k in order if k in existing and existing[k] != "")
        data["quark"]["cookie"] = new_cookie_str
        data["quark"]["refreshed_at"] = int(time.time())
        _atomic_write_json(auth_file, data)
    except Exception:
        pass


# ============================================================
# 风控熔断器与全局转存节流器
# ============================================================

def check_risk_cooldown() -> Optional[dict]:
    """若夸克近期返回了风控限制码，在冷却窗口内拒绝自动继续撞墙。"""
    adir = _auth_dir()
    if not adir:
        return None
    cd_file = adir / "quark-cooldown.json"
    info = _read_json(cd_file)
    until = float(info.get("until") or 0)
    now = time.time()
    if until > now:
        remain_min = max(1, int((until - now + 59) // 60))
        reason = str(info.get("reason") or "夸克风控保护冷却中")
        return {"active": True, "until": int(until), "remain_minutes": remain_min, "reason": reason}
    return None


def record_risk_cooldown(code: int, message: str, cooldown_seconds: int = 1800) -> None:
    adir = _auth_dir()
    if not adir:
        return
    cd_file = adir / "quark-cooldown.json"
    now = time.time()
    try:
        _atomic_write_json(cd_file, {
            "code": int(code),
            "reason": str(message)[:240],
            "triggered_at": int(now),
            "until": int(now + max(60, cooldown_seconds)),
        })
    except Exception:
        pass


def clear_risk_cooldown() -> None:
    adir = _auth_dir()
    if not adir:
        return
    cd_file = adir / "quark-cooldown.json"
    try:
        if cd_file.exists():
            cd_file.unlink()
    except OSError:
        pass


def enforce_inter_transfer_gap(min_gap: float = 20.0, max_gap: float = 40.0) -> float:
    """两次真实夸克转存之间自动保持自然间隔，避免多部剧同时更新时连续秒级轰炸。"""
    if min_gap <= 0:
        return 0.0
    adir = _auth_dir()
    if not adir:
        return 0.0
    pace_file = adir / "quark-transfer-pace.json"
    info = _read_json(pace_file)
    last_ts = float(info.get("last_save_at") or 0)
    if last_ts <= 0:
        return 0.0
    target_gap = random.uniform(min_gap, max(min_gap, max_gap))
    elapsed = time.time() - last_ts
    if elapsed < target_gap:
        wait_s = min(60.0, target_gap - elapsed)
        time.sleep(wait_s)
        return round(wait_s, 1)
    return 0.0


def mark_transfer_completed() -> None:
    adir = _auth_dir()
    if not adir:
        return
    pace_file = adir / "quark-transfer-pace.json"
    try:
        _atomic_write_json(pace_file, {"last_save_at": round(time.time(), 2)})
    except Exception:
        pass


# ============================================================
# 反作弊报告（dw-data-channel ACS）与行为埋点（track.lc.quark.cn）
# ============================================================

def _js_encode_uri_component(value: Any) -> str:
    """精确对齐浏览器 JS `encodeURIComponent`：仅保留 A-Za-z0-9-_.!~*'() 不编码。"""
    return urllib.parse.quote(str(value), safe="!'()*")


def calc_acs_sign(method: str, path: str, query: Dict[str, Any], body: str, ts: str, nonce: str) -> str:
    """对齐 share.js 模块 509 的签名算法：SHA256(method + path + sorted_qs + MD5(body) + _ts + _nonce)。"""
    sorted_qs = "&".join(
        f"{k}={_js_encode_uri_component(query[k])}"
        for k in sorted(query.keys())
    )
    body_md5 = hashlib.md5(body.encode("utf-8")).hexdigest()
    raw = f"{method.upper()}{path}{sorted_qs}{body_md5}{ts}{nonce}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def build_acs_body(device: dict, ucid: str = "") -> str:
    """构造与真实 Windows Chrome 4.6.11 完全一致的 34 段 ACS 设备环境报文（wdr=false, hle=0）。

    除 `dtm`（本次环境探测耗时 ms）和 `guid/ucid`（当前账号/设备标识）外，其余屏幕尺寸、WebGL 渲染器、
    Canvas/Audio/字体哈希等全部取自本机固化的 `device["profile"]`，与真实 Windows Chrome 抓包字节级同构。
    """
    b_uid = device["b_user_id"]
    profile = device.get("profile") if isinstance(device.get("profile"), dict) else {}
    def f(key: str) -> str:
        val = profile.get(key, DEFAULT_DEVICE_PROFILE.get(key, ""))
        return str(val)
    args_pairs = [
        ("dtm", str(random.randint(12, 28))),
        ("uss", f("uss")),
        ("dpr", f("dpr")),
        ("arch", f("arch")),
        ("hcc", f("hcc")),
        ("ubs", f("ubs")),
        ("ubl", f("ubl")),
        ("uts", f("uts")),
        ("udt", f("udt")),
        ("os", f("os")),
        ("osv", f("osv")),
        ("language", f("language")),
        ("timezone", f("timezone")),
        ("online", f("online")),
        ("ett", f("ett")),
        ("dls", f("dls")),
        ("rtt", f("rtt")),
        ("ua", f("ua")),
        ("vdr", f("vdr")),
        ("pl", f("pl")),
        ("plg", f("plg")),
        ("mtp", f("mtp")),
        ("cfp", f("cfp")),
        ("wdr", "false"),
        ("ppet", f("ppet")),
        ("ovrw", f("ovrw")),
        ("chm", f("chm")),
        ("hle", "0"),
        ("wglr", f("wglr")),
        ("wglv", f("wglv")),
        ("wglext", f("wglext")),
        ("wglmts", f("wglmts")),
        ("wglmvs", f("wglmvs")),
        ("wglmrbs", f("wglmrbs")),
        ("wglaa", f("wglaa")),
        ("afp", f("afp")),
        ("lngs", f("lngs")),
        ("scd", f("scd")),
        ("spd", f("spd")),
        ("owih", f("owih")),
        ("mfp", f("mfp")),
        ("estr", f("estr")),
        ("lsa", f("lsa")),
        ("ssa", f("ssa")),
        ("idba", f("idba")),
        ("sqe", f("sqe")),
        ("pdf", f("pdf")),
        ("tse", f("tse")),
        ("saw", f("saw")),
        ("sah", f("sah")),
        ("iw", f("iw")),
        ("ih", f("ih")),
        ("sor", f("sor")),
        ("fts", f("fts")),
        ("tzo", f("tzo")),
        ("dtf", f("dtf")),
        ("nfs", f("nfs")),
        ("dnt", f("dnt")),
        ("pcsm", f("pcsm")),
        ("prm", f("prm")),
        ("swa", f("swa")),
        ("wasm", f("wasm")),
        ("cgm", f("cgm")),
        ("ivc", f("ivc")),
        ("fcc", f("fcc")),
        ("mch", f("mch")),
        ("hdr", f("hdr")),
        ("ctr", f("ctr")),
        ("fr", f("fr")),
    ]
    umid = str(profile.get("umidtoken") or "").strip()
    if umid:
        args_pairs.append(("umidtoken", umid))
    args_pairs.extend([
        ("ucid", ucid or ""),
        ("guid", b_uid),
    ])
    encoded_args = ",".join(f"{k}={_js_encode_uri_component(v)}" for k, v in args_pairs)
    slots = ["-"] * 33 + [encoded_args]
    return "||".join(slots)


# ============================================================
# 读取转存拟人配置
# ============================================================

def human_sim_settings() -> Tuple[bool, float, float]:
    """返回 (是否开启真实网页模拟, 最小停留秒数, 最大停留秒数)。"""
    if os.environ.get("KUAIYING_FAST_TEST", "").strip() in ("1", "true", "yes"):
        return False, 0.0, 0.0
    enabled = True
    dwell_min = 30.0
    dwell_max = 60.0
    cfg_path = os.environ.get("KUAIYING_CONFIG_FILE", "").strip()
    if cfg_path and Path(cfg_path).exists():
        cfg = _read_json(Path(cfg_path))
        if "quark_human_sim" in cfg:
            enabled = bool(cfg.get("quark_human_sim", True))
        try:
            if "quark_dwell_min" in cfg:
                dwell_min = float(cfg["quark_dwell_min"])
            if "quark_dwell_max" in cfg:
                dwell_max = float(cfg["quark_dwell_max"])
        except (TypeError, ValueError):
            pass
    env_sim = os.environ.get("KUAIYING_QUARK_HUMAN_SIM", "").strip().lower()
    if env_sim in ("0", "false", "no", "off"):
        enabled = False
    elif env_sim in ("1", "true", "yes", "on"):
        enabled = True
    env_min = os.environ.get("KUAIYING_QUARK_DWELL_MIN", "").strip()
    env_max = os.environ.get("KUAIYING_QUARK_DWELL_MAX", "").strip()
    if env_min:
        try:
            dwell_min = float(env_min)
        except ValueError:
            pass
    if env_max:
        try:
            dwell_max = float(env_max)
        except ValueError:
            pass
    dwell_min = max(0.0, min(180.0, dwell_min))
    dwell_max = max(dwell_min, min(240.0, dwell_max))
    return enabled, dwell_min, dwell_max


def inspect_quark_error(payload: Any) -> None:
    """检查夸克响应体是否命中风控错误码；命中则记录冷却并抛出专用异常。"""
    if not isinstance(payload, dict):
        return
    code = payload.get("code")
    try:
        code_int = int(code) if code is not None and str(code).lstrip("-").isdigit() else 0
    except (TypeError, ValueError):
        code_int = 0
    if code_int in RISK_CONTROL_CODES:
        msg = RISK_CONTROL_CODES[code_int]
        raw_msg = str(payload.get("message") or "").strip()
        if raw_msg and raw_msg not in msg:
            msg = f"{msg}（{raw_msg}）"
        record_risk_cooldown(code_int, msg)
        raise QuarkRiskControlError(msg, code=code_int)
    data_obj = payload.get("data")
    save_ctrl = payload.get("share_control") or (
        data_obj.get("share_control") if isinstance(data_obj, dict) else None
    )
    if isinstance(save_ctrl, dict) and save_ctrl.get("save_forbidden"):
        msg = RISK_CONTROL_CODES[41030]
        record_risk_cooldown(41030, msg)
        raise QuarkRiskControlError(msg, code=41030)


# ============================================================
# 真实分享页会话状态机
# ============================================================

class QuarkSharePageSession:
    """单次打开夸克分享页 → 浏览 30~60s → 选目录 → 转存的完整网页会话。"""

    def __init__(self, quark_client, share_id: str, passcode: str = "",
                 human_sim: bool = True, dwell_min: float = 30.0, dwell_max: float = 60.0):
        self.qc = quark_client
        self.http: httpx.Client = quark_client.client
        self.share_id = share_id
        self.passcode = passcode or ""
        self.share_url = f"{PAN_DOMAIN}/s/{share_id}"
        self.human_sim = human_sim
        self.dwell_min = dwell_min
        self.dwell_max = dwell_max

        self.device = load_or_create_browser_device()
        self.sid = str(uuid.uuid4())
        self.toolkit_sid = str(uuid.uuid1())
        self.share_dn = str(uuid.uuid4())
        self.opened_monotonic = time.monotonic()
        self.target_dwell = random.uniform(dwell_min, dwell_max) if human_sim and dwell_max > 0 else 0.0
        self.member_type = "NORMAL"
        self.ucid = self._cookie_val("__uid")
        self.stoken = ""
        self.raw_title = share_id
        self.root_rows: List[dict] = []
        self._inject_browser_cookies()

    def _cookie_val(self, name: str) -> str:
        for c in self.http.cookies.jar:
            if c.name == name and c.value:
                return c.value
        return ""

    def _inject_browser_cookies(self) -> None:
        """注入持久化的浏览器设备与灰度 Cookie（不覆盖已有的新值）。"""
        b_uid = self.device["b_user_id"]
        defaults = {
            "b-user-id": (b_uid, ".quark.cn"),
            "xlly_s": ("1", ".quark.cn"),
            "__wpkreporterwid_": (self.device["wpk_wid"], "pan.quark.cn"),
        }
        saved_web = self.device.get("web_cookies") or {}
        for k, v in saved_web.items():
            if k and v:
                domain = "pan.quark.cn" if k in ("web-grey-id", "web-grey-id.sig", "grey-id",
                                                  "grey-id.sig", "isQuark", "isQuark.sig") else ".quark.cn"
                defaults[k] = (str(v), domain)
        present = {c.name for c in self.http.cookies.jar}
        for name, (val, dom) in defaults.items():
            if name not in present:
                self.http.cookies.set(name, val, domain=dom)

    def sync_cookies(self) -> None:
        """把本次会话收到的所有新 Cookie 同步到状态文件与 cookies.json。"""
        jar_pairs: Dict[str, str] = {}
        web_subset: Dict[str, str] = {}
        web_keys = {"__sdid", "ctoken", "web-grey-id", "web-grey-id.sig",
                    "grey-id", "grey-id.sig", "isQuark", "isQuark.sig", "b-user-id", "xlly_s"}
        for c in self.http.cookies.jar:
            if c.domain and "quark.cn" in c.domain and c.name and c.value is not None:
                jar_pairs[c.name] = c.value
                if c.name in web_keys and c.value:
                    web_subset[c.name] = c.value
        if web_subset:
            save_browser_web_cookies(web_subset)
        initial_pus = getattr(self.qc, "_initial_pus", "") or jar_pairs.get("__pus", "")
        persist_rotated_auth_cookies(jar_pairs, initial_pus)

    def _safe_get(self, url: str, params: Optional[dict] = None, headers: Optional[dict] = None,
                  timeout: float = 8.0) -> Optional[httpx.Response]:
        try:
            return self.http.get(url, params=params, headers=headers, timeout=timeout)
        except Exception:
            return None

    def _send_track(self, extra_params: Dict[str, Any]) -> None:
        """向 track.lc.quark.cn/collect 发送真实网页行为信标（失败静默，绝不阻断主流程）。"""
        if not self.human_sim:
            return
        b_uid = self.device["b_user_id"]
        now_ms = int(time.time() * 1000)
        base = {
            "uc_param_str": "dndsfrpfbibdosvessbtbmnilauputogpintnwmtsvcppcprsnnnchmicckpua",
            "uid": b_uid,
            "sid": self.sid,
            "appid": "29351a4155a4",
            "dn": b_uid,
            "ut": b_uid,
            "ds": b_uid,
            "fr": "unknown",
            "ev_ct": "clouddrive",
            "fact_app_type": "safari",
            "entry": "default",
            "project_id": "quark-cloud-drive",
            "login_status": "1" if self._cookie_val("__pus") else "0",
            "platform": "pc",
            "sessionID": self.toolkit_sid,
            "wa_param_str": "ucid:1;",
            "ucid": self.ucid or "",
            "outerUuid": "undefined",
            "bundle_version": WEB_BUNDLE_VERSION,
            "system_enter_type": "windows",
            "share_dn": self.share_dn,
            "pwdid": self.share_id,
            "ref_url": "",
            "chkey": "",
            "host": "pan.quark.cn",
            "fever": WEB_BUNDLE_VERSION,
            "auto_save": "0",
            "sharelink_source": "other",
            "new_visitor": "false",
            "first_v_time": str(self.device["first_visit_ms"]),
            "fe_ab_test": "_s_dc:1",
            "ch_platform": "Windows",
            "ch_platform_version": "19.0.0",
            "ch_full_version": CHROME_FULL_VERSION,
            "ch_arch": "x86",
            "ch_model": '""',
            "ch_bitness": "64",
            "ch_full_version_list": SEC_CH_UA_FULL_LIST,
            "ch_wow64": "?0",
            "ch_mobile": "?0",
            "computer_info_succ": "1",
            "webshare_to_native": "quark",
            "is_native": "0",
            "user_type": self.member_type,
            "url_type": "2" if self.passcode else "1",
            "pagetype": "normal",
            "page": "page_clouddrive_websharedetail",
            "page_h5": "page_clouddrive_websharedetail",
        }
        base.update({k: str(v) for k, v in extra_params.items()})
        base["no_url_de"] = "1"
        base["time"] = str(now_ms)
        hdrs = {
            "User-Agent": CHROME_UA,
            "Referer": f"{PAN_DOMAIN}/",
            "Origin": PAN_DOMAIN,
            "Content-Type": "text/plain;charset=UTF-8",
            "Sec-CH-UA": SEC_CH_UA,
            "Sec-CH-UA-Mobile": "?0",
            "Sec-CH-UA-Platform": '"Windows"',
            "Sec-Fetch-Site": "same-site",
            "Sec-Fetch-Mode": "no-cors",
            "Sec-Fetch-Dest": "empty",
        }
        try:
            self.http.post(f"{TRACK_DOMAIN}/collect", params=base, content=b"", headers=hdrs, timeout=5.0)
        except Exception:
            pass

    def _send_acs_report(self) -> None:
        """发送 dw-data-channel.quark.cn ACS 桌面环境报告（带真实 SHA256+MD5 签名）。"""
        if not self.human_sim:
            return
        try:
            ts = str(int(time.time() * 1000))
            nonce = str(random.randint(100_000_000, 999_999_999))
            body = build_acs_body(self.device, ucid=self.ucid)
            path = "/api/v1/web/report"
            q = {"type": "acs", "app": "6"}
            sign = calc_acs_sign("POST", path, q, body, ts, nonce)
            params = {"type": "acs", "app": "6", "_ts": ts, "_nonce": nonce, "_sign": sign}
            hdrs = drive_cors_headers(json_content=False)
            hdrs["Content-Type"] = "text/plain"
            hdrs["x-encode"] = "ec=0&df=0"
            self.http.post(f"{ACS_REPORT_DOMAIN}{path}", params=params,
                           content=body.encode("utf-8"), headers=hdrs, timeout=6.0)
        except Exception:
            pass

    def open_and_verify(self) -> Tuple[Optional[str], Optional[str]]:
        """完整模拟真实浏览器点开分享页 → 初始化页面环境 → 获取 stoken 与根目录列表。"""
        cooldown = check_risk_cooldown()
        if cooldown and os.environ.get("KUAIYING_IGNORE_QUARK_COOLDOWN", "") != "1":
            raise QuarkRiskControlError(
                f"{cooldown['reason']}（预计剩余 {cooldown['remain_minutes']} 分钟冷却时间）",
                code=41030,
            )

        self.opened_monotonic = time.monotonic()

        if self.human_sim:
            # 1) 文档导航 GET https://pan.quark.cn/s/<share_id>（拿 ctoken / web-grey-id）
            self._safe_get(self.share_url, headers=nav_headers(), timeout=10.0)
            time.sleep(random.uniform(0.35, 0.85))

            # 2) 页面挂载阶段同源环境自检与配置接口（验证高熵 Client Hints、签发 grey-id / isQuark）
            same_hdrs = pan_same_origin_headers(self.share_url, with_baxia_ver=False)
            t_comp = time.monotonic()
            self._safe_get(f"{PAN_DOMAIN}/api/computerinfo", params={"fr": "pc", "platform": "pc"}, headers=same_hdrs)
            comp_cost_ms = max(40, int((time.monotonic() - t_comp) * 1000))
            time.sleep(random.uniform(0.04, 0.12))
            self._safe_get(f"{PAN_DOMAIN}/api/config", params={"fr": "pc", "platform": "pc"}, headers=same_hdrs)
            time.sleep(random.uniform(0.03, 0.08))
            self._safe_get(f"{PAN_DOMAIN}/api/client_version", params={"fr": "pc", "platform": "pc"}, headers=same_hdrs)
            time.sleep(random.uniform(0.04, 0.10))
            # 真实已登录分享页挂载时还会并发拉取：会员引导配置、AB 实验、账号信息
            self._safe_get(
                f"{PAN_DOMAIN}/api/desktop_buwang_config",
                params={"fr": "pc", "platform": "pc"},
                headers=same_hdrs,
            )
            self._safe_get(f"{PAN_DOMAIN}/api/ab", params={"fr": "pc", "platform": "pc"}, headers=same_hdrs)
            r_acc = self._safe_get(f"{PAN_DOMAIN}/account/info", params={"fr": "pc", "platform": "pc"}, headers=same_hdrs)
            if r_acc is not None and r_acc.status_code == 200:
                try:
                    acc_data = (r_acc.json().get("data") or {})
                    if acc_data.get("uid"):
                        self.ucid = str(acc_data["uid"])
                except Exception:
                    pass
            time.sleep(random.uniform(0.04, 0.12))
            self._safe_get(
                f"{DRIVE_PC_DOMAIN}/1/clouddrive/config",
                params={"pr": "ucpro", "fr": "pc", "uc_param_str": ""},
                headers=drive_cors_headers(json_content=False),
            )
            r_mem = self._safe_get(
                f"{DRIVE_MEMBER_DOMAIN}/1/clouddrive/member",
                params={"pr": "ucpro", "fr": "pc", "uc_param_str": "",
                        "fetch_subscribe": "true", "_ch": "home", "fetch_identity": "true"},
                headers=drive_cors_headers(json_content=False),
            )
            if r_mem is not None and r_mem.status_code == 200:
                try:
                    mtype = ((r_mem.json().get("data") or {}).get("member_type") or "").strip()
                    if mtype:
                        self.member_type = mtype
                except Exception:
                    pass
            # 与真实已登录网页一致的其余首屏接口：曾登录设备、默认「来自：分享」分类统计、用户码
            self._safe_get(
                f"{DRIVE_PC_DOMAIN}/1/clouddrive/devices/ever_login",
                params={"pr": "ucpro", "fr": "pc", "uc_param_str": "", "device_platform": "PC_APP"},
                headers=drive_cors_headers(json_content=False),
            )
            if self._cookie_val("__pus"):
                self._safe_get(
                    f"{DRIVE_PC_DOMAIN}/1/clouddrive/file/category",
                    params={"pr": "ucpro", "fr": "pc", "uc_param_str": "", "cat": "", "_page": "1",
                            "_size": "0", "_fetch_total": "1", "_sort": "", "source": "save_as",
                            "labels": "SAVE_AS_TOP_LAYER"},
                    headers=drive_cors_headers(json_content=False),
                )
                self._safe_get(
                    f"{PAN_DOMAIN}/account/usercode",
                    params={"fr": "pc", "platform": "pc"},
                    headers=pan_same_origin_headers(self.share_url, with_baxia_ver=True),
                )
            self._send_track({
                "stat_a": "a2s0k", "stat_b": "activity", "stat_c": "0", "stat_d": "0",
                "event_id": "19999", "not_product_log": "1", "type": "event",
                "arg1": "weak_computer_info", "arg1_h5": "weak_computer_info",
                "lt": "event", "c_lt": "event", "cost_time": str(comp_cost_ms),
                "spm": "a2s0k.activity.0.0",
            })
            time.sleep(random.uniform(0.18, 0.45))

        # 3) 请求 drive-h.quark.cn 获取分享 stoken（签发 __sdid；真机 Web 4.6.11 抓包 token 不带 __dt/__t）
        token_resp = self.qc._request(
            "POST", DRIVE_H_DOMAIN, "/1/clouddrive/share/sharepage/token",
            json_data={
                "pwd_id": self.share_id,
                "passcode": self.passcode,
                "support_visit_limit_private_share": True,
            },
            headers=drive_cors_headers(json_content=True),
        )
        inspect_quark_error(token_resp)
        stoken = (token_resp.get("data") or {}).get("stoken")
        if not stoken:
            self.sync_cookies()
            return None, None
        self.stoken = str(stoken)

        if self.human_sim and self._cookie_val("__pus"):
            # 与真实已登录网页一致：token 成功后拉取「我的分享」并更新已读状态（仅用于补齐页面完整请求链）
            self._safe_get(
                f"{DRIVE_PC_DOMAIN}/1/clouddrive/share/mypage/detail",
                params={"pr": "ucpro", "fr": "pc", "uc_param_str": "", "_page": "1", "_size": "0",
                        "_order_field": "created_at", "_order_type": "desc", "_fetch_total": "1",
                        "_fetch_notify_follow": "1", "_filter": "all", "_share_type": "0,1"},
                headers=drive_cors_headers(json_content=False),
            )
            try:
                self.http.post(
                    f"{DRIVE_PC_DOMAIN}/1/clouddrive/share/update_list",
                    params={"pr": "ucpro", "fr": "pc", "uc_param_str": ""},
                    json={"share_read_statues": [0, 1], "fetch_total": 1, "page_size": 100},
                    headers=drive_cors_headers(json_content=True),
                )
            except Exception:
                pass
            time.sleep(random.uniform(0.15, 0.35))

        # 4) 请求 drive-h.quark.cn 分享根目录详情（对齐 Web 4.6.11 的 ver=2 & _size=50 参数）
        detail_resp = self.fetch_share_detail(pdir_fid="0", page=1, size=50)
        inspect_quark_error(detail_resp)
        data_obj = detail_resp.get("data") or {}
        self.raw_title = ((data_obj.get("share") or {}).get("title")) or self.share_id
        self.root_rows = data_obj.get("list") or []

        if self.human_sim:
            # 5) 触发真实网页的 dd_config(bx-v)、分享搜索预热、默认转存目录查询、曝光埋点与 ACS 桌面环境报告
            bx_hdrs = pan_same_origin_headers(self.share_url, with_baxia_ver=True)
            self._safe_get(f"{PAN_DOMAIN}/api/dd_config", params={"ids": "1", "fr": "pc", "platform": "pc"}, headers=bx_hdrs)
            # 对齐真实 Chrome 抓包：搜索预热是 POST JSON，不是空 GET
            try:
                self.http.post(
                    "https://api-album.quark.cn/api/share/search/prefetch",
                    params={"biz_scene": "search-preload", "pr": "ucpro", "fr": "pc", "uc_param_str": ""},
                    json={"data": {"pwd_id": self.share_id, "stoken": self.stoken, "source": "share_entry"}},
                    headers=drive_cors_headers(json_content=True),
                    timeout=6.0,
                )
            except Exception:
                pass
            self._safe_get(
                f"{DRIVE_PC_DOMAIN}/1/clouddrive/share/sharepage/dir",
                params={"pr": "ucpro", "fr": "pc", "uc_param_str": "", "aver": "1"},
                headers=drive_cors_headers(json_content=False),
            )
            self._send_track({
                "stat_a": "a2s0k", "stat_b": "websharedetail", "refer": "",
                "event_id": "2001",
                "sourcetype": "passcode" if self.passcode else "directaccess",
                "my_link": "0", "lt": "pageview", "c_lt": "pageview",
                "spm-cnt": "a2s0k.websharedetail.0.0", "spm": "a2s0k.websharedetail.0.0",
            })
            self._send_acs_report()
            self.sync_cookies()

        return self.stoken, self.raw_title

    def fetch_share_detail(self, pdir_fid: str = "0", page: int = 1, size: int = 50) -> dict:
        is_root = "1" if str(pdir_fid) == "0" else "0"
        params = {
            "ver": "2",
            "pwd_id": self.share_id,
            "stoken": self.stoken,
            "pdir_fid": str(pdir_fid),
            "force": "0",
            "_page": str(page),
            "_size": str(size),
            "_fetch_banner": is_root,
            "_fetch_share": is_root,
            "fetch_relate_conversation": is_root,
            "_fetch_total": "1",
            "_sort": "file_type:asc,file_name:asc",
        }
        # 真机 Web 4.6.11 抓包确认：detail 请求不带 __dt/__t
        return self.qc._request(
            "GET", DRIVE_H_DOMAIN, "/1/clouddrive/share/sharepage/detail",
            params=params,
            headers=drive_cors_headers(json_content=False),
        )

    def collect_files(self, max_depth: int = 5) -> List[dict]:
        """按真实网页分页（_size=50, ver=2）遍历分享目录树，拟人模式下展开子目录自带人类点击停顿。"""
        files: List[dict] = []
        visited = set()

        def walk(pdir_fid: str, rel_dir: str, depth: int) -> None:
            if depth > max_depth or pdir_fid in visited:
                return
            visited.add(pdir_fid)
            page = 1
            while True:
                if pdir_fid == "0" and page == 1 and self.root_rows:
                    rows = list(self.root_rows)
                else:
                    if self.human_sim:
                        time.sleep(random.uniform(1.1, 2.8))
                    resp = self.fetch_share_detail(pdir_fid=pdir_fid, page=page, size=50)
                    rows = (resp.get("data") or {}).get("list") or []
                for row in rows:
                    fname = str(row.get("file_name") or "").strip()
                    if not fname:
                        continue
                    is_dir = row.get("dir") is True or row.get("dir") == 1 or row.get("file_type") in (0, "0")
                    rel = f"{rel_dir}/{fname}" if rel_dir else fname
                    if is_dir:
                        walk(str(row.get("fid") or ""), rel, depth + 1)
                    else:
                        files.append({
                            "fid": str(row.get("fid") or ""),
                            "share_fid_token": str(row.get("share_fid_token") or ""),
                            "pdir_fid": str(pdir_fid),
                            "rel_dir": rel_dir,
                            "relative": rel,
                            "name": fname,
                            "size": int(row.get("size") or 0),
                        })
                if len(rows) < 50:
                    break
                page += 1

        walk("0", "", 0)
        return files

    def wait_human_browsing_before_save(self) -> float:
        """在真正打开转存目录与点击保存前，模拟真人 30–60 秒的阅读、浏览子目录与思考停留。"""
        if not self.human_sim or self.target_dwell <= 0:
            return 0.0

        elapsed = time.monotonic() - self.opened_monotonic
        # 如果还没展开过根目录里的子文件夹，像真人一样随机点开一个子目录看看里面是什么
        sub_dirs = [
            str(r.get("fid") or "")
            for r in (self.root_rows or [])
            if (r.get("dir") is True or r.get("dir") == 1 or r.get("file_type") in (0, "0")) and r.get("fid")
        ]
        if sub_dirs and elapsed < self.target_dwell - 6.0:
            first_pause = min(random.uniform(5.5, 12.5), max(1.0, (self.target_dwell - elapsed) * 0.35))
            time.sleep(first_pause)
            try:
                self.fetch_share_detail(pdir_fid=sub_dirs[0], page=1, size=50)
            except Exception:
                pass

        # 补足剩余阅读停留时间（分段微睡，期间自然平滑）
        while True:
            now_elapsed = time.monotonic() - self.opened_monotonic
            remain = self.target_dwell - now_elapsed
            if remain <= 0:
                break
            time.sleep(min(remain, random.uniform(3.0, 7.0)))

        total_ms = int((time.monotonic() - self.opened_monotonic) * 1000)
        # 模拟用户点击「转存至」选择保存目录：发送真实点击埋点与页面停留时长（page_time）
        self._send_track({
            "stat_a": "a2s0k", "stat_b": "websharedetail",
            "stat_c": "function", "stat_d": "savefolder",
            "event_id": "2101", "type": "click",
            "arg1": "function_savefolder", "arg1_h5": "function_savefolder",
            "lt": "event", "c_lt": "event",
            "spm": "a2s0k.websharedetail.function.savefolder",
        })
        self._send_track({
            "stat_a": "a2s0k", "stat_b": "websharedetail", "refer": "",
            "lt": "onlinetime", "c_lt": "onlinetime",
            "page_time": str(total_ms), "event_id": "19999",
            "spm": "a2s0k.websharedetail.0.0",
        })
        # 打开「转存至」目录选择弹窗时的真实请求：sharepage/dir + 根目录 file/sort（含防脱敏参数）
        self._safe_get(
            f"{DRIVE_PC_DOMAIN}/1/clouddrive/share/sharepage/dir",
            params={"pr": "ucpro", "fr": "pc", "uc_param_str": "", "aver": "1"},
            headers=drive_cors_headers(json_content=False),
        )
        time.sleep(random.uniform(0.06, 0.18))
        self._safe_get(
            f"{DRIVE_PC_DOMAIN}/1/clouddrive/file/sort",
            params={"pr": "ucpro", "fr": "pc", "uc_param_str": "", "pdir_fid": "0",
                    "_page": "1", "_size": "100", "_fetch_total": "false", "_fetch_sub_dirs": "1",
                    "_sort": "", "fetch_all_file": "1", "fetch_risk_file_name": "1"},
            headers=drive_cors_headers(json_content=False),
        )
        time.sleep(random.uniform(0.9, 1.9))
        return round(total_ms / 1000.0, 1)

    def finish_without_save(self) -> None:
        """若检查后无需转存（例如全部剧集已在库中），模拟真人看一眼后关掉页面，上报短停留并落盘 Cookie。"""
        if self.human_sim:
            time.sleep(random.uniform(1.8, 4.2))
            total_ms = int((time.monotonic() - self.opened_monotonic) * 1000)
            self._send_track({
                "stat_a": "a2s0k", "stat_b": "websharedetail", "refer": "",
                "lt": "onlinetime", "c_lt": "onlinetime",
                "page_time": str(total_ms), "event_id": "19999",
                "spm": "a2s0k.websharedetail.0.0",
            })
        self.sync_cookies()

    def save_share(self, json_data: dict) -> dict:
        """在 drive-h.quark.cn 发起真实网页转存请求，并在成功后清理冷却标记与同步 Cookie。

        对齐真机 Chrome 158 抓包：Web 4.6.11 的 save 请求不带 __dt/__t；整包转存 pdir_save_all=true 时
        也不携带空的 fid_list/fid_token_list/exclude_fids。
        """
        if self.human_sim:
            # 模拟选好目录后点击「确认 / 保存到网盘」前的人类停顿
            time.sleep(random.uniform(1.1, 2.4))
        resp = self.qc._request(
            "POST", DRIVE_H_DOMAIN, "/1/clouddrive/share/sharepage/save",
            json_data=json_data,
            headers=drive_cors_headers(json_content=True),
        )
        inspect_quark_error(resp)
        self.sync_cookies()
        return resp
