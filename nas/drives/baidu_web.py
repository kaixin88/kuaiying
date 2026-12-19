#!/usr/bin/env python3
"""百度网盘 Web 接口会话客户端（纯 Python + httpx）。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import http.cookiejar
import json
import os
import random
import re
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import httpx

PAN_DOMAIN = "https://pan.baidu.com"
PASSPORT_DOMAIN = "https://passport.baidu.com"
HM_SITE_ID = "7a3960b6f067eb0085b7f96ff5e660b0"
APP_ID = "250528"

# 统一 Windows 10/11 64 位桌面 Microsoft Edge 159 指纹（与真机标准请求逐字段一致）
EDGE_MAJOR = "159"
EDGE_FULL_VERSION = "159.0.4402.72"
CHROMIUM_FULL_VERSION = "159.0.8154.113"
EDGE_UA = (
    f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    f"(KHTML, like Gecko) Chrome/{EDGE_MAJOR}.0.0.0 Safari/537.36 Edg/{EDGE_MAJOR}.0.0.0"
)
SEC_CH_UA = f'"Microsoft Edge";v="{EDGE_MAJOR}", "Not/A)Brand";v="8", "Chromium";v="{EDGE_MAJOR}"'
SEC_CH_UA_FULL_LIST = (
    f'"Microsoft Edge";v="{EDGE_FULL_VERSION}", '
    f'"Not/A)Brand";v="8.0.0.0", '
    f'"Chromium";v="{CHROMIUM_FULL_VERSION}"'
)

# 仅 downloads.py 请求 PCS dlink 二进制流时保留客户端 UA，绝不混入网页 API
DOWNLOAD_UA = "netdisk;P2SP;2.2.91.136"

# 百度网盘前端 init-new.js / errorMsg.js / errMap.js 定义的频率限制、验证码与封禁错误码
RISK_CONTROL_CODES: Dict[int, str] = {
    -62: "百度网盘触发提取安全验证码（-62），已自动暂停重试保护账号",
    -19: "百度网盘触发操作安全验证码（-19），已自动暂停重试保护账号",
    -63: "百度网盘触发安全验证码校验（-63），已自动暂停重试保护账号",
    8046: "百度网盘触发 AntiRequest 安全校验（8046），已自动暂停重试保护账号",
    -64: "百度网盘提示外链访问触发频控限制（-64），已自动进入退避等待",
    -65: "百度网盘提示当前账号操作过于频繁（-65），已自动进入退避等待保护账号",
    9100: "百度网盘提示该账号存在异常受限（9100），已暂停自动操作",
    9200: "百度网盘提示该账号存在异常受限（9200），已暂停自动操作",
    9300: "百度网盘提示该账号转存/分享功能暂被冻结（9300），已暂停自动操作",
    9400: "百度网盘提示账号异常需安全验证后使用（9400），已暂停自动操作",
    9500: "百度网盘提示账号进入安全保护模式（9500），已暂停自动操作",
}

# 单次转存文件数量超限（非频率限制，允许按小批次差量转存）
BATCH_LIMIT_CODES = {120, 130, -33, 31075, 31174, 31175}

# 分享失效或提取码错误码
DEAD_SHARE_CODES = {-7, -8, -9, -12, -70, 105, 115, 117}

_PASSPORT_ONLY_COOKIES = {
    "STOKEN", "STOKEN_BFESS", "PTOKEN", "PTOKEN_BFESS",
    "UBI", "UBI_BFESS", "HOSUPPORT", "HOSUPPORT_BFESS",
    "pplogid", "pplogid_BFESS",
}
_BAIDU_ROOT_COOKIES = {"BDUSS", "BDUSS_BFESS", "BAIDUID", "BAIDUID_BFESS", "__bid_n", "ab_sr", "ppfuid", "ploganondeg"}
_PAN_HOST_COOKIES = {"csrfToken", "ndut_fmt", "XFI", "XFCS", "XFT"}

_ANON_LOCK = threading.Lock()
_ANON_COOKIES: Dict[str, str] = {}
_ANON_SHARE_CACHE: Dict[str, Tuple[float, Dict[str, str]]] = {}


class BaiduRiskControlError(RuntimeError):
    def __init__(self, message: str, code: int = 0):
        super().__init__(message)
        self.code = code


# ============================================================
# HTTP 头与全局 logid / dp-logid 构造器
# ============================================================

def nav_headers(referer: str = "") -> Dict[str, str]:
    """模拟 Edge 桌面文档导航请求头。"""
    hdrs = {
        "User-Agent": EDGE_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Upgrade-Insecure-Requests": "1",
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


def xhr_headers(referer: str = f"{PAN_DOMAIN}/disk/main", json_body: bool = False) -> Dict[str, str]:
    """模拟 pan.baidu.com 同源 XHR/Fetch 请求头。"""
    hdrs = {
        "User-Agent": EDGE_UA,
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Origin": PAN_DOMAIN,
        "Referer": referer or f"{PAN_DOMAIN}/",
        "X-Requested-With": "XMLHttpRequest",
        "Sec-CH-UA": SEC_CH_UA,
        "Sec-CH-UA-Mobile": "?0",
        "Sec-CH-UA-Platform": '"Windows"',
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
    }
    if json_body:
        hdrs["Content-Type"] = "application/json;charset=UTF-8"
    else:
        hdrs["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
    return hdrs


def beacon_headers(referer: str) -> Dict[str, str]:
    """模拟 new Image() 发送 /api/analytics 埋点的请求头。"""
    return {
        "User-Agent": EDGE_UA,
        "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": referer,
        "Sec-CH-UA": SEC_CH_UA,
        "Sec-CH-UA-Mobile": "?0",
        "Sec-CH-UA-Platform": '"Windows"',
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "no-cors",
        "Sec-Fetch-Dest": "image",
    }


def calc_logid(baiduid: str) -> str:
    """对齐 boot_7dd69c6.js：base64Encode(getCookie('BAIDUID'))。"""
    raw = (baiduid or "").strip()
    if not raw:
        raw = f"{os.urandom(16).hex().upper()}:FG=1"
    return base64.b64encode(raw.encode("utf-8")).decode("ascii")


class DpLogIdTracker:
    """对齐 bpdatajs-sdk-min-1.3.3.js 的 DpLogId 生成器（单页面会话内序号单调递增）。"""

    def __init__(self, uk: str = ""):
        self.session_id = str(random.randint(100_000, 999_999))
        self.fallback_uid = f"00{random.randint(10_000_000, 99_999_999)}"
        self.uk = str(uk or "").strip()
        self._count = 0
        self._lock = threading.Lock()

    def set_uk(self, uk: str) -> None:
        val = str(uk or "").strip()
        if val and val != "0":
            self.uk = val

    def next_id(self, uk: str = "") -> str:
        with self._lock:
            self._count = (self._count + 1) if self._count < 9999 else 1
            seq = f"{self._count:04d}"
        use_uk = str(uk or self.uk or "").strip()
        uid_part = use_uk if (use_uk.isdigit() and len(use_uk) == 10) else self.fallback_uid
        return f"{self.session_id}{uid_part}{seq}"


def build_web_params(extra: Optional[Dict[str, Any]], bdstoken: str = "",
                     baiduid: str = "", dp_tracker: Optional[DpLogIdTracker] = None,
                     uk: str = "") -> Dict[str, Any]:
    """对齐 boot.js $(document).ajaxSend 自动注入的公共查询参数。"""
    out: Dict[str, Any] = dict(extra or {})
    out.setdefault("channel", "chunlei")
    out.setdefault("web", 1)
    out.setdefault("app_id", int(APP_ID))
    if "bdstoken" not in out:
        out["bdstoken"] = bdstoken or ""
    out.setdefault("logid", calc_logid(baiduid))
    out.setdefault("clienttype", 0)
    if dp_tracker is not None and "dp-logid" not in out:
        out["dp-logid"] = dp_tracker.next_id(uk=uk)
    return out


# ============================================================
# 本地持久化状态、设备标识与 Cookie 子域治理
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
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return raw
    except Exception:
        pass
    return {}


def generate_baidu_device(seed: str) -> Dict[str, Any]:
    """初始化本机百度浏览器状态容器。

    重要红线：百度边缘网关（BFE）会对 Cookie 中的 BAIDUID 做校验和验证，构造随机 32 位 HEX BAIDUID
    会直接触发 HTTP 405！因此初始 baiduid 必须留空，由首次真实请求从服务端 Set-Cookie 获取后永久固化。
    """
    now_sec = int(time.time())
    first_sec = now_sec - random.randint(7 * 86400, 45 * 86400)
    return {
        "seed": seed,
        "baiduid": "",
        "bid_n": "",
        "first_visit_sec": first_sec,
        "screen": "1920x1080",
        "dpr": 1,
        "ua": EDGE_UA,
        "web_cookies": {},
    }


def load_or_create_baidu_device() -> dict:
    """加载或初始化本机固定的百度浏览器会话状态（data/auth/baidu-web-state.json）。"""
    adir = _auth_dir()
    state_file = adir / "baidu-web-state.json" if adir else None
    state = _read_json(state_file) if state_file else {}
    changed = False
    if not state.get("seed") and not state.get("baiduid"):
        seed = os.urandom(16).hex()
        fresh = generate_baidu_device(seed)
        for k, v in fresh.items():
            state.setdefault(k, v)
        changed = True
    if not isinstance(state.get("web_cookies"), dict):
        state["web_cookies"] = {}
        changed = True
    if changed and state_file:
        try:
            _atomic_write_json(state_file, state)
        except Exception:
            pass
    return state


def save_baidu_web_cookies(updates: Dict[str, str]) -> None:
    if not updates:
        return
    adir = _auth_dir()
    if not adir:
        return
    state_file = adir / "baidu-web-state.json"
    state = load_or_create_baidu_device()
    wc = dict(state.get("web_cookies") or {})
    dirty = False
    for k, v in updates.items():
        if k and v and wc.get(k) != v:
            wc[k] = v
            dirty = True
        if k == "BAIDUID" and v and state.get("baiduid") != v:
            state["baiduid"] = v
            dirty = True
    if dirty:
        state["web_cookies"] = wc
        state["updated_at"] = int(time.time())
        try:
            _atomic_write_json(state_file, state)
        except Exception:
            pass


def parse_cookie_pairs(cookie_str: str) -> Dict[str, str]:
    """解析扁平 Cookie 字符串。

    关键兼容修复：旧版 baidu_auth.py 遍历 CookieJar 时按域名字母序输出（.pan.baidu.com 在 .passport.baidu.com 前面），
    导致扁平串里出现两次 STOKEN，第二次是 passport 的 STOKEN！
    因此遇到同名 STOKEN 时保留第一次出现的网盘 STOKEN，其它普通键保留最新非空值。
    """
    pairs: Dict[str, str] = {}
    for part in str(cookie_str or "").split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        key = k.strip()
        val = v.strip()
        if not key or not val:
            continue
        if key in ("PTOKEN", "PTOKEN_BFESS", "UBI", "UBI_BFESS", "HOSUPPORT", "HOSUPPORT_BFESS", "pplogid", "pplogid_BFESS"):
            continue
        if key == "STOKEN" and "STOKEN" in pairs:
            continue
        pairs[key] = val
    return pairs


def extract_clean_cookie_from_jar(jar: Iterable[Any], fallback_bduss: str = "") -> str:
    """从 CookieJar / httpx.Cookies 中提取干净的百度网盘 Cookie 字符串，严防 passport.baidu.com 覆盖网盘 STOKEN。"""
    pan_stoken = ""
    merged: Dict[str, str] = {}
    for c in jar:
        dom = str(getattr(c, "domain", "") or "").lower()
        name = str(getattr(c, "name", "") or "").strip()
        val = str(getattr(c, "value", "") or "").strip()
        if not name or not val:
            continue
        if "baidu.com" not in dom:
            continue
        if "passport.baidu.com" in dom and name in _PASSPORT_ONLY_COOKIES:
            continue
        if name == "STOKEN":
            if "pan.baidu.com" in dom:
                pan_stoken = val
                merged["STOKEN"] = val
            elif not pan_stoken and "passport" not in dom:
                merged["STOKEN"] = val
            continue
        if name in _PASSPORT_ONLY_COOKIES:
            continue
        merged[name] = val
    if pan_stoken:
        merged["STOKEN"] = pan_stoken
    if fallback_bduss and not merged.get("BDUSS"):
        merged["BDUSS"] = fallback_bduss
    # 保证核心票据排在前面，便于阅读与排障
    priority = ("BDUSS", "BDUSS_BFESS", "STOKEN", "BAIDUID", "BAIDUID_BFESS", "PANPSC", "csrfToken", "ndut_fmt", "PANWEB")
    ordered: List[str] = []
    seen = set()
    for k in priority:
        if k in merged:
            ordered.append(f"{k}={merged[k]}")
            seen.add(k)
    for k, v in merged.items():
        if k not in seen:
            ordered.append(f"{k}={v}")
    return "; ".join(ordered)


def cookie_domain_for(name: str) -> str:
    if name in _BAIDU_ROOT_COOKIES:
        return ".baidu.com"
    if name in _PAN_HOST_COOKIES:
        return "pan.baidu.com"
    return ".pan.baidu.com"


def apply_cookies_to_httpx(client: httpx.Client, cookie_str: str, device: Optional[dict] = None) -> Dict[str, str]:
    """将用户 Cookie 与本机固化浏览器 Cookie 按真实子域写入 httpx.Client。"""
    device = device or load_or_create_baidu_device()
    pairs = parse_cookie_pairs(cookie_str)
    saved_web = device.get("web_cookies") or {}

    # 优先补齐本机固化的浏览器辅助 Cookie（不覆盖传入的新值）
    defaults = {
        "BAIDUID": device.get("baiduid") or "",
        "BAIDUID_BFESS": device.get("baiduid") or "",
        "__bid_n": device.get("bid_n") or "",
        "PANWEB": "1",
        f"Hm_lvt_{HM_SITE_ID}": str(device.get("first_visit_sec") or int(time.time())),
        f"Hm_lpvt_{HM_SITE_ID}": str(int(time.time())),
    }
    for k, v in saved_web.items():
        if k and v and k != "BDCLND":
            defaults[k] = str(v)
    for k, v in defaults.items():
        if v and k not in pairs:
            pairs[k] = v

    for name, val in pairs.items():
        dom = cookie_domain_for(name)
        client.cookies.set(name, val, domain=dom, path="/")
    return pairs


def apply_cookies_to_cookiejar(jar: http.cookiejar.CookieJar, pairs: Dict[str, str]) -> None:
    """同步写入标准库 CookieJar（供 downloads.py 的 dlink 二进制流及单测兼容使用）。"""
    for name, val in pairs.items():
        if not name or val is None:
            continue
        dom = cookie_domain_for(name)
        is_dot = dom.startswith(".")
        jar.set_cookie(http.cookiejar.Cookie(
            0, name, str(val), None, False,
            dom, True, is_dot, "/", True, False, None, False, None, None, {},
        ))


def persist_rotated_baidu_cookies(httpx_jar: Iterable[Any], initial_bduss: str) -> None:
    """将服务端通过 Set-Cookie 滚动刷新的 PANPSC / STOKEN / ndut_fmt / csrfToken 安全回写。

    安全红线：仅当 cookies.json 当前 BDUSS 与会话启动时一致时才回写，绝不覆盖已退出或切换的新账号。
    """
    web_updates: Dict[str, str] = {}
    auth_updates: Dict[str, str] = {}
    web_keys = {"PANPSC", "csrfToken", "ndut_fmt", "PANWEB", "BAIDUID", "BAIDUID_BFESS"}
    for c in httpx_jar:
        dom = str(getattr(c, "domain", "") or "").lower()
        name = str(getattr(c, "name", "") or "").strip()
        val = str(getattr(c, "value", "") or "").strip()
        if not name or not val or "baidu.com" not in dom:
            continue
        if "passport.baidu.com" in dom:
            continue
        if name == "STOKEN":
            if "pan.baidu.com" in dom:
                web_updates["STOKEN"] = val
                auth_updates["STOKEN"] = val
            continue
        if name in web_keys:
            web_updates[name] = val
            auth_updates[name] = val
        elif name in ("BDUSS", "BDUSS_BFESS"):
            auth_updates[name] = val

    if web_updates:
        save_baidu_web_cookies(web_updates)

    if not initial_bduss or not auth_updates:
        return
    auth_file_env = os.environ.get("KUAIYING_AUTH_FILE", "").strip()
    adir = _auth_dir()
    auth_path = Path(auth_file_env) if auth_file_env else (adir / "cookies.json" if adir else None)
    if not auth_path or not auth_path.exists():
        return
    try:
        all_auth = _read_json(auth_path)
        b_entry = all_auth.get("baidu")
        if not isinstance(b_entry, dict) or not b_entry.get("cookie"):
            return
        cur_pairs = parse_cookie_pairs(b_entry["cookie"])
        if cur_pairs.get("BDUSS") != initial_bduss:
            return
        changed = False
        for k in ("STOKEN", "PANPSC", "BAIDUID", "BAIDUID_BFESS", "csrfToken", "ndut_fmt"):
            new_val = auth_updates.get(k)
            if new_val and cur_pairs.get(k) != new_val:
                cur_pairs[k] = new_val
                changed = True
        if changed:
            priority = ("BDUSS", "BDUSS_BFESS", "STOKEN", "BAIDUID", "BAIDUID_BFESS", "PANPSC", "csrfToken", "ndut_fmt", "PANWEB")
            ordered = [f"{k}={cur_pairs[k]}" for k in priority if k in cur_pairs]
            ordered.extend(f"{k}={v}" for k, v in cur_pairs.items() if k not in priority)
            b_entry["cookie"] = "; ".join(ordered)
            b_entry["refreshed_at"] = int(time.time())
            all_auth["baidu"] = b_entry
            _atomic_write_json(auth_path, all_auth)
    except Exception:
        pass


# ============================================================
# 频率限制退避等待退避暂停、转存错峰与配置读取
# ============================================================

def _cooldown_file() -> Optional[Path]:
    adir = _auth_dir()
    return adir / "baidu-cooldown.json" if adir else None


def check_risk_cooldown() -> Optional[Dict[str, Any]]:
    cfile = _cooldown_file()
    if not cfile:
        return None
    data = _read_json(cfile)
    until = float(data.get("until") or 0)
    now = time.time()
    if until > now:
        remain_min = max(1, int((until - now + 59) // 60))
        return {"until": until, "remain_minutes": remain_min, "reason": str(data.get("reason") or "百度频率限制退避等待中")}
    return None


def record_risk_cooldown(code: int, reason: str, minutes: int = 30) -> None:
    cfile = _cooldown_file()
    if not cfile:
        return
    try:
        _atomic_write_json(cfile, {
            "code": code,
            "reason": reason,
            "triggered_at": int(time.time()),
            "until": time.time() + minutes * 60,
        })
    except Exception:
        pass


def clear_risk_cooldown() -> None:
    cfile = _cooldown_file()
    if cfile and cfile.exists():
        try:
            cfile.unlink()
        except OSError:
            pass


def enforce_inter_transfer_gap(min_gap: float = 20.0, max_gap: float = 40.0) -> None:
    """两次百度真实转存之间保持 20–40 秒错峰间隔，避免多剧巡检同秒连刷。"""
    if os.environ.get("KUAIYING_FAST_TEST", "").strip() in ("1", "true", "yes"):
        return
    adir = _auth_dir()
    if not adir:
        return
    pace_file = adir / "baidu-transfer-pace.json"
    data = _read_json(pace_file)
    last_ts = float(data.get("last_transfer_at") or 0)
    if last_ts > 0:
        elapsed = time.time() - last_ts
        required = random.uniform(min_gap, max_gap)
        if 0 <= elapsed < required:
            time.sleep(required - elapsed)


def mark_transfer_completed() -> None:
    adir = _auth_dir()
    if not adir:
        return
    try:
        _atomic_write_json(adir / "baidu-transfer-pace.json", {"last_transfer_at": time.time()})
    except Exception:
        pass


def human_sim_settings() -> Tuple[bool, float, float]:
    """读取百度网页平滑设置（支持独立配置 baidu_*，未显式配置时继承默认 30–60s）。"""
    if os.environ.get("KUAIYING_FAST_TEST", "").strip() in ("1", "true", "yes"):
        return False, 0.0, 0.0
    enabled = True
    dwell_min = 30.0
    dwell_max = 60.0
    cfg_path = os.environ.get("KUAIYING_CONFIG_FILE", "").strip()
    if cfg_path and Path(cfg_path).exists():
        cfg = _read_json(Path(cfg_path))
        if "baidu_human_sim" in cfg:
            enabled = bool(cfg.get("baidu_human_sim", True))
        elif "quark_human_sim" in cfg:
            enabled = bool(cfg.get("quark_human_sim", True))
        try:
            if "baidu_dwell_min" in cfg:
                dwell_min = float(cfg["baidu_dwell_min"])
            if "baidu_dwell_max" in cfg:
                dwell_max = float(cfg["baidu_dwell_max"])
        except (TypeError, ValueError):
            pass
    env_sim = os.environ.get("KUAIYING_BAIDU_HUMAN_SIM", "").strip().lower()
    if env_sim in ("0", "false", "no", "off"):
        enabled = False
    elif env_sim in ("1", "true", "yes", "on"):
        enabled = True
    env_min = os.environ.get("KUAIYING_BAIDU_DWELL_MIN", "").strip()
    env_max = os.environ.get("KUAIYING_BAIDU_DWELL_MAX", "").strip()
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


def inspect_baidu_error(payload: Any) -> None:
    """检查百度接口响应是否命中验证码/频控/封禁码；命中则写退避等待并抛出 BaiduRiskControlError。"""
    if not isinstance(payload, dict):
        return
    errno = payload.get("errno")
    try:
        code_int = int(errno) if errno is not None and str(errno).lstrip("-").isdigit() else 0
    except (TypeError, ValueError):
        code_int = 0
    if code_int in RISK_CONTROL_CODES:
        msg = RISK_CONTROL_CODES[code_int]
        raw_msg = str(payload.get("show_msg") or payload.get("errmsg") or payload.get("err_msg") or "").strip()
        if raw_msg and raw_msg not in msg:
            msg = f"{msg}（{raw_msg}）"
        record_risk_cooldown(code_int, msg)
        raise BaiduRiskControlError(msg, code=code_int)


# ============================================================
# 分享短链、HTML 上下文解析与公开访客探盘引擎
# ============================================================

def split_surl(surl: str) -> Tuple[str, str]:
    """百度短链 `/s/1xxxx` 比 `/share/verify?surl=xxxx` 多一位前导 '1'（知识库外链为 '5'）。"""
    raw = str(surl or "").strip()
    if raw and raw[0] in ("1", "5") and len(raw) >= 16:
        return raw, raw[1:]
    return "1" + raw, raw


def parse_share_url(url: str, passcode: str = "") -> Tuple[str, str]:
    text = str(url or "").strip()
    match = re.search(r"(?:pwd=|提取码\s*[:：]?\s*)([0-9a-zA-Z]{4})", text)
    pwd = (passcode or (match.group(1) if match else "")).strip()
    m_link = re.search(r"/s/([0-9a-zA-Z_-]+)", text) or re.search(r"surl=([0-9a-zA-Z_-]+)", text)
    if not m_link:
        raise RuntimeError("无法解析百度分享链接")
    return m_link.group(1), pwd


def is_dead_share_html(final_url: str, html: str) -> bool:
    u = str(final_url or "")
    body = str(html or "")
    if "/error" in u or "share_nofound" in u or "share_nofound" in body or "error-404" in body:
        return True
    # 若页面已内嵌合法 shareid 与 share_uk，说明是正常分享正文页（避免文件名或前端 JS 字典命中“已过期”等词误杀）
    meta = parse_share_html(body)
    if meta.get("shareid") and meta.get("share_uk"):
        return False
    head_slice = body[:30000]
    dead_phrases = (
        "分享已失效", "分享不存在", "取消分享了", "该分享已删除或已取消",
        "啊哦，你来晚了", "页面不存在", "涉及侵权", "含违规内容",
        "文件已被取消", "链接已失效",
    )
    return any(p in head_slice for p in dead_phrases)


def parse_share_html(html: str) -> Dict[str, Any]:
    """兼容解析 ShareSingle (locals.mset / window.yunData) 与 ShareList-V2 的页面嵌入上下文。"""
    out: Dict[str, Any] = {
        "shareid": "",
        "share_uk": "",
        "bdstoken": "",
        "uk": "",
        "loginstate": 0,
        "vip_level": 0,
        "is_vip": 0,
        "is_svip": 0,
        "username": "",
        "title": "",
    }
    text = str(html or "")
    if not text:
        return out

    m_locals = re.search(r"locals\.mset\((\{.*?\})\)\s*;", text, re.S)
    if m_locals:
        try:
            obj = json.loads(m_locals.group(1))
            if isinstance(obj, dict):
                for k in ("bdstoken", "username"):
                    if obj.get(k):
                        out[k] = str(obj[k])
                for k in ("shareid", "share_uk", "uk"):
                    if obj.get(k) not in (None, ""):
                        out[k] = str(obj[k])
                for k in ("loginstate", "vip_level", "is_vip", "is_svip"):
                    if obj.get(k) is not None:
                        try:
                            out[k] = int(obj[k])
                        except (TypeError, ValueError):
                            pass
        except Exception:
            pass

    if not out["shareid"]:
        m = re.search(r'"shareid"\s*:\s*"?(\d+)', text) or re.search(r"shareid\s*[:=]\s*['\"]?(\d+)", text)
        if m:
            out["shareid"] = m.group(1)
    if not out["share_uk"]:
        m = re.search(r'"share_uk"\s*:\s*"?(\d+)', text) or re.search(r'share_uk\s*:\s*["\'](\d+)', text) or re.search(r'"uk"\s*:\s*"?(\d+)', text)
        if m:
            out["share_uk"] = m.group(1)
    if not out["bdstoken"]:
        m = re.search(r'"bdstoken"\s*:\s*"([0-9a-fA-F]{16,64})"', text) or re.search(r"bdstoken\s*:\s*'([0-9a-fA-F]{16,64})'", text)
        if m:
            out["bdstoken"] = m.group(1)
    if not out["uk"]:
        m = re.search(r"uk\s*:\s*'(\d+)'", text) or re.search(r'"uk"\s*:\s*"?(\d+)', text)
        if m and m.group(1) != out["share_uk"]:
            out["uk"] = m.group(1)
    m_title = re.search(r"<title>(.*?)</title>", text, re.S | re.I)
    if m_title:
        t = re.sub(r"\s+", " ", m_title.group(1)).strip()
        for suffix in ("_免费高速下载|百度网盘-分享无限制", "-百度网盘", "百度网盘 请输入提取码"):
            t = t.replace(suffix, "").strip()
        out["title"] = t
    return out


def _get_anon_baiduid() -> str:
    """只返回百度服务端真实签发过的访客 BAIDUID（未签发前返回空串，绝不构造以免触发 BFE 405）。"""
    with _ANON_LOCK:
        return _ANON_COOKIES.get("BAIDUID", "")


def _remember_anon_from_jar(jar: Iterable[Any]) -> None:
    with _ANON_LOCK:
        for c in jar:
            name = str(getattr(c, "name", "") or "").strip()
            val = str(getattr(c, "value", "") or "").strip()
            if name in ("BAIDUID", "BAIDUID_BFESS", "csrfToken", "PANWEB") and val:
                _ANON_COOKIES[name] = val


def _anonymous_resolve_share(client: httpx.Client, url: str, passcode: str = "") -> Optional[Dict[str, str]]:
    """在完全未登录访客态下解析百度分享，返回 {page_surl, verify_surl, shareid, share_uk, sekey, title}。"""
    surl, pwd = parse_share_url(url, passcode)
    page_surl, verify_surl = split_surl(surl)
    cache_key = f"{page_surl}|{pwd}"
    now = time.time()
    with _ANON_LOCK:
        hit = _ANON_SHARE_CACHE.get(cache_key)
        if hit and now - hit[0] < 600:
            cached = dict(hit[1])
            if cached.get("bdclnd"):
                client.cookies.set("BDCLND", cached["bdclnd"], domain=".pan.baidu.com", path="/")
            return cached

    dp = DpLogIdTracker()
    share_url = f"{PAN_DOMAIN}/s/{page_surl}" + (f"?pwd={pwd}" if pwd else "")

    r1 = client.get(share_url, headers=nav_headers(), follow_redirects=False)
    _remember_anon_from_jar(client.cookies.jar)
    baiduid = _get_anon_baiduid()

    bdclnd_raw = ""
    if r1.status_code in (301, 302, 303, 307, 308):
        loc = r1.headers.get("location") or ""
        next_url = urllib.parse.urljoin(PAN_DOMAIN, loc)
        if "/error" in next_url or "share_nofound" in next_url:
            return None
        r_init = client.get(next_url, headers=nav_headers(), follow_redirects=True)
        _remember_anon_from_jar(client.cookies.jar)
        baiduid = _get_anon_baiduid()
        if is_dead_share_html(str(r_init.url), r_init.text):
            return None
        if "/share/init" in str(r_init.url):
            if not pwd:
                # 需要提取码但调用方没有提供提取码：说明链接本身存活（非失效页）
                return {
                    "page_surl": page_surl,
                    "verify_surl": verify_surl,
                    "shareid": "",
                    "share_uk": "",
                    "sekey": "",
                    "bdclnd": "",
                    "needs_pwd": "1",
                    "title": "",
                }
            v_params = build_web_params(
                {"t": int(time.time() * 1000), "bioc": 1, "surl": verify_surl},
                bdstoken="", baiduid=baiduid, dp_tracker=dp,
            )
            rv = client.post(
                f"{PAN_DOMAIN}/share/verify",
                params=v_params,
                data={"pwd": pwd, "vcode": "", "vcode_str": ""},
                headers=xhr_headers(str(r_init.url)),
            )
            _remember_anon_from_jar(client.cookies.jar)
            v_data = rv.json()
            if v_data.get("errno") != 0:
                return None
            bdclnd_raw = str(v_data.get("randsk") or "")
            if bdclnd_raw:
                client.cookies.set("BDCLND", bdclnd_raw, domain=".pan.baidu.com", path="/")
            r_doc = client.get(share_url, headers=nav_headers(referer=str(r_init.url)), follow_redirects=True)
        else:
            r_doc = r_init
    else:
        r_doc = r1

    _remember_anon_from_jar(client.cookies.jar)
    if is_dead_share_html(str(r_doc.url), r_doc.text):
        return None
    for c in client.cookies.jar:
        if c.name == "BDCLND" and c.value:
            bdclnd_raw = c.value
            break

    meta = parse_share_html(r_doc.text)
    if not meta["shareid"] or not meta["share_uk"]:
        return None
    sekey = urllib.parse.unquote(bdclnd_raw) if bdclnd_raw else ""
    resolved = {
        "page_surl": page_surl,
        "verify_surl": verify_surl,
        "shareid": meta["shareid"],
        "share_uk": meta["share_uk"],
        "sekey": sekey,
        "bdclnd": bdclnd_raw,
        "title": meta["title"],
        "share_url": share_url,
    }
    with _ANON_LOCK:
        _ANON_SHARE_CACHE[cache_key] = (now, dict(resolved))
        if len(_ANON_SHARE_CACHE) > 1000:
            stale = [k for k, v in _ANON_SHARE_CACHE.items() if now - v[0] > 1800]
            for k in stale:
                _ANON_SHARE_CACHE.pop(k, None)
    return resolved


def _new_anon_client(timeout: float = 12.0) -> httpx.Client:
    client = httpx.Client(timeout=timeout, follow_redirects=False)
    with _ANON_LOCK:
        snap = dict(_ANON_COOKIES)
    if snap.get("BAIDUID"):
        client.cookies.set("BAIDUID", snap["BAIDUID"], domain=".baidu.com", path="/")
    if snap.get("BAIDUID_BFESS"):
        client.cookies.set("BAIDUID_BFESS", snap["BAIDUID_BFESS"], domain=".baidu.com", path="/")
    client.cookies.set("PANWEB", "1", domain=".pan.baidu.com", path="/")
    if snap.get("csrfToken"):
        client.cookies.set("csrfToken", snap["csrfToken"], domain="pan.baidu.com", path="/")
    return client


def anonymous_verify_share(url: str, passcode: str = "", timeout: float = 12.0) -> bool:
    """公开链接校验百度分享链接（支持带提取码校验，绝不携带用户登录 Cookie）。"""
    try:
        with _new_anon_client(timeout=timeout) as client:
            info = _anonymous_resolve_share(client, url, passcode)
            return bool(info and (info.get("shareid") or info.get("needs_pwd") == "1"))
    except Exception:
        return False


def anonymous_probe_share(url: str, passcode: str = "", max_depth: int = 3,
                          timeout: float = 15.0) -> List[Dict[str, Any]]:
    """未登录递归列出百度分享内的全部文件（绝不携带用户登录 Cookie，保护真实账号零暴露）。"""
    with _new_anon_client(timeout=timeout) as client:
        info = _anonymous_resolve_share(client, url, passcode)
        if not info or not info.get("shareid") or not info.get("share_uk"):
            return []
        baiduid = _get_anon_baiduid()
        dp = DpLogIdTracker()
        shareid = info["shareid"]
        share_uk = info["share_uk"]
        sekey = info.get("sekey") or ""
        verify_surl = info["verify_surl"]
        referer = info.get("share_url") or f"{PAN_DOMAIN}/s/{info['page_surl']}"

        out: List[Dict[str, Any]] = []
        visited = set()

        def walk(dir_path: str, prefix: str, depth: int) -> None:
            if depth > max_depth:
                return
            visit_key = dir_path or "/"
            if visit_key in visited:
                return
            visited.add(visit_key)
            is_root = not dir_path or dir_path == "/"
            page = 1
            while True:
                raw_params: Dict[str, Any] = {
                    "uk": share_uk,
                    "shareid": shareid,
                    "page": page,
                    "num": 100,
                    "order": "time" if is_root else "name",
                    "desc": 1 if is_root else 0,
                    "showempty": 0,
                    "view_mode": 1,
                    "web": 1,
                }
                if is_root:
                    raw_params["root"] = 1
                    raw_params["shorturl"] = verify_surl
                else:
                    raw_params["dir"] = dir_path
                if sekey:
                    raw_params["sekey"] = sekey
                    raw_params["is_from_web"] = "true"
                params = build_web_params(raw_params, bdstoken="", baiduid=baiduid, dp_tracker=dp)
                resp = client.get(f"{PAN_DOMAIN}/share/list", params=params, headers=xhr_headers(referer))
                data = resp.json()
                if data.get("errno") != 0:
                    return
                items = data.get("list") or []
                for item in items:
                    name = str(item.get("server_filename") or "").strip()
                    if not name:
                        continue
                    rel = f"{prefix}/{name}" if prefix else name
                    if int(item.get("isdir") or 0) == 1:
                        sub_path = str(item.get("path") or (dir_path.rstrip("/") + "/" + name))
                        walk(sub_path, rel, depth + 1)
                    elif item.get("fs_id"):
                        out.append({
                            "fs_id": item["fs_id"],
                            "name": name,
                            "relative": rel,
                            "rel_dir": prefix,
                            "size": int(item.get("size") or 0),
                        })
                if len(items) < 100:
                    break
                page += 1

        walk("/", "", 0)
        return out


# ============================================================
# 真实已登录分享页会话状态机（打开分享 → 浏览 30~60s → 选目录 → 转存）
# ============================================================

class BaiduSharePageSession:
    """完整复现真实 Windows Edge 用户打开百度分享页、浏览停留、打开目录树弹窗并保存的协议链。"""

    def __init__(self, baidu_client, url: str, passcode: str = "",
                 human_sim: bool = True, dwell_min: float = 30.0, dwell_max: float = 60.0):
        self.bc = baidu_client
        self.http: httpx.Client = baidu_client.http
        surl, parsed_pwd = parse_share_url(url, passcode)
        self.page_surl, self.verify_surl = split_surl(surl)
        self.pwd = parsed_pwd
        self.share_url = f"{PAN_DOMAIN}/s/{self.page_surl}" + (f"?pwd={self.pwd}" if self.pwd else "")
        self.human_sim = human_sim
        self.dwell_min = dwell_min
        self.dwell_max = dwell_max

        self.device = getattr(baidu_client, "device", None) or load_or_create_baidu_device()
        self.dp = getattr(baidu_client, "dp", None) or DpLogIdTracker()
        self.opened_monotonic = time.monotonic()
        self.target_dwell = random.uniform(dwell_min, dwell_max) if human_sim and dwell_max > 0 else 0.0

        self.shareid = ""
        self.share_uk = ""
        self.sekey = ""
        self.bdstoken = getattr(baidu_client, "bdstoken", "") or ""
        self.uk = ""
        self.vip_type = "norm"
        self.raw_title = self.page_surl
        self.root_rows: List[dict] = []

    def _baiduid(self) -> str:
        for c in self.http.cookies.jar:
            if c.name == "BAIDUID" and c.value:
                return c.value
        return str(self.device.get("baiduid") or "")

    def _cookie_val(self, name: str, domain_hint: str = "") -> str:
        for c in self.http.cookies.jar:
            if c.name == name and c.value:
                if not domain_hint or domain_hint in str(c.domain or ""):
                    return c.value
        return ""

    def sync_cookies(self) -> None:
        initial_bduss = getattr(self.bc, "_initial_bduss", "") or self._cookie_val("BDUSS")
        persist_rotated_baidu_cookies(self.http.cookies.jar, initial_bduss)
        # 同步回写到 Baidu.jar 以供后续调用复用
        if hasattr(self.bc, "jar"):
            latest: Dict[str, str] = {}
            for c in self.http.cookies.jar:
                dom = str(c.domain or "").lower()
                if "passport.baidu.com" in dom:
                    continue
                if c.name and c.value:
                    latest[c.name] = c.value
            apply_cookies_to_cookiejar(self.bc.jar, latest)

    def _safe_get(self, path_or_url: str, params: Optional[dict] = None, referer: str = "",
                  with_common: bool = True, timeout: float = 8.0) -> Optional[httpx.Response]:
        url = path_or_url if path_or_url.startswith("http") else f"{PAN_DOMAIN}{path_or_url}"
        q = build_web_params(params, bdstoken=self.bdstoken, baiduid=self._baiduid(),
                             dp_tracker=self.dp, uk=self.uk) if with_common else (params or {})
        try:
            return self.http.get(url, params=q, headers=xhr_headers(referer or self.share_url), timeout=timeout)
        except Exception:
            return None

    def _safe_post(self, path_or_url: str, params: Optional[dict] = None, data: Optional[dict] = None,
                   json_data: Optional[dict] = None, referer: str = "",
                   with_common: bool = True, timeout: float = 8.0) -> Optional[httpx.Response]:
        url = path_or_url if path_or_url.startswith("http") else f"{PAN_DOMAIN}{path_or_url}"
        q = build_web_params(params, bdstoken=self.bdstoken, baiduid=self._baiduid(),
                             dp_tracker=self.dp, uk=self.uk) if with_common else (params or {})
        try:
            if json_data is not None:
                return self.http.post(url, params=q, json=json_data,
                                      headers=xhr_headers(referer or self.share_url, json_body=True), timeout=timeout)
            return self.http.post(url, params=q, data=data or {},
                                  headers=xhr_headers(referer or self.share_url, json_body=False), timeout=timeout)
        except Exception:
            return None

    def _send_v5_analytics(self, event_type: str, value: str = "", extra: Optional[Dict[str, Any]] = None) -> None:
        """对齐 context-all log.js 的 /api/analytics?version=v5 1x1 信标（失败静默）。"""
        if not self.human_sim:
            return
        now_ms = int(time.time() * 1000)
        q: Dict[str, Any] = {
            "_lsid": str(now_ms),
            "_lsix": "1",
            "clienttype": "0",
            "vmode": "list",
            "searchForm": "false",
            "dp-logid": self.dp.next_id(uk=self.uk),
            "version": "v5",
            "browserName": "Edge",
            "browserVersion": f"{EDGE_MAJOR}.0.0.0",
            "osName": "windows",
            "platform": "desktop",
            "ua": EDGE_UA,
            "type": event_type,
        }
        if value:
            q["value"] = value
        if extra:
            q.update({k: str(v) for k, v in extra.items()})
        try:
            self.http.get(f"{PAN_DOMAIN}/api/analytics", params=q,
                          headers=beacon_headers(self.share_url), timeout=5.0)
        except Exception:
            pass

    def _send_v20_ubc(self, page: str, bp_type: str, value: str, comment: str,
                      from_mod: str = "net_basics", extra_ext: Optional[Dict[str, Any]] = None) -> None:
        """对齐 bpdatajs-sdk 1.3.3 (chooseAreaPageLog / bottomShareLog) 的 /api/analytics?version=v20 信标。"""
        if not self.human_sim:
            return
        bp_key = f"wangpan_web_19005_{from_mod}_{page}_{bp_type}_{value}" if from_mod else f"wangpan_web_19005_{page}_{bp_type}_{value}"
        dp_id = self.dp.next_id(uk=self.uk)
        ext: Dict[str, Any] = {
            "clienttype": 0,
            "parasitifer": "web",
            "serverId": 19005,
            "bpKey": bp_key,
            "bpComment": comment,
            "source": "",
            "dp-logid": dp_id,
            "value": comment,
            "user_type": self.vip_type,
            "is_login": 1 if self._cookie_val("BDUSS") else 0,
            "share_id": self.shareid,
            "link_share_uk": self.share_uk,
            "browserName": "Edge",
            "browserVersion": f"{EDGE_MAJOR}.0.0.0",
            "osName": "windows",
            "platform": "desktop",
            "ua": EDGE_UA,
        }
        if extra_ext:
            ext.update(extra_ext)
        q: Dict[str, Any] = {
            "clienttype": "0",
            "version": "v20",
            "type": bp_key,
            "value": comment,
            "ext": json.dumps(ext, ensure_ascii=False, separators=(",", ":")),
            "parasitifer": "web",
            "serverId": "19005",
            "bpKey": bp_key,
            "bpComment": comment,
            "source": "",
            "dp-logid": dp_id,
            "browserName": "Edge",
            "browserVersion": f"{EDGE_MAJOR}.0.0.0",
            "osName": "windows",
            "platform": "desktop",
            "ua": EDGE_UA,
            "t": str(int(time.time() * 1000)),
        }
        try:
            self.http.get(f"{PAN_DOMAIN}/api/analytics", params=q,
                          headers=beacon_headers(self.share_url), timeout=5.0)
        except Exception:
            pass

    def _follow_share_navigation(self, url: str, referer: str = "") -> httpx.Response:
        """跟随 /s/1xxx → passport SSO auth 或 /share/init 的最多 6 跳重定向链。"""
        cur_url = url
        cur_ref = referer
        resp: Optional[httpx.Response] = None
        for _ in range(7):
            resp = self.http.get(cur_url, headers=nav_headers(cur_ref), follow_redirects=False, timeout=25.0)
            if resp.status_code not in (301, 302, 303, 307, 308):
                return resp
            loc = resp.headers.get("location") or ""
            if not loc:
                return resp
            next_url = urllib.parse.urljoin(str(resp.url), loc)
            cur_ref = cur_url
            cur_url = next_url
        assert resp is not None
        return resp

    def open_and_verify(self) -> Tuple[str, str, str]:
        """打开百度分享页 →（按需提取码校验）→ 加载页面伴随接口与根目录列表。"""
        cooldown = check_risk_cooldown()
        if cooldown and os.environ.get("KUAIYING_IGNORE_BAIDU_COOLDOWN", "") != "1":
            raise BaiduRiskControlError(
                f"{cooldown['reason']}（预计剩余 {cooldown['remain_minutes']} 分钟退避等待时间）",
                code=-65,
            )

        self.opened_monotonic = time.monotonic()

        # 1) 文档导航 GET /s/1<surl>?pwd=<pwd>
        doc_resp = self._follow_share_navigation(self.share_url)
        final_url = str(doc_resp.url)
        if is_dead_share_html(final_url, doc_resp.text):
            self.sync_cookies()
            raise RuntimeError("百度分享链接已失效或不存在")

        # 2) 若落在 /share/init 提取码输入页，完整复现提取页首屏接口与 /share/verify?bioc=1
        if "/share/init" in final_url:
            init_meta = parse_share_html(doc_resp.text)
            if init_meta.get("bdstoken"):
                self.bdstoken = init_meta["bdstoken"]
            if init_meta.get("uk"):
                self.uk = init_meta["uk"]
                self.dp.set_uk(self.uk)

            if self.human_sim:
                self._safe_post("/api/report/user", params={"bdstoken": "null"},
                                data={"timestamp": str(int(time.time())), "action": "web_unlogin_share_browse"},
                                referer=final_url)
                self._safe_get(
                    "/api/getsyscfg",
                    params={
                        "cfg_category_keys": '[{"cfg_category_key":"pc_soft_multi_from","cfg_version":0}]',
                        "version": "1.0.0",
                    },
                    referer=final_url,
                )
                self._safe_get("/business-api/experiment/get", params={"pathname": "/share/autoExtract"}, referer=final_url)
                self._safe_get("/share/tplconfig",
                               params={"surl": self.page_surl, "fields": "LRURPVSDB", "view_mode": "1"},
                               referer=final_url)
                time.sleep(random.uniform(0.45, 1.05))

            if not self.pwd:
                self.sync_cookies()
                raise RuntimeError("该百度分享需要提取码，但未提供提取码")

            verify_data = None
            for cand in dict.fromkeys([self.verify_surl, self.page_surl]):
                v_params = build_web_params(
                    {"t": int(time.time() * 1000), "bioc": 1, "surl": cand},
                    bdstoken=self.bdstoken, baiduid=self._baiduid(), dp_tracker=self.dp, uk=self.uk,
                )
                rv = self.http.post(
                    f"{PAN_DOMAIN}/share/verify",
                    params=v_params,
                    data={"pwd": self.pwd, "vcode": "", "vcode_str": ""},
                    headers=xhr_headers(final_url),
                    timeout=25.0,
                )
                verify_data = rv.json()
                inspect_baidu_error(verify_data)
                if verify_data.get("errno") == 0:
                    break
            if not verify_data or verify_data.get("errno") != 0:
                self.sync_cookies()
                raise RuntimeError("百度提取码校验失败：" + json.dumps(verify_data or {}, ensure_ascii=False))

            randsk = str(verify_data.get("randsk") or "")
            if randsk:
                self.http.cookies.set("BDCLND", randsk, domain=".pan.baidu.com", path="/")
                self.sekey = urllib.parse.unquote(randsk)
            if self.human_sim:
                time.sleep(random.uniform(0.25, 0.65))
            doc_resp = self._follow_share_navigation(self.share_url, referer=final_url)
            final_url = str(doc_resp.url)
            if is_dead_share_html(final_url, doc_resp.text):
                self.sync_cookies()
                raise RuntimeError("百度分享链接已失效或不存在")

        # 3) 解析正文页上下文（ShareSingle / ShareList-V2）
        meta = parse_share_html(doc_resp.text)
        self.shareid = meta.get("shareid") or ""
        self.share_uk = meta.get("share_uk") or ""
        if meta.get("bdstoken"):
            self.bdstoken = meta["bdstoken"]
            self.bc.bdstoken = self.bdstoken
        if meta.get("uk"):
            self.uk = meta["uk"]
            self.dp.set_uk(self.uk)
        if meta.get("is_svip") == 1 or meta.get("vip_level", 0) >= 2:
            self.vip_type = "svip"
        elif meta.get("is_vip") == 1:
            self.vip_type = "other"
        if meta.get("title"):
            self.raw_title = meta["title"]

        if not self.sekey:
            bdclnd = self._cookie_val("BDCLND")
            if bdclnd:
                self.sekey = urllib.parse.unquote(bdclnd)

        if not self.bdstoken:
            self.bdstoken = self.bc.token()

        if not self.shareid or not self.share_uk:
            self.sync_cookies()
            raise RuntimeError("解析百度分享失败，链接可能失效或登录态已过期")

        # 4) 模拟真实网页正文挂载后的伴随请求与首屏曝光信标
        if self.human_sim:
            self._send_v5_analytics("web_third_link_page_show", "外链页展示", {"from": "0", "from0": "2", "isNewSharePage": "0"})
            self._send_v20_ubc("share_common_page", "display", "web_share_v2_show", "web外链页-展现")
            self._safe_post("/api/report/user",
                            data={"timestamp": str(int(time.time())), "action": "web_share_browse"})
            self._safe_get("/share/tplconfig",
                           params={"surl": self.page_surl, "fields": "cfrom_id,Espace_info,card_info", "view_mode": "1"})
            self._safe_post("/share/mountsinfo",
                            params={"time": "1", "rand": "1", "version": "1"},
                            data={"share_uk": self.share_uk, "share_id": self.shareid})
            self._safe_get("/pcloud/user/getinfo", params={"query_uk": self.share_uk, "third": "0"})
            r_risk = self._safe_post("/share/risklabel",
                                     params={"uk": self.share_uk, "share_id": self.shareid, "pwd": self.pwd})
            # preFetchData.js 在分享页初始化时预取的空间与配置接口
            self._safe_get("/api/enterprise/organization/allorganizationinfo")
            self._safe_get("/workspace/userquery")
            self._safe_get("/ostp/sharedspace/member/getallsharedspaceinfo",
                           params={"biz_id": "1", "page": "1", "size": "1000"})
            self._safe_get("/act/api/conf", params={"conf_key": "working_space_is_show_share_save"})
            self._safe_get("/act/api/conf", params={"conf_key": "working_space_share_save_tips"})
            if r_risk is not None and r_risk.status_code == 200:
                try:
                    rtask = (r_risk.json() or {}).get("taskid")
                    if rtask:
                        self._safe_post("/share/taskquery", params={
                            "uk": self.share_uk, "share_id": self.shareid,
                            "taskid": str(rtask), "scene": "risk_label", "pwd": self.pwd,
                        })
                except Exception:
                    pass
            time.sleep(random.uniform(0.18, 0.45))

        # 5) 首屏根目录 /share/list（对齐 ShareList-V2 参数，且目录数 > 0 时触发 /share/dirfilenums）
        root_resp = self.fetch_share_list("/", page=1, num=100)
        inspect_baidu_error(root_resp)
        if root_resp.get("errno") != 0:
            self.sync_cookies()
            raise RuntimeError("读取百度分享根目录失败：" + json.dumps(root_resp, ensure_ascii=False))
        if root_resp.get("title"):
            t = str(root_resp["title"]).strip("/").split("/")[-1].strip()
            if t:
                self.raw_title = t
        self.root_rows = root_resp.get("list") or []

        if self.human_sim:
            dir_fsids = [str(r["fs_id"]) for r in self.root_rows if int(r.get("isdir") or 0) == 1 and r.get("fs_id")]
            if dir_fsids:
                self._safe_post(
                    "/share/dirfilenums",
                    json_data={"fsids": dir_fsids[:20], "shareid": str(self.shareid), "uk": str(self.share_uk), "type": 1},
                )
            self.sync_cookies()

        return self.shareid, self.share_uk, self.sekey

    def fetch_share_list(self, dir_path: str = "/", page: int = 1, num: int = 100) -> dict:
        is_root = not dir_path or dir_path == "/"
        raw_params: Dict[str, Any] = {
            "uk": self.share_uk,
            "shareid": self.shareid,
            "page": page,
            "num": num,
            "order": "time" if is_root else "name",
            "desc": 1 if is_root else 0,
            "showempty": 0,
            "view_mode": 1,
            "web": 1,
        }
        if is_root:
            raw_params["root"] = 1
            raw_params["shorturl"] = self.verify_surl
        else:
            raw_params["dir"] = dir_path
        if self.sekey:
            raw_params["sekey"] = self.sekey
            raw_params["is_from_web"] = "true"
        q = build_web_params(raw_params, bdstoken=self.bdstoken, baiduid=self._baiduid(),
                             dp_tracker=self.dp, uk=self.uk)
        resp = self.http.get(f"{PAN_DOMAIN}/share/list", params=q, headers=xhr_headers(self.share_url), timeout=35.0)
        if resp.status_code == 429:
            msg = "百度网盘接口提示请求过于频繁（HTTP 429），已自动进入退避等待"
            record_risk_cooldown(429, msg)
            raise BaiduRiskControlError(msg, code=429)
        data = resp.json()
        inspect_baidu_error(data)
        return data

    def collect_files(self, max_depth: int = 4) -> List[dict]:
        """按真实网页目录展开节奏递归遍历分享文件。"""
        files: List[dict] = []
        visited = set()

        def walk(dir_path: str, prefix: str, depth: int) -> None:
            if depth > max_depth:
                return
            vkey = dir_path or "/"
            if vkey in visited:
                return
            visited.add(vkey)
            page = 1
            is_root = not dir_path or dir_path == "/"
            while True:
                if is_root and page == 1 and self.root_rows:
                    rows = list(self.root_rows)
                else:
                    if self.human_sim:
                        time.sleep(random.uniform(1.1, 2.6))
                    data = self.fetch_share_list(dir_path=dir_path, page=page, num=100)
                    if data.get("errno") != 0:
                        raise RuntimeError("读取百度分享文件失败：" + json.dumps(data, ensure_ascii=False))
                    rows = data.get("list") or []
                    if self.human_sim:
                        dir_fsids = [str(r["fs_id"]) for r in rows if int(r.get("isdir") or 0) == 1 and r.get("fs_id")]
                        if dir_fsids:
                            self._safe_post(
                                "/share/dirfilenums",
                                json_data={"fsids": dir_fsids[:20], "shareid": str(self.shareid),
                                           "uk": str(self.share_uk), "type": 1},
                            )
                for item in rows:
                    name = str(item.get("server_filename") or "").strip()
                    if not name:
                        continue
                    rel = f"{prefix}/{name}" if prefix else name
                    if int(item.get("isdir") or 0) == 1:
                        sub_path = str(item.get("path") or (dir_path.rstrip("/") + "/" + name))
                        walk(sub_path, rel, depth + 1)
                    elif item.get("fs_id"):
                        files.append({
                            "fs_id": item["fs_id"],
                            "name": name,
                            "relative": rel,
                            "rel_dir": prefix,
                            "size": int(item.get("size") or 0),
                        })
                if len(rows) < 100:
                    break
                page += 1

        walk("/", "", 0)
        return files

    def wait_human_browsing_before_save(self) -> float:
        """按标准节奏在分享页查看文件（默认 30–60 秒）→ 点击「保存到网盘」唤起目录树弹窗。"""
        if not self.human_sim or self.target_dwell <= 0:
            return 0.0

        elapsed = time.monotonic() - self.opened_monotonic
        sub_dirs = [str(r.get("path") or "") for r in (self.root_rows or [])
                    if int(r.get("isdir") or 0) == 1 and r.get("path")]
        if sub_dirs and elapsed < self.target_dwell - 6.0:
            first_pause = min(random.uniform(5.0, 12.0), max(1.0, (self.target_dwell - elapsed) * 0.35))
            time.sleep(first_pause)
            try:
                self.fetch_share_list(dir_path=sub_dirs[0], page=1, num=100)
            except Exception:
                pass

        while True:
            remain = self.target_dwell - (time.monotonic() - self.opened_monotonic)
            if remain <= 0:
                break
            time.sleep(min(remain, random.uniform(3.0, 7.0)))

        total_sec = round(time.monotonic() - self.opened_monotonic, 1)
        # 模拟用户点击「保存到网盘」唤起 fileTreeDialog：上报点击/展示信标 + 拉取容量与根目录树
        self._send_v20_ubc("share_common_page", "click", "go_save_clk", "点击立即保存")
        self._send_v20_ubc("choose_area_page", "display", "choose_area_dis", "选择文件夹位置展现", from_mod="")
        self._safe_get("/api/quota", params={"checkexpire": "1", "checkfree": "1"})
        time.sleep(random.uniform(0.08, 0.22))
        self._safe_get("/api/list", params={"dir": "/", "order": "name", "desc": "0", "start": "0", "limit": "500"})
        time.sleep(random.uniform(0.8, 1.7))
        return total_sec

    def ensure_target_dir(self, clean_path: str, known_dirs: Optional[set] = None) -> str:
        """按 fileTreeDialog + createFolder.js 真实交互按需展开目录树，只对不存在的子目录调用 /api/create。"""
        known = known_dirs if known_dirs is not None else set()
        segs = [p for p in str(clean_path or "").split("/") if p]
        if not segs:
            return "/"
        parent = "/"
        for idx, seg in enumerate(segs, start=1):
            cur = "/" + "/".join(segs[:idx])
            if cur in known:
                parent = cur
                continue
            exists = False
            try:
                rows = self.bc.list_own(parent)
                for r in rows:
                    if int(r.get("isdir") or 0) == 1 and str(r.get("server_filename") or "") == seg:
                        exists = True
                        break
            except FileNotFoundError:
                exists = False
            except Exception:
                exists = False
            if not exists:
                if self.human_sim:
                    self._send_v20_ubc("choose_area_page", "click", "build_file_clk", "点击新建文件夹", from_mod="")
                    time.sleep(random.uniform(0.55, 1.25))
                mk_resp = self.bc.mkdir(cur, referer=self.share_url)
                inspect_baidu_error(mk_resp)
            elif self.human_sim:
                self._send_v20_ubc("choose_area_page", "click", "choose_file_clk", "点击展开文件夹", from_mod="")
                time.sleep(random.uniform(0.2, 0.5))
            known.add(cur)
            parent = cur
        return "/" + "/".join(segs)

    def wait_transfer_task(self, task_id: Any, savepath: str) -> dict:
        """对齐 transferFilesService.js transferTask()：每 2.5s 轮询 /share/taskquery 直至完成。"""
        deadline = time.time() + 180.0
        last_data: dict = {}
        while time.time() < deadline:
            gap = 2.5 + (random.uniform(0.15, 0.85) if self.human_sim else 0.0)
            time.sleep(gap)
            q = build_web_params({"taskid": str(task_id)}, bdstoken=self.bdstoken,
                                 baiduid=self._baiduid(), dp_tracker=self.dp, uk=self.uk)
            resp = self.http.get(f"{PAN_DOMAIN}/share/taskquery", params=q,
                                 headers=xhr_headers(self.share_url), timeout=25.0)
            data = resp.json()
            inspect_baidu_error(data)
            last_data = data
            if data.get("errno") != 0:
                return data
            task_errno = int(data.get("task_errno") or 0)
            if task_errno not in (0, -30):
                return {"errno": task_errno, "show_msg": f"异步保存任务失败(task_errno={task_errno})", "raw": data}
            status = str(data.get("status") or "").lower()
            if status == "success" or task_errno == -30:
                return {"errno": 0, "status": "success", "task_id": task_id, "savepath": savepath}
            if status in ("failed", "fail", "error"):
                return {"errno": task_errno or -31, "show_msg": "文件异步保存失败", "raw": data}
        return {"errno": -31, "show_msg": "等待百度异步保存任务超时", "raw": last_data}

    def transfer_files(self, fsids: List[Any], to_dir: str) -> dict:
        """对齐 fileTreeDialog 确定按钮 + transferFilesService.execTransfer() 发起真实网页转存。"""
        if self.human_sim:
            self._send_v20_ubc("choose_area_page", "click", "choose_sure_clk", "点击确定",
                               from_mod="", extra_ext={"save_path": to_dir})
            self._send_v20_ubc("share_common_page", "display", "file_operation", "操作文件",
                               extra_ext={"action": "transfer"})
            self._safe_post("/api/report/user",
                            data={"timestamp": str(int(time.time())), "action": "share_transfer"})
            time.sleep(random.uniform(0.95, 2.15))

        clean_ids = [int(x) if str(x).isdigit() else x for x in fsids]
        raw_params: Dict[str, Any] = {
            "shareid": self.shareid,
            "from": self.share_uk,
            "sekey": self.sekey,
            "ondup": "newcopy",
            "async": 1,
        }
        q = build_web_params(raw_params, bdstoken=self.bdstoken, baiduid=self._baiduid(),
                             dp_tracker=self.dp, uk=self.uk)
        post_data: Dict[str, Any] = {
            "fsidlist": "[" + ",".join(str(x) for x in clean_ids) + "]",
            "path": to_dir or "/",
        }
        resp = self.http.post(f"{PAN_DOMAIN}/share/transfer", params=q, data=post_data,
                              headers=xhr_headers(self.share_url), timeout=60.0)
        if resp.status_code == 429:
            msg = "百度网盘转存接口提示请求过于频繁（HTTP 429），已自动进入退避等待"
            record_risk_cooldown(429, msg)
            raise BaiduRiskControlError(msg, code=429)
        result = resp.json()
        inspect_baidu_error(result)

        # 检查 info 嵌套错误码（如 errno=12 时 info[0].errno 为 120/-32/-30 等）
        if result.get("errno") == 12:
            infos = result.get("info") or []
            sub_errnos = [int(i.get("errno") or 0) for i in infos if isinstance(i, dict) and int(i.get("errno") or 0) != 0]
            if sub_errnos and any(e not in (-30, 31061) for e in sub_errnos):
                first_bad = next(e for e in sub_errnos if e not in (-30, 31061))
                inspect_baidu_error({"errno": first_bad, "show_msg": result.get("show_msg") or ""})
                result = dict(result, errno=first_bad)

        if result.get("errno") == 0:
            task_id = int(result.get("task_id") or 0)
            if task_id > 0:
                task_res = self.wait_transfer_task(task_id, to_dir)
                if task_res.get("errno") != 0:
                    self.sync_cookies()
                    return task_res
            self._send_v5_analytics("web_sharelink_transfer_success", "", {
                "errno": "0", "from": str(self.shareid), "source": str(self.shareid),
            })
        else:
            self._send_v5_analytics("web_sharelink_transfer_fail", "", {
                "errno": str(result.get("errno")), "from": str(self.shareid), "source": str(self.shareid),
            })

        self.sync_cookies()
        return result

    def finish_without_save(self) -> None:
        """若差量检查发现无需转存（全集均已在库中），按标准节奏浏览片刻后关闭页面并落盘滚动 Cookie。"""
        if self.human_sim:
            time.sleep(random.uniform(1.8, 4.2))
        self.sync_cookies()
