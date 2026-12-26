#!/usr/bin/env python3
"""快影自动追剧本机核心：配置、聚合检索、校验、转存和本地记录。"""
from __future__ import annotations

import json
import hashlib
import os
import re
import secrets
import sqlite3
from collections import Counter
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from pathlib import Path

import ai
import maintenance
from filelock import FileLock

VERSION = "1.0.66"
BASE_DIR = Path(__file__).resolve().parent
HOME_DIR = Path(os.environ.get("KUAIYING_HOME") or BASE_DIR).expanduser()
CONFIG_FILE = Path(os.environ.get("KUAIYING_CONFIG_FILE") or HOME_DIR / "config.json").expanduser()
DATA_DIR = Path(os.environ.get("KUAIYING_DATA_DIR") or HOME_DIR / "data").expanduser()
DB_FILE = DATA_DIR / "kuaiying.db"
AUTH_FILE = DATA_DIR / "auth" / "cookies.json"
DRIVES = ("quark", "guangya", "baidu")
MIN_INTERVAL_MINUTES = 20  # 巡检间隔下限：避免短间隔密集请求搜索与网盘服务
DRIVE_NAMES = {"quark": "夸克", "guangya": "光鸭", "baidu": "百度"}
QUALITY_RANK = {"remux": 0, "2160p": 1, "1080p": 2, "720p": 3}
SOURCE_KUAISOU = "kuaisou"
CONFIG_LOCK = FileLock(lambda: CONFIG_FILE.with_suffix(".lock"))
AUTH_LOCK = FileLock(lambda: AUTH_FILE.with_suffix(".lock"))
JOB_SUBMIT_LOCK = FileLock(lambda: DATA_DIR / "jobs-submit.lock")
_job_context = threading.local()


def source_priority(item: dict) -> int:
    """同清晰度内，快搜源排在其它聚合来源前面。"""
    return 0 if str(item.get("source") or "") == SOURCE_KUAISOU else 1


def coverage_count(item: dict) -> int:
    """片源标题标出的总集数；5-9 算 5 集，不是 9 集。"""
    total = 0
    for row in item.get("coverage") or []:
        start = int(row.get("start") or 0)
        end = int(row.get("end") or 0)
        if start > 0 and end >= start:
            total += end - start + 1
    return total


def _looks_like_tv(item: dict) -> bool:
    """没有订阅上下文时，用集数/文件名/标题判断是不是剧集。"""
    if item.get("coverage") or int(item.get("file_count") or 0) > 1:
        return True
    title = str(item.get("raw_title") or "")
    return bool(re.search(
        r"(?:S\d{1,2}E\d{1,3}|更(?:新)?(?:至)?\s*\d{1,3}\s*集|第\s*\d{1,3}\s*集|全\s*\d{1,3}\s*集)",
        title, re.I))


def candidate_size_tier(item: dict, is_movie: bool | None = None) -> int:
    """0=正常体积，1=偏大（只是偏好：没有正常的，偏大的照样用，不会因此干等）。
    电视剧按单集 2GB 以内算正常、电影按整部 2GB 以内算正常（1.0.52：剧集 1.5GB→2GB，电影 4GB→2GB；
    1.8GB/集这种原本会被判「偏大」反复重找，现在直接算正常体积）。
    体积未知时不降权，避免把没标大小的好片源直接排到后面。
    """
    size = int(item.get("size_bytes") or 0)
    if size <= 0:
        return 0
    movie = bool(is_movie) if is_movie is not None else not _looks_like_tv(item)
    if movie:
        return 0 if size <= 2 * 1024 ** 3 else 1
    episodes = coverage_count(item) or max(1, int(item.get("file_count") or 0))
    return 0 if size <= int(2 * 1024 ** 3) * episodes else 1


def candidate_rank_size_tier(item: dict, is_movie: bool | None = None) -> int:
    """排序用体积档：0=已知正常，1=已知偏大，2=体积未知。

    体积未知不能压过已知正常/已知偏大的片子，否则会出现
    “4K 未标大小排第一、快搜 1080 反而最后”的倒挂。
    """
    if int(item.get("size_bytes") or 0) <= 0:
        return 2
    return candidate_size_tier(item, is_movie)


def is_dual_quality(text: str) -> bool:
    """标题同时包含 4K/2160p 与 1080/720 等双版本标记时，整包往往存有两套视频。"""
    value = (text or "").lower()
    has_4k = "2160" in value or bool(re.search(r"(?<![0-9a-z])(?:4k|uhd)(?![0-9a-z])", value))
    has_hd = bool(re.search(r"(?<![0-9])(?:1080[pi]?|720p)(?![0-9])", value))
    return (has_4k and has_hd) or ("双版本" in value and has_4k)


def is_higher_unselected_quality(quality: str | None, qualities: list[str] | None,
                                 raw_title: str = "") -> bool:
    """判断片源是否高于勾选档位（如只选 1080p 时的 4K/Remux/双版本包）。

    1.0.52 起只保留作判断/兼容用途，不再用于过滤候选——清晰度只是偏好，排前面而已。
    """
    wanted = [q for q in (qualities or []) if q in QUALITY_RANK] or ["1080p"]
    best_wanted_rank = min(QUALITY_RANK[q] for q in wanted)
    if raw_title and is_dual_quality(raw_title) and best_wanted_rank > QUALITY_RANK["2160p"]:
        return True
    if not quality or quality in wanted:
        return False
    rank = QUALITY_RANK.get(quality)
    return rank is not None and rank < best_wanted_rank


def preferred_quality_rank(item: dict, qualities: list[str] | None) -> tuple[int, int]:
    """清晰度只是偏好（1.0.52）：勾选命中第 0 档（按勾选顺序）、无标常规片源第 1 档、其他清晰度第 2 档（按距离）。

    以前「未勾选的高码率/4K」被放到第 3 档甚至直接过滤掉，只有 4K 片源时一直等不到结果；
    现在任何清晰度都能被选中，只是排在勾选的后面。
    """
    wanted = [q for q in (qualities or []) if q in QUALITY_RANK]
    q = str(item.get("quality") or "")
    if not wanted:
        return 0, QUALITY_RANK.get(q, 9)
    if q in wanted:
        return 0, wanted.index(q)
    if not q:
        return 1, 0
    return 2, quality_distance(item, wanted)


def candidate_sort_key(item: dict, is_movie: bool | None = None,
                       preferred_qualities: list[str] | None = None,
                       preferred_drive: str = "") -> tuple:
    drive_penalty = 0 if (not preferred_drive or item.get("pan_type") == preferred_drive) else 1
    if preferred_qualities is not None:
        q_tier, q_order = preferred_quality_rank(item, preferred_qualities)
        dual_penalty = 1 if is_dual_quality(str(item.get("raw_title") or "")) else 0
        # 1.0.52：勾选的清晰度只作偏好排序——先勾选档/勾选顺序，再正常体积档，其余清晰度按距离排后面，
        # 不再把未勾选的高码率直接丢掉或判死；设了首选接收盘时同档优先排首选网盘。
        return (drive_penalty, q_tier, candidate_rank_size_tier(item, is_movie), q_order, dual_penalty,
                source_priority(item), -coverage_end(item), -coverage_count(item),
                -int(item.get("file_count") or 0), -(item.get("size_bytes") or 0))
    quality = QUALITY_RANK.get(item.get("quality") or "", 9)
    # 先保证体积正常，再看清晰度/来源/覆盖：4K 单集 2GB 会让位给 1080p 单集 1GB；
    # 只有全是超大盘时才回退到超大盘。
    return (drive_penalty, candidate_rank_size_tier(item, is_movie), quality, source_priority(item),
            -coverage_end(item), -coverage_count(item), -int(item.get("file_count") or 0),
            -(item.get("size_bytes") or 0))


def quality_distance(item: dict, qualities: list[str]) -> int:
    """片源清晰度和订阅设置的距离，用来在没命中时挑最接近的一条（1.0.52：上下都能回退，只比远近）。"""
    raw = str(item.get("quality") or "")
    if not raw:
        return 0
    rank = QUALITY_RANK.get(raw, 9)
    wanted = [QUALITY_RANK.get(q, 9) for q in (qualities or [])] or [QUALITY_RANK["1080p"]]
    return min(abs(rank - target) for target in wanted)


def pansou_source(raw: str) -> tuple[str, str]:
    """把 Pansou 的 plugin:xxx 标记变成可存储、可展示的来源。"""
    value = str(raw or "").strip()
    if not value:
        return "pansou", "Pansou"
    channel = value.split(":")[-1] if value.startswith("plugin:") else value
    return f"pansou:{channel}", f"Pansou · {channel}"


def public_source_label(source: str | None, label: str | None) -> str:
    """用户侧不展示内置快搜标记；其内部排序优先级保持不变。"""
    raw = str(label or "").strip()
    if str(source or "") == SOURCE_KUAISOU or raw == "快搜":
        return ""
    return raw
DEFAULT_CONFIG = {
    "source_drives": list(DRIVES),
    "target_drive": "quark",
    "qualities": ["1080p"],
    "first_drive": "",
    "search_services": [],
    "internal_search_services": [],
    "kuaisou_enabled": True,
    "kuaisou_base_url": "https://kuaisou.us.ci",
    "kuaisou_timeout": 20,
    "kuaisou_cache_seconds": 600,
    "kuaisou_max_items": 3,
    "save_root": "/快影自动追剧",
    "interval_minutes": 60,
    # 1.0.48：自动巡检的节流设置（都默认开启，可在 设置 → 自动追剧 关闭或调整）
    # 夜间免打扰：这段时间内不自动巡检（凌晨基本没有剧集更新）
    "quiet_hours_enabled": True,
    "quiet_hours_start": 0,
    "quiet_hours_end": 7,
    # 随机分钟：每个用户在 0-59 里固定抽一个分钟，巡检落在 :MM 而不是整点，
    # 避免所有 NAS 同一分钟一起搜索/爬取。random_minute=-1 表示还没抽，首次用到时自动生成。
    "random_minute_enabled": True,
    "random_minute": -1,
    "request_timeout": 25,
    "verify_links": True,
    "verify_sample": 40,
    "download_root": "downloads",
    "download_threads": 4,
    "cleanup_after_download": False,
    "subscription_save_mode": "cloud",
    "auto_clean_partials": True,
    "partial_min_age_hours": 24,
    "ai_base_url": "",
    "ai_api_key": "",
    "ai_model": "",
    "ai_clean_enabled": False,
    "ai_min_candidates": 3,
    "ai_timeout": 30,
    # 1.0.66：默认不同步同名剧——追剧只采用能确认属于所选豆瓣条目的片源，
    # 同名但不同作品（短剧/旧版/动画等）不下载；开启后恢复按片名包容匹配。
    "same_name_sync": False,
}
PAN_HOSTS = {
    "pan.quark.cn": "quark", "drive.quark.cn": "quark",
    "pan.baidu.com": "baidu", "yun.baidu.com": "baidu",
    "guangyapan.com": "guangya", "www.guangyapan.com": "guangya",
    "aliyundrive.com": "aliyun", "alipan.com": "aliyun",
    "115.com": "115", "cloud.189.cn": "tianyi", "caiyun.139.com": "mobile",
    "123pan.com": "123", "pan.xunlei.com": "xunlei", "drive.uc.cn": "uc",
}
BAD_WORDS = ("预告", "花絮", "样片", "特辑", "解说", "原声带", "片头曲", "片尾曲", "主题曲", "插曲", "纯享版",
             # 1.0.43：非影视正片包（电子书/有声书/广播剧）绝不能当片源转存。
             # 只收无歧义词，别把《小说家》《漫画威龙》这类正经片名一起挡掉。
             "有声书", "有声剧", "广播剧", "评书", "电子书", "epub", "mobi", "azw3")
_EXTRA_OP_ED_RE = re.compile(r"(?<![无去跳过含带])(?:片头|片尾)")
_EXTRA_FILE_RE = re.compile(
    r"(?:预告|花絮|样片|特辑|彩蛋|片头曲|片尾曲|主题曲|插曲|原声带|纯享|先导|加更|超前|"
    r"(?<![无去跳过含带])(?:片头|片尾)|"
    r"(?<![A-Za-z0-9])(?:op|ed|ost|pv|cm|mv|ncop|nced)(?![A-Za-z0-9]))",
    re.I,
)


def is_extra_title(text: str) -> bool:
    """识别纯片头片尾、预告、花絮、OST 等非正片分享标题（保留『无片头片尾/去片头』正片）。"""
    low = str(text or "").lower()
    if any(word in low for word in BAD_WORDS):
        return True
    if _EXTRA_OP_ED_RE.search(low) and not coverage_of(text):
        return True
    return False


def is_extra_media_file(name: str) -> bool:
    """识别分享目录内混入的片头、片尾、预告、花絮等非正片单文件。"""
    stem = Path(str(name or "")).stem
    if not stem:
        return False
    if _EXTRA_FILE_RE.search(stem):
        # 标题写「S01E01 无片头版」是正片；纯「片头.mp4」「第1季片尾.mkv」「OP.mp4」才是花絮附件。
        ep = maintenance._episode(name)
        negated = re.sub(r"无片头片尾|去片头片尾|无片尾|无片头", "", stem)
        if not ep or re.search(r"(?<![无去跳过含带])(?:片头|片尾)|预告|花絮|特辑|片头曲|片尾曲|主题曲|插曲|"
                               r"纯享|先导|加更|超前|彩蛋", negated):
            return True
    return False
# 搜索框里常混进类型词和清晰度（「逆徒 漫剧」「某某 短剧 4K」），整串去做标题匹配必然 0 条。
TITLE_HINTS = ("漫剧", "短剧", "微短剧", "国漫", "日漫", "动漫", "动画片", "动画", "电视剧",
               "连续剧", "电影", "综艺", "纪录片", "剧场版", "合集", "全集", "完结", "未删减",
               "高清", "超清", "蓝光", "4k", "2160p", "1080p", "720p", "在线观看", "免费")
DOUBAN_SEARCH_API = "https://m.douban.com/rexxar/api/v2/search/subjects"
# AI 操控会秒级连发：片名过长要快速拒绝；单次搜索允许慢，但响应由 web 层限时，
# 超时先回「后台查询中」，搜索线程继续跑，不截断真实搜索。
MAX_TITLE_LENGTH = 60
MAX_SEARCH_TIMEOUT = 25
SEARCH_BUDGET = 60
_DOUBAN_CACHE: dict[str, tuple[float, list[dict]]] = {}
_DOUBAN_LOCK = threading.Lock()


def validate_title(title: str) -> str:
    """片名校验：AI 传超长串时不进搜索，直接快速失败。"""
    value = str(title or "").strip()
    if not value:
        raise ValueError("请输入剧名或影片名")
    if len(value) > MAX_TITLE_LENGTH:
        raise ValueError(f"片名太长（{len(value)} 字），请只传片名，最多 {MAX_TITLE_LENGTH} 字")
    return value


LOG_ROTATE_BYTES = 5 * 1024 * 1024
_LOG_CHECK_TS = [0.0]


def maybe_rotate_log(path: "Path | None" = None) -> None:
    """日志文件超过 5MB 时就地保留最后 256KB（1.0.50）。

    服务日志（网页每次轮询一行 + 搜索源日志）只追加不轮转，NAS 上长期不重启会把系统盘写满。
    原地打开 'wb' 不会换 inode，其它进程以 O_APPEND 打开的句柄仍能继续写。
    """
    now = time.monotonic()
    if now - _LOG_CHECK_TS[0] < 60:
        return
    _LOG_CHECK_TS[0] = now
    target = Path(path) if path else (HOME_DIR / "kuaiying.log")
    try:
        size = target.stat().st_size
        if size <= LOG_ROTATE_BYTES:
            return
        with open(target, "rb") as reader:
            reader.seek(max(0, size - 256 * 1024))
            tail = reader.read()
        with open(target, "wb") as writer:
            writer.write(tail)
    except OSError:
        pass


def log(message: str) -> None:
    print(time.strftime("[%Y-%m-%d %H:%M:%S] ") + str(message), flush=True)
    maybe_rotate_log()


def humanize_drive_error(text: str) -> str:
    """把网盘接口的原始 JSON 翻成人话，前端不再直接甩 600 字符的英文报错。"""
    raw = str(text or "")
    low = raw.lower()
    if "23008" in raw or "同名冲突" in raw or "doloading" in low:
        return "网盘提示同名目录冲突（目录刚创建、尚未同步完成），请稍后重试"
    # 只在确认为真实存储空间不足时提示容量不足；严禁把接口正常字段 use_capacity / free_space / quota 误判为满盘！
    if ("空间不足" in raw or "容量不足" in raw
            or "capacity limit" in low or "capacity exceed" in low or "exceed capacity" in low
            or "insufficient storage" in low or "not enough space" in low or "no space left" in low
            or "disk full" in low or "storage full" in low or "over quota" in low
            or re.search(r'["\']?errno["\']?\s*[:=]\s*-32\b', low)):
        return "网盘容量不足，请清理空间或换个接收盘后再试"
    if ("41029" in raw or "41030" in raw or "41031" in raw or "45058" in raw
            or "暂停" in raw or "受限" in raw or "save_forbidden" in low or "visit_limit" in low
            or "百度网盘" in raw or "夸克" in raw and "频繁" in raw
            or re.search(r'["\']?errno["\']?\s*[:=]\s*(?:-62|-19|-63|-64|-65|8046|9[1-5]00)\b', low)):
        if "分钟" in raw or "夸克" in raw or "百度网盘" in raw:
            return raw[:220]
        return "网盘服务提示当前操作过于频繁或暂时受限，已自动暂停稍后重试"
    if ("41023" in raw or "41027" in raw or "转存文件数" in raw or "数量超出" in raw
            or "file count limit" in low
            or re.search(r'["\']?errno["\']?\s*[:=]\s*(?:120|130|-33|31075|31174|31175)\b', low)):
        return "单次转存文件数量超出普通账号限制，系统将优先按小批次转存，请稍后重试"
    if "429" in raw or "too many requests" in low:
        return "网盘接口提示请求过于频繁（HTTP 429），已自动限流，请稍后再试"
    if re.search(r'["\']?errno["\']?\s*[:=]\s*(?:105|115|117|-7|-8|-9|-12|-70)\b', low):
        return "分享链接已失效或提取码不正确"
    if re.search(r'["\']?errno["\']?\s*[:=]\s*132\b', low):
        return "百度网盘删除操作需要设备安全核验（errno=132），建议在常用浏览器完成验证或重新授权后再试"
    if "401" in raw or "403" in raw or "login" in low or "cookie" in low or "auth" in low:
        return "网盘授权失效，请到「网盘授权」重新登录后再试"
    if "timed out" in low or "timeout" in low:
        return "网盘响应超时，请稍后重试"
    if "not found" in low or "404" in raw:
        return "分享链接不存在或已失效"
    status = re.search(r"Client error '(\d{3})([^']*)'", raw)
    if status:
        detail = status.group(2).strip()
        if detail.startswith("for url"):
            detail = ""
        return f"网盘接口拒绝了本次请求（HTTP {status.group(1)}）" + (f"：{detail[:120]}" if detail else "，请稍后重试")
    return raw[:200] or "网盘接口返回未知错误"


def atomic_json(path: Path, value: dict, private: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # 固定 .tmp 名字会让设置页保存、后台巡检、授权回写互相抢同一个文件（1.0.21 实测）。
    temp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600 if private else 0o666)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        # Windows 上另一个线程正好在替换同一个目标时会拒绝访问；重试几次即可。
        for attempt in range(6):
            try:
                os.replace(temp, path)
                break
            except PermissionError:
                if attempt == 5:
                    raise
                time.sleep(0.02 * (attempt + 1))
    finally:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass
    if private:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def remaining_timeout(cfg: dict, timeout: float) -> float:
    """Every network layer consumes the same monotonic search deadline."""
    deadline = cfg.get("_deadline")
    left = float(deadline) - time.monotonic() if deadline is not None else float(timeout)
    if left <= 0:
        raise TimeoutError("搜索总预算已用完")
    return max(0.01, min(float(timeout), left))


def _dedupe_services(items) -> list:
    out = []
    seen = set()
    for item in items if isinstance(items, list) else [items]:
        key = json.dumps(item, sort_keys=True, ensure_ascii=False) if isinstance(item, dict) else str(item).strip().rstrip("/")
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def dedupe_search_services(items) -> list:
    return _dedupe_services(items)


def _parse_search_services(raw: str) -> list:
    value = str(raw or "").strip()
    if not value:
        return []
    if value.startswith("["):
        try:
            parsed = json.loads(value)
            items = parsed if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            items = [item.strip() for item in value.split(",") if item.strip()]
    else:
        items = [item.strip() for item in value.split(",") if item.strip()]
    return _dedupe_services(items)


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    user: dict = {}
    if CONFIG_FILE.exists():
        try:
            loaded = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                user = loaded
                cfg.update(user)
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"config.json 无法读取：{exc}") from exc
    cfg["search_services"] = _dedupe_services(cfg.get("search_services") or [])
    services_env = os.environ.get("KUAIYING_SEARCH_SERVICES")
    if services_env is not None:
        cfg["search_services"] = _parse_search_services(services_env)
    internal_env = os.environ.get("KUAIYING_INTERNAL_SEARCH_SERVICES")
    if internal_env is not None:
        cfg["internal_search_services"] = _parse_search_services(internal_env)
    # 搜索服务允许为空：完整搜索仍会聚合内置快搜。只有快搜关闭且没有 Pansou 时才报错。
    # 生命周期脚本注入的这些环境变量只作为「出厂默认值」：
    # 配置文件里仍是内置默认值（用户没改过）时才用 env 兜底；用户保存过自己的值就以配置为准。
    # 1.0.21 无条件覆盖，导致设置页改下载目录写了盘却不生效。
    root_env = os.environ.get("KUAIYING_DOWNLOAD_ROOT")
    if root_env and str(user.get("download_root") or DEFAULT_CONFIG["download_root"]).strip() in (
            "", DEFAULT_CONFIG["download_root"]):
        cfg["download_root"] = root_env.strip()
    mode_env = os.environ.get("KUAIYING_SUBSCRIPTION_SAVE_MODE")
    if mode_env and str(user.get("subscription_save_mode") or DEFAULT_CONFIG["subscription_save_mode"]).strip().lower() in (
            "", DEFAULT_CONFIG["subscription_save_mode"]):
        cfg["subscription_save_mode"] = mode_env.strip().lower()
    kuaisou_env = os.environ.get("KUAIYING_KUAISOU_ENABLED")
    if kuaisou_env is not None and "kuaisou_enabled" not in user:
        cfg["kuaisou_enabled"] = kuaisou_env.strip().lower() in ("1", "true", "yes", "on")
    cfg["source_drives"] = [x for x in cfg.get("source_drives", []) if x in DRIVES] or list(DRIVES)
    if cfg.get("target_drive") not in DRIVES:
        cfg["target_drive"] = "quark"
    qualities = cfg.get("qualities") or ["1080p"]
    cfg["qualities"] = [q for q in qualities if q in QUALITY_RANK] or ["1080p"]
    cfg["interval_minutes"] = max(MIN_INTERVAL_MINUTES, int(cfg.get("interval_minutes") or 60))
    cfg["quiet_hours_enabled"] = bool(cfg.get("quiet_hours_enabled", True))
    cfg["quiet_hours_start"] = _hour_or(cfg.get("quiet_hours_start"), 0)
    cfg["quiet_hours_end"] = _hour_or(cfg.get("quiet_hours_end"), 7)
    cfg["random_minute_enabled"] = bool(cfg.get("random_minute_enabled", True))
    cfg["random_minute"] = _minute_or_auto(cfg.get("random_minute"))
    try:
        threads = int(cfg.get("download_threads") or 4)
    except (TypeError, ValueError):
        threads = 4
    # 每个文件强制 4–6 段（smartdl 口径），老配置里的 1/8 也在保存时收敛到区间内。
    cfg["download_threads"] = max(4, min(6, threads))
    cfg["partial_min_age_hours"] = max(1, int(cfg.get("partial_min_age_hours") or 24))
    cfg["ai_min_candidates"] = max(1, int(cfg.get("ai_min_candidates") or 3))
    cfg["ai_timeout"] = max(10, int(cfg.get("ai_timeout") or 30))
    cfg["kuaisou_enabled"] = bool(cfg.get("kuaisou_enabled", True))
    cfg["kuaisou_base_url"] = str(cfg.get("kuaisou_base_url") or "https://kuaisou.us.ci").rstrip("/")
    cfg["kuaisou_timeout"] = max(8, int(cfg.get("kuaisou_timeout") or 20))
    cfg["kuaisou_cache_seconds"] = max(30, int(cfg.get("kuaisou_cache_seconds") or 600))
    cfg["kuaisou_max_items"] = max(1, min(8, int(cfg.get("kuaisou_max_items") or 3)))
    cfg["same_name_sync"] = bool(cfg.get("same_name_sync", False))
    if cfg.get("subscription_save_mode") not in ("cloud", "local"):
        cfg["subscription_save_mode"] = "cloud"
    return cfg


def save_config(cfg: dict) -> None:
    # 内置搜索服务由应用生命周期注入，不写进用户配置。
    clean = {k: cfg[k] for k in DEFAULT_CONFIG if k in cfg and k != "internal_search_services"}
    # 写回前把分片数收敛到 4–6：老配置里的 1/8 只在内存里改过，文件里还是旧值，用户会以为没生效。
    try:
        clean["download_threads"] = max(4, min(6, int(clean.get("download_threads") or 4)))
    except (TypeError, ValueError):
        clean["download_threads"] = 4
    with CONFIG_LOCK:
        existing = {}
        if CONFIG_FILE.exists():
            existing = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        existing = {k: v for k, v in existing.items() if k in DEFAULT_CONFIG and k != "internal_search_services"}
        existing.update(clean)
        existing.pop("internal_search_services", None)
        atomic_json(CONFIG_FILE, existing, private=True)


# ---------------------------------------------------------------------------
# 自动巡检节流（1.0.48）：夜间免打扰 + 每用户随机分钟
# ---------------------------------------------------------------------------

def _hour_or(value, default: int) -> int:
    try:
        hour = int(value)
    except (TypeError, ValueError):
        return int(default)
    return hour if 0 <= hour <= 23 else int(default)


def _minute_or_auto(value) -> int:
    """0–59 是用户固定下来的分钟；其它（含 -1、空、越界）一律当「还没抽」。"""
    if value in (None, "", -1, "-1"):
        return -1
    try:
        minute = int(value)
    except (TypeError, ValueError):
        return -1
    return minute if 0 <= minute <= 59 else -1


def in_quiet_hours(moment: datetime, cfg: dict) -> bool:
    """moment 是否落在「夜间不自动巡检」时段（[start, end)，跨零点也支持）。"""
    if not cfg.get("quiet_hours_enabled", True):
        return False
    start = _hour_or(cfg.get("quiet_hours_start"), 0)
    end = _hour_or(cfg.get("quiet_hours_end"), 7)
    if start == end:
        return False
    hour = int(moment.hour)
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


def patrol_minute(cfg: dict, persist: bool = True) -> int:
    """每个用户固定一个 0–59 的巡检分钟；关闭随机分钟返回 -1。

    第一次用到时随机抽一个并写回 config.json，之后每次都用同一个分钟——
    既让同一台 NAS 的巡检时间稳定可预期，又让不同用户的整点压力被摊到 60 个分钟上。
    """
    if not cfg.get("random_minute_enabled", True):
        return -1
    minute = _minute_or_auto(cfg.get("random_minute"))
    if minute >= 0:
        return minute
    minute = secrets.randbelow(60)
    if persist:
        try:
            fresh = load_config()
            fresh["random_minute"] = minute
            save_config(fresh)
            cfg["random_minute"] = minute
        except Exception as exc:  # 写盘失败也不影响本次调度，下次再抽
            log(f"随机巡检分钟保存失败：{exc}")
    return minute


def next_patrol_at(now: datetime, cfg: dict, minute: int | None = None) -> datetime:
    """下一次自动巡检时刻。

    - 随机分钟开启：以「当天 00:MM」为锚点，每 interval_minutes 一格，取严格大于 now 的第一个格点。
      间隔 60 分钟就是「每小时第 MM 分」，不再整点；间隔 30/20 分钟依然保持原节拍（:MM / :MM+30 …）。
    - 随机分钟关闭：退回旧行为「本轮结束后 interval_minutes 分钟」。
    - 结果落在夜间免打扰时段时，按间隔往后顺延到第一个允许的格点（默认 0–7 点不跑）。
    """
    interval = max(MIN_INTERVAL_MINUTES, int(cfg.get("interval_minutes") or 60))
    if minute is None:
        minute = patrol_minute(cfg)
    if minute is None or int(minute) < 0:
        nxt = now + timedelta(minutes=interval)
    else:
        offset = int(minute) % 60
        anchor = now.replace(hour=0, minute=offset, second=0, microsecond=0)
        if anchor > now:
            nxt = anchor
        else:
            idx = int((now - anchor).total_seconds() // (interval * 60)) + 1
            nxt = anchor + timedelta(minutes=interval * idx)
    guard = 0
    while in_quiet_hours(nxt, cfg) and guard < 200:
        nxt += timedelta(minutes=interval)
        guard += 1
    return nxt


def describe_patrol(cfg: dict) -> str:
    """一句人话说明自动巡检怎么排：给启动日志和页面提示用。"""
    interval = max(MIN_INTERVAL_MINUTES, int(cfg.get("interval_minutes") or 60))
    if interval % 1440 == 0:
        freq = f"{interval // 1440} 天"
    elif interval % 60 == 0:
        freq = f"{interval // 60} 小时"
    elif interval > 60:
        freq = f"{interval // 60} 小时 {interval % 60} 分钟"
    else:
        freq = f"{interval} 分钟"
    minute = _minute_or_auto(cfg.get("random_minute"))
    if cfg.get("random_minute_enabled", True):
        if minute >= 0 and interval == 60:
            when = f"每小时第 {minute:02d} 分巡检一次"
        elif minute >= 0:
            when = f"每 {freq}巡检一次，锚点 :{minute:02d} 分"
        else:
            when = f"每 {freq}巡检一次，随机分钟待抽取"
    else:
        when = f"每 {freq}巡检一次（不随机分钟）"
    if cfg.get("quiet_hours_enabled", True):
        start = _hour_or(cfg.get("quiet_hours_start"), 0)
        end = _hour_or(cfg.get("quiet_hours_end"), 7)
        if start != end:
            when += f"，{start}–{end} 点不自动巡检"
    return when


_FORBIDDEN_SYSTEM_TREES_POSIX = (
    "/etc", "/private/etc", "/proc", "/sys", "/dev", "/run",
    "/var/run", "/var/lock", "/boot", "/usr", "/bin", "/sbin",
    "/lib", "/lib64", "/root", "/snap",
)
_FORBIDDEN_TEMP_ROOTS_POSIX = ("/tmp", "/var/tmp", "/private/tmp", "/dev/shm")
def _split_colon_paths(raw: str) -> list[str]:
    chunks = str(raw or "").split(":")
    out: list[str] = []
    idx = 0
    while idx < len(chunks):
        cur = chunks[idx].strip()
        if len(cur) == 1 and cur.isalpha() and idx + 1 < len(chunks) and chunks[idx + 1].startswith(("\\", "/")):
            out.append(f"{cur}:{chunks[idx + 1].strip()}")
            idx += 2
        else:
            if cur:
                out.append(cur)
            idx += 1
    return out


_FNOS_VOL_SUBPATH_RE = re.compile(r"^/(vol[1-9]\d*)/[^/\x00]+")


def _safe_resolve(path: Path) -> Path:
    try:
        return Path(os.path.realpath(str(path)))
    except OSError:
        return Path(os.path.abspath(str(path)))


def _is_link_or_junction(path: Path) -> bool:
    try:
        return path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)())
    except OSError:
        return True


def _has_symlink_along(target: Path, stop_at: Path | None = None) -> bool:
    """检查从 stop_at 到 target 的整条路径上是否存在符号链接或目录联接（防软链逃逸）。"""
    cur = Path(os.path.abspath(str(target)))
    stop_abs = Path(os.path.abspath(str(stop_at))) if stop_at is not None else None
    visited = set()
    while True:
        key = str(cur)
        if key in visited:
            break
        visited.add(key)
        if _is_link_or_junction(cur):
            return True
        if stop_abs is not None and cur == stop_abs:
            break
        if cur.parent == cur:
            break
        cur = cur.parent
    return False


def _check_user_path_syntax(raw: str) -> str:
    """统一拦截空字节、URL 二次编码绕过（%2e/%2f/%5c）、~ 用户目录展开与 .. 路径穿越。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    if "\x00" in text:
        raise ValueError("路径包含非法空字符")
    if re.search(r"%(?:2e|2f|5c|00)", text, re.I):
        raise ValueError("路径包含不支持的编码序列，请直接填写规范路径")
    decoded = urllib.parse.unquote(text)
    if "\x00" in decoded:
        raise ValueError("路径包含非法空字符")
    if text.startswith("~") or decoded.startswith("~"):
        raise ValueError("不支持使用 ~ 路径缩写，请填写明确的目录绝对路径")
    for candidate in (text, decoded):
        normalized = candidate.replace("\\", "/")
        segs = [s for s in normalized.split("/") if s]
        if ".." in segs or ".." in Path(candidate).parts:
            raise ValueError("路径不能包含 ..，请直接填写目标目录的规范路径")
    return text


def _is_valid_fnos_volume_subpath(path: Path | str) -> bool:
    """飞牛存储空间路径校验：只接受系统实际存在的 /vol<数字>/子目录，拒绝 /volume-fake 或裸卷根。"""
    text = str(path or "").strip()
    m = _FNOS_VOL_SUBPATH_RE.match(text)
    if not m:
        return False
    vol_root = Path("/" + m.group(1))
    try:
        return vol_root.exists() and vol_root.is_dir() and not _is_link_or_junction(vol_root)
    except OSError:
        return False


def _is_forbidden_download_base(resolved: Path, fnos: bool = False) -> bool:
    """拒绝根目录、系统关键目录及宿主机系统临时目录（/tmp、/var/tmp 等）。"""
    if resolved.parent == resolved:
        return True
    try:
        sys_tmp = _safe_resolve(Path(tempfile.gettempdir()))
        if resolved == sys_tmp:
            return True
    except OSError:
        pass
    if os.name == "nt":
        win_sys = [os.environ.get("SystemRoot") or r"C:\Windows",
                   os.environ.get("ProgramFiles") or r"C:\Program Files",
                   os.environ.get("ProgramFiles(x86)") or r"C:\Program Files (x86)"]
        for item in win_sys:
            if item:
                try:
                    if resolved.is_relative_to(_safe_resolve(Path(item))):
                        return True
                except (OSError, ValueError):
                    continue
        return False
    for prefix in _FORBIDDEN_SYSTEM_TREES_POSIX:
        p = Path(prefix)
        if resolved == p or resolved.is_relative_to(p):
            return True
        rp = _safe_resolve(p)
        if resolved == rp or resolved.is_relative_to(rp):
            return True
    for tmp_root in _FORBIDDEN_TEMP_ROOTS_POSIX:
        tp = Path(tmp_root)
        rtp = _safe_resolve(tp)
        if resolved == tp or resolved == rtp:
            return True
        if fnos and (resolved.is_relative_to(tp) or resolved.is_relative_to(rtp)):
            return True
    return False


def allowed_download_bases() -> list[Path]:
    """仅允许应用自有目录与用户明确授权的目录作为下载根与目录浏览白名单。

    严格遵循飞牛平台权限边界：
    1. 绝不包含 /tmp、/var/tmp、tempfile.gettempdir()、用户主目录或当前工作目录；
    2. 仅包含应用自有目录（HOME_DIR、DATA_DIR、TRIM_PKGVAR、TRIM_DATA_SHARE_PATHS）
       及用户明确授权目录（TRIM_DATA_ACCESSIBLE_PATHS、显式授权清单）。
    """
    fnos = fnos_authorization_hint()["fnos"]
    raw_bases: list[Path] = [HOME_DIR, DATA_DIR, CONFIG_FILE.parent]
    pkg_var = str(os.environ.get("TRIM_PKGVAR") or "").strip()
    if pkg_var and Path(pkg_var).is_absolute():
        raw_bases.append(Path(pkg_var))
    if Path("/.dockerenv").exists() and Path("/downloads").is_dir() and not _is_link_or_junction(Path("/downloads")):
        raw_bases.append(Path("/downloads"))
    for name in ("TRIM_DATA_SHARE_PATHS", "TRIM_DATA_ACCESSIBLE_PATHS"):
        for val in _split_colon_paths(os.environ.get(name) or ""):
            if val and Path(val).is_absolute():
                raw_bases.append(Path(val))
    for item in str(os.environ.get("KUAIYING_ALLOWED_DOWNLOAD_BASES") or "").split(os.pathsep):
        val = item.strip()
        if val and Path(val).is_absolute():
            raw_bases.append(Path(val))
    for item in _user_allowed_bases(fnos=fnos):
        raw_bases.append(item)

    out: list[Path] = []
    seen: set[str] = set()
    for base in raw_bases:
        try:
            _check_user_path_syntax(str(base))
            if _is_link_or_junction(base):
                continue
            resolved = _safe_resolve(base)
            if _is_forbidden_download_base(resolved, fnos=fnos):
                continue
            key = str(resolved)
            if key not in seen:
                seen.add(key)
                out.append(resolved)
        except (OSError, ValueError):
            continue
    return out


def is_path_allowed(path: Path | str, bases: list[Path] | None = None) -> bool:
    try:
        assert_path_allowed(path, bases=bases)
        return True
    except (PermissionError, ValueError, OSError):
        return False


def assert_path_allowed(path: Path | str, bases: list[Path] | None = None) -> Path:
    """统一校验目录浏览、新建目录与下载写入目标路径，越界或含软链一律抛 PermissionError。"""
    raw = str(path or "").strip()
    try:
        clean = _check_user_path_syntax(raw)
    except ValueError as exc:
        raise PermissionError(str(exc))
    if not clean:
        raise PermissionError("路径不能为空")
    candidate = Path(clean)
    if not candidate.is_absolute():
        raise PermissionError("只允许访问应用目录或已授权目录下的绝对路径")
    fnos = fnos_authorization_hint()["fnos"]
    resolved = _safe_resolve(candidate)
    if _is_forbidden_download_base(resolved, fnos=fnos):
        raise PermissionError("不允许访问系统目录或临时目录")
    allowed = bases if bases is not None else allowed_download_bases()
    for base in allowed:
        try:
            if not resolved.is_relative_to(base):
                continue
            if _has_symlink_along(candidate, stop_at=base):
                raise PermissionError("不允许通过符号链接访问目录")
            return resolved
        except ValueError:
            continue
    raise PermissionError("只能访问应用自有目录或用户已明确授权的文件夹")


def validate_download_root(value: str) -> str:
    """校验下载目录配置：拒绝相对穿越、编码绕过、符号链接、系统临时目录及未授权路径。"""
    raw = _check_user_path_syntax(value)
    if not raw:
        return ""
    path = Path(raw)
    if not path.is_absolute():
        parts = [p for p in path.parts if p not in ("", ".")]
        if len(parts) != 1 or parts[0] in (".", ".."):
            raise ValueError("相对路径只能填单个目录名，例如 downloads；保存到存储卷请填已授权的绝对路径")
        candidate = HOME_DIR / parts[0]
    else:
        candidate = path
        if fnos_authorization_hint()["fnos"]:
            # 飞牛环境下：若不在应用数据/共享目录内，存储卷路径必须位于真实存在的 /vol<N>/... 下
            app_prefixes = [ _safe_resolve(HOME_DIR), _safe_resolve(DATA_DIR) ]
            pkg_var = str(os.environ.get("TRIM_PKGVAR") or "").strip()
            if pkg_var and Path(pkg_var).is_absolute():
                app_prefixes.append(_safe_resolve(Path(pkg_var)))
            resolved_cand = _safe_resolve(candidate)
            in_app_dir = any(resolved_cand.is_relative_to(ap) for ap in app_prefixes)
            if not in_app_dir and str(candidate).startswith("/vol") and not _is_valid_fnos_volume_subpath(candidate):
                raise ValueError(f"存储卷路径不合法或对应存储卷不存在：{raw}")
    try:
        assert_path_allowed(candidate)
        return raw
    except PermissionError as exc:
        if "符号链接" in str(exc):
            raise ValueError(f"下载目录不允许包含符号链接：{raw}")
    hint = fnos_authorization_hint()
    if hint["fnos"]:
        raise ValueError(f"下载目录不在本应用可访问的范围内：{raw}。"
                         f"请先在飞牛「应用中心 → 快影自动追剧 → 应用设置 → 授权目录」里添加该文件夹，"
                         f"或在设置页复制「授权命令」到 SSH 执行后再填这个路径")
    raise ValueError(f"下载目录必须位于应用自有目录或已授权的目录内，不能使用 {raw}")


def resolve_download_root_dir(value: str | None = None, cfg: dict | None = None,
                              create: bool = True) -> Path:
    """所有下载入口统一的目录解析与建目录栅栏（建目录前后双重核验，防软链并发替换）。"""
    eff_cfg = cfg if cfg is not None else load_config()
    raw = str(value or "").strip()
    if not raw:
        raw = str(eff_cfg.get("download_root") or DEFAULT_CONFIG["download_root"]).strip()
    checked = validate_download_root(raw) or DEFAULT_CONFIG["download_root"]
    candidate = Path(checked)
    if not candidate.is_absolute():
        candidate = HOME_DIR / candidate
    resolved = assert_path_allowed(candidate)
    if create:
        candidate.mkdir(parents=True, exist_ok=True)
        resolved = assert_path_allowed(candidate)
    return resolved


def download_root_path(cfg: dict | None = None) -> Path:
    return resolve_download_root_dir(None, cfg=cfg, create=True)


def user_allowed_bases_file() -> Path:
    """用户通过「授权命令」登记的自定义下载目录清单（纯文本，一行一个绝对路径）。"""
    return DATA_DIR / "allowed-download-bases.txt"


def _user_allowed_bases(fnos: bool | None = None) -> list[Path]:
    is_fnos = fnos_authorization_hint()["fnos"] if fnos is None else fnos
    try:
        text = user_allowed_bases_file().read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return []
    out = []
    for line in text.splitlines():
        item = line.strip()
        if not item or item.startswith("#"):
            continue
        try:
            clean = _check_user_path_syntax(item)
        except ValueError:
            continue
        p = Path(clean)
        if not p.is_absolute() or clean == "/" or _is_link_or_junction(p):
            continue
        if is_fnos and not _is_valid_fnos_volume_subpath(clean):
            continue
        resolved = _safe_resolve(p)
        if _is_forbidden_download_base(resolved, fnos=is_fnos):
            continue
        out.append(p)
    return out


def fnos_authorization_hint() -> dict:
    """当前是不是飞牛 fnOS 应用环境（由平台注入 TRIM_* 变量可判断），以及是否已有目录授权。"""
    fnos = any(str(os.environ.get(k) or "").strip() for k in ("TRIM_SYS_VERSION", "TRIM_APPNAME", "TRIM_PKGVAR"))
    accessible = _split_colon_paths(os.environ.get("TRIM_DATA_ACCESSIBLE_PATHS") or "")
    shares = _split_colon_paths(os.environ.get("TRIM_DATA_SHARE_PATHS") or "")
    return {"fnos": fnos, "accessible_paths": accessible, "share_paths": shares}


def suggested_permission_command(path: str | None = None, uid: int | None = None,
                                 gid: int | None = None) -> str:
    """给用户复制到 SSH 里执行的一段授权代码：建目录、把属主改成本应用运行账号、给读写权限。"""
    candidate = str(path or "").strip()
    if not candidate or candidate in ("/", "/tmp", "/var/tmp", "/root", "/etc") or candidate.startswith(("/tmp/", "/etc/", "/root/")):
        candidate = "/vol1/你的目录/快影下载"
    real_uid = uid if uid is not None else getattr(os, "getuid", lambda: 1000)()
    real_gid = gid if gid is not None else getattr(os, "getgid", lambda: 1000)()
    safe_target = "'" + candidate.replace("'", "'\\''") + "'"
    allow_file = str(user_allowed_bases_file())
    safe_file = "'" + allow_file.replace("'", "'\\''") + "'"
    return "\n".join([
        "# 把下面第一行 TARGET 改成你想要的目录（目录不存在会自动创建；重复执行没影响）",
        f"TARGET={safe_target}",
        f"sudo mkdir -p \"$TARGET\"",
        f"sudo chown -R {real_uid}:{real_gid} \"$TARGET\"",
        f"sudo chmod -R u+rwX,g+rwX \"$TARGET\"",
        f"sudo mkdir -p \"$(dirname {safe_file})\"",
        f"grep -qxF \"$TARGET\" {safe_file} 2>/dev/null || echo \"$TARGET\" | sudo tee -a {safe_file} >/dev/null",
        'echo "已授权：$TARGET（回到快影设置页，点「检测当前可用目录」即可看到它，选中后保存）"',
    ])


def probe_writable(path: Path) -> dict:
    """本进程对目录是否真的写得进去（能读、能列、能建文件）；拒绝符号链接，写不进去时区分原因。"""
    result = {"exists": False, "is_dir": False, "readable": False, "writable": False, "error": ""}
    try:
        if _is_link_or_junction(path):
            result["error"] = "不允许使用符号链接作为目录"
            return result
        result["exists"] = path.exists()
        result["is_dir"] = path.is_dir()
        result["readable"] = os.access(path, os.R_OK) if result["exists"] else False
        if not result["is_dir"]:
            result["error"] = "目录不存在"
            return result
        probe = path / f".kuaiying-write-test-{os.getpid()}-{secrets.token_hex(4)}"
        with open(probe, "wb") as fh:
            fh.write(b"ok")
        probe.unlink(missing_ok=True)
        result["writable"] = True
    except PermissionError as exc:
        result["error"] = f"没有写入权限：{exc}"
    except OSError as exc:
        result["error"] = str(exc)
    return result


def safe_job_download_root(value: str | None, cfg: dict | None = None) -> Path:
    """任务运行期下载目录复验：越界或失效时回退到已校验的默认下载目录。"""
    raw = str(value or "").strip()
    if raw:
        try:
            return resolve_download_root_dir(raw, cfg=cfg, create=True)
        except (ValueError, PermissionError) as exc:
            log(f"任务下载目录不可用（{exc}），改用默认目录")
    return download_root_path(cfg)


def safe_filename(value: str, fallback: str = "未命名") -> str:
    value = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", str(value or "")).strip(" .")
    # 1.0.66：先摘出扩展名，只在主文件名里把 ".." 换成 "·"。
    # 否则 "01.4K.SDR.60fps..mkv" 会被换成 "01.4K.SDR.60fps·mkv"，Path.suffix 变成
    # ".60fps·mkv"：落盘的视频不在 MEDIA_EXTS 里，本地扫描数不到、播放器也认不出扩展名。
    raw_suffix = Path(value).suffix
    suffix = raw_suffix if len(raw_suffix) <= 16 else ""
    stem = value[:-len(raw_suffix)] if raw_suffix else value
    stem = stem.replace("..", "·").strip(" .")
    value = (stem or fallback) + suffix
    if len(value) > 120:
        value = value[:120 - len(suffix)].rstrip(" .") + suffix
    if len(value.encode("utf-8")) > 240:
        stem = value[:-len(suffix)] if suffix else value
        value = stem.encode("utf-8")[:240 - len(suffix.encode("utf-8"))].decode("utf-8", "ignore") + suffix
    if re.fullmatch(r"(?i)(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?", value):
        value = "_" + value
    return value


def _service_url(service) -> str:
    if isinstance(service, dict):
        return str(service.get("url") or "").strip()
    return str(service or "").strip()


def is_local_search_service(service) -> bool:
    """本机回环地址属于应用自己的 Pansou，不再作为用户配置保存或展示。"""
    url = _service_url(service).lower()
    return url.startswith(("http://127.0.0.1", "https://127.0.0.1",
                           "http://localhost", "https://localhost",
                           "http://[::1]", "https://[::1]"))


def init_config(force: bool = False) -> None:
    persisted_defaults = {k: v for k, v in DEFAULT_CONFIG.items() if k != "internal_search_services"}
    if CONFIG_FILE.exists() and not force:
        try:
            cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            cfg = {}
        if not isinstance(cfg, dict):
            cfg = {}
        services = list(cfg.get("search_services") or [])
        cleaned = _dedupe_services([item for item in services if not is_local_search_service(item)])
        missing_keys = any(k not in cfg for k in persisted_defaults)
        changed = missing_keys or cleaned != services or "search_services_configured" in cfg
        merged = dict(persisted_defaults)
        kuaisou_env = os.environ.get("KUAIYING_KUAISOU_ENABLED")
        if kuaisou_env is not None and "kuaisou_enabled" not in cfg:
            merged["kuaisou_enabled"] = kuaisou_env.strip().lower() in ("1", "true", "yes", "on")
        merged.update(cfg)
        merged["search_services"] = cleaned
        merged.pop("search_services_configured", None)
        merged.pop("internal_search_services", None)
        if changed:
            save_config(merged)
        return
    save_config(dict(DEFAULT_CONFIG))


def load_auth() -> dict:
    try:
        return json.loads(AUTH_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def remember_first_drive(drive: str) -> None:
    """第一次授权网盘时，把它设为默认接收盘与搜索来源；之后用户可在设置里改。"""
    if drive not in DRIVES:
        return
    with CONFIG_LOCK:
        cfg = load_config()
        if cfg.get("first_drive"):
            return
        cfg["first_drive"] = drive
        cfg["target_drive"] = drive
        cfg["source_drives"] = [drive]
        save_config(cfg)
    log_activity(f"默认接收网盘设为 {DRIVE_NAMES.get(drive, drive)}（第一次授权的网盘）")


def save_drive_cookie(drive: str, cookie: str) -> None:
    if drive not in ("quark", "baidu"):
        raise ValueError("该网盘不使用 Cookie 授权")
    cookie = cookie.strip()
    if "=" not in cookie:
        raise ValueError("Cookie 格式不正确")
    if drive == "baidu" and "BDUSS=" not in cookie:
        raise ValueError("百度 Cookie 至少需要 BDUSS")
    with AUTH_LOCK:
        data = load_auth()
        data[drive] = {"cookie": cookie, "updated_at": int(time.time())}
        atomic_json(AUTH_FILE, data, private=True)
    remember_first_drive(drive)


def clear_drive_auth(drive: str) -> None:
    with AUTH_LOCK:
        data = load_auth()
        data.pop(drive, None)
        atomic_json(AUTH_FILE, data, private=True)


def mark_auth_verified(drive: str, verified: bool) -> None:
    with AUTH_LOCK:
        data = load_auth()
        entry = data.get(drive)
        if isinstance(entry, dict):
            entry["verified"] = bool(verified)
            entry["checked_at"] = int(time.time())
            atomic_json(AUTH_FILE, data, private=True)


def auth_verified_map() -> dict[str, bool | None]:
    data = load_auth()
    out: dict[str, bool | None] = {}
    for drive, entry in data.items():
        if isinstance(entry, dict):
            out[drive] = entry.get("verified")
    return out


def auth_env() -> dict:
    env = os.environ.copy()
    auth = load_auth()
    env["KUAIYING_DATA_DIR"] = str(DATA_DIR)
    env["KUAIYING_AUTH_FILE"] = str(AUTH_FILE)
    env["KUAIYING_CONFIG_FILE"] = str(CONFIG_FILE)
    if (auth.get("quark") or {}).get("cookie"):
        env["QUARK_COOKIE"] = auth["quark"]["cookie"]
    if (auth.get("baidu") or {}).get("cookie"):
        env["BAIDU_COOKIE"] = auth["baidu"]["cookie"]
    env["GUANGYAPAN_DRIVE_STATE_ROOT"] = str(DATA_DIR / "auth" / "guangya-state")
    return env


class AutoCloseConnection(sqlite3.Connection):
    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


_SCHEMA_SQL = """
    CREATE TABLE IF NOT EXISTS subscriptions (
      id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL UNIQUE,
      enabled INTEGER NOT NULL DEFAULT 1, qualities_json TEXT,
      target_drive TEXT, last_run_at TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
      douban_id TEXT NOT NULL DEFAULT '', cover TEXT NOT NULL DEFAULT '', meta TEXT NOT NULL DEFAULT '',
      episode_total INTEGER NOT NULL DEFAULT 0, media_type TEXT NOT NULL DEFAULT '',
      total_checked_at TEXT NOT NULL DEFAULT '', completed_at TEXT NOT NULL DEFAULT ''
    );
    CREATE TABLE IF NOT EXISTS subscription_files (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      subscription_id INTEGER NOT NULL,
      location TEXT NOT NULL,
      drive TEXT NOT NULL DEFAULT '',
      path TEXT NOT NULL,
      name TEXT NOT NULL,
      season INTEGER NOT NULL DEFAULT 1,
      episode INTEGER NOT NULL DEFAULT 0,
      quality TEXT NOT NULL DEFAULT '',
      size_bytes INTEGER NOT NULL DEFAULT 0,
      seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
      UNIQUE(subscription_id,location,path),
      FOREIGN KEY(subscription_id) REFERENCES subscriptions(id) ON DELETE CASCADE
    );
    CREATE TABLE IF NOT EXISTS resources (
      id INTEGER PRIMARY KEY AUTOINCREMENT, subscription_id INTEGER NOT NULL,
      signature TEXT NOT NULL, pan_type TEXT NOT NULL, share_url TEXT NOT NULL,
      passcode TEXT NOT NULL DEFAULT '', raw_title TEXT NOT NULL DEFAULT '', quality TEXT,
      coverage_json TEXT NOT NULL DEFAULT '[]', availability TEXT NOT NULL DEFAULT 'active',
      source TEXT NOT NULL DEFAULT '', source_label TEXT NOT NULL DEFAULT '', file_count INTEGER NOT NULL DEFAULT 0,
      last_checked_at TEXT, transferred_at TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
      UNIQUE(subscription_id,signature),
      FOREIGN KEY(subscription_id) REFERENCES subscriptions(id) ON DELETE CASCADE
    );
    CREATE TABLE IF NOT EXISTS own_shares (
      id INTEGER PRIMARY KEY AUTOINCREMENT, resource_id INTEGER NOT NULL UNIQUE,
      drive TEXT NOT NULL, share_url TEXT NOT NULL, passcode TEXT NOT NULL DEFAULT '',
      folder TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
      FOREIGN KEY(resource_id) REFERENCES resources(id) ON DELETE CASCADE
    );
    CREATE TABLE IF NOT EXISTS activity (
      id INTEGER PRIMARY KEY AUTOINCREMENT, message TEXT NOT NULL,
      created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS transfer_jobs (
      id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, raw_title TEXT NOT NULL DEFAULT '',
      quality TEXT, source_pan TEXT NOT NULL, source_url TEXT NOT NULL, source_passcode TEXT NOT NULL DEFAULT '',
      source_label TEXT NOT NULL DEFAULT '', target_drive TEXT NOT NULL, action TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
      own_url TEXT NOT NULL DEFAULT '', own_passcode TEXT NOT NULL DEFAULT '', remote_folder TEXT NOT NULL DEFAULT '',
      download_root TEXT NOT NULL DEFAULT '', local_path TEXT NOT NULL DEFAULT '',
      cleanup_requested INTEGER NOT NULL DEFAULT 0, cleanup_status TEXT NOT NULL DEFAULT 'not_requested',
      cleanup_due_at REAL NOT NULL DEFAULT 0,
      cancel_requested INTEGER NOT NULL DEFAULT 0, subscription_id INTEGER,
      progress INTEGER NOT NULL DEFAULT 0, downloaded_bytes INTEGER NOT NULL DEFAULT 0,
      total_bytes INTEGER NOT NULL DEFAULT 0, message TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '',
      created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
"""
# 老库升级只做一次性迁移，靠 user_version 记住做过没有；否则每次连库都要写一遍。
_SCHEMA_VERSION = 6
_CORE_TABLES = ("subscriptions", "subscription_files", "resources", "own_shares", "activity", "transfer_jobs")


def _has_table(db: sqlite3.Connection, name: str) -> bool:
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _upgrade_columns(db: sqlite3.Connection) -> bool:
    """老版本缺的列补上；只在真的缺列时写库，正常连接只有几次 PRAGMA 读。

    两个进程（网页 + 后台）可能同时升级同一个旧库，ALTER 撞车会报
    ``duplicate column name`` 并把连接留在未提交状态，后续所有写都拿到
    ``database is locked``。这里逐列容错，撞车当成「已升级」。
    """
    changed = False
    for table, specs in (
        ("subscriptions", (("douban_id", "TEXT NOT NULL DEFAULT ''"), ("cover", "TEXT NOT NULL DEFAULT ''"),
                           ("meta", "TEXT NOT NULL DEFAULT ''"),
                           ("episode_total", "INTEGER NOT NULL DEFAULT 0"),
                           ("media_type", "TEXT NOT NULL DEFAULT ''"),
                           ("total_checked_at", "TEXT NOT NULL DEFAULT ''"),
                           ("completed_at", "TEXT NOT NULL DEFAULT ''"))),
        ("resources", (("transferred_at", "TEXT"), ("source", "TEXT NOT NULL DEFAULT ''"),
                        ("source_label", "TEXT NOT NULL DEFAULT ''"),
                        ("file_count", "INTEGER NOT NULL DEFAULT 0"),
                        ("content_version", "TEXT NOT NULL DEFAULT ''"))),
        ("transfer_jobs", (("source_label", "TEXT NOT NULL DEFAULT ''"),
                            ("cancel_requested", "INTEGER NOT NULL DEFAULT 0"),
                            ("subscription_id", "INTEGER"),
                            ("job_uuid", "TEXT NOT NULL DEFAULT ''"),
                            ("task_key", "TEXT"),
                            ("worker_id", "TEXT NOT NULL DEFAULT ''"),
                            ("heartbeat", "REAL NOT NULL DEFAULT 0"),
                            ("attempts", "INTEGER NOT NULL DEFAULT 0"),
                            ("config_json", "TEXT NOT NULL DEFAULT '{}'"),
                            ("sync_pending", "INTEGER NOT NULL DEFAULT 0"),
                            ("cleanup_due_at", "REAL NOT NULL DEFAULT 0"))),
    ):
        columns = {r["name"] for r in db.execute(f"PRAGMA table_info({table})")}
        for name, ddl in specs:
            if name in columns:
                continue
            try:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
                changed = True
            except sqlite3.OperationalError as exc:
                text = str(exc).lower()
                if "duplicate column" not in text:
                    raise
    return changed


_schema_lock = threading.Lock()
_wal_path: str | None = None


def _prepare_schema(db: sqlite3.Connection) -> None:
    global _wal_path
    with _schema_lock:
        # 每个库文件只需要切一次 WAL；换了库（测试/迁移）要重新切。
        if _wal_path != str(DB_FILE):
            try:
                db.execute("PRAGMA journal_mode=WAL")
            except sqlite3.DatabaseError:
                pass
            _wal_path = str(DB_FILE)
        version = int(db.execute("PRAGMA user_version").fetchone()[0] or 0)
        if not all(_has_table(db, name) for name in _CORE_TABLES):
            db.executescript(_SCHEMA_SQL)
            version = 0
        changed = _upgrade_columns(db)
        if version < _SCHEMA_VERSION:
            if version < 2:
                db.execute("""UPDATE resources SET transferred_at=(SELECT o.created_at FROM own_shares o
                  WHERE o.resource_id=resources.id) WHERE transferred_at IS NULL
                  AND EXISTS (SELECT 1 FROM own_shares o WHERE o.resource_id=resources.id)""")
            if version < 3:
                # 1.0.21 把片名里的 "Top074" 误读成第 74 集，历史行按老规则存了错误的覆盖范围；
                # 用新规则重算一遍，避免升级后还显示"更新至 74 集"。
                for row in db.execute("SELECT id,raw_title,coverage_json FROM resources").fetchall():
                    fixed = json.dumps(coverage_of(row["raw_title"] or ""), ensure_ascii=False)
                    if fixed != (row["coverage_json"] or "[]"):
                        db.execute("UPDATE resources SET coverage_json=? WHERE id=?", (fixed, row["id"]))
            if version < 4:
                db.execute("UPDATE transfer_jobs SET job_uuid=lower(hex(randomblob(16))) WHERE job_uuid=''")
                db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS active_task_key ON transfer_jobs(task_key)
                    WHERE task_key IS NOT NULL AND status IN ('queued','transferring','downloading','cleaning')""")
                db.execute("CREATE TABLE IF NOT EXISTS runtime_flags (name TEXT PRIMARY KEY, value TEXT NOT NULL)")
            if version < 5:
                # 1.0.29 把 "1080P 9.0分" 误读为 P9（第 9 集），用收紧后的规则重算历史片源覆盖范围。
                for row in db.execute("SELECT id,raw_title,coverage_json FROM resources").fetchall():
                    fixed = json.dumps(coverage_of(row["raw_title"] or ""), ensure_ascii=False)
                    if fixed != (row["coverage_json"] or "[]"):
                        db.execute("UPDATE resources SET coverage_json=? WHERE id=?", (fixed, row["id"]))
                # v4 库里手工/旧版本留下的空 job_uuid 也要补；否则 worker 归属校验会失效。
                db.execute("UPDATE transfer_jobs SET job_uuid=lower(hex(randomblob(16))) WHERE job_uuid=''")
            if version < 6:
                # 1.0.39 之前把「全36集 更新至12集」误判为 1..36、把「01-16集」误判为单集 16；
                # 重算历史覆盖范围，并清理历史记录里对外展示的「快搜」标记。
                for row in db.execute("SELECT id,raw_title,coverage_json FROM resources").fetchall():
                    fixed = json.dumps(coverage_of(row["raw_title"] or ""), ensure_ascii=False)
                    if fixed != (row["coverage_json"] or "[]"):
                        db.execute("UPDATE resources SET coverage_json=?,transferred_at=NULL WHERE id=?",
                                   (fixed, row["id"]))
                db.execute("UPDATE resources SET source_label='' WHERE source='kuaisou' OR source_label='快搜'")
                db.execute("UPDATE transfer_jobs SET source_label='' WHERE source_label='快搜'")
            db.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
            changed = True
        if changed:
            db.commit()


def db_connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    # 后台巡检、转存任务和网页请求会同时写库；默认 5 秒就抛 database is locked，
    # 这里给 30 秒重试窗口，并用 WAL 让读请求不被写事务挡住。
    # isolation_level=None：语句级自动提交。默认的隐式事务一旦某条写失败/连接被泄漏，
    # 写锁会一直挂到进程重启（实测「锁 3 分钟、重启就好」）。
    db = sqlite3.connect(DB_FILE, timeout=30, factory=AutoCloseConnection, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=30000")
    db.execute("PRAGMA wal_autocheckpoint=1000")
    db.execute("PRAGMA synchronous=NORMAL")
    db.execute("PRAGMA foreign_keys=ON")
    # 建表和迁移只在需要时写一次，日常连库全部是读，不再抢写锁。
    for attempt in range(3):
        try:
            _prepare_schema(db)
            break
        except sqlite3.OperationalError as exc:
            if "lock" not in str(exc).lower() and "busy" not in str(exc).lower():
                raise
            if attempt == 2:
                log(f"数据库初始化被占用，先按只读继续：{exc}")
            time.sleep(0.8 * (attempt + 1))
    return db


@contextmanager
def transaction(db):
    """Explicit short transactions for connections running in autocommit mode."""
    db.execute("BEGIN IMMEDIATE")
    try:
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise


def checkpoint_db() -> None:
    """把 WAL 合回主库并截断，避免长期运行后 kuaiying.db-wal 一直涨。"""
    try:
        db = sqlite3.connect(DB_FILE, timeout=5)
        try:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            db.close()
    except sqlite3.DatabaseError as exc:
        log(f"WAL 收缩跳过：{exc}")


def record_activity(db: sqlite3.Connection, message: str) -> None:
    db.execute("INSERT INTO activity(message) VALUES (?)", (message,))
    db.execute("DELETE FROM activity WHERE id NOT IN (SELECT id FROM activity ORDER BY id DESC LIMIT 300)")
    db.commit()
    log(message)


def log_activity(message: str) -> None:
    """写活动日志；库被占时退避重试，实在写不进去也不影响用户正在做的事。"""
    for attempt in range(3):
        try:
            with closing(db_connect()) as db:
                record_activity(db, message)
            return
        except sqlite3.OperationalError as exc:
            if "lock" not in str(exc).lower() and "busy" not in str(exc).lower():
                raise
            time.sleep(0.4 * (attempt + 1))
    log(message)


def list_activity(limit: int = 100) -> list[dict]:
    db = db_connect()
    return [dict(r) for r in db.execute("SELECT * FROM activity ORDER BY id DESC LIMIT ?", (limit,)).fetchall()]


def list_resources(limit: int = 300) -> list[dict]:
    db = db_connect()
    rows = db.execute("""SELECT r.*,s.title FROM resources r JOIN subscriptions s ON s.id=r.subscription_id
      ORDER BY r.id DESC LIMIT ?""", (limit,)).fetchall()
    out = []
    for r in rows:
        item = dict(r)
        item["source_label"] = public_source_label(item.get("source"), item.get("source_label"))
        out.append(item)
    return out


def is_movie_subscription(sub: sqlite3.Row | dict) -> bool:
    """判断追剧条目是否为单部电影（非分集剧集/综艺）。"""
    data = dict(sub) if isinstance(sub, sqlite3.Row) else (sub or {})
    media_type = str(data.get("media_type") or "").strip().lower()
    if media_type == "movie":
        return True
    if media_type in ("tv", "series", "variety"):
        return False
    if int(data.get("episode_total") or 0) > 0:
        return False
    return False


def add_subscription(title: str, qualities: list[str] | None = None, target_drive: str | None = None,
                     douban_id: str = "", cover: str = "", meta: str = "",
                     episode_total: int = 0, media_type: str = "") -> int:
    title = title.strip()
    if not title:
        raise ValueError("剧名不能为空")
    db = db_connect()
    douban_id = douban_id.strip()
    media_type = media_type.strip().lower()
    if media_type not in ("", "movie", "tv"):
        media_type = ""
    existing = db.execute("SELECT id,douban_id FROM subscriptions WHERE title=?", (title,)).fetchone()
    if existing and douban_id and existing["douban_id"] and existing["douban_id"] != douban_id:
        raise ValueError(f"已追过同名剧《{title}》，请先移除原追剧再添加这部")
    db.execute("INSERT INTO subscriptions(title,qualities_json,target_drive,douban_id,cover,meta,episode_total,media_type) "
               "VALUES (?,?,?,?,?,?,?,?) "
               "ON CONFLICT(title) DO UPDATE SET enabled=1,completed_at='',qualities_json=excluded.qualities_json,"
               "target_drive=excluded.target_drive,douban_id=excluded.douban_id,cover=excluded.cover,"
               "meta=excluded.meta,episode_total=CASE WHEN excluded.episode_total>0 "
               "THEN excluded.episode_total ELSE subscriptions.episode_total END,"
               "media_type=CASE WHEN excluded.media_type<>'' THEN excluded.media_type ELSE subscriptions.media_type END",
               (title, json.dumps(qualities, ensure_ascii=False) if qualities else None, target_drive,
                douban_id, cover.strip(), meta.strip(), int(episode_total or 0), media_type))
    db.commit()
    row = db.execute("SELECT id FROM subscriptions WHERE title=?", (title,)).fetchone()
    record_activity(db, f"已添加追剧：{title}")
    return int(row["id"])


def _douban_id_by_title(title: str) -> str:
    """按剧名反查豆瓣 ID（只要剧集）。保留给老调用方，内部走 douban_identify。"""
    info = douban_identify(title)
    return str(info.get("douban_id") or "") if str(info.get("kind") or "") == "tv" else ""


_DOUBAN_IDENT_CACHE: dict[str, tuple[float, dict]] = {}
_DOUBAN_IDENT_LOCK = threading.Lock()


def douban_identify(title: str, ttl: int = 6 * 3600) -> dict:
    """按片名识别「豆瓣 ID + 是电影还是剧集 + 总集数」。

    1.0.56：以前纯片名添加时只按「剧集」反查，电影一律被排除 → 《欢迎来龙餐馆》既拿不到
    media_type 也拿不到集数，被当成「没有集数的剧集」，每轮换一条分享重复转存。
    现在：同名优先剧集，其次电影；命中后查详情确认类型与 episodes_count（电影为 0）。
    返回 {"douban_id": str, "kind": "tv"|"movie"|"", "episode_total": int, "title": str, "year": str}
    """
    key = title_fold(title) or str(title or "").strip().lower()
    if not key:
        return {}
    now = time.time()
    with _DOUBAN_IDENT_LOCK:
        hit = _DOUBAN_IDENT_CACHE.get(key)
        if hit and now - hit[0] < ttl:
            return dict(hit[1])
        if len(_DOUBAN_IDENT_CACHE) > 800:
            for old_key in [k for k, v in _DOUBAN_IDENT_CACHE.items() if now - v[0] > ttl]:
                _DOUBAN_IDENT_CACHE.pop(old_key, None)
    try:
        rows = douban_search(title, limit=12)
    except Exception:
        rows = []
    exact_tv = exact_movie = loose_tv = loose_movie = None
    for row in rows:
        kind = str(row.get("kind") or "")
        if kind not in ("tv", "movie"):
            continue
        same = bool(key) and title_fold(str(row.get("title") or "")) == key
        if kind == "tv":
            if same and exact_tv is None:
                exact_tv = row
            elif loose_tv is None:
                loose_tv = row
        else:
            if same and exact_movie is None:
                exact_movie = row
            elif loose_movie is None:
                loose_movie = row
    pick = exact_tv or exact_movie or loose_tv or loose_movie
    info: dict = {}
    if pick:
        douban_id = str(pick.get("id") or "")
        kind = str(pick.get("kind") or "")
        total = 0
        if douban_id:
            try:
                total = douban_episode_total(douban_id)
            except Exception:
                total = 0
            detected = _DOUBAN_KIND_CACHE.get(douban_id) or ""
            if detected:
                kind = detected
        if total:
            kind = "tv"
        info = {"douban_id": douban_id, "kind": kind, "episode_total": int(total),
                "title": str(pick.get("title") or ""), "year": str(pick.get("year") or "")}
    with _DOUBAN_IDENT_LOCK:
        _DOUBAN_IDENT_CACHE[key] = (now, dict(info))
    return info


_MOVIE_WORDS = re.compile(r"电影|剧场版|院线|蓝光|BluRay|BDrip|WEB-DL|片长|完整版", re.I)
_TV_WORDS = re.compile(r"电视剧|连续剧|剧集|全\s*\d+\s*集|共\s*\d+\s*集|更新(?:至|到)?\s*\d+\s*[集话期]|"
                       r"第\s*\d+\s*季|S\d{1,2}(?![0-9])|EP?\d{1,3}(?![0-9])|集全|全\s*\d+\s*期", re.I)


def infer_identity_from_candidates(title: str, candidates: list[dict]) -> dict:
    """豆瓣查不到时，用搜到的片源自己判断「电影还是剧集 + 大概多少集」（1.0.56）。

    依据：候选标题里的「全N集/共N集/更新至N集/第N季/S01E01/EP01」是剧集特征；
    全部候选都是单文件、没有任何集号或集数词、且标题带电影词（电影/剧场版/蓝光/片长）→ 电影。
    宁可判不准也不硬猜：证据不足时返回空 dict，交给后续巡检再试。
    """
    if not candidates:
        return {}
    total_votes: list[int] = []
    tv_hits = movie_hits = 0
    episode_hits = 0
    for item in candidates:
        raw = str(item.get("raw_title") or item.get("note") or "")
        if not raw:
            continue
        if _TV_WORDS.search(raw):
            tv_hits += 1
        if _MOVIE_WORDS.search(raw):
            movie_hits += 1
        cov = item.get("coverage") or []
        try:
            ends = [int(p.get("end") or 0) for p in cov if 0 < int(p.get("end") or 0) < 999]
        except Exception:
            ends = []
        if ends and max(ends) >= 2:
            episode_hits += 1
        for pattern in (r"全\s*(\d{1,3})\s*[集话期]", r"共\s*(\d{1,3})\s*[集话期]",
                        r"更新(?:至|到)\s*(?:第\s*)?(\d{1,3})\s*[集话期]"):
            for m in re.finditer(pattern, raw):
                number = int(m.group(1))
                if 0 < number < 999:
                    total_votes.append(number)
    # 只有「至少两条候选报同一个总集数」才采信：单条标题里的数字很可能是引流虚标（如「全337集」），
    # 采信它会把总集数带歪、进而把别的剧当缺集反复转存。
    total = 0
    if len(total_votes) >= 2:
        counted = Counter(total_votes).most_common(1)[0]
        if counted[1] >= 2:
            total = int(counted[0])
    if total:
        return {"kind": "tv", "episode_total": total, "source": "candidates"}
    if tv_hits or episode_hits:
        return {"kind": "tv", "episode_total": 0, "source": "candidates"}
    if movie_hits >= 2 and not total_votes:
        return {"kind": "movie", "episode_total": 0, "source": "candidates"}
    return {}


def ensure_subscription_identity(db: sqlite3.Connection, sub_id: int) -> dict:
    """确保追剧条目的「类型 + 总集数」已识别：查豆瓣补 media_type / episode_total / douban_id。

    1.0.56：纯片名、AI、MCP 添加的条目以前要等后台 fill_episode_totals 才补，且电影永远补不到；
    现在第一次巡检前先识别一次，电影立刻按电影处理，剧集拿到集数后直接按缺集判断。
    """
    row = db.execute("SELECT id,title,douban_id,media_type,episode_total FROM subscriptions WHERE id=?",
                     (int(sub_id),)).fetchone()
    if not row:
        return {}
    media_type = str(row["media_type"] or "").strip().lower()
    total = int(row["episode_total"] or 0)
    if media_type == "movie" or total > 0:
        return {"kind": media_type or "tv", "episode_total": total,
                "douban_id": str(row["douban_id"] or "")}
    douban_id = str(row["douban_id"] or "").strip()
    info = douban_identify(str(row["title"] or ""))
    if not douban_id and info.get("douban_id"):
        douban_id = str(info["douban_id"])
    kind = str(info.get("kind") or "")
    new_total = int(info.get("episode_total") or 0)
    if not kind and douban_id:
        try:
            new_total = douban_episode_total(douban_id) or new_total
        except Exception:
            pass
        kind = _DOUBAN_KIND_CACHE.get(douban_id) or ""
        if new_total:
            kind = "tv"
    fields, values = [], []
    if douban_id and douban_id != str(row["douban_id"] or ""):
        fields.append("douban_id=?")
        values.append(douban_id)
    if new_total and new_total != total:
        fields.append("episode_total=?")
        values.append(new_total)
    if kind in ("tv", "movie") and kind != media_type:
        fields.append("media_type=?")
        values.append(kind)
    if fields:
        fields.append("total_checked_at=CURRENT_TIMESTAMP")
        values.append(int(sub_id))
        db.execute(f"UPDATE subscriptions SET {', '.join(fields)} WHERE id=?", values)
        db.commit()
        if kind == "movie":
            record_activity(db, f"{row['title']}：豆瓣识别为电影，按单片处理（不再按缺集追更）")
        elif new_total:
            record_activity(db, f"{row['title']}：豆瓣识别为剧集，共 {new_total} 集")
    return {"kind": kind or media_type, "episode_total": new_total or total, "douban_id": douban_id}


def fill_episode_totals(limit: int = 5) -> None:
    """后台补追剧总集数与影片类型：只在巡检线程里跑，读列表永远不碰网络。

    按 total_checked_at 轮询：新添加（从未查过）的优先查，查不到总集数的综艺/长番自动排到队尾，
    避免前 5 部无集数条目长期饥饿阻塞后面新加的电视剧。
    1.0.43：没有 douban_id 的条目（AI/MCP/纯片名添加）先按剧名反查豆瓣 ID，
    否则永远进不了队列，总集数永远是 0，完结判定和缺集补齐全部失效。
    """
    db = db_connect()
    try:
        rows = db.execute("SELECT id,douban_id,media_type,title FROM subscriptions "
                          "WHERE episode_total=0 AND media_type NOT IN ('movie','tv') "
                          "ORDER BY total_checked_at='' DESC, total_checked_at ASC, id DESC LIMIT ?",
                          (int(limit),)).fetchall()
        for row in rows:
            try:
                info = douban_identify(str(row["title"] or ""))
                douban_id = str(row["douban_id"] or "").strip() or str(info.get("douban_id") or "")
                total = int(info.get("episode_total") or 0)
                kind = str(info.get("kind") or "")
                if douban_id and douban_id != str(row["douban_id"] or ""):
                    db.execute("UPDATE subscriptions SET douban_id=? WHERE id=?", (douban_id, int(row["id"])))
                    db.commit()
                if not total and douban_id:
                    total = douban_episode_total(douban_id) or 0
                    kind = kind or _DOUBAN_KIND_CACHE.get(douban_id) or ""
            except Exception:
                db.execute("UPDATE subscriptions SET total_checked_at=CURRENT_TIMESTAMP WHERE id=?",
                           (int(row["id"]),))
                db.commit()
                continue
            if total:
                db.execute("UPDATE subscriptions SET episode_total=?,media_type='tv',"
                           "total_checked_at=CURRENT_TIMESTAMP WHERE id=?",
                           (total, int(row["id"])))
                db.commit()
            elif kind == "movie":
                db.execute("UPDATE subscriptions SET media_type='movie',"
                           "total_checked_at=CURRENT_TIMESTAMP WHERE id=?", (int(row["id"]),))
                db.commit()
            else:
                db.execute("UPDATE subscriptions SET total_checked_at=CURRENT_TIMESTAMP WHERE id=?",
                           (int(row["id"]),))
                db.commit()
    finally:
        db.close()


def list_subscriptions() -> list[dict]:
    db = db_connect()
    local_mode = load_config().get("subscription_save_mode") == "local"
    rows = db.execute("""SELECT s.*,
      (SELECT COUNT(*) FROM resources r WHERE r.subscription_id=s.id AND r.availability='active') resources
      FROM subscriptions s ORDER BY s.id DESC""").fetchall()
    out = []
    for row in rows:
        item = dict(row)
        total = int(item.get("episode_total") or 0)
        # 读列表不再同步请求豆瓣：AI 会频繁调 list_subscriptions/get_settings，
        # 一次网络抖动就把整个 /api/state 拖慢。缺失的总集数交给后台 fill_episode_totals() 补齐。
        if not total:
            match = re.search(r"(?:共|全)\s*(\d{1,3})\s*集", str(item.get("meta") or ""))
            total = int(match.group(1)) if match else 0
            item["episode_total"] = total
        is_movie = is_movie_subscription(item)
        item["is_movie"] = is_movie
        cloud_keys, local_keys = set(), set()
        cloud_files, local_files = 0, 0
        for f in db.execute("""SELECT location,season,episode,id,name FROM subscription_files
          WHERE subscription_id=?""", (int(row["id"]),)):
            loc = f["location"]
            # 1.0.57：电影目录里混入的预告/花絮/彩蛋不算正片份数，避免「已入库 · 电影」旁边显示 3/5 个文件
            if is_movie and is_extra_media_file(str(f["name"] or "")):
                continue
            if loc == "cloud":
                cloud_files += 1
            elif loc == "local":
                local_files += 1
            # 未识别的视频保留在详情，不把文件数或 AI 猜测当作剧集实际集数。
            if not f["episode"]:
                continue
            key = (int(f["season"] or 1), int(f["episode"]))
            if loc == "cloud":
                cloud_keys.add(key)
            elif loc == "local":
                local_keys.add(key)
        if is_movie:
            cloud_count, local_count = cloud_files, local_files
            owned = local_count if local_mode else cloud_count
            full = owned >= 1
            status = "已入库 · 电影" if full else "等待片源 · 电影"
            item["episode_end"] = 0
            item["episode_full"] = full
            item["episode_owned"] = 1 if full else 0
            item["episode_total"] = 1 if full else 0
            item["status_label"] = status
            item["progress_pct"] = 100 if full else 0
            item["cloud_count"] = cloud_count
            item["local_count"] = local_count
            item["episode_label"] = "电影正片" if full else ""
            item["last_note"] = _subscription_last_note(db, item.get("title") or "",
                                                        str(item.get("created_at") or ""))
            out.append(item)
            continue
        keys = local_keys if local_mode else cloud_keys
        cloud_count, local_count = len(cloud_keys), len(local_keys)
        owned = len(keys)
        labels, end, has_full_mark = [], 0, False
        for r in db.execute("SELECT raw_title,coverage_json FROM resources "
                            "WHERE subscription_id=? AND availability='active' ORDER BY id DESC",
                            (int(row["id"]),)):
            try:
                coverage = json.loads(r["coverage_json"] or "[]")
            except json.JSONDecodeError:
                coverage = []
            labels.append(coverage_label(coverage, r["raw_title"] or ""))
            valid_ends = [int(x.get("end") or 0) for x in coverage if 0 < int(x.get("end") or 0) < 999]
            if valid_ends:
                end = max(end, max(valid_ends))
            if any(int(x.get("end") or 0) >= 999 for x in coverage):
                has_full_mark = True
        # 这里的已收集数只认实际扫到的文件；片源标题里的“更新至 6 集”不能当已入库。
        if total:
            full = owned >= total
        else:
            full = bool(end and end < 999 and owned >= end)
        if total and owned:
            # 1.0.57：已收数超过总集数（多版本/多分段）时显示总集数，不显示「全集 88」这种对不上的数字
            status = f"全集 {total}" if owned >= total else f"追剧中 {owned}/{total}"
        elif total:
            status = f"等待首集 · 共 {total} 集"
        elif owned:
            status = f"追剧中 · 已收 {owned} 集"
        else:
            status = "等待首次检查"
        item["episode_end"] = end
        item["episode_full"] = full
        item["episode_owned"] = owned
        item["episode_total"] = total
        item["status_label"] = status
        item["progress_pct"] = min(100, round(owned * 100 / total)) if total else 0
        item["cloud_count"] = cloud_count
        item["local_count"] = local_count
        item["episode_label"] = (f"全 {end} 集" if end and end < 999 else "全集") if full else (
            f"更新至 {end} 集" if end else ("全集" if has_full_mark else ""))
        item["last_note"] = _subscription_last_note(db, item.get("title") or "",
                                                    str(item.get("created_at") or ""))
        out.append(item)
    return out


def _subscription_last_note(db: sqlite3.Connection, title: str, created_at: str = "") -> str:
    """最近一次这条追剧的运行记录，用在卡片「上次检查」后面说明干了什么。

    严格限定在本次添加追剧之后的活动记录，避免移除后重新追剧时读到旧实例残留日志。
    """
    title = str(title or "").strip()
    if not title:
        return ""
    like = title.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    try:
        added_row = db.execute("SELECT MAX(id) max_id FROM activity WHERE message=?",
                               (f"已添加追剧：{title}",)).fetchone()
        min_id = int(added_row["max_id"] or 0) if added_row else 0
        if min_id:
            hits = db.execute("SELECT message FROM activity WHERE id>? AND message LIKE ? ESCAPE '\\' "
                              "ORDER BY id DESC LIMIT 20", (min_id, like)).fetchall()
        elif created_at:
            hits = db.execute("SELECT message FROM activity WHERE created_at>=? AND message LIKE ? ESCAPE '\\' "
                              "ORDER BY id DESC LIMIT 20", (created_at, like)).fetchall()
        else:
            hits = db.execute("SELECT message FROM activity WHERE message LIKE ? ESCAPE '\\' "
                              "ORDER BY id DESC LIMIT 20", (like,)).fetchall()
    except sqlite3.Error:
        return ""
    for hit in hits:
        text = str(hit["message"] or "")
        if text.startswith(title + " "):
            return text[len(title) + 1:].strip()
        if text.startswith(title + "："):
            return text[len(title) + 1:].strip()
    return ""


def create_transfer_job(candidate: dict, title: str, action: str, target_drive: str,
                        cleanup: bool, download_root: str = "", subscription_id: int | None = None,
                        task_key: str | None = None) -> int:
    cfg = load_config()
    snapshot = json.dumps({k: cfg[k] for k in ("save_root", "download_threads")}, ensure_ascii=False)
    with closing(db_connect()) as db, transaction(db):
        if subscription_id and not db.execute("SELECT 1 FROM subscriptions WHERE id=?", (subscription_id,)).fetchone():
            raise ValueError("追剧已移除，任务没有提交")
        cur = db.execute("""INSERT INTO transfer_jobs(title,raw_title,quality,source_pan,source_url,source_passcode,
          source_label,target_drive,action,cleanup_requested,cleanup_status,download_root,message,subscription_id,
          job_uuid,task_key,config_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
          (title, candidate.get("raw_title") or "", candidate.get("quality") or "", candidate["pan_type"],
           candidate["share_url"], candidate.get("passcode") or "",
           public_source_label(candidate.get("source"), candidate.get("source_label")),
           target_drive, action, int(cleanup), "pending" if cleanup else "not_requested", download_root, "等待开始",
           int(subscription_id) if subscription_id else None, uuid.uuid4().hex, task_key,
            snapshot))
        return int(cur.lastrowid)


def task_key(candidate: dict, title: str, action: str, drive: str, root: str, sub_id=None) -> str:
    parts = [title.strip(), normalize_share_url(candidate.get("share_url") or ""), action, drive,
             root, sub_id, candidate.get("quality") or "", content_version(candidate), load_config().get("save_root")]
    return hashlib.sha256(json.dumps(parts, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def content_version(candidate: dict) -> str:
    """资源「内容是否变了」的指纹。

    1.0.52 修复死循环：任务流程用 {coverage, file_count=0} 算指纹，巡检用 {coverage, file_count=11} 算指纹，
    同一条片源两处指纹不同 → 被当成「内容变了」把 oversize 标记冲掉 → 同一条偏大片源被无限重转。
    现在有真实覆盖时只看覆盖；没有覆盖（电影/单集）才看文件数。
    """
    coverage = candidate.get("coverage") or coverage_of(candidate.get("raw_title") or "")
    parts = [coverage, candidate.get("files") or []]
    if not coverage:
        parts.append(int(candidate.get("file_count") or 0))
    return hashlib.sha256(json.dumps(parts, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def update_transfer_job(job_id: int, allow_canceled: bool = False, **fields) -> None:
    allowed = {"status", "own_url", "own_passcode", "remote_folder", "local_path", "cleanup_status",
               "cleanup_due_at", "progress", "downloaded_bytes", "total_bytes", "message", "error", "download_root",
               "source_label", "sync_pending", "cancel_requested"}
    values = {k: v for k, v in fields.items() if k in allowed}
    if not values:
        return
    # 库里的时间统一按 UTC 存，网页再换算成本地时间。
    values["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
    columns = ",".join(f"{k}=?" for k in values)
    context = getattr(_job_context, "identity", None)
    where, args = "id=?", [job_id]
    if context and context[0] == job_id:
        where += " AND job_uuid=? AND worker_id=?"
        if not allow_canceled:
            where += " AND cancel_requested=0"
        args.extend(context[1:])
    with closing(db_connect()) as db:
        db.execute(f"UPDATE transfer_jobs SET {columns} WHERE {where}", (*values.values(), *args))


def _enrich_job(item: dict) -> dict:
    item["source_label"] = public_source_label(item.get("source"), item.get("source_label"))
    item["episode_label"] = coverage_label(coverage_of(item.get("raw_title") or item.get("title") or ""),
                                           item.get("raw_title") or "")
    action = str(item.get("action") or "")
    status = str(item.get("status") or "")
    remote_folder = str(item.get("remote_folder") or "").strip()
    cleanup_done = str(item.get("cleanup_status") or "") == "done"
    oversize_deleted = "片源过大" in str(item.get("error") or item.get("message") or "")
    transfer_done = bool(
        (action == "transfer" and status == "completed")
        or (action == "download" and remote_folder and not cleanup_done and not oversize_deleted)
    )
    cloud_stage_done = bool(
        (action == "transfer" and status == "completed")
        or (action == "download" and (remote_folder or cleanup_done) and not oversize_deleted)
    )
    item["transfer_done"] = transfer_done
    item["cloud_done"] = cloud_stage_done
    item["cloud_badge"] = "✓ 云端已完成" if cloud_stage_done else ""
    if status == "transferring":
        label = "转存中"
    elif status == "completed":
        label = "转存完成" if action == "transfer" else "下载完成"
    elif status == "queued":
        label = "转存完成 · 等待下载" if transfer_done else "排队中"
    elif status == "downloading":
        label = "转存完成 · 下载中" if transfer_done else "下载中"
    elif status == "cleaning":
        label = "下载完成 · 清理中"
    elif status == "error":
        if item.get("cancel_requested"):
            label = "已取消（网盘已转存）" if (transfer_done and not item.get("cleanup_requested")) else "已取消"
        else:
            label = "下载失败（网盘已转存）" if transfer_done else "失败"
    else:
        label = status
    item["status_label"] = label
    return item


def get_transfer_job(job_id: int) -> dict | None:
    with closing(db_connect()) as db:
        row = db.execute("SELECT * FROM transfer_jobs WHERE id=?", (job_id,)).fetchone()
        return _enrich_job(dict(row)) if row else None


def list_transfer_jobs(limit: int = 60) -> list[dict]:
    db = db_connect()
    rows = [dict(r) for r in db.execute("SELECT * FROM transfer_jobs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()]
    return [_enrich_job(item) for item in rows]


def _compress_ep_set(nums: set[int] | list[int], max_parts: int = 6) -> str:
    ordered = sorted({int(x) for x in nums if int(x) > 0})
    if not ordered:
        return ""
    parts, start, prev = [], ordered[0], ordered[0]
    for n in ordered[1:] + [None]:
        if n is not None and n == prev + 1:
            prev = n
            continue
        parts.append(str(start) if start == prev else f"{start}-{prev}")
        if n is not None:
            start = prev = n
    if len(parts) > max_parts:
        return "、".join(parts[:max_parts]) + f" 等 {len(ordered)} 集"
    return "、".join(parts)


def _is_oversize_retry_job(item: dict) -> bool:
    text = f"{item.get('message') or ''}{item.get('error') or ''}"
    return item.get("status") == "error" and "片源过大" in text and ("已删除转存" in text or "继续找下一条" in text)


def list_display_jobs(limit: int = 60) -> list[dict]:
    """网页『下载与转存』展示列表：同一部追剧的云端转存与多片源分段下载合并为单条任务卡片展示。"""
    db = db_connect()
    raw_rows = [dict(r) for r in db.execute(
        "SELECT * FROM transfer_jobs ORDER BY id DESC LIMIT ?", (max(limit * 4, 200),)
    ).fetchall()]
    if not raw_rows:
        return []
    enriched = [_enrich_job(r) for r in raw_rows]
    subs_by_id: dict[int, dict] = {}
    subs_by_title: dict[str, int] = {}
    for s in db.execute("SELECT * FROM subscriptions").fetchall():
        sd = dict(s)
        sid = int(sd["id"])
        subs_by_id[sid] = sd
        subs_by_title[str(sd["title"])] = sid

    grouped: dict[int, list[dict]] = {}
    manual_items: list[dict] = []
    for item in enriched:
        sid = int(item.get("subscription_id") or 0)
        # 兼容历史 _ensure_auto_job 生成的同名无 subscription_id 云端汇总记录，并入同一追剧卡片。
        if not sid and item.get("action") == "transfer" and not str(item.get("source_url") or "").strip():
            sid = subs_by_title.get(str(item.get("title") or ""), 0)
        if sid and sid in subs_by_id:
            grouped.setdefault(sid, []).append(item)
        else:
            manual_items.append(item)

    merged_list: list[dict] = []
    for sid, group in grouped.items():
        sub = subs_by_id[sid]
        visible = [g for g in group if not _is_oversize_retry_job(g)] or group
        is_movie = is_movie_subscription(sub)
        unit = "部" if is_movie else _owned_unit(db, sid)
        cloud_eps: set[int] = set()
        local_eps: set[int] = set()
        cloud_files = local_files = 0
        for f in db.execute("SELECT location,episode FROM subscription_files WHERE subscription_id=?", (sid,)):
            loc = f["location"]
            ep = int(f["episode"] or 0)
            if loc == "cloud":
                cloud_files += 1
                if ep > 0:
                    cloud_eps.add(ep)
            elif loc == "local":
                local_files += 1
                if ep > 0:
                    local_eps.add(ep)
        cloud_count = cloud_files if is_movie else len(cloud_eps)
        local_count = local_files if is_movie else len(local_eps)
        eff_total = int(sub.get("episode_total") or 0) or _explicit_full_total(db, sid)

        active_states = ("downloading", "transferring", "cleaning", "queued")
        active = [g for g in visible if g.get("status") in active_states]
        errors = [g for g in visible if g.get("status") == "error"]
        completed = [g for g in visible if g.get("status") == "completed"]
        has_local_action = any(g.get("action") in ("download", "fetch") for g in visible)

        # 挑选代表行：正在下载/转存优先，其次排队，最后最新一条。
        rank_map = {"downloading": 0, "cleaning": 1, "transferring": 2, "queued": 3, "error": 4, "completed": 5}
        primary = sorted(visible, key=lambda g: (rank_map.get(str(g.get("status") or ""), 9), -int(g["id"])))[0]
        rep = dict(primary)
        rep["merged_subscription"] = True
        rep["subscription_id"] = sid
        rep["sub_job_ids"] = [int(g["id"]) for g in group]
        distinct_urls = {normalize_share_url(g.get("source_url") or "") for g in visible if str(g.get("source_url") or "").strip()}
        rep["source_count"] = max(1, len(distinct_urls)) if visible else 1
        rep["action"] = "download" if has_local_action else str(primary.get("action") or "transfer")

        cloud_done = bool(any(g.get("cloud_done") or g.get("transfer_done") for g in visible) or cloud_count > 0)
        cloud_retained = bool(any(g.get("transfer_done") for g in visible) or cloud_count > 0)
        rep["cloud_done"] = cloud_done
        rep["transfer_done"] = cloud_retained or (rep["action"] == "transfer" and cloud_done)
        if cloud_done:
            if not is_movie and cloud_count > 0:
                rep["cloud_badge"] = f"✓ 云端已完成 · {cloud_count}{unit}"
            else:
                rep["cloud_badge"] = "✓ 云端已完成"
        else:
            rep["cloud_badge"] = ""

        # 汇总字节与进度
        dl_jobs = [g for g in visible if g.get("action") in ("download", "fetch")]
        total_bytes = sum(int(g.get("total_bytes") or 0) for g in dl_jobs)
        done_bytes = sum(
            int(g.get("total_bytes") or g.get("downloaded_bytes") or 0) if g.get("status") == "completed"
            else int(g.get("downloaded_bytes") or 0)
            for g in dl_jobs
        )
        rep["downloaded_bytes"] = done_bytes
        rep["total_bytes"] = total_bytes

        if active:
            top_state = active[0]["status"]
            rep["status"] = top_state
            if total_bytes > 0:
                pct = min(99, max(10 if cloud_done else 2, round(done_bytes * 100 / total_bytes)))
            else:
                pct = round(sum(int(g.get("progress") or 0) for g in visible) / max(1, len(visible)))
                pct = min(99, max(10 if cloud_done else 2, pct))
            rep["progress"] = pct
            if top_state == "transferring":
                rep["status_label"] = "云端转存中"
            elif top_state == "downloading":
                rep["status_label"] = "云端已完成 · 下载中" if cloud_done else "下载中"
            elif top_state == "cleaning":
                rep["status_label"] = "下载完成 · 清理中"
            else:
                rep["status_label"] = "云端已完成 · 等待下载" if cloud_done else "排队中"
            rep["error"] = errors[0].get("error") or "" if (errors and not active) else ""
        elif errors and not completed:
            rep["status"] = "error"
            rep["progress"] = int(primary.get("progress") or 0)
            if all(g.get("cancel_requested") for g in errors):
                rep["status_label"] = "已取消（云端已完成）" if cloud_retained else "已取消"
            else:
                rep["status_label"] = "下载失败（云端已完成）" if cloud_retained else "失败"
        else:
            rep["status"] = "completed"
            rep["progress"] = 100
            rep["status_label"] = "下载完成" if has_local_action else "转存完成"
            rep["error"] = errors[0].get("error") or "" if errors else ""

        # 取最新的本地目录与网盘目录
        latest_local = next((g["local_path"] for g in visible if str(g.get("local_path") or "").strip()), "")
        latest_remote = next((g["remote_folder"] for g in visible
                              if str(g.get("remote_folder") or "").strip() and g.get("cleanup_status") != "done"), "")
        rep["local_path"] = latest_local
        rep["remote_folder"] = latest_remote
        if not is_movie:
            owned_target = local_eps if has_local_action else cloud_eps
            if owned_target:
                compact = _compress_ep_set(owned_target, max_parts=4)
                rep["episode_label"] = f"已收 {len(owned_target)}/{eff_total} {unit}" if eff_total else f"第 {compact} {unit}"

        # 构造清晰可读的分行进度说明（显示在单条任务卡片下方）
        drive_name = DRIVE_NAMES.get(str(rep.get("target_drive") or ""), str(rep.get("target_drive") or ""))
        summary_lines: list[str] = []
        src_note = f"（已自动合并 {rep['source_count']} 个片源）" if rep["source_count"] > 1 else ""
        if cloud_done:
            if not is_movie and cloud_count > 0:
                cloud_range = _compress_ep_set(cloud_eps, max_parts=5)
                summary_lines.append(f"☁ 云端已完成：{drive_name}网盘已就绪 {cloud_count} {unit}" + (f"（第 {cloud_range} {unit}）" if cloud_range else "") + src_note)
            elif cloud_retained:
                summary_lines.append(f"☁ 云端已完成：已存入{drive_name}网盘{src_note}")
            else:
                summary_lines.append(f"☁ 云端已完成：临时中转已完成并自动清理{src_note}")
        elif active and active[0]["status"] == "transferring":
            summary_lines.append(f"☁ 云端进度：正在转存到{drive_name}网盘…{src_note}")

        if has_local_action:
            if not is_movie and local_eps:
                local_range = _compress_ep_set(local_eps, max_parts=5)
                line2 = f"⬇ 本地已下：共 {len(local_eps)} {unit}（第 {local_range} {unit}）"
                if active:
                    line2 += f" · 剩余 {len(active)} 个分段正在下载/排队"
                elif eff_total and len(local_eps) < eff_total:
                    miss = missing_episodes_text({1: local_eps}, eff_total, None, max_parts=4)
                    if miss:
                        line2 += f" · 暂缺第 {miss} {unit}（后续巡检自动补齐）"
                summary_lines.append(line2)
            elif active:
                done_cnt = len(completed)
                summary_lines.append(
                    f"⬇ 本地进度：已完成 {done_cnt}/{len(dl_jobs)} 个分段，当前{active[0].get('message') or active[0]['status_label']}"
                    if len(dl_jobs) > 1 else f"⬇ 本地进度：{active[0].get('message') or active[0]['status_label']}"
                )
        if errors and completed:
            summary_lines.append(f"⚠ 其中 {len(errors)} 个候选片源异常已跳过：{errors[0].get('error') or errors[0].get('message') or '失败'}")

        rep["summary_lines"] = summary_lines
        if not active and has_local_action and rep["status"] == "completed":
            if is_movie:
                rep["message"] = f"云端与本地均已完成（电影正片已下载到 NAS）{src_note}"
            elif local_count:
                rep["message"] = f"下载完成：本地已入库 {local_count} {unit}{src_note}"
        elif not active and not has_local_action and rep["status"] == "completed":
            if not is_movie and cloud_count:
                rep["message"] = f"转存完成：{drive_name}网盘已入库 {cloud_count} {unit}{src_note}"

        rep["sub_tasks"] = [
            {
                "id": g["id"],
                "action": g["action"],
                "episode_label": g.get("episode_label") or "",
                "raw_title": g.get("raw_title") or g.get("title") or "",
                "status": g["status"],
                "status_label": g.get("status_label") or g["status"],
                "message": g.get("message") or "",
                "error": g.get("error") or "",
                "remote_folder": g.get("remote_folder") or "",
                "local_path": g.get("local_path") or "",
            }
            for g in sorted(visible, key=lambda x: int(x["id"]))
        ]
        rep["_sort_id"] = max(int(g["id"]) for g in visible)
        merged_list.append(rep)

    for m in manual_items:
        m["merged_subscription"] = False
        m["sub_job_ids"] = [int(m["id"])]
        m["source_count"] = 1
        m["summary_lines"] = []
        m["sub_tasks"] = []
        m["_sort_id"] = int(m["id"])
        merged_list.append(m)

    merged_list.sort(key=lambda x: -int(x.get("_sort_id") or x.get("id") or 0))
    for x in merged_list:
        x.pop("_sort_id", None)
    return merged_list[:limit]


def remove_subscription(sub_id: int) -> None:
    with closing(db_connect()) as db:
        row = db.execute("SELECT title FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
        cancelled = cancel_subscription_jobs(int(sub_id))
        db.execute("DELETE FROM subscriptions WHERE id=?", (sub_id,))
        if row:
            suffix = f"，已停止 {cancelled} 个任务" if cancelled else ""
            record_activity(db, f"已移除追剧：{row['title']}（不删除网盘文件{suffix}）")


def detect_pan(url: str, fallback: str | None = None) -> str | None:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    for known, pan in PAN_HOSTS.items():
        if host == known or host.endswith("." + known):
            return pan
    aliases = {"guangyapan": "guangya", "guangya": "guangya", "quark": "quark", "baidu": "baidu"}
    return aliases.get((fallback or "").lower(), fallback)


def signature(pan: str, url: str) -> str:
    clean = url.split("?")[0].rstrip("/")
    key = [p for p in clean.split("/") if p][-1] if clean else clean
    return f"{pan}:{key}"


def normalize_share_url(url: str) -> str:
    """同一分享链接不同参数/末尾斜杠归一化，用于任务幂等判断。"""
    text = str(url or "").strip()
    parsed = urllib.parse.urlparse(text)
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}{parsed.path.rstrip('/')}"
    return text.split("?")[0].rstrip("/")


def find_duplicate_job(title: str, share_url: str, action: str | None = None,
                       include_completed: bool = True) -> dict | None:
    """同一部剧、同一条分享链接已有排队/运行（可选含完成）任务时返回它。"""
    key = normalize_share_url(share_url)
    if not key:
        return None
    db = db_connect()
    statuses = "'queued','transferring','downloading','cleaning'"
    if include_completed:
        statuses += ",'completed'"
    sql = f"""SELECT * FROM transfer_jobs WHERE title=? AND status IN ({statuses})"""
    args = [title]
    if action:
        sql += " AND action=?"
        args.append(action)
    sql += " ORDER BY id DESC LIMIT 100"
    for row in db.execute(sql, args).fetchall():
        if normalize_share_url(row["source_url"]) == key:
            return dict(row)
    return None


def job_canceled(job_id: int) -> bool:
    with closing(db_connect()) as db:
        row = db.execute("SELECT cancel_requested,job_uuid,worker_id FROM transfer_jobs WHERE id=?", (job_id,)).fetchone()
    context = getattr(_job_context, "identity", None)
    return (row is None or bool(row["cancel_requested"]) or bool(context and context[0] == job_id and
            (row["job_uuid"], row["worker_id"]) != context[1:]))


def _clean_job_partials_by_rows(rows: list, cfg: dict | None = None) -> int:
    """在删除任务记录前，按归属标记安全清理正在下载的 .part 分片。"""
    if not rows:
        return 0
    try:
        import downloads
        import localfiles
    except Exception:
        return 0
    cfg = cfg or load_config()
    removed = 0
    owner_cache: dict[str, list[Path]] = {}
    for row in rows:
        try:
            local_raw = str(row["local_path"] or "").strip()
            job_uuid = str(row["job_uuid"] or "").strip()
            if not job_uuid:
                continue
            root = safe_job_download_root(row["download_root"], cfg)
            targets: list[Path] = []
            if local_raw:
                path = Path(local_raw)
                target = path.parent if path.is_file() else path
                owner = localfiles.read_json(target / localfiles.OWNER)
                if (target.is_dir() and localfiles.safe_path(target, root)
                        and localfiles.owns_job(owner, job_uuid)):
                    targets.append(target)
            # 排队中/刚取消的任务可能还没有 local_path；此时按 owner 标记在
            # 下载根下找回该 job_uuid 的目录，不能把半截文件留在用户硬盘上。
            if not targets:
                cache_key = str(root)
                if cache_key not in owner_cache:
                    try:
                        owner_cache[cache_key] = list(root.rglob(localfiles.OWNER))
                    except OSError:
                        owner_cache[cache_key] = []
                for owner_file in owner_cache[cache_key]:
                    target = owner_file.parent
                    owner = localfiles.read_json(owner_file)
                    if (owner.get("app") == "kuaiying"
                            and owner.get("kind") in ("download", "staging")
                            and localfiles.owns_job(owner, job_uuid)
                            and localfiles.safe_path(target, root)):
                        targets.append(target)
            for target in dict.fromkeys(targets):
                removed += downloads.clear_partials(target)
        except Exception:
            continue
    return removed


def settle_job_rows(rows: list, cfg: dict | None = None, timeout: float = 2.0) -> int:
    """等执行器退出后清分片；删除/重置任务前调用，避免“刚清完又被 worker 写回”。"""
    if not rows:
        return 0
    import jobs
    # 固定按 id 加锁，避免取消追剧与全局重置同时持有一部分锁时互相等待。
    ordered = sorted(rows, key=lambda row: int(row["id"]))
    locks = [jobs._job_lock(int(row["id"])) for row in ordered]
    deadline = time.monotonic() + max(0.0, float(timeout))
    acquired = []
    try:
        for lock in locks:
            remaining = max(0.0, deadline - time.monotonic())
            if not lock.acquire(blocking=True, timeout=remaining):
                raise TimeoutError("任务执行器仍在运行，已保留任务记录；请稍后重试取消或重置")
            acquired.append(lock)
        return _clean_job_partials_by_rows(ordered, cfg)
    finally:
        for lock in reversed(acquired):
            lock.release()


def cancel_subscription_jobs(sub_id: int) -> int:
    """只停止并移除还在排队/运行的任务；已完成和失败的记录保留给用户查看。"""
    with JOB_SUBMIT_LOCK:
        with closing(db_connect()) as db:
            rows = db.execute("""SELECT id,job_uuid,local_path,download_root FROM transfer_jobs WHERE subscription_id=?
              AND status IN ('queued','transferring','downloading','cleaning')""", (int(sub_id),)).fetchall()
            if rows:
                db.execute("""UPDATE transfer_jobs SET cancel_requested=1 WHERE subscription_id=? AND status IN
                  ('queued','transferring','downloading','cleaning')""", (int(sub_id),))
                settle_job_rows(rows)
            deleted = db.execute("""DELETE FROM transfer_jobs WHERE subscription_id=? AND status IN
              ('queued','transferring','downloading','cleaning')""", (int(sub_id),)).rowcount
        return max(0, int(deleted or 0))


def release_subscription_resource(subscription_id: int, share_url: str) -> None:
    """自动追剧的下载任务失败后撤销「已处理」标记，下一轮巡检才会重试。"""
    if not subscription_id or not share_url:
        return
    try:
        db = db_connect()
        rows = db.execute("SELECT id,share_url FROM resources WHERE subscription_id=? AND transferred_at IS NOT NULL",
                          (int(subscription_id),)).fetchall()
        ids = [r["id"] for r in rows if normalize_share_url(r["share_url"]) == normalize_share_url(share_url)]
        if ids:
            db.execute(f"UPDATE resources SET transferred_at=NULL WHERE id IN ({','.join('?' * len(ids))})", ids)
            db.commit()
    except Exception as exc:
        log(f"撤销资源处理标记失败：{exc}")


# 1.0.52：体积只是偏好。转存后实测「偏大」时：只有在库里还有别的可用候选、且这部剧的偏大重试没超预算时，
# 才删除重找；否则直接接受这条偏大的片源继续下载，避免「找不到小的就反复转存-删除-再搜索」。
OVERSIZE_RETRY_LIMIT = 2


def oversize_alternatives_left(sub_id: int, share_url: str) -> bool:
    """当前这条片源之外，库里是否还有别的 active 候选（没被标成超大盘）。"""
    try:
        target = normalize_share_url(share_url)
        with closing(db_connect()) as db:
            rows = db.execute(
                "SELECT share_url FROM resources WHERE subscription_id=? AND availability='active'",
                (int(sub_id),)).fetchall()
            return any(normalize_share_url(r["share_url"]) != target for r in rows)
    except Exception:
        return False


def oversize_retry_budget_left(sub_id: int) -> bool:
    """同一部剧被实测为偏大而回退重找的次数限制（按已标记为 oversize 的资源数算）。"""
    try:
        with closing(db_connect()) as db:
            row = db.execute(
                "SELECT COUNT(*) c FROM resources WHERE subscription_id=? AND availability='oversize'",
                (int(sub_id),)).fetchone()
            return int(row["c"] or 0) < OVERSIZE_RETRY_LIMIT
    except Exception:
        return False


def mark_resource_oversize(subscription_id: int, share_url: str) -> None:
    """转存后实测超大盘：标记降权，后续巡检不再反复转存同一条。"""
    if not subscription_id or not share_url:
        return
    try:
        with closing(db_connect()) as db:
            rows = db.execute("SELECT id,share_url FROM resources WHERE subscription_id=?",
                              (int(subscription_id),)).fetchall()
            ids = [r["id"] for r in rows
                   if normalize_share_url(r["share_url"]) == normalize_share_url(share_url)]
            if ids:
                db.execute(f"UPDATE resources SET availability='oversize' WHERE id IN ({','.join('?' * len(ids))})",
                           ids)
                db.commit()
    except Exception as exc:
        log(f"标记超大盘资源失败：{exc}")


def quality_of(text: str) -> str | None:
    value = (text or "").lower()
    if "remux" in value:
        return "remux"
    # 标题常见「4K更至13」「UHD」「臻彩」：4K 后面可能直接跟中文，不能依赖 \b 词边界。
    if ("2160p" in value or "2160i" in value
            or re.search(r"(?<![0-9a-z])(?:4k|uhd)(?![0-9a-z])", value)
            or "臻彩" in value or "帧享" in value):
        return "2160p"
    if ("1080p" in value or "1080i" in value
            or re.search(r"(?<![0-9a-z])fhd(?![0-9a-z])", value)
            or re.search(r"(?:蓝光|超清|bd|hd)\s*1080(?![0-9])", value)):
        return "1080p"
    if "720p" in value or re.search(r"(?<![0-9a-z])hd720(?![0-9a-z])", value):
        return "720p"
    return None


_SIZE_HINT_AFTER = re.compile(r"(\d+(?:\.\d+)?)\s*(TB|GB|G|MB|M)\s*[/／]?\s*集", re.I)
_SIZE_HINT_BEFORE = re.compile(r"(?:单集|每集)\s*(\d+(?:\.\d+)?)\s*(TB|GB|G|MB|M)", re.I)


def per_episode_size_bytes(text: str) -> int:
    """从「[1GB集]」「单集1.5G」「1GB/集」这类标题里读单集体积。"""
    value = str(text or "")
    match = _SIZE_HINT_AFTER.search(value) or _SIZE_HINT_BEFORE.search(value)
    if not match:
        return 0
    size = float(match.group(1))
    unit = match.group(2).upper()
    factor = {"TB": 1024 ** 4, "GB": 1024 ** 3, "G": 1024 ** 3,
              "MB": 1024 ** 2, "M": 1024 ** 2}[unit]
    return int(size * factor)


def clean_note(text: str) -> str:
    """片源标题常带分享链接和「【标题】：」前缀，展示前清理掉。"""
    value = re.sub(r"https?://\S+", " ", str(text or ""))
    value = re.sub(r"^[【\[]?(?:标题|资源名称|片名)[】\]]?\s*[：:]\s*", "", value.strip())
    return re.sub(r"\s{2,}", " ", value).strip()


def title_core(title: str) -> tuple[str, list[str]]:
    """把「逆徒 漫剧」拆成核心片名「逆徒」和被剥掉的类型词，供各源重新检索。"""
    raw = re.sub(r"[\s\u3000]+", " ", str(title or "")).strip()
    if not raw:
        return "", []
    core, hints = [], []
    for token in (x for x in re.split(r"[\s/|,，、·・]+", raw) if x):
        key = token.strip("()（）[]【】《》\"'“”").lower()
        if key in TITLE_HINTS:
            hints.append(key)
        else:
            core.append(token)
    if not core or not hints:
        return raw, []
    return "".join(core) if all(len(x) <= 4 for x in core) else " ".join(core), hints


def title_variants(title: str) -> list[str]:
    """从严格到宽松的查询串：原串 → 剥掉已知类型词 → 空格前的片名。

    用户习惯「片名 + 空格 + 类型」地输入，类型词不一定在我们的词表里，
    所以空格前那一段也当成候选片名，留给「结果太少」时补搜。
    """
    raw = re.sub(r"[\s\u3000]+", " ", str(title or "")).strip()
    if not raw:
        return []
    variants = [raw]
    core_text = title_core(raw)[0]
    if core_text and core_text != raw:
        variants.append(core_text)
    head = raw.split(" ")[0]
    if len(raw.split(" ")) > 1 and len(head) >= 2 and head not in variants:
        variants.append(head)
    return variants


# 1.0.43：片源标题里「集数 / 清晰度 / 年份 / 网盘口播」这些装饰对「是不是同一部剧」毫无信息，
# 归一化时全部剥掉，只留片名骨架再做前缀比较。
_TITLE_FOLD_NOISE = (
    re.compile(r"全\s*\d+\s*集|共\s*\d+\s*集|更新?至\s*\d+\s*集|全\s*\d+\s*季|\d{1,4}\s*[集话期]|第\s*\d{1,3}\s*[集话期季]"),
    re.compile(r"(?i)(?<![a-z])(?:s\d{1,2}\s*e\d{1,4}|ep?\s*\d{1,4})(?![a-z])"),
    re.compile(r"(?i)(?:4k|2160p|1080p|720p|480p|hdr|remux|web-?dl|blu-?ray|hdtv|hevc|x26[45]|h26[45]|aac|dts|ddp)"),
    re.compile(r"(?:19|20)\d{2}"),
    re.compile(r"夸克网盘|百度网盘|阿里云盘|迅雷网盘|115网盘|网盘|资源分享|资源|在线观看|免费观看|高清|超清|蓝光|"
               r"国剧|美剧|韩剧|日剧|港剧|台剧|国产剧|电视剧|连续剧|全集|完结|未删减|无删减|国语|中字|中英字幕|双语|豆瓣|评分"),
)


def title_fold(text: str) -> str:
    """把分享标题折成「只有片名」的骨架：小写、去链接/标点/emoji/集数/清晰度/年份/口播词。"""
    value = re.sub(r"https?://\S+", " ", str(text or "")).lower()
    for pattern in _TITLE_FOLD_NOISE:
        value = pattern.sub(" ", value)
    value = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", " ", value)
    # 开头的单字母/两字母是分享者的分类标记（「Y 隐秘的角落」「S 开端」），不参与片名。
    value = re.sub(r"^\s*(?:[a-z]{1,3}\s+)+", "", value)
    return re.sub(r"\s+", "", value)


def title_is_target(text: str, wanted: str) -> bool:
    """片源标题是否就是这部剧（而不是「恰好包含这几个字」的别的剧）。

    1.0.42 之前用 `wanted in 标题`，于是《开端》把「牵手七夕，我在娱乐圈演开端（75集）」
    《S死亡开端【337全集】》《开端 Begyndelser (2025)》和电子书《龙卧亭事件：隐秘的角落》
    全部当成自己的片源转进同一个目录。现在改为比较归一化后的**前缀**：
    只有片名骨架以目标片名开头才算命中，前面还挂着别的片名的一律拒绝。
    """
    target = title_fold(wanted) or re.sub(r"[\s·・_-]+", "", str(wanted or "")).lower()
    if not target:
        return True
    folded = title_fold(text)
    if not folded:
        return False
    if not folded.startswith(target):
        return False
    # 1.0.53：title_fold 会把年份当噪声去掉，所以这里看「去标点但保留数字」的原文：
    # 片名后紧跟四位年份样式数字时，只有像本剧年份才认——《繁花》不能把同名短剧《繁花1990》当自己。
    compact = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", str(text or "").lower())
    target_years = set(re.findall(r"(?:19|20)\d{2}", str(wanted or ""))) | set(re.findall(r"(?:19|20)\d{2}", target))
    for m in re.finditer(re.escape(target) + r"(19\d{2}|20\d{2})", compact):
        year = int(m.group(1))
        if str(year) not in target_years and not (2000 <= year <= time.localtime().tm_year + 1):
            return False
    # 1.0.53：原文里片名后面「紧挨着」别的汉字、且不是常见装饰词（全N集/更N集/季/版本/题材词…）时，
    # 基本是另一部剧：《繁花》不能把《繁花向阳》《繁花1990》当自己。有空格/括号分隔的装饰标题照常放行。
    raw = str(text or "")
    pattern = r"\s*".join(re.escape(ch) for ch in target)
    hit = re.search(pattern, raw.lower())
    if hit:
        tail = raw[hit.end():]
        if tail and "\u4e00" <= tail[0] <= "\u9fff":
            if not re.match(
                    r"^(?:第[一二三四五六七八九十百零\d]{1,4}[季部篇]|全\d|共\d|更|更新|完|结|番外|特别|特辑|彩蛋|幕后|花絮|"
                    r"s\d|season|漫剧|短剧|微短剧|动画|动漫|国漫|日漫|剧版|电影|电视剧|网剧|纪录片|综艺|"
                    r"国语|粤语|沪语|普通话|原声|中字|双语|高清|超清|蓝光|"
                    r"古装|爱情|悬疑|剧情|犯罪|国产|大陆|都市|家庭|历史|战争|奇幻|科幻|喜剧|动作|冒险|武侠|仙侠|偶像|青春|年代|谍战|军旅|"
                    r"[^\s]{1,6}版)", tail):
                return False
    return True


_ONGOING_WORDS = re.compile(r"持续更新|连载中?|未完结|热播中|追更")
_SUBTITLE_EXTS = {".srt", ".ass", ".ssa", ".vtt", ".sub", ".sup", ".idx"}


def subscription_season(title: str) -> int | None:
    """从追剧标题里提取显式季号（如『庆余年 第二季』『怪奇物语 S05』）。"""
    return maintenance._season_hint(str(title or ""))


def _effective_season(owned: dict[int, set[int]], sub_season: int | None = None) -> int:
    if sub_season and sub_season > 0:
        return int(sub_season)
    non_empty = [int(s) for s, eps in (owned or {}).items() if eps]
    if len(non_empty) == 1:
        return non_empty[0]
    return 1


def coverage_of(text: str) -> list[dict]:
    text = re.sub(r"https?://\S+", " ", text or "")
    season = maintenance._season_hint(text)
    if not season:
        season_match = re.search(r"(?:第\s*(\d+)\s*季|(?<![A-Za-z0-9])s(\d{1,2})\b)", text, re.I)
        season = int(season_match.group(1) or season_match.group(2)) if season_match else 1
    # 必须先看「更新至/更至 N 集|话|期」：连载剧标题常写「【全36集】【更新至12集】」，
    # 若先看「全36集」会误判为已完结全集，导致后续更新至 14 集时 content_version 不变而断更。
    upto = re.search(r"更新(?:至|到)\s*(?:第\s*)?(\d{1,3})\s*(?:集|话|期)", text)
    if upto:
        return [{"season": season, "start": 1, "end": int(upto.group(1))}]
    upto = re.search(r"更(?:新)?(?:至|到)?\s*(?:第\s*)?(\d{1,3})\s*(?:集|话|期)", text)
    if upto:
        return [{"season": season, "start": 1, "end": int(upto.group(1))}]
    upto = re.search(r"更(?:新)?(?:至|到)?\s*(\d{1,3})(?=\s*(?:[】\]\)]|$))", text)
    if upto:
        return [{"season": season, "start": 1, "end": int(upto.group(1))}]
    ranges = []
    for m in re.finditer(r"(?<![A-Za-z0-9])(?:s(\d{1,2})[\s._-]*)?(?:ep?|p)\s*(\d{1,3})\s*[-~至]\s*(?:s\d{1,2}[\s._-]*)?(?:ep?|p)?\s*(\d{1,3})(?!\d)", text, re.I):
        a, b = int(m.group(2)), int(m.group(3))
        if 0 < a < b <= 500:
            ranges.append({"season": int(m.group(1) or season), "start": a, "end": b})
    for m in re.finditer(r"第\s*(\d{1,3})\s*[-~至]\s*(\d{1,3})\s*[集话期]", text):
        a, b = int(m.group(1)), int(m.group(2))
        if 0 < a < b <= 500:
            ranges.append({"season": season, "start": a, "end": b})
    for m in re.finditer(r"(?<![A-Za-z0-9.\-])0*(\d{1,3})\s*[-~至]\s*0*(\d{1,3})\s*[集话期]", text):
        a, b = int(m.group(1)), int(m.group(2))
        if 0 < a < b <= 500 and not any(r["start"] == a and r["end"] == b for r in ranges):
            ranges.append({"season": season, "start": a, "end": b})
    if ranges:
        return ranges
    ongoing = bool(_ONGOING_WORDS.search(text))
    full = re.search(r"全\s*(\d{1,3})\s*[集话期]|全集", text)
    if full:
        if ongoing:
            # 「全40集 持续更新中」或「全集 连载中」属于未完结动态目录，不能当成已更满全集。
            return []
        end = int(full.group(1)) if full.group(1) else 999
        return [{"season": season, "start": 1, "end": end}]
    # 剥掉「共40集」这类总集数描述后再匹配单集，避免误当成第 40 集单集。
    single_text = re.sub(r"(?:共|全)\s*\d{1,3}\s*[集话期]", " ", text)
    # e/ep/p 前面不能是字母或数字（避免把 "Top074" 或 "1080P 9.0分" 误判为集号）。
    m = re.search(r"(?<![A-Za-z0-9])(?:s(\d{1,2})[\s._-]*(?:ep?|p)\s*|ep?\s*|p)(\d{1,3})(?!\d)(?!\.\d+\s*分)", single_text, re.I)
    if m and 0 < int(m.group(2)) <= 500:
        return [{"season": int(m.group(1) or season), "start": int(m.group(2)), "end": int(m.group(2))}]
    m = re.search(r"第\s*(\d{1,3})\s*[集话期]", single_text)
    if m and 0 < int(m.group(1)) <= 500:
        return [{"season": season, "start": int(m.group(1)), "end": int(m.group(1))}]
    m = re.search(r"(?<![\d])(\d{1,3})\s*[集话期]", single_text)
    if m and 0 < int(m.group(1)) <= 500:
        return [{"season": season, "start": int(m.group(1)), "end": int(m.group(1))}]
    return []


def collapsed_episode_ranges(triples: list[tuple[int, int, str]]) -> list[dict]:
    """把真实文件识别出的 (season, episode, part) 合并成紧凑的 coverage 区间。"""
    by_season: dict[int, list[int]] = {}
    for s, e, _ in triples:
        if int(e or 0) > 0:
            by_season.setdefault(int(s or 1), []).append(int(e))
    out: list[dict] = []
    for season in sorted(by_season):
        nums = sorted(set(by_season[season]))
        if not nums:
            continue
        start = prev = nums[0]
        for n in nums[1:]:
            if n == prev + 1:
                prev = n
            else:
                out.append({"season": season, "start": start, "end": prev})
                start = prev = n
        out.append({"season": season, "start": start, "end": prev})
    return out


def filter_share_entries(entries: list[dict], filter_spec: dict | None = None) -> tuple[list[dict], dict]:
    """对远端分享或转存目录的文件清单做差量过滤：
    1) 剔除 .url/.lnk 等推广文件，以及电视剧目录里的纯片头/片尾/预告/花絮附件；
    2) 剔除用户未勾选的高码率/4K 子目录；
    3) 剔除目标位置已拥有的 (season, episode, part) 视频及对应集字幕、增量轮次的重复海报杂项。
    """
    if not entries:
        return [], {"all_owned": False, "no_valid_episodes": False, "skipped_media": 0,
                    "real_coverage": [], "media_count": 0}
    spec = filter_spec or {}
    is_movie = bool(spec.get("is_movie"))
    non_junk = [
        x for x in entries
        if Path(str(x.get("name") or Path(x["relative"]).name)).suffix.lower() not in {".url", ".lnk"}
    ]
    working = non_junk if non_junk else list(entries)
    orig_media = [
        x for x in working
        if Path(str(x.get("name") or Path(x["relative"]).name)).suffix.lower() in maintenance.MEDIA_EXTS
    ]
    if not orig_media:
        # 1.0.43：整个分享里一个视频都没有（纯电子书 / 图片 / 引流广告包）→ 直接判「无有效正片」。
        # 1.0.42 之前这里会正常往下走并返回 no_valid_episodes=False，于是把《龙卧亭事件：隐秘的角落》
        # 这种电子书分享整包转存进用户的剧集目录。
        return [], {"all_owned": False, "no_valid_episodes": True, "skipped_media": 0,
                    "real_coverage": [], "media_count": 0}
    if not is_movie and orig_media:
        # 剔除片头、片尾、预告、花絮等非正片视频，防止把「片头片尾」分享当成正片转存下载。
        non_extra = [
            x for x in working
            if not (Path(str(x.get("name") or Path(x["relative"]).name)).suffix.lower() in maintenance.MEDIA_EXTS
                    and is_extra_media_file(str(x.get("name") or Path(x["relative"]).name)))
        ]
        non_extra_media = [
            x for x in non_extra
            if Path(str(x.get("name") or Path(x["relative"]).name)).suffix.lower() in maintenance.MEDIA_EXTS
        ]
        if not non_extra_media:
            return [], {"all_owned": False, "no_valid_episodes": True, "skipped_media": 0,
                        "real_coverage": [], "media_count": 0}
        working = non_extra

    # 1.0.52：清晰度只是偏好，不再在这里按勾选清晰度剔除文件，也不再把「整包 4K」判成无有效正片——
    # 以前只有 4K 片源时会永远空转；现在它照常探真实覆盖，选片时排在勾选清晰度后面而已。

    sub_season = spec.get("sub_season")
    sub_season = int(sub_season) if sub_season else None
    real_triples: list[tuple[int, int, str]] = []
    total_media = 0
    for item in working:
        rel = str(item.get("relative") or "")
        name = str(item.get("name") or Path(rel).name)
        ext = Path(name).suffix.lower()
        if ext in maintenance.MEDIA_EXTS:
            total_media += 1
            if not is_movie:
                ep = maintenance._episode(name)
                if ep:
                    s = ep[0] if ep[2] else (maintenance._season_hint(rel) or sub_season or ep[0])
                    real_triples.append((int(s), int(ep[1]), maintenance._part(name)))
    # 当同一分享里已经有明确集号的正片时，过滤掉混在里面的无集号视频杂项（如未标集数的宣传短片）。
    if not is_movie and real_triples:
        cleaned_working: list[dict] = []
        total_media = 0
        for item in working:
            rel = str(item.get("relative") or "")
            name = str(item.get("name") or Path(rel).name)
            ext = Path(name).suffix.lower()
            if ext in maintenance.MEDIA_EXTS:
                if not maintenance._episode(name) and not _variety_dates(name):
                    continue
                total_media += 1
            cleaned_working.append(item)
        working = cleaned_working
    real_coverage = [] if is_movie else collapsed_episode_ranges(real_triples)
    if total_media <= 1 and real_coverage:
        # 1.0.43：整个分享只有 1 个视频时，它不可能是「第 404 集」这种多集覆盖。
        # 只有文件名里明确写了「第N集 / E05 / S01E05」才保留集号，否则按单片处理（电影/单集），
        # 避免 Beginnings.2025.1080p.中英字幕.404.mp4 被解析成第 404 集后把总集数带成 404。
        explicit = any(
            re.search(r"第\s*\d{1,3}\s*[集话期]", str(x.get("name") or ""))
            or re.search(r"(?i)(?<![a-z])s\d{1,2}\s*e\d{1,4}(?![a-z])|(?<![a-z])ep?\s*\d{1,3}(?![a-z])",
                         str(x.get("name") or ""))
            for x in orig_media
        )
        if not explicit:
            real_coverage = []
    raw_owned = spec.get("owned") or []
    if not raw_owned or is_movie:
        # 1.0.61：首轮本地下载/空 owned 时也要做「同一分享内同一集多套命名/多清晰度只留一份」，
        # 否则 01.mp4 和 cunk.on.cinema.s01e01.mkv 会被同时下载（实测《扯淡电影史》重复 6 集）。
        if not is_movie:
            pre_qualities = list(spec.get("qualities") or [])
            if pre_qualities and total_media > 1:
                groups0: dict[tuple[int, int, str], list[dict]] = {}
                preserved0: list[dict] = []
                for item in working:
                    rel0 = str(item.get("relative") or "")
                    name0 = str(item.get("name") or Path(rel0).name)
                    ext0 = Path(name0).suffix.lower()
                    ep0 = maintenance._episode(name0)
                    if ext0 in maintenance.MEDIA_EXTS and ep0:
                        s0 = ep0[0] if ep0[2] else (maintenance._season_hint(rel0) or sub_season or ep0[0])
                        groups0.setdefault((int(s0), int(ep0[1]), maintenance._part(name0)), []).append(item)
                    else:
                        preserved0.append(item)
                for its in groups0.values():
                    if len(its) == 1:
                        preserved0.append(its[0]); continue
                    def _rank0(it0: dict) -> tuple[int, int, int, str]:
                        q0 = quality_of(str(it0.get("relative") or ""))
                        if q0 in pre_qualities:
                            return 0, pre_qualities.index(q0), 0, str(it0.get("relative") or "")
                        if not q0:
                            return 1, 0, 0, str(it0.get("relative") or "")
                        return 2, quality_distance({"quality": q0}, pre_qualities), 0, str(it0.get("relative") or "")
                    its.sort(key=_rank0)
                    preserved0.append(its[0])
                working = preserved0
                total_media = sum(1 for x in working
                                  if Path(str(x.get("name") or x.get("relative") or "")).suffix.lower() in maintenance.MEDIA_EXTS)
        return working, {"all_owned": False, "no_valid_episodes": False, "skipped_media": 0,
                         "real_coverage": real_coverage, "media_count": total_media}
    owned_set: set[tuple[int, int, str]] = set()
    for row in raw_owned:
        if isinstance(row, (list, tuple)) and len(row) >= 2:
            owned_set.add((int(row[0] or 1), int(row[1]), str(row[2] if len(row) > 2 else "")))
    if not owned_set:
        return working, {"all_owned": False, "no_valid_episodes": False, "skipped_media": 0,
                         "real_coverage": real_coverage, "media_count": total_media}
    eff_owned_seasons = {s for s, _, _ in owned_set}
    default_season = sub_season or (next(iter(eff_owned_seasons)) if len(eff_owned_seasons) == 1 else None)
    owned_base = {(s, e) for s, e, p in owned_set if not p}
    needed: list[dict] = []
    skipped_media = 0
    for item in working:
        rel = str(item.get("relative") or "")
        name = str(item.get("name") or Path(rel).name)
        ext = Path(name).suffix.lower()
        ep = maintenance._episode(name)
        part = maintenance._part(name)
        if ep:
            hint_s = maintenance._season_hint(rel)
            s = ep[0] if ep[2] else (hint_s or default_season or ep[0])
            if (int(s), int(ep[1]), part) in owned_set or (
                    ext not in maintenance.MEDIA_EXTS and not part and (int(s), int(ep[1])) in owned_base):
                if ext in maintenance.MEDIA_EXTS:
                    skipped_media += 1
                continue
        elif ext not in maintenance.MEDIA_EXTS and ext not in _SUBTITLE_EXTS:
            # 已有旧集落盘的增量轮次：跳过无集号的海报/说明文本/引流图，避免每更一集重复转存下载。
            continue
        needed.append(item)
    qualities = list(spec.get("qualities") or [])
    if qualities:
        # 1.0.52：同一分享里同一集常有 1080p 与 4K 两套文件——只留一份，按勾选偏好挑（没有勾选的才用其他清晰度），
        # 避免把两套同一集一起转存造成重复文件。
        groups: dict[tuple[int, int, str], list[dict]] = {}
        preserved: list[dict] = []
        for item in needed:
            rel = str(item.get("relative") or "")
            name = str(item.get("name") or Path(rel).name)
            ext = Path(name).suffix.lower()
            ep = maintenance._episode(name)
            if ext in maintenance.MEDIA_EXTS and ep:
                s = ep[0] if ep[2] else (maintenance._season_hint(rel) or default_season or ep[0])
                groups.setdefault((int(s), int(ep[1]), maintenance._part(name)), []).append(item)
            else:
                preserved.append(item)
        chosen_ids: set[int] = {id(x) for x in preserved}
        for items in groups.values():
            if len(items) == 1:
                chosen_ids.add(id(items[0]))
                continue
            def _pref_rank(it: dict) -> tuple[int, int]:
                q = quality_of(str(it.get("relative") or ""))
                if q in qualities:
                    return 0, qualities.index(q)
                if not q:
                    return 1, 0
                return 2, quality_distance({"quality": q}, qualities)
            items_sorted = sorted(items, key=lambda it: (_pref_rank(it), str(it.get("relative") or "")))
            chosen_ids.add(id(items_sorted[0]))
        needed = [x for x in needed if id(x) in chosen_ids]
    needed_media = [
        x for x in needed
        if Path(str(x.get("name") or Path(x["relative"]).name)).suffix.lower() in maintenance.MEDIA_EXTS
    ]
    if not needed_media and skipped_media > 0:
        return [], {"all_owned": True, "no_valid_episodes": False, "skipped_media": skipped_media,
                    "real_coverage": real_coverage, "media_count": total_media}
    return (needed if needed_media else working), {
        "all_owned": False, "no_valid_episodes": False, "skipped_media": skipped_media,
        "real_coverage": real_coverage, "media_count": len(needed_media),
    }


def coverage_end(item: dict) -> int:
    return max([int(x.get("end") or 0) for x in item.get("coverage") or []] or [0])


def _owned_episodes(db: sqlite3.Connection, sub_id: int, location: str | None = None) -> dict[int, set[int]]:
    """已实际入库的季/集；只认文件表，不把片源标题的覆盖范围当已收。"""
    result: dict[int, set[int]] = {}
    for row in db.execute("""SELECT season,episode FROM subscription_files
      WHERE subscription_id=? AND episode>0 AND (? IS NULL OR location=?)""", (sub_id, location, location)).fetchall():
        result.setdefault(int(row["season"] or 1), set()).add(int(row["episode"]))
    return result


def _owned_triples(db: sqlite3.Connection, sub_id: int, location: str | None = None) -> list[list]:
    """已实际入库的 [season, episode, part] 列表，用于转存前差量过滤（兼容综艺上/下分段）。"""
    seen: set[tuple[int, int, str]] = set()
    out: list[list] = []
    for row in db.execute("""SELECT season,episode,name FROM subscription_files
      WHERE subscription_id=? AND episode>0 AND (? IS NULL OR location=?)""", (sub_id, location, location)).fetchall():
        triple = (int(row["season"] or 1), int(row["episode"]), maintenance._part(str(row["name"] or "")))
        if triple not in seen:
            seen.add(triple)
            out.append([triple[0], triple[1], triple[2]])
    return out


def _merge_owned(owned: dict[int, set[int]], extra: dict[int, set[int]]) -> dict[int, set[int]]:
    """把库里的进账并进内存覆盖表：本轮提交的范围只增不减，别被重读覆盖掉。"""
    for season, episodes in extra.items():
        owned.setdefault(int(season), set()).update(int(e) for e in episodes)
    return owned


LATE_SYNC_WAITS = (30, 60, 120)


def _schedule_late_sync(sub_id: int, job_id: int, title: str = "") -> None:
    """转存成功了但网盘索引还没生效：后台隔一会儿再扫几次，扫到就把集数补进卡片。

    1.0.45 之前这种情况要等下一次巡检（默认 60 分钟）才更新，用户看到的是「等待首集」。
    """
    def worker() -> None:
        for wait in LATE_SYNC_WAITS:
            time.sleep(wait)
            try:
                with closing(db_connect()) as db:
                    if not db.execute("SELECT 1 FROM subscriptions WHERE id=?", (sub_id,)).fetchone():
                        return
                import library
                scanned = library.sync(sub_id, load_config(), prune=True)
                count = int(scanned.get("cloud") or 0)
                if count:
                    unit = str(scanned.get("unit") or "集")
                    update_transfer_job(job_id, message=f"转存完成：网盘端已入库 {count} {unit}")
                    # 1.0.50：以前每次补扫成功都泄漏一个没关的 sqlite 连接，长期运行会攒下大量句柄。
                    with closing(db_connect()) as db:
                        record_activity(db, f"{title or scanned.get('title') or ''}：网盘索引已生效，已入库 {count} {unit}".lstrip("："))
                    return
            except Exception as exc:
                log(f"补扫网盘目录失败：{exc}")
    threading.Thread(target=worker, name=f"late-sync-{sub_id}", daemon=True).start()


def _can_probe_share(item: dict) -> bool:
    """当前授权能不能实探这条分享的真实目录（夸克/百度有 Cookie 才算）。"""
    pan = str(item.get("pan_type") or "")
    if pan not in ("quark", "baidu"):
        return False
    try:
        auth = load_auth()
    except Exception:
        return False
    return bool(str((auth.get(pan) or {}).get("cookie") or "").strip())


def _pending_downloads(db: sqlite3.Connection, sub_id: int) -> int:
    """这部剧当前还在排/在下的下载任务数；本地模式下它们还没落库，等于「已占位」。"""
    row = db.execute("""SELECT COUNT(*) n FROM transfer_jobs WHERE subscription_id=?
      AND action='download' AND status IN ('queued','transferring','downloading','cleaning')""",
                     (sub_id,)).fetchone()
    return int(row["n"] or 0) if row else 0


def _pending_episode_coverages(db: sqlite3.Connection, sub_id: int,
                                episode_total: int = 0, sub_season: int | None = None,
                                default_season: int | None = None) -> dict[int, set[int]]:
    """在排/在下的任务已经占了哪些集；巡检时不能把同一范围重复排一遍。

    优先读 resources.coverage_json；raw_title 里“全集”往往没有集数，
    只看标题会把第一条全集漏掉，下一轮又转一次。
    """
    result: dict[int, set[int]] = {}
    jobs = db.execute("""SELECT raw_title,source_url FROM transfer_jobs WHERE subscription_id=?
      AND action IN ('download','transfer')
      AND status IN ('queued','transferring','downloading','cleaning')""",
                      (sub_id,)).fetchall()
    resource_rows = db.execute("""SELECT share_url,coverage_json FROM resources
      WHERE subscription_id=?""", (sub_id,)).fetchall()
    by_url = {}
    for r in resource_rows:
        try:
            cov = json.loads(r["coverage_json"] or "[]")
        except Exception:
            continue
        if cov:
            by_url.setdefault(normalize_share_url(r["share_url"]), []).extend(cov)
    for row in jobs:
        raw_title = row["raw_title"] or ""
        explicit_s = maintenance._season_hint(raw_title)
        coverage = by_url.get(normalize_share_url(row["source_url"] or ""))
        if not coverage:
            coverage = coverage_of(raw_title)
        for part in coverage:
            start = int(part.get("start") or 0)
            end = int(part.get("end") or 0)
            season = int(part.get("season") or 1)
            if not explicit_s and season == 1 and (sub_season or default_season):
                season = int(sub_season or default_season)
            if end >= 999 and episode_total > 0:
                end = episode_total
            if start > 0 and end >= start:
                result.setdefault(season, set()).update(range(start, end + 1))
    return result


def _coverage_complete(owned: dict[int, set[int]], episode_total: int,
                       sub_season: int | None = None) -> bool:
    """已知总集数时，目标季是否已经把 1..total 全部占住（兼容第 2 季等多季追剧）。"""
    if episode_total <= 0:
        return False
    target_season = _effective_season(owned, sub_season)
    return all(n in owned.get(target_season, set()) for n in range(1, episode_total + 1))


def _already_covered(item: dict, owned: dict[int, set[int]], episode_total: int = 0,
                     sub_season: int | None = None) -> bool:
    """候选片源提到的每一集是否都已有实际文件；缺任何一集就允许再转存。"""
    raw_title = str(item.get("raw_title") or "")
    coverage = item.get("coverage") or coverage_of(raw_title)
    if not coverage:
        # 没有集数信息（综艺常用日期命名）：不能凭"已经收过文件"就认定覆盖，
        # 否则第一条转完就把后面更完整的合集全跳过了。
        return False
    explicit_s = maintenance._season_hint(raw_title)
    target_default = _effective_season(owned, sub_season)
    for part in coverage:
        season = int(part.get("season") or 1)
        if not explicit_s and season == 1 and target_default != 1:
            season = target_default
        start = int(part.get("start") or 1)
        end = int(part.get("end") or 0)
        if end >= 999:
            # “全集”常被标成 1-999；已知总集数时按总集数判断，否则无法判断覆盖。
            if episode_total <= 0:
                return False
            end = episode_total
        have = owned.get(season, set())
        if any(number not in have for number in range(start, end + 1)):
            return False
    return True


def coverage_label(coverage: list[dict] | None, title: str = "") -> str:
    """把片源标题里的集数描述变成一句人话：全集 / 全 40 集 / 更新至 24 集。"""
    ends = [int(x.get("end") or 0) for x in coverage or []]
    title = title or ""
    if not ends:
        seasons = re.search(r"全\s*(\d{1,2}|[零〇一二两三四五六七八九十]{1,3})\s*季", title)
        if seasons:
            parsed = maintenance.parse_chinese_int(seasons.group(1))
            return f"全 {parsed or seasons.group(1)} 季"
    unit = "期" if ("期" in title and "集" not in title) else "集"
    has_upto = bool(re.search(r"更(?:新)?(?:至|到)?\s*(?:第\s*)?\d+", title) or _ONGOING_WORDS.search(title))
    full = (bool(re.search(r"全集|全\s*\d{1,3}\s*[集话期]", title)) and not has_upto) or any(x >= 999 for x in ends)
    end = max([x for x in ends if x < 999] or [0])
    if full:
        return f"全 {end} {unit}" if end else "全集"
    return f"更新至 {end} {unit}" if end else ""


def _iter_provider_items(data: dict):
    if isinstance(data, dict) and isinstance(data.get("data"), dict):
        data = data["data"]
    merged = data.get("merged_by_type") if isinstance(data, dict) else None
    if isinstance(merged, dict):
        for pan, items in merged.items():
            for item in items or []:
                if isinstance(item, dict):
                    yield pan, item
        return
    items = data.get("items") or data.get("list") or data.get("results") if isinstance(data, dict) else data
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict):
                yield item.get("pan_type") or item.get("type") or "", item


def candidates_from_response(data: dict, title: str, loose: bool = False) -> list[dict]:
    """把各搜索源的返回转成候选；loose=True 时不做片名匹配，原始命中全收。"""
    out = []
    wanted = re.sub(r"[\s·・_-]+", "", title_core(title)[0]).lower()
    for pan_key, item in _iter_provider_items(data):
        link = item.get("url") or item.get("link") or item.get("share_url") or ""
        if isinstance(link, list):
            link = link[0] if link else ""
        if not str(link).startswith(("http://", "https://")):
            continue
        note = clean_note(item.get("note") or item.get("title") or item.get("name") or "")
        pan = detect_pan(str(link))
        normalized = re.sub(r"[\s·・_-]+", "", note).lower()
        if pan not in DRIVES or is_extra_title(note):
            continue
        if wanted and not loose and not title_is_target(note, wanted):
            continue
        size = item.get("size") or item.get("size_bytes") or 0
        coverage = coverage_of(note)
        size_bytes = int(size) if str(size).isdigit() else 0
        if not size_bytes:
            # Pansou 多数结果不带体积，但标题常写「[1GB集]」；按集数折算成总大小。
            per_episode = per_episode_size_bytes(note)
            if per_episode:
                episodes = coverage_count({"coverage": coverage}) or int(item.get("file_count") or 0) or 1
                size_bytes = per_episode * episodes
        source, source_label = pansou_source(item.get("source") or "")
        out.append({
            "signature": signature(pan, str(link)), "pan_type": pan, "share_url": str(link),
            "passcode": str(item.get("password") or item.get("passcode") or ""),
            "raw_title": note, "quality": quality_of(note), "coverage": coverage,
            "size_bytes": size_bytes,
            "source": source, "source_label": source_label, "source_priority": 1,
            "file_count": int(item.get("file_count") or 0),
            "checked_at": str(item.get("datetime") or ""),
            "trusted": False,
        })
    return out


def http_json(url: str, method: str = "GET", body: dict | None = None,
              headers: dict | None = None, timeout: int = 25) -> dict:
    payload = json.dumps(body).encode() if body is not None else None
    hdrs = dict(headers or {})
    has_ua = any(k.lower() == "user-agent" for k in hdrs)
    req = urllib.request.Request(url, data=payload, method=method, headers=hdrs)
    if payload and not any(k.lower() == "content-type" for k in hdrs):
        req.add_header("Content-Type", "application/json")
    if not has_ua:
        req.add_header("User-Agent", "kuaiying-nas/1.0")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        # 缓存夸克公开接口返回的访客会话标识供后续校验复用
        if "quark.cn" in url:
            try:
                from drives import quark_web as _qweb
                for sc in (resp.headers.get_all("Set-Cookie") or []):
                    m = re.match(r"\s*(__sdid)=([^;]+)", sc)
                    if m:
                        _qweb.remember_anon_cookie(m.group(1), m.group(2))
            except Exception:
                pass
        raw = resp.read().decode("utf-8", "replace")
    return json.loads(raw) if raw.strip() else {}


_SIZE_PROBE_CACHE: dict[str, tuple[float, dict]] = {}
_SIZE_PROBE_LOCK = threading.Lock()
_VIDEO_SUFFIXES = (".mkv", ".mp4", ".ts", ".avi", ".mov", ".wmv", ".flv", ".m4v")


def probe_quark_share(url: str, passcode: str = "", ttl: int = 1800,
                      include_episodes: bool = False, sub_season: int | None = None,
                      qualities: list[str] | None = None, is_movie: bool = False) -> dict:
    """递归读取夸克公开分享目录，返回真实总大小与文件数（可选附带集数覆盖）；无法读取时返回空字典。"""
    q_key = ",".join(qualities or [])
    key = f"{url or ''}|q={q_key}|m={int(bool(is_movie))}" if qualities or is_movie else str(url or "")
    now = time.time()
    with _SIZE_PROBE_LOCK:
        hit = _SIZE_PROBE_CACHE.get(key)
        if hit and now - hit[0] < ttl:
            cached = dict(hit[1])
            if not include_episodes:
                return {"size_bytes": cached["size_bytes"], "file_count": cached["file_count"]}
            return cached
    match = re.search(r"/s/([A-Za-z0-9_-]+)", str(url or ""))
    cookie = str((load_auth().get("quark") or {}).get("cookie") or "")
    if not match or not cookie:
        return {}
    share_id = match.group(1)
    from drives import quark_web as _qweb
    headers = _qweb.anonymous_probe_headers()
    detail_headers = {k: v for k, v in headers.items() if k.lower() != "content-type"}
    try:
        token = http_json(
            "https://drive-h.quark.cn/1/clouddrive/share/sharepage/token?pr=ucpro&fr=pc&uc_param_str=",
            "POST",
            {"pwd_id": share_id, "passcode": passcode or "", "support_visit_limit_private_share": True},
            headers, 12,
        )
        stoken = str((token.get("data") or {}).get("stoken") or "")
        if not stoken:
            return {}
        total = files = 0
        entries: list[dict] = []
        visited: set[str] = set()

        def walk(fid: str, depth: int, prefix: str = "") -> None:
            nonlocal total, files
            if depth > 5 or fid in visited:
                return
            visited.add(fid)
            is_root = "1" if fid == "0" else "0"
            for page in range(1, 12):
                params = urllib.parse.urlencode({
                    "pr": "ucpro", "fr": "pc", "uc_param_str": "", "ver": "2",
                    "pwd_id": share_id, "stoken": stoken,
                    "pdir_fid": fid, "force": "0", "_page": str(page), "_size": "50",
                    "_fetch_banner": is_root, "_fetch_share": is_root,
                    "fetch_relate_conversation": is_root, "_fetch_total": "1",
                    "_sort": "file_type:asc,file_name:asc",
                })
                data = http_json("https://drive-h.quark.cn/1/clouddrive/share/sharepage/detail?" + params,
                                 headers=detail_headers, timeout=12)
                rows = (data.get("data") or {}).get("list") or []
                for row in rows:
                    name = str(row.get("file_name") or "")
                    rel = f"{prefix}/{name}" if prefix else name
                    if row.get("dir") or row.get("file_type") in (0, "0"):
                        walk(str(row.get("fid") or ""), depth + 1, rel)
                    else:
                        files += 1
                        sz = int(row.get("size") or 0)
                        total += sz
                        entries.append({"relative": rel, "name": name, "size": sz})
                if len(rows) < 50:
                    break
        walk("0", 0)
        if not entries:
            return {}
        _, filter_meta = filter_share_entries(
            entries, {"sub_season": sub_season, "qualities": qualities or [], "is_movie": is_movie})
        full_result = {
            "probed": True,
            "size_bytes": total,
            "file_count": files,
            "real_coverage": filter_meta.get("real_coverage") or [],
            "media_count": int(filter_meta.get("media_count") or 0),
            "no_valid_episodes": bool(filter_meta.get("no_valid_episodes")),
        }
        with _SIZE_PROBE_LOCK:
            _SIZE_PROBE_CACHE[key] = (now, dict(full_result))
        if not include_episodes:
            return {"size_bytes": total, "file_count": files}
        return full_result
    except Exception:
        return {}


def probe_baidu_share(url: str, passcode: str = "", ttl: int = 1800,
                      include_episodes: bool = False, sub_season: int | None = None,
                      qualities: list[str] | None = None, is_movie: bool = False) -> dict:
    """递归读取百度公开分享目录元数据，用于连载固定链接更新检测与集数校验。"""
    q_key = ",".join(qualities or [])
    pwd_key = (passcode or "").strip()
    base_key = f"baidu:{url or ''}|p={pwd_key}" if pwd_key else f"baidu:{url or ''}"
    key = f"{base_key}|q={q_key}|m={int(bool(is_movie))}" if qualities or is_movie else base_key
    now = time.time()
    with _SIZE_PROBE_LOCK:
        hit = _SIZE_PROBE_CACHE.get(key)
        if hit and now - hit[0] < ttl:
            cached = dict(hit[1])
            if not include_episodes:
                return {"size_bytes": cached["size_bytes"], "file_count": cached["file_count"]}
            return cached
    try:
        from drives import baidu_web as _bweb
        entries = _bweb.anonymous_probe_share(str(url or ""), passcode or "", max_depth=3)
        if not entries:
            return {}
        total = sum(int(x.get("size") or 0) for x in entries)
        files = len(entries)
        _, filter_meta = filter_share_entries(
            entries, {"sub_season": sub_season, "qualities": qualities or [], "is_movie": is_movie})
        full_result = {
            "probed": True,
            "size_bytes": total,
            "file_count": files,
            "real_coverage": filter_meta.get("real_coverage") or [],
            "media_count": int(filter_meta.get("media_count") or 0),
            "no_valid_episodes": bool(filter_meta.get("no_valid_episodes")),
        }
        with _SIZE_PROBE_LOCK:
            _SIZE_PROBE_CACHE[key] = (now, dict(full_result))
        if not include_episodes:
            return {"size_bytes": total, "file_count": files}
        return full_result
    except Exception:
        return {}


def enrich_candidate_sizes(items: list[dict], limit: int = 8,
                           include_episodes: bool = False, ttl: int = 1800,
                           sub_season: int | None = None,
                           qualities: list[str] | None = None,
                           is_movie: bool = False) -> list[dict]:
    """给最可能入选的夸克/百度片源补真实体积与真实目录集数。

    当 include_episodes=True（自动追剧巡检）时，即使候选已标过体积也会按短 TTL 探查前几条，
    从而及时发现固定分享链接「原地加新集但标题没变」的增量更新，并识破虚标集数的假链接与片头片尾杂项包。
    """
    if include_episodes:
        targets = [x for x in items if x.get("pan_type") in ("quark", "baidu")]
        # 探测前不因未标大小(size_bytes=0)把全集包排到后面，优先探测清晰度吻合、覆盖集数多、最大集号高的候选。
        def _pre_probe_key(x: dict) -> tuple:
            q_tier, q_order = preferred_quality_rank(x, qualities) if qualities else (0, QUALITY_RANK.get(x.get("quality") or "", 9))
            return (1 if q_tier == 3 else 0, q_tier, q_order, source_priority(x),
                    -coverage_count(x), -coverage_end(x), -int(x.get("file_count") or 0))
        targets = sorted(targets, key=_pre_probe_key)[:max(0, limit)]
    else:
        targets = [x for x in items if x.get("pan_type") in ("quark", "baidu")
                   and int(x.get("size_bytes") or 0) <= 0]
        targets = sorted(targets, key=candidate_sort_key)[:max(0, limit)]
    if not targets:
        return items

    def _probe(x: dict) -> dict:
        if x.get("pan_type") == "baidu":
            return probe_baidu_share(x.get("share_url") or "", x.get("passcode") or "",
                                     ttl=ttl, include_episodes=include_episodes,
                                     sub_season=sub_season, qualities=qualities, is_movie=is_movie)
        return probe_quark_share(x.get("share_url") or "", x.get("passcode") or "",
                                 ttl=ttl, include_episodes=include_episodes,
                                 sub_season=sub_season, qualities=qualities, is_movie=is_movie)

    with ThreadPoolExecutor(max_workers=min(2, len(targets))) as pool:
        metas = list(pool.map(_probe, targets))
    for item, meta in zip(targets, metas):
        if not meta:
            continue
        item["size_bytes"] = int(meta.get("size_bytes") or item.get("size_bytes") or 0)
        item["file_count"] = int(meta.get("file_count") or item.get("file_count") or 0)
        if include_episodes and meta.get("probed"):
            item["probed"] = True
            if meta.get("no_valid_episodes"):
                item["no_valid_episodes"] = True
                item["coverage"] = []
            elif meta.get("real_coverage"):
                # 用分享目录内真实视频文件解析出的集数覆盖标题猜测，根治虚标集数与固定目录原地更新。
                item["coverage"] = meta["real_coverage"]
            elif not is_movie:
                # 实探过目录但未认出任何集数（例如只有无集号文件或空目录）：不能再保留标题虚标的集数范围！
                item["coverage"] = []
    return items


def douban_search(title: str, limit: int = 20, ttl: int = 600) -> list[dict]:
    """豆瓣影片搜索（手机端 rexxar 接口）：返回海报、评分和片名候选。"""
    key = (title or "").strip().lower()
    if not key:
        return []
    now = time.time()
    with _DOUBAN_LOCK:
        hit = _DOUBAN_CACHE.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
        for old in [k for k, v in _DOUBAN_CACHE.items() if now - v[0] > ttl * 6]:
            _DOUBAN_CACHE.pop(old, None)
    url = DOUBAN_SEARCH_API + "?" + urllib.parse.urlencode({"q": title, "type": "movie", "count": limit})
    data = http_json(url, headers={
        "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                      "AppleWebKit/605.1.15 Mobile/15E148",
        "Referer": "https://m.douban.com/movie/",
        "Accept": "application/json",
    }, timeout=12)
    items = ((data.get("subjects") or {}).get("items") or [])
    out = []
    for item in items:
        target = item.get("target") or {}
        if not isinstance(target, dict) or not target.get("id"):
            continue
        # 豆瓣搜索会混进「剧集榜」「片单」「演员」等条目，只保留电影与剧集本身。
        kind = str(item.get("target_type") or "").strip().lower()
        subtitle = str(target.get("card_subtitle") or "").strip()
        if kind and kind not in ("movie", "tv"):
            continue
        if not kind and "人关注" in subtitle:
            continue
        parts = [p.strip() for p in subtitle.split("/") if p.strip()]
        year = next((p for p in parts if re.fullmatch(r"(?:19|20)\d{2}", p)), "")
        region = next((p for p in parts if p != year and ("中国" in p or "美国" in p or "日本" in p
                        or "韩国" in p or "港" in p or "台" in p or "英" in p or "法" in p
                        or "泰" in p or "印度" in p or "地区" == p)), "")
        genre = next((p for p in parts if p not in (year, region)), "")
        rating = target.get("rating") or {}
        score = rating.get("value")
        inferred_kind = kind if kind in ("movie", "tv") else (
            "tv" if re.search(r"集|季|真人秀|脱口秀", subtitle) else "movie")
        out.append({
            "id": str(target.get("id")),
            "title": str(target.get("title") or "").strip(),
            "kind": inferred_kind,
            "subtitle": subtitle,
            "year": year,
            "region": region,
            "genre": genre,
            "cover": str(target.get("cover_url") or ""),
            "rating": f"{score:.1f}" if isinstance(score, (int, float)) and score else "",
            "rating_count": rating.get("count") or 0,
            "url": f"https://movie.douban.com/subject/{target.get('id')}/",
        })
    with _DOUBAN_LOCK:
        _DOUBAN_CACHE[key] = (now, out)
    return out


_DOUBAN_CONFLICT_CACHE: dict[str, tuple[float, bool]] = {}
_DOUBAN_CONFLICT_LOCK = threading.Lock()


def douban_same_title_conflict(title: str, douban_id: str, ttl: int = 6 * 3600) -> bool:
    """豆瓣里是否还存在同名但不同作品的条目（1.0.66）。

    例如《繁花》既有剧集，也有同名电影/短剧。strict（默认，same_name_sync=False）时，
    没有豆瓣编号的片源（Pansou 等）在存在同名作品的情况下无法确认是不是本剧，一律不采用；
    豆瓣接口不可用或条目没配豆瓣 ID 时返回 False，不阻断正常追剧。
    """
    douban_id = str(douban_id or "").strip()
    wanted = title_fold(title)
    if not wanted or not douban_id:
        return False
    key = f"{wanted}|{douban_id}"
    now = time.time()
    with _DOUBAN_CONFLICT_LOCK:
        hit = _DOUBAN_CONFLICT_CACHE.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
    conflict = False
    try:
        for row in douban_search(title):
            if str(row.get("kind") or "") not in ("tv", "movie"):
                continue
            if title_fold(str(row.get("title") or "")) != wanted:
                continue
            rid = str(row.get("id") or "").strip()
            if rid and rid != douban_id:
                conflict = True
                break
    except Exception:
        conflict = False
    with _DOUBAN_CONFLICT_LOCK:
        if len(_DOUBAN_CONFLICT_CACHE) > 500:
            for old_key in [k for k, v in _DOUBAN_CONFLICT_CACHE.items() if now - v[0] > ttl]:
                _DOUBAN_CONFLICT_CACHE.pop(old_key, None)
        _DOUBAN_CONFLICT_CACHE[key] = (now, conflict)
    return conflict


def candidate_matches_douban(row: dict, douban_id: str, title: str = "", strict: bool = True) -> bool:
    """片源候选是否属于指定的豆瓣条目（1.0.66：追剧默认不同步同名剧）。

    strict=True（默认，same_name_sync 关闭）时：
    - 候选自带豆瓣编号（快搜目录）：必须与追剧条目的豆瓣编号一致，不同一律拒绝；
    - 候选没有豆瓣编号（Pansou 等）：只要豆瓣里存在同名不同作品，就无法确认身份，拒绝。
    strict=False（用户主动开启 same_name_sync）或追剧条目没有豆瓣编号时：不做身份过滤。
    """
    douban_id = str(douban_id or "").strip()
    if not douban_id or not strict:
        return True
    other_id = str((row or {}).get("douban_id") or "").strip()
    if other_id:
        return other_id == douban_id
    return not douban_same_title_conflict(title, douban_id)


_DOUBAN_TOTAL_CACHE: dict[str, tuple[float, int]] = {}
_DOUBAN_KIND_CACHE: dict[str, str] = {}
_DOUBAN_TOTAL_LOCK = threading.Lock()


def douban_episode_total(douban_id: str) -> int:
    """豆瓣详情里的总集数；电影或接口失败返回 0。"""
    douban_id = str(douban_id or "").strip()
    if not douban_id:
        return 0
    now = time.time()
    with _DOUBAN_TOTAL_LOCK:
        hit = _DOUBAN_TOTAL_CACHE.get(douban_id)
        if hit and now - hit[0] < 6 * 3600:
            return hit[1]
        if len(_DOUBAN_TOTAL_CACHE) > 1000:
            stale = [k for k, v in _DOUBAN_TOTAL_CACHE.items() if now - v[0] > 24 * 3600]
            for old in stale:
                _DOUBAN_TOTAL_CACHE.pop(old, None)
                _DOUBAN_KIND_CACHE.pop(old, None)
    headers = {
        "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                      "AppleWebKit/605.1.15 Mobile/15E148",
        "Referer": "https://m.douban.com/",
        "Accept": "application/json",
    }
    total = 0
    detected_kind = ""
    for kind in ("tv", "movie"):
        try:
            data = http_json(f"https://m.douban.com/rexxar/api/v2/{kind}/{douban_id}?for_mobile=1",
                             headers=headers, timeout=12)
            total = int(data.get("episodes_count") or 0)
            if total:
                detected_kind = "tv"
                break
            if data.get("id") and (str(data.get("type") or "") == "movie" or str(data.get("subtype") or "") == "movie"):
                detected_kind = "movie"
        except Exception:
            continue
    with _DOUBAN_TOTAL_LOCK:
        _DOUBAN_TOTAL_CACHE[douban_id] = (now, total)
        if detected_kind:
            _DOUBAN_KIND_CACHE[douban_id] = detected_kind
    return total


def search_one(service, title: str, drives: list[str], timeout: int,
               loose: bool = False) -> list[dict]:
    if isinstance(service, str):
        service = {"url": service}
    base = str(service.get("url") or "").strip()
    if not base:
        return []
    if "{query}" in base:
        url = base.replace("{query}", urllib.parse.quote(title))
    else:
        endpoint = base.rstrip("/")
        if not endpoint.endswith("/api/search"):
            endpoint += "/api/search"
        # Pansou 的契约参数是 cloud_types；部分版本不过滤，客户端仍会按真实链接再筛一遍。
        url = endpoint + "?" + urllib.parse.urlencode({"kw": title, "cloud_types": ",".join(drives)})
    headers = dict(service.get("headers") or {})
    if service.get("token"):
        headers["Authorization"] = "Bearer " + str(service["token"])
    data = http_json(url, headers=headers, timeout=timeout)
    return candidates_from_response(data, title, loose=loose)


_PANSOU_HEALTH: dict[str, tuple[float, dict]] = {}
_HEALTH_LOCK = threading.Lock()


def pansou_health(service, ttl: int = 300) -> dict:
    """读 Pansou 的 /api/health，判断 TG 频道是否连通。

    频道挂了只代表频道类资源（光鸭等）没有产出，插件仍在工作，
    所以 status=failing 不能当成「服务不可用」。
    """
    if isinstance(service, str):
        service = {"url": service}
    base = str(service.get("url") or "").strip().rstrip("/")
    if not base:
        return {}
    now = time.time()
    with _HEALTH_LOCK:
        hit = _PANSOU_HEALTH.get(base)
        if hit and now - hit[0] < ttl:
            return dict(hit[1])
    try:
        data = http_json(base + "/api/health", timeout=2)
        tg = data.get("tg") or {}
        live = data.get("liveness") or {}
        info = {
            "ok": True,
            "status": str(data.get("status") or ""),
            "tg_reachable": bool(tg.get("reachable")),
            "channel_total": int(live.get("channel_total") or 0),
            "plugin_total": int(live.get("plugin_total") or data.get("plugin_count") or 0),
            "reason": str(tg.get("reason") or "")[:160],
        }
    except Exception as exc:
        info = {"ok": False, "error": str(exc)[:160]}
    with _HEALTH_LOCK:
        _PANSOU_HEALTH[base] = (now, dict(info))
    return info


def search_health_warning(services: list) -> str:
    """频道全挂时给一句准确解释，避免把「频道没产出」误报成「没有资源」。"""
    for service in services:
        info = pansou_health(service)
        if info.get("ok") and not info.get("tg_reachable") \
                and int(info.get("channel_total") or 0) == 0:
            return ("搜片服务的 TG 频道未连通（channel_total=0），频道类资源（含光鸭）"
                    "暂时搜不到；插件源仍在工作，稍后会自动重试")
    return ""


def _search_services(cfg: dict) -> list:
    services, seen = [], set()
    for service in list(cfg.get("internal_search_services") or []) + list(cfg.get("search_services") or []):
        key = json.dumps(service, sort_keys=True, ensure_ascii=False) if isinstance(service, dict) else str(service)
        if key in seen:
            continue
        seen.add(key)
        services.append(service)
    return services


def all_results(title: str, cfg: dict, budget: float = 24.0) -> tuple[list[dict], str]:
    """不过滤片名、清晰度和有效期，把各源的原始命中全倒出来，给「搜不到时」兜底。

    只做两件确定性的事：剥掉类型词多查一轮、按分享链接去重。
    返回 ``(rows, error)``：搜索源全部不可用时 error 里带一句人话，
    页面据此区分「真没有片源」和「搜索服务挂了」。总耗时受 budget 限制，
    不会再出现源停机后转两分钟才回空结果的情况。
    """
    title = str(title or "").strip()
    if not title:
        return [], ""
    cfg = dict(cfg, _deadline=min(float(cfg.get("_deadline") or float("inf")), time.monotonic() + budget))
    queries = title_variants(title)
    found: dict[str, dict] = {}
    errors: list[str] = []
    started = time.monotonic()
    if cfg.get("kuaisou_enabled", True):
        try:
            import kuaisou
            for query in queries:
                if time.monotonic() - started > budget:
                    break
                for row in kuaisou.search_all(query, cfg):
                    found.setdefault(row["signature"], row)
        except Exception as exc:
            log(f"放出全部结果时内置搜片源不可用：{exc}")
            errors.append(f"搜片源：{exc}")
    per_request = max(3, min(MAX_SEARCH_TIMEOUT, int(cfg.get("request_timeout", 25))))
    services = _search_services(cfg)
    for service in services:
        for query in queries:
            left = budget - (time.monotonic() - started)
            if left <= 1:
                errors.append(f"搜索服务响应超时（已等 {int(time.monotonic() - started)} 秒）")
                break
            try:
                rows = search_one(service, query, list(DRIVES), int(min(per_request, left)), loose=True)
            except Exception as exc:
                log(f"放出全部结果时搜索源失败：{exc}")
                errors.append("搜索服务无响应，请检查内置搜片服务或稍后重试" if _is_timeout(exc) else str(exc))
                continue
            for row in rows:
                found.setdefault(row["signature"], row)
    rows = list(found.values())
    rows.sort(key=lambda x: (-int(x.get("file_count") or 0), -int(x.get("size_bytes") or 0)))
    if rows:
        return rows[:300], ""
    warning = search_health_warning(services) if time.monotonic() < cfg["_deadline"] else ""
    if warning:
        errors.append(warning)
    return [], "；".join(dict.fromkeys(errors))


def _is_timeout(exc: Exception) -> bool:
    text = str(exc).lower()
    return "timed out" in text or "timeout" in text


def _dedupe_key(row: dict) -> tuple:
    note = re.sub(r"https?://\S+", " ", str(row.get("raw_title") or ""))
    note = re.sub(r"[\[\]【】()（）{}<>《》]", " ", note).lower()
    note = re.sub(r"[\s._·・:：\-]+", "", note)
    coverage = json.dumps(row.get("coverage") or [], ensure_ascii=False, sort_keys=True)
    if not note:
        return "__signature__", row.get("signature") or id(row), coverage
    return note, row.get("quality") or "", coverage


def dedupe_candidates(rows: list[dict], preferred_drive: str = "",
                      preferred_qualities: list[str] | None = None) -> list[dict]:
    """同一条片名/清晰度/集数覆盖的多条分享，只留体积合理、优先清晰度与网盘那份。"""
    best: dict[tuple, dict] = {}
    for row in rows:
        key = _dedupe_key(row)
        current = best.get(key)
        if current is None:
            best[key] = row
            continue
        def score(item):
            q_rank = (preferred_quality_rank(item, preferred_qualities)
                      if preferred_qualities is not None
                      else (0, QUALITY_RANK.get(item.get("quality"), 99)))
            return (-(1 if q_rank[0] == 3 else 0),
                    -candidate_rank_size_tier(item),
                    -q_rank[0],
                    0 if is_dual_quality(str(item.get("raw_title") or "")) else 1,
                    -source_priority(item),
                    int(item.get("size_bytes") or 0) > 0,
                    int(item.get("size_bytes") or 0),
                    1 if item.get("pan_type") == preferred_drive else 0,
                    -q_rank[1])
        if score(row) > score(current):
            best[key] = row
    return list(best.values())


def fast_search(title: str, cfg: dict, douban_id: str = "") -> list[dict]:
    """只取内部片源 Provider 的快速结果，先让页面有片可看；Pansou 由后续请求补全。"""
    if not cfg.get("kuaisou_enabled", True):
        return []
    cfg = dict(cfg, _deadline=min(float(cfg.get("_deadline") or float("inf")), time.monotonic() + SEARCH_BUDGET))
    import kuaisou
    wanted = list(cfg.get("qualities") or ["1080p"])
    rows = []
    for row in kuaisou.search(title, douban_id, cfg):
        if row["pan_type"] not in cfg["source_drives"]:
            continue
        # 1.0.52：清晰度只参与排序，不再丢行。
        rows.append(row)
    preferred_drive = str(cfg.get("target_drive") or "")
    rows = dedupe_candidates(rows, preferred_drive, wanted)
    if douban_id:
        strict = not bool(cfg.get("same_name_sync", False))
        rows = [r for r in rows if candidate_matches_douban(r, douban_id, title, strict)]
    rows.sort(key=lambda r: candidate_sort_key(r, preferred_qualities=wanted, preferred_drive=preferred_drive))
    return rows


def aggregate_search(title: str, cfg: dict, with_meta: bool = False, douban_id: str = "",
                     include_fast: bool = True):
    """先查内部片源 Provider，再查 Pansou 聚合；失败或空结果自动降级。

    确定性去重永远先跑；1.0.52 起勾选清晰度只是偏好排序（勾选的在前、其他清晰度在后，不会再被丢掉）；
    可选 AI 清洗只在配置了接口后做软过滤。
    """
    cfg = dict(cfg, _deadline=min(float(cfg.get("_deadline") or float("inf")), time.monotonic() + SEARCH_BUDGET))
    wanted_qualities = list(cfg.get("qualities") or ["1080p"])
    found: dict[str, dict] = {}
    filtered_higher_sigs: set[str] = set()
    errors = []
    kuaisou_count = 0
    kuaisou_error = ""
    if include_fast and cfg.get("kuaisou_enabled", True):
        try:
            import kuaisou
            for row in kuaisou.search(title, douban_id, cfg):
                if row["pan_type"] not in cfg["source_drives"]:
                    continue
                # 1.0.52：勾选清晰度只是偏好，不再丢弃未勾选清晰度/高码率的结果。
                found.setdefault(row["signature"], row)
                kuaisou_count += 1
        except Exception as exc:
            # 1.0.51：内置快搜是可选的加速源，连不上/超时就静默回退 Pansou：
            # 不写日志、也不计入「搜索源不可用」，只在 meta.kuaisou.error 里留痕给调试接口看。
            kuaisou_error = str(exc)
    # 「片名 + 空格 + 类型」是常见写法：先用原串查，结果太少再用空格前的片名补搜。
    variants = title_variants(title)
    plain = variants[1] if len(variants) > 1 else title
    services = []
    seen_services = set()
    for service in list(cfg.get("internal_search_services") or []) + list(cfg.get("search_services") or []):
        service_key = json.dumps(service, sort_keys=True, ensure_ascii=False) if isinstance(service, dict) else str(service)
        if service_key in seen_services:
            continue
        seen_services.add(service_key)
        services.append(service)
    timed_out = False
    for query in variants:
        for service in services:
            left = cfg["_deadline"] - time.monotonic()
            if left <= 1:
                errors.append(f"搜索服务响应超时（已等 {int(SEARCH_BUDGET)} 秒）")
                timed_out = True
                break
            try:
                rows = search_one(service, query, cfg["source_drives"],
                                  int(min(cfg.get("request_timeout", 25), MAX_SEARCH_TIMEOUT, left)))
            except Exception as exc:  # 单服务失败不阻断后续服务
                errors.append(f"{service.get('name') if isinstance(service, dict) else service}: {exc}")
                continue
            for row in rows:
                if row["pan_type"] not in cfg["source_drives"]:
                    continue
                found.setdefault(row["signature"], row)
            available = {r.get("quality") for r in found.values() if r["pan_type"] in cfg["source_drives"]}
            # 快搜开启时始终补查 Pansou，避免快搜只有一两条就提前截断。
            if not (include_fast and cfg.get("kuaisou_enabled", True)) and found and set(wanted_qualities).issubset(available):
                break
        if timed_out:
            break
        # 结果够就用原串收工；只有少得可怜时才退到更宽松的片名再查一轮。
        if len(found) >= MIN_RESULTS_PER_SEARCH:
            break
    if not services and not (include_fast and cfg.get("kuaisou_enabled", True)):
        raise RuntimeError("还没有可用的搜索源：内置搜片服务未就绪")
    warning = search_health_warning(services) if not found and not filtered_higher_sigs and time.monotonic() < cfg["_deadline"] else ""
    if not found and not filtered_higher_sigs and errors:
        # 预算耗尽时 search_health_warning 可能来不及探测，不能让前端看到
        # searching=false + 0 条 + 空 resource_error 的“假成功”。
        detail = "；".join(dict.fromkeys(
            str(x) for x in errors if x is not None and str(x).strip()))
        warning = warning or ("部分搜索源暂时不可用：" + detail[:500])
        log("部分聚合服务不可用：" + detail)
    merged = list(found.values())
    for row in merged:
        row.setdefault("coverage_label", coverage_label(row.get("coverage"), row.get("raw_title") or ""))
    before = len(merged)
    merged = dedupe_candidates(merged, str(cfg.get("target_drive") or ""), wanted_qualities)
    deduped_count = len(merged)
    same_name_dropped = 0
    if douban_id:
        # 1.0.66：追剧默认不同步同名剧——只留能确认属于所选豆瓣条目的片源。
        strict = not bool(cfg.get("same_name_sync", False))
        kept = [r for r in merged if candidate_matches_douban(r, douban_id, title, strict)]
        same_name_dropped = len(merged) - len(kept)
        merged = kept
    meta = {"dedupe_before": before, "dedupe_removed": before - deduped_count,
            # 1.0.52：清晰度不再被过滤（只排序），保留字段兼容老前端。
            "filtered_quality": 0,
            "same_name_dropped": same_name_dropped,
            "kuaisou": {"used": kuaisou_count, "error": kuaisou_error},
            "warning": warning,
            "errors": list(dict.fromkeys(
                str(x) for x in errors if x is not None and str(x).strip())),
            "ai": {"used": False, "before": len(merged), "after": len(merged),
                   "dropped": 0, "error": ""}}
    merged, ai_meta = ai.clean_candidates(plain or title, merged, cfg)
    meta["ai"] = ai_meta
    preferred_drive = str(cfg.get("target_drive") or "")
    merged.sort(key=lambda r: candidate_sort_key(r, preferred_qualities=wanted_qualities, preferred_drive=preferred_drive))
    return (merged, meta) if with_meta else merged


def verify_link(pan: str, url: str, passcode: str = "") -> bool:
    if pan not in DRIVES or detect_pan(url) != pan or urllib.parse.urlparse(url).scheme not in ("http", "https"):
        return False
    from drives import quark_web as _qweb
    if pan == "quark":
        match = re.search(r"/s/([A-Za-z0-9_-]+)", url or "")
        if not match:
            return False
        try:
            data = http_json(
                "https://drive-h.quark.cn/1/clouddrive/share/sharepage/token?pr=ucpro&fr=pc&uc_param_str=",
                "POST",
                {"pwd_id": match.group(1), "passcode": passcode or "", "support_visit_limit_private_share": True},
                _qweb.anonymous_probe_headers(), 12,
            )
            expired = (data.get("data") or {}).get("expired_at")
            return data.get("code") == 0 and bool(data.get("data")) and not (
                isinstance(expired, (int, float)) and expired < time.time() * 1000)
        except Exception:
            return False
    if pan == "baidu":
        from drives import baidu_web as _bweb
        return _bweb.anonymous_verify_share(url, passcode or "", timeout=12.0)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": _qweb.CHROME_UA})
        with urllib.request.urlopen(req, timeout=12) as resp:
            final_url = str(resp.geturl() or "")
            html = resp.read(30000).decode("utf-8", "replace")
        if "/error/" in final_url or "share_nofound" in html:
            return False
        return not any(x in html for x in ("分享已失效", "分享不存在", "取消分享", "页面不存在", "已过期"))
    except Exception:
        return False


_VERIFY_LINK_CACHE: dict[str, tuple[float, bool]] = {}
_VERIFY_LINK_LOCK = threading.Lock()


def cached_verify_link(pan: str, url: str, passcode: str = "", ttl: int = 900) -> bool:
    sig = signature(pan, url)
    pwd = (passcode or "").strip()
    cache_key = f"{sig}|pwd={pwd}" if pwd else sig
    now = time.time()
    with _VERIFY_LINK_LOCK:
        hit = _VERIFY_LINK_CACHE.get(cache_key)
        if hit and now - hit[0] < ttl:
            return hit[1]
    ok = verify_link(pan, url, passcode)
    with _VERIFY_LINK_LOCK:
        _VERIFY_LINK_CACHE[cache_key] = (now, ok)
        if len(_VERIFY_LINK_CACHE) > 5000:
            stale = [k for k, v in _VERIFY_LINK_CACHE.items() if now - v[0] > 3600]
            for old in stale:
                _VERIFY_LINK_CACHE.pop(old, None)
    return ok


def save_to_drive(drive: str, candidate: dict, title: str, cfg: dict) -> dict:
    scripts = {"quark": "qshare.py", "guangya": "gy_share.py", "baidu": "baidu_share.py"}
    if drive not in scripts or detect_pan(candidate.get("share_url") or "") != drive:
        raise ValueError("分享所属网盘与接收网盘不一致")
    cmd = [sys.executable, str(BASE_DIR / scripts[drive]), "--url", candidate["share_url"],
           "--title", title + (" " + candidate["quality"] if candidate.get("quality") else ""),
           "--folder", cfg.get("save_root") or "/快影自动追剧", "--no-share"]
    passcode = candidate.get("passcode") or ""
    if passcode:
        cmd += ["--passcode" if drive != "guangya" else "--code", passcode]
    filter_spec = cfg.get("_filter_spec")
    if filter_spec and drive in ("quark", "baidu"):
        cmd += ["--filter-json", json.dumps(filter_spec, ensure_ascii=False)]
    sub_env = auth_env()
    proc = subprocess.run(cmd, cwd=BASE_DIR, env=sub_env, capture_output=True,
                          text=True, encoding="utf-8", errors="replace", timeout=900)
    lines = [x for x in proc.stdout.splitlines() if x.strip()]
    try:
        result = json.loads(lines[-1]) if lines else {"ok": False, "error": proc.stderr[-1000:]}
    except json.JSONDecodeError:
        result = {"ok": False, "error": (proc.stdout + proc.stderr)[-1500:]}
    if not result.get("ok"):
        raise RuntimeError(humanize_drive_error(str(result.get("error") or result.get("stage") or result))[:300])
    out = {"drive": drive, "share_url": "",
           "passcode": "",
           "folder": result.get("folder") or cfg.get("save_root") or ""}
    if result.get("real_coverage") is not None:
        out["real_coverage"] = result.get("real_coverage") or []
    if result.get("no_valid_episodes"):
        out["no_valid_episodes"] = True
    if result.get("skipped_all_owned"):
        out["skipped_all_owned"] = True
        out["folder"] = result.get("folder") or ""
        out["real_coverage"] = result.get("real_coverage") or []
    if result.get("flattened"):
        # 分享子目录在网盘建不出来，文件平铺到了上一级目录；任务卡上要说明，不能让用户以为丢了集。
        out["flattened"] = [str(x) for x in result["flattened"]]
    return out


def store_resources(db: sqlite3.Connection, sub_id: int, candidates: list[dict], verify: bool) -> list[dict]:
    valid_items = [item for item in candidates if item.get("pan_type") in DRIVES]
    if not valid_items:
        return []
    if not db.execute("SELECT 1 FROM subscriptions WHERE id=?", (sub_id,)).fetchone():
        return []

    def _check_one(item: dict) -> bool:
        if not verify or (item.get("source") == SOURCE_KUAISOU and item.get("trusted")):
            return True
        try:
            return cached_verify_link(item["pan_type"], item["share_url"], item.get("passcode") or "")
        except Exception:
            return False

    if verify and len(valid_items) > 1:
        with ThreadPoolExecutor(max_workers=min(3, len(valid_items))) as pool:
            statuses = list(pool.map(_check_one, valid_items))
    else:
        statuses = [_check_one(item) for item in valid_items]

    if not db.execute("SELECT 1 FROM subscriptions WHERE id=?", (sub_id,)).fetchone():
        return []

    kept = []
    for item, active in zip(valid_items, statuses):
        if not db.execute("SELECT 1 FROM subscriptions WHERE id=?", (sub_id,)).fetchone():
            break
        previous = db.execute("SELECT id,coverage_json,file_count,content_version,availability FROM resources WHERE subscription_id=? AND signature=?",
                              (sub_id, item["signature"])).fetchone()
        version = content_version(item)
        availability = "active" if active else "dead"
        if previous:
            old_version = previous["content_version"] or content_version({
                "coverage": json.loads(previous["coverage_json"] or "[]"), "file_count": previous["file_count"]})
            if old_version != version:
                # 1.0.53：只有实探到真实目录内容变化（原地加新集/换片）才算「内容变了」。
                # 搜索结果带回来的标题元数据（未实探）常与库里的实探结果对不上——以前会清空 transferred_at、
                # 把 oversize 冲回 active，导致同一条片源每小时重复转存 / 偏大死循环。
                if item.get("probed"):
                    db.execute("UPDATE resources SET transferred_at=NULL WHERE id=?", (previous["id"],))
                elif previous["availability"] == "oversize":
                    availability = "oversize"
            elif previous["availability"] == "oversize":
                # 转存后实测超大盘的资源，内容没变就继续保持降权，别每小时重复转存一遍。
                availability = "oversize"
        clean_label = public_source_label(item.get("source"), item.get("source_label"))
        try:
            db.execute("""INSERT INTO resources(subscription_id,signature,pan_type,share_url,passcode,raw_title,
              quality,coverage_json,availability,source,source_label,file_count,content_version,last_checked_at)
              VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)
              ON CONFLICT(subscription_id,signature) DO UPDATE SET share_url=excluded.share_url,passcode=excluded.passcode,
              raw_title=excluded.raw_title,quality=excluded.quality,coverage_json=excluded.coverage_json,
              availability=excluded.availability,source=excluded.source,source_label=excluded.source_label,
              file_count=excluded.file_count,content_version=excluded.content_version,last_checked_at=CURRENT_TIMESTAMP""",
              (sub_id, item["signature"], item["pan_type"], item["share_url"], item.get("passcode") or "",
               item.get("raw_title") or "", item.get("quality"), json.dumps(item.get("coverage") or []),
               availability, item.get("source") or "", clean_label,
                int(item.get("file_count") or 0), version))
            db.commit()
        except sqlite3.IntegrityError:
            # 追剧在写入瞬间被移除（外键级联已删），直接安全中止。
            break
        if active and availability == "active":
            kept.append(item)
    return kept


def authorized_source_drives() -> list[str]:
    """后台追剧也只搜索已授权网盘，和网页搜索保持一致。"""
    import auth
    drives = []
    for drive in DRIVES:
        try:
            if auth.configured(drive):
                drives.append(drive)
        except Exception:
            continue
    return drives


MAX_FIRST_ROUNDS = 5
MAX_CANDIDATES_PER_ROUND = 5
# 一次搜索拿到这么多条就不再用更宽松的关键词补搜；少于这数才把「空格前的片名」当备选再查。
MIN_RESULTS_PER_SEARCH = 5
# 没有集数信息、或标成“全集/1-999”的片源无法判断重复，每轮最多提交一条；
# 多条同时转存会生成“下载 15/16”这类重复任务。
MAX_UNLABELED_PER_ROUND = 1
# 同一轮里连续转存失败（最常见是网盘满）不要挨个把候选试一遍：
# 连挂两条就停下，留一条日志，别在网盘里留一串空目录。
MAX_CONSECUTIVE_FAILURES = 2
# 本地模式下转存失败是在后台线程里发生的，巡检看不到失败原因；同一条链接 1 小时内失败这么多次
# 就先别再自动提交了（实测一次接口 400 会连续生成 5 条相同的失败任务），等用户手动重试或下一周期。
MAX_RECENT_TRANSFER_FAILURES = 2


def _recent_within_minutes(job_id: int, minutes: int, db: sqlite3.Connection) -> bool:
    row = db.execute("SELECT created_at >= datetime('now', ?) ok FROM transfer_jobs WHERE id=?",
                     (f"-{int(minutes)} minutes", int(job_id))).fetchone()
    return bool(row and row["ok"])


MAX_RECENT_DL_FAILURES = 3
RECENT_DL_FAILURE_WINDOW_MINUTES = 60


def _recent_download_failures(db: sqlite3.Connection, sub_id: int, share_url: str) -> int:
    row = db.execute("""SELECT COUNT(*) n FROM transfer_jobs WHERE subscription_id=? AND action='download'
      AND source_url=? AND status='error' AND cancel_requested=0 AND error NOT LIKE '%片源过大%'
      AND error NOT LIKE '%执行已中断%' AND created_at >= datetime('now', ?)""",
      (sub_id, share_url, f"-{RECENT_DL_FAILURE_WINDOW_MINUTES} minutes")).fetchone()
    return int(row["n"] or 0) if row else 0


def missing_episodes_text(owned: dict[int, set[int]], episode_total: int,
                          sub_season: int | None = None, max_parts: int = 6) -> str:
    """已知总集数时，把缺的集号压成「3-5、7」这样的人话；无法判断时返回空串。"""
    if episode_total <= 0:
        return ""
    season = _effective_season(owned, sub_season)
    have = owned.get(season, set()) or set()
    missing = [n for n in range(1, int(episode_total) + 1) if n not in have]
    if not missing:
        return ""
    if len(missing) >= int(episode_total):
        return "1-" + str(episode_total)
    parts, start, prev = [], missing[0], missing[0]
    for number in missing[1:] + [None]:
        if number is not None and number == prev + 1:
            prev = number
            continue
        parts.append(str(start) if start == prev else f"{start}-{prev}")
        if number is not None:
            start = prev = number
    if len(parts) > max_parts:
        tail = f" 等 {len(missing)} 集" if len(missing) else ""
        return "、".join(parts[:max_parts]) + tail
    return "、".join(parts)


_VARIETY_DATE_RE = re.compile(r"(?:20\d{2})[\s._/\-]?(?:0[1-9]|1[0-2])[\s._/\-]?(?:0[1-9]|[12]\d|3[01])")


def _variety_dates(text: str) -> set[str]:
    return {re.sub(r"\D+", "", m.group(0)) for m in _VARIETY_DATE_RE.finditer(str(text or ""))}


def _explicit_full_total(db: sqlite3.Connection, sub_id: int) -> int:
    """豆瓣无总集数时，若活跃片源明确标有『全 N 集』（非更新至 N 集、非 999），提取一致的完结集数。"""
    full_totals: set[int] = set()
    max_any_end = 0
    for row in db.execute("SELECT raw_title,coverage_json FROM resources WHERE subscription_id=? AND availability='active'",
                          (sub_id,)).fetchall():
        raw = str(row["raw_title"] or "")
        try:
            cov = json.loads(row["coverage_json"] or "[]")
        except Exception:
            cov = []
        for part in cov:
            end = int(part.get("end") or 0)
            if 0 < end < 999:
                max_any_end = max(max_any_end, end)
        if re.search(r"更(?:新)?(?:至|到)?\s*(?:第\s*)?\d+", raw) or _ONGOING_WORDS.search(raw):
            continue
        m = re.search(r"全\s*(\d{1,3})\s*[集话期]", raw)
        if m and 0 < int(m.group(1)) < 500:
            full_totals.add(int(m.group(1)))
    if len(full_totals) == 1:
        n = next(iter(full_totals))
        if n >= max_any_end:
            return n
    return 0


def missing_episode_gain(item: dict, owned: dict[int, set[int]], episode_total: int = 0,
                         sub_season: int | None = None) -> tuple[int, int]:
    """返回 (该候选能新增补齐的缺失集数, 与已有集数的重叠集数)。

    让候选按『当前最能补齐缺集』动态挑选：已有 1..7 与 12..15 时，含 8..11 的片源收益为 4，
    必定排在只含 12..15（收益 0）或单集片源前面；收益相同时优先选重叠更少的分段包。
    """
    raw_title = str(item.get("raw_title") or "")
    coverage = item.get("coverage") or coverage_of(raw_title)
    if not coverage:
        return 0, 0
    explicit_s = maintenance._season_hint(raw_title)
    target_default = _effective_season(owned, sub_season)
    gain = overlap = 0
    seen: set[tuple[int, int]] = set()
    for part in coverage:
        season = int(part.get("season") or 1)
        if not explicit_s and season == 1 and target_default != 1:
            season = target_default
        start = int(part.get("start") or 1)
        end = int(part.get("end") or 0)
        if end >= 999:
            if episode_total <= 0:
                return 1, 0
            end = episode_total
        if end < start or start <= 0:
            continue
        have = owned.get(season, set())
        for num in range(start, min(end, 500) + 1):
            if (season, num) in seen:
                continue
            seen.add((season, num))
            if num in have:
                overlap += 1
            else:
                gain += 1
    return gain, overlap


def _coverage_mergeable(item: dict, episode_total: int = 0) -> bool:
    """这条候选的覆盖范围能不能记进「本轮已覆盖」。

    实探过的真实覆盖永远可以；标题声明只有在「有具体集数」时才可信。
    总集数未知又只写了「全集」的候选会被并成 1-999，之后再也判不出缺集（1.0.42 的坑）。
    """
    if item.get("probed"):
        return True
    coverage = item.get("coverage") or []
    if not coverage:
        return False
    if episode_total > 0:
        return True
    return all(0 < int(part.get("end") or 0) < 999 for part in coverage)


def _merge_coverage(owned: dict[int, set[int]], item: dict, episode_total: int = 0,
                    sub_season: int | None = None) -> None:
    """把一条片源的集数记进「已覆盖」，避免同一轮里重复提交相同范围。"""
    raw_title = str(item.get("raw_title") or "")
    explicit_s = maintenance._season_hint(raw_title)
    target_default = _effective_season(owned, sub_season)
    for part in item.get("coverage") or coverage_of(raw_title):
        season = int(part.get("season") or 1)
        if not explicit_s and season == 1 and target_default != 1:
            season = target_default
        start = int(part.get("start") or 1)
        end = int(part.get("end") or 0)
        if end >= 999 and episode_total > 0:
            # “全集”标记按实际总集数收口，不能真记 1-999；否则同一条全集每轮都重复提交。
            end = episode_total
        if end >= start > 0:
            owned.setdefault(season, set()).update(range(start, end + 1))


def _owned_episode_count(db: sqlite3.Connection, sub_id: int, location: str | None = None) -> int:
    row = db.execute("""SELECT COUNT(DISTINCT season || '-' || episode) n FROM subscription_files
      WHERE subscription_id=? AND episode>0 AND (? IS NULL OR location=?)""", (sub_id, location, location)).fetchone()
    return int(row["n"] or 0) if row else 0


def _single_file_work_done(db: sqlite3.Connection, sub_id: int, location: str | None = None) -> bool:
    """已入库的文件是否都是「单片」（没有集号）且至少一个——用于把纯片名添加的电影按作品收工。"""
    rows = db.execute(
        """SELECT episode FROM subscription_files WHERE subscription_id=? AND (? IS NULL OR location=?)""",
        (sub_id, location, location)).fetchall()
    if not rows:
        return False
    return all(int(r["episode"] or 0) <= 0 for r in rows)


def _owned_file_count(db: sqlite3.Connection, sub_id: int, location: str | None = None) -> int:
    row = db.execute("""SELECT COUNT(*) n FROM subscription_files
      WHERE subscription_id=? AND (? IS NULL OR location=?)""", (sub_id, location, location)).fetchone()
    return int(row["n"] or 0) if row else 0


def _missing_episodes(db: sqlite3.Connection, sub_id: int, total: int,
                      location: str | None = None, season: int | None = None) -> list[int]:
    if total <= 0:
        return []
    rows = db.execute(
        """SELECT season,episode FROM subscription_files WHERE subscription_id=? AND episode>0
        AND (? IS NULL OR location=?)""", (sub_id, location, location)).fetchall()
    seasons = {int(r["season"] or 1) for r in rows}
    if season is not None:
        target_season = int(season)
    elif len(seasons) == 1:
        target_season = next(iter(seasons))
    elif len(seasons) > 1:
        distinct = {(int(r["season"] or 1), int(r["episode"])) for r in rows}
        if len(distinct) >= total:
            return []
        target_season = max(seasons)
    else:
        target_season = 1
    have = {int(r["episode"]) for r in rows if int(r["season"] or 1) == target_season}
    return [n for n in range(1, total + 1) if n not in have]


def _owned_unit(db: sqlite3.Connection, sub_id: int) -> str:
    """综艺按「期」说，电视剧按「集」说：看已入库文件名里有没有「第X期」。"""
    try:
        rows = db.execute("""SELECT name FROM subscription_files
          WHERE subscription_id=? AND episode>0 LIMIT 50""", (sub_id,)).fetchall()
        if any("期" in str(r["name"] or "") for r in rows):
            return "期"
    except Exception:
        pass
    return "集"


def _round_summary(db: sqlite3.Connection, sub_id: int, episode_total: int,
                   active: list[dict], location: str | None = None) -> tuple[int, int, str]:
    """返回（已入库集数, 目标集数, 一句人话），用于判断更新到哪、缺哪些。"""
    owned = _owned_episode_count(db, sub_id, location)
    unit = _owned_unit(db, sub_id)
    total = int(episode_total or 0)
    end = max([coverage_end(r) for r in active] or [0])
    if not total:
        total = end if 0 < end < 999 else 0
    if not total:
        return owned, 0, f"已入库 {owned} {unit}，暂时没有总{unit}数信息"
    missing = _missing_episodes(db, sub_id, total, location)
    if not missing:
        return owned, total, f"已收齐 {total} {unit}"
    shown = "、".join(str(n) for n in missing[:20]) + ("…" if len(missing) > 20 else "")
    source = f"片源最多更新到第 {end} {unit}" if 0 < end < 999 else "片源未标注完结集数"
    return owned, total, f"已入库 {owned}/{total} {unit}，缺第 {shown} {unit}（{source}）"


def run_subscription(row: sqlite3.Row | dict, cfg: dict, require_auth: bool = False) -> dict:
    db = db_connect()
    title = row["title"]
    sub_id = int(row["id"])
    # 1.0.56：先用豆瓣确认「电影还是剧集 + 总集数」，再决定按电影还是按缺集追更。
    try:
        ensure_subscription_identity(db, sub_id)
    except Exception as exc:
        log(f"识别影片类型失败：{exc}")
    fresh = db.execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
    if fresh:
        row = fresh
    is_movie = is_movie_subscription(row)
    sub_cfg = dict(cfg)
    authorized = authorized_source_drives()
    sub_cfg["source_drives"] = authorized
    if row["qualities_json"] if isinstance(row, sqlite3.Row) else row.get("qualities_json"):
        raw = row["qualities_json"] if isinstance(row, sqlite3.Row) else row.get("qualities_json")
        sub_cfg["qualities"] = json.loads(raw)
    target = row["target_drive"] if isinstance(row, sqlite3.Row) else row.get("target_drive")
    sub_cfg["target_drive"] = target or cfg["target_drive"]
    # 接收盘就是这部剧的落盘点：搜索只查同一个盘，避免把百度分享交给夸克适配器。
    # 不能因为「目标盘不在全局来源里」就直接清空，否则老配置升级后会永远搜不到候选。
    target_drive = sub_cfg["target_drive"]
    episode_total = int((row["episode_total"] if isinstance(row, sqlite3.Row) else row.get("episode_total")) or 0)
    sub_season = subscription_season(title)
    completed_at = str((row["completed_at"] if (isinstance(row, sqlite3.Row) and "completed_at" in row.keys())
                        else (row.get("completed_at") if isinstance(row, dict) else "")) or "").strip()
    if require_auth and target_drive not in authorized:
        drive_label = DRIVE_NAMES.get(target_drive, target_drive)
        record_activity(db, f"{title}：接收网盘（{drive_label}）尚未授权，跳过本轮巡检")
        db.execute("UPDATE subscriptions SET last_run_at=CURRENT_TIMESTAMP WHERE id=?", (sub_id,))
        db.commit()
        return {"title": title, "found": 0, "active": 0, "saved": 0, "failed": 0,
                "rounds": 0, "owned": 0, "total": episode_total, "skipped_reason": "unauthorized"}
    sub_cfg["source_drives"] = [target_drive] if target_drive in DRIVES else []
    last_run = str((row["last_run_at"] if isinstance(row, sqlite3.Row) else row.get("last_run_at")) or "").strip()
    # 第一次追这部剧时多复检几轮，尽量一次补齐；单部电影一轮即够。
    max_rounds = 1 if is_movie else (MAX_FIRST_ROUNDS if not last_run else 1)
    saved, failed, rounds = 0, 0, 0
    checked_total = 0
    candidates: list[dict] = []
    active: list[dict] = []
    skipped = last_uncovered = 0
    owned_count, total_count, summary = 0, 0, ""
    local_mode = sub_cfg.get("subscription_save_mode") == "local"
    import jobs
    jobs.recover_interrupted()
    if local_mode:
        try:
            import library
            library.reconcile_local(sub_id, sub_cfg)
        except Exception as exc:
            log(f"本地文件对账失败：{exc}")
    else:
        try:
            import library
            # 完结静默只影响日志，不影响对账：云端文件被删后必须能重新发现缺集并恢复追更。
            library.sync(sub_id, sub_cfg, prune=False)
        except Exception as exc:
            log(f"云端文件对账失败：{exc}")
    location = "local" if local_mode else "cloud"
    if is_movie and _owned_file_count(db, sub_id, location) >= 1:
        if not completed_at:
            record_activity(db, f"{title}：电影正片已入库，无需重复处理")
        db.execute("UPDATE subscriptions SET last_run_at=CURRENT_TIMESTAMP,"
                   "completed_at=CASE WHEN completed_at='' THEN CURRENT_TIMESTAMP ELSE completed_at END WHERE id=?",
                   (sub_id,))
        db.commit()
        return {"title": title, "found": 0, "active": 0, "saved": 0, "failed": 0,
                "rounds": 0, "owned": 1, "total": 1}
    # 已覆盖只从库里读一次，后面只增不减：下载是异步的，本轮提交的范围库里还没有，
    # 每轮重读会把上一轮的记录抹掉，5 轮复检就变成同一部剧提交 5 条下载（1.0.18 的坑）。
    actual_owned = _owned_episodes(db, sub_id, location)
    default_season = _effective_season(actual_owned, sub_season)
    eff_total = episode_total or _explicit_full_total(db, sub_id)
    if not is_movie and not eff_total and _single_file_work_done(db, sub_id, location):
        # 1.0.55：纯片名添加的电影（豆瓣没带 media_type、也没有总集数）以前被当成剧集处理：
        # 每轮把「另一条无集数分享」再转一份，40 条分享就存出 40 份不同文件，还得手动挑。
        # 现在只要已入库的文件全是单片（集号 0）、且至少 1 个，就按「这部作品已收」收工。
        if not completed_at:
            record_activity(db, f"{title}：已入库 {_owned_file_count(db, sub_id, location)} 个文件，按单片作品处理，不再换分享重复转存")
        db.execute("UPDATE subscriptions SET last_run_at=CURRENT_TIMESTAMP,"
                   "completed_at=CASE WHEN completed_at='' THEN CURRENT_TIMESTAMP ELSE completed_at END,"
                   "media_type=CASE WHEN media_type='' THEN 'movie' ELSE media_type END WHERE id=?", (sub_id,))
        db.commit()
        return {"title": title, "found": 0, "active": 0, "saved": 0, "failed": 0,
                "rounds": 0, "owned": 1, "total": 1}
    if _coverage_complete(actual_owned, eff_total, sub_season) and _pending_downloads(db, sub_id) == 0:
        if not completed_at:
            record_activity(db, f"{title}：已收齐全部 {eff_total} 集，追剧已完成")
        db.execute("UPDATE subscriptions SET last_run_at=CURRENT_TIMESTAMP,"
                   "completed_at=CASE WHEN completed_at='' THEN CURRENT_TIMESTAMP ELSE completed_at END WHERE id=?",
                   (sub_id,))
        db.commit()
        return {"title": title, "found": 0, "active": 0, "saved": 0, "failed": 0,
                "rounds": 0, "owned": _owned_episode_count(db, sub_id, location),
                "total": eff_total}
    if completed_at:
        # 之前已标记完结，这轮对账却发现文件少了（用户在网盘/NAS 删了某集）：日志里要说清楚缺了哪些集。
        missing_text = missing_episodes_text(actual_owned, eff_total, sub_season)
        if missing_text:
            record_activity(db, f"{title}：发现缺集（缺第 {missing_text} 集），已恢复追更")
        else:
            record_activity(db, f"{title}：已入库文件少于预期，已恢复追更")
        db.execute("UPDATE subscriptions SET completed_at='' WHERE id=?", (sub_id,))
        db.commit()
    if local_mode:
        # 若上一轮已有任务完成了网盘转存（remote_folder 非空），仅因网络/重启中断在本地下载阶段，
        # 直接复用已转存网盘目录断点续接下载，绝不重复向网盘二次转存同一链接。
        resumed = jobs.resume_interrupted_subscription_downloads(sub_id)
        if resumed:
            record_activity(db, f"{title}：已直接复用网盘已转存目录继续下载（跳过重复转存，共 {resumed} 个任务）")
    owned = _merge_owned({}, actual_owned)
    _merge_owned(owned, _pending_episode_coverages(db, sub_id, eff_total, sub_season, default_season))
    if _coverage_complete(owned, eff_total, sub_season):
        record_activity(db, f"{title}：已有任务覆盖全部 {eff_total} 集，本轮不再重复转存")
        db.execute("UPDATE subscriptions SET last_run_at=CURRENT_TIMESTAMP WHERE id=?", (sub_id,))
        db.commit()
        return {"title": title, "found": 0, "active": 0, "saved": 0, "failed": 0,
                "rounds": 0, "owned": _owned_episode_count(db, sub_id, location),
                "total": eff_total}
    search_meta: dict = {}
    skipped_higher_quality = 0
    skipped_unprobed = 0
    unlabeled_count = 0  # 跨复检轮次累计：全集/无集数候选整轮只提交一条
    covered_all = False
    for attempt in range(max_rounds):
        if not db.execute("SELECT 1 FROM subscriptions WHERE id=?", (sub_id,)).fetchone():
            break  # 用户中途删了这部剧，不再继续复检
        raw_search = aggregate_search(
            title, sub_cfg, with_meta=True,
            douban_id=str((row["douban_id"] if isinstance(row, sqlite3.Row) else row.get("douban_id")) or ""))
        if isinstance(raw_search, tuple) and len(raw_search) == 2:
            candidates, search_meta = raw_search
            search_meta = search_meta or {}
        else:
            candidates, search_meta = list(raw_search or []), {}
        candidates = [item for item in candidates if item.get("pan_type") == sub_cfg["target_drive"]]
        # 先探查候选分享目录的真实文件数与真实集数，再写入 resources：
        # 1) 固定分享目录「原地加新集但没改标题」时，file_count / real_coverage 变化会自动清空 transferred_at 触发追更；
        # 2) 引流链接「标题虚标更至15集、实际只有12-15集」时，直接修正为真实 12..15，绝不误标 8..11 已拥有；
        # 3) 纯「片头和片尾」或整包未勾选 4K 的链接直接标记 no_valid_episodes 剔除。
        candidates = enrich_candidate_sizes(
            candidates, limit=20, include_episodes=True, ttl=300,
            sub_season=sub_season, qualities=sub_cfg["qualities"], is_movie=is_movie)
        candidates = [c for c in candidates if not c.get("no_valid_episodes")]
        active = store_resources(db, sub_id, candidates, bool(cfg.get("verify_links", True)))
        eff_total = episode_total or _explicit_full_total(db, sub_id)
        _merge_owned(owned, _owned_episodes(db, sub_id, location))
        # 1.0.53：已知总集数时，覆盖范围远超总集数（如 30 集的《繁花》遇到 88 集同名短剧《繁花1990》）
        # 基本是别的剧/合集，跳过；避免把错剧整包转进来。
        def _coverage_far_exceeds_total(r: dict) -> bool:
            if not eff_total or is_movie:
                return False
            try:
                cov = json.loads(r["coverage_json"] or "[]") if isinstance(r, sqlite3.Row) else (r.get("coverage") or [])
            except Exception:
                cov = []
            # 「全集/999」是开放式覆盖，不代表集数远超，不参与判断。
            ends = [int(p.get("end") or 0) for p in cov if 0 < int(p.get("end") or 0) < 999]
            max_end = max(ends or [0])
            return max_end > int(eff_total) + max(3, int(eff_total) // 5)
        active = [r for r in active if not _coverage_far_exceeds_total(r)]
        if not eff_total and not is_movie:
            # 1.0.56：豆瓣没给出类型/集数时，用这一轮搜到的片源自己判断（标题里的「全24集/更新至15集/第2季」
            # 和真实覆盖范围都算证据），免得电影被当成「没有集数的剧集」每轮换分享重复转存。
            guess = infer_identity_from_candidates(title, active or candidates)
            if guess.get("kind") == "movie":
                is_movie = True
                db.execute("UPDATE subscriptions SET media_type='movie',total_checked_at=CURRENT_TIMESTAMP WHERE id=?",
                           (sub_id,))
                db.commit()
                record_activity(db, f"{title}：片源特征判断为电影，按单片处理")
            elif guess.get("episode_total"):
                eff_total = int(guess["episode_total"])
                db.execute("UPDATE subscriptions SET episode_total=?,media_type='tv',"
                           "total_checked_at=CURRENT_TIMESTAMP WHERE id=?", (eff_total, sub_id))
                db.commit()
                record_activity(db, f"{title}：按片源标题判断共 {eff_total} 集")
        all_uncovered = [r for r in active if not _already_covered(r, owned, eff_total, sub_season)]
        skipped = len(active) - len(all_uncovered)
        # 1.0.52：勾选的清晰度只是偏好——不再剔除未勾选清晰度（含更高码率/4K）的候选，只把它们排在后面。
        uncovered = list(all_uncovered)
        skipped_higher_quality = 0
        last_uncovered = len(uncovered)
        if not uncovered:
            break  # 本轮可用片源都已被待下载任务/已入库覆盖，不用重复搜
        pool = [r for r in uncovered if r.get("quality") in sub_cfg["qualities"]]
        fallback = False
        if not pool and uncovered:
            # 一条都没命中勾选清晰度：不再空等下一轮，直接按清晰度距离挑最接近的（能下就下）。
            pool = list(uncovered)
            fallback = True

        def _dynamic_rank(r: dict) -> tuple:
            base = ((quality_distance(r, sub_cfg["qualities"]),) if fallback else ()) + candidate_sort_key(
                r, is_movie, sub_cfg["qualities"])
            if is_movie:
                return base
            gain, overlap = missing_episode_gain(r, owned, eff_total, sub_season)
            # 在清晰度与体积档位合规的前提下，优先挑选能补齐最多缺失集数的片源；不再只看最大集号 end。
            return base[:5] + (-gain, -coverage_end(r), overlap) + base[6:]

        pool.sort(key=_dynamic_rank)
        note = "未命中设置清晰度，退回最接近片源，" if fallback else ""
        checked = 0
        consecutive_failures = 0
        prev_open_rows = db.execute(
            """SELECT raw_title,coverage_json,file_count,share_url FROM resources
               WHERE subscription_id=? AND transferred_at IS NOT NULL""",
            (sub_id,),
        ).fetchall()
        prev_open_count = 0
        prev_max_files = 0
        prev_dates: set[str] = set()
        for pr in prev_open_rows:
            prev_dates.update(_variety_dates(pr["raw_title"] or ""))
            prev_max_files = max(prev_max_files, int(pr["file_count"] or 0))
            try:
                pcov = json.loads(pr["coverage_json"] or "[]")
            except Exception:
                pcov = []
            if not pcov or any(int(p.get("end") or 0) >= 999 for p in pcov):
                prev_open_count += 1
        remaining_pool = list(pool)
        while remaining_pool:
            remaining_pool.sort(key=_dynamic_rank)
            item = remaining_pool.pop(0)
            # 每轮都要往后翻几条候选，不能只看排序第一的那条。
            if checked >= MAX_CANDIDATES_PER_ROUND:
                break
            # 若候选尚未实探目录（例如排在第 20 名之后），提交前补探一次真实目录，杜绝虚标标题污染已拥有范围。
            if not is_movie and not item.get("probed") and item.get("pan_type") in ("quark", "baidu"):
                enrich_candidate_sizes([item], limit=1, include_episodes=True, ttl=300,
                                       sub_season=sub_season, qualities=sub_cfg["qualities"], is_movie=is_movie)
                if item.get("no_valid_episodes"):
                    skipped += 1
                    continue
                if item.get("probed"):
                    ver = content_version(item)
                    db.execute("UPDATE resources SET coverage_json=?,file_count=?,content_version=? "
                               "WHERE subscription_id=? AND signature=?",
                               (json.dumps(item.get("coverage") or [], ensure_ascii=False),
                                int(item.get("file_count") or 0), ver, sub_id, item["signature"]))
                    db.commit()
            quality = item.get("quality") or ""
            resource = db.execute("SELECT * FROM resources WHERE subscription_id=? AND signature=?",
                                  (sub_id, item["signature"])).fetchone()
            if not resource:
                continue
            if resource["transferred_at"]:
                if not local_mode:
                    # 1.0.53：云端转存失败（非偏大/非取消）不应被 transferred_at 永久挡死——否则这条片源
                    # 再也不会重试，缺集永远补不上。限频自动重试：同一链接 60 分钟内最多 2 次失败重试。
                    norm_url = normalize_share_url(resource["share_url"])
                    failed_jobs = [r for r in db.execute(
                        """SELECT id,source_url,error,status FROM transfer_jobs
                           WHERE subscription_id=? AND action='transfer'""", (sub_id,)).fetchall()
                        if normalize_share_url(r["source_url"]) == norm_url]
                    recent_fail = [r for r in failed_jobs
                                   if r["status"] == "error"
                                   and "片源过大" not in str(r["error"] or "")
                                   and _recent_within_minutes(r["id"], RECENT_DL_FAILURE_WINDOW_MINUTES, db)]
                    has_live = any(r["status"] in ("queued", "transferring", "downloading", "cleaning", "completed")
                                   for r in failed_jobs)
                    # 只有「确实存在失败任务」才考虑重试；没有任务记录（如 skipped_all_owned 已处理）一律保持跳过。
                    if not failed_jobs or has_live or len(recent_fail) >= MAX_RECENT_TRANSFER_FAILURES:
                        continue
                    db.execute("UPDATE resources SET transferred_at=NULL WHERE id=?", (resource["id"],))
                    db.commit()
                    resource = db.execute("SELECT * FROM resources WHERE id=?", (resource["id"],)).fetchone()
                # 本地模式下：若该链接已完成过本地下载（但因标题虚标集数仍差集），不再每轮死循环重下；
                # 仅在之前只做过云端转存、尚未下到本地时允许补下一次。
                done_dl = db.execute(
                    """SELECT 1 FROM transfer_jobs WHERE subscription_id=? AND action='download'
                       AND status='completed' AND cancel_requested=0""",
                    (sub_id,),
                ).fetchall()
                if done_dl:
                    done_urls = {
                        normalize_share_url(r["source_url"])
                        for r in db.execute(
                            """SELECT source_url FROM transfer_jobs WHERE subscription_id=?
                               AND action='download' AND status='completed'""",
                            (sub_id,),
                        ).fetchall()
                    }
                    if normalize_share_url(resource["share_url"]) in done_urls:
                        continue
            if _already_covered(item, owned, eff_total, sub_season):
                continue  # 这轮已经拿到同范围，或实际入库已覆盖
            if not is_movie and not item.get("probed") and owned and _can_probe_share(item):
                # 1.0.43（BUG-142-05）：有能力实探时必须先探真实目录再决定要不要转。
                # 1.0.42 只看标题声明，于是「12集全、实际只有 2,4–12」的分享每小时被当成能补 1、3 集，
                # 反复转存却永远补不上。探不出集数的候选这一轮先不提交，下一轮再试。
                skipped += 1
                skipped_unprobed += 1
                continue
            coverage = item.get("coverage") if "coverage" in item else coverage_of(item.get("raw_title") or "")
            if coverage is None:
                coverage = []
            if not coverage and not item.get("probed"):
                coverage = coverage_of(item.get("raw_title") or "")
            # 纯片头片尾/预告花絮标题兜底拦截
            if not is_movie and not coverage and is_extra_title(item.get("raw_title") or ""):
                skipped += 1
                continue
            open_ended = not coverage or any(int(part.get("end") or 0) >= 999 for part in coverage)
            if open_ended:
                if eff_total > 0 and not is_movie:
                    # 1.0.54：总集数已知，却拿不到任何真实集号、文件数还明显不够（如《云初令》里只有 3 个文件的
                    # 「4K 长期每日更新·效果展示视频」杂包）——直接跳过，别浪费转存还把目录搞乱。
                    fc = int(item.get("file_count") or 0)
                    if 0 < fc < int(eff_total):
                        skipped += 1
                        continue
                if unlabeled_count >= MAX_UNLABELED_PER_ROUND:
                    continue  # 没有集数/标成“全集”的候选每轮只提交一条，避免重复转存刷屏
                # 未知总集数且本剧已入库过集数、且历史已转存过无集数/“全集”包时：
                # 除非出现新日期（日播/周播综艺）或实探文件数比历史更多，否则不再每小时盲存另一条同名全集。
                if eff_total <= 0 and not is_movie and prev_open_count > 0 and _owned_file_count(db, sub_id, location) > 0:
                    item_dates = _variety_dates(item.get("raw_title") or "")
                    has_new_date = bool(item_dates - prev_dates)
                    has_more_files = int(item.get("file_count") or 0) > max(prev_max_files, _owned_episode_count(db, sub_id, location))
                    if not has_new_date and not has_more_files:
                        skipped += 1
                        continue
                unlabeled_count += 1
            checked += 1
            checked_total += 1
            if not db.execute("SELECT 1 FROM subscriptions WHERE id=?", (sub_id,)).fetchone():
                break
            action = "download" if sub_cfg.get("subscription_save_mode") == "local" else "transfer"
            duplicate = find_duplicate_job(title, item.get("share_url") or "", action, include_completed=False)
            if duplicate:
                db.execute("UPDATE resources SET transferred_at=CURRENT_TIMESTAMP WHERE id=?", (resource["id"],))
                db.commit()
                record_activity(db, f"{title} {quality}：已有相同任务 #{duplicate['id']}，跳过重复提交")
                continue
            if sub_cfg.get("subscription_save_mode") == "local":
                try:
                    recent_failures = _recent_download_failures(db, sub_id, item.get("share_url") or "")
                    if recent_failures >= MAX_RECENT_DL_FAILURES:
                        skipped += 1
                        if recent_failures == MAX_RECENT_DL_FAILURES:
                            record_activity(db, f"{title} {quality}：这条片源 {RECENT_DL_FAILURE_WINDOW_MINUTES} 分钟内已连续失败 "
                                                 f"{recent_failures} 次，先不自动重试；可在任务页点「重试任务」，或等下一周期巡检")
                        continue
                    import jobs
                    cleanup = bool(cfg.get("cleanup_after_download")) and sub_cfg["target_drive"] != "guangya"
                    job = jobs.start_job(item, title, "download", sub_cfg["target_drive"], cleanup,
                                         str(cfg.get("download_root") or ""), sub_id)
                    db.execute("UPDATE resources SET transferred_at=CURRENT_TIMESTAMP WHERE id=?", (resource["id"],))
                    db.commit()
                    saved += 1
                    if _coverage_mergeable(item, eff_total):
                        _merge_coverage(owned, item, eff_total, sub_season)
                    record_activity(db, f"{title} {quality}：{note}已提交转存并下载到 NAS（任务 #{job['id']}）")
                    if _coverage_complete(owned, eff_total, sub_season):
                        covered_all = True
                        record_activity(db, f"{title}：首条片源已覆盖全部 {eff_total} 集，停止继续提交")
                        break
                    # 不同集数范围的分段片源允许立即并发完成云端秒存，本地拉取由下载队列按顺序串行执行，互不阻塞。
                    if is_movie:
                        break
                    continue
                except Exception as exc:
                    db.rollback()
                    failed += 1
                    record_activity(db, f"{title} {quality}：提交本地下载失败：{exc}")
                    continue
            try:
                transfer_cfg = dict(sub_cfg)
                if not is_movie:
                    transfer_cfg["_filter_spec"] = {
                        "owned": _owned_triples(db, sub_id, "cloud"),
                        "qualities": sub_cfg["qualities"],
                        "sub_season": sub_season,
                        "is_movie": False,
                    }
                transfer = save_to_drive(sub_cfg["target_drive"], item, title, transfer_cfg)
                if not db.execute("SELECT 1 FROM subscriptions WHERE id=?", (sub_id,)).fetchone():
                    break
                if transfer.get("skipped_all_owned"):
                    real_cov = transfer.get("real_coverage") or []
                    if real_cov or transfer.get("no_valid_episodes"):
                        ver = content_version({"coverage": real_cov, "file_count": item.get("file_count") or 0})
                        db.execute("UPDATE resources SET coverage_json=?,content_version=?,transferred_at=CURRENT_TIMESTAMP WHERE id=?",
                                   (json.dumps(real_cov, ensure_ascii=False), ver, resource["id"]))
                    else:
                        db.execute("UPDATE resources SET transferred_at=CURRENT_TIMESTAMP WHERE id=?", (resource["id"],))
                    db.commit()
                    skipped += 1
                    consecutive_failures = 0
                    skip_note = "分享内无有效正片剧集，已跳过" if transfer.get("no_valid_episodes") else "分享目录内实测无新增剧集，已跳过重复转存"
                    record_activity(db, f"{title} {quality}：{skip_note}")
                    continue
                real_cov = transfer.get("real_coverage")
                if real_cov:
                    item = dict(item, coverage=real_cov, probed=True)
                    ver = content_version({"coverage": real_cov, "file_count": item.get("file_count") or 0})
                    db.execute("UPDATE resources SET coverage_json=?,content_version=?,transferred_at=CURRENT_TIMESTAMP WHERE id=?",
                               (json.dumps(real_cov, ensure_ascii=False), ver, resource["id"]))
                else:
                    db.execute("UPDATE resources SET transferred_at=CURRENT_TIMESTAMP WHERE id=?", (resource["id"],))
                db.commit()
                saved += 1
                consecutive_failures = 0
                folder_now = str(transfer.get("folder") or "")
                existing_tr_job = db.execute(
                    "SELECT id,remote_folder FROM transfer_jobs WHERE subscription_id=? AND action='transfer' "
                    "ORDER BY id DESC LIMIT 1", (sub_id,)).fetchone()
                # 1.0.54：同一部剧的两次转存如果落到不同目录（如 1080p 目录 + 4K 目录），必须各自留任务记录；
                # 以前复用同一条任务并覆盖 remote_folder，导致旧目录从「本剧云端目录」清单里消失、已入库集数被清零。
                if existing_tr_job and str(existing_tr_job["remote_folder"] or "") in ("", folder_now):
                    job_id = int(existing_tr_job["id"])
                else:
                    job_id = create_transfer_job(
                        item, title, "transfer", sub_cfg["target_drive"], False,
                        subscription_id=sub_id)
                record_activity(db, f"{title} {quality}：{note}已转存到{DRIVE_NAMES[transfer['drive']]}")
                # 1.0.43：总集数未知时不并入「标题声明」的覆盖（`全集` 会被并成 1-999，
                # 后面就再也判不出缺集）；实探到的真实覆盖始终可以并入。
                if _coverage_mergeable(item, eff_total):
                    _merge_coverage(owned, item, eff_total, sub_season)  # 这条片源覆盖的范围已落网盘，本轮别再挑同范围的
                cloud_count = 0
                unit = "集"
                try:
                    import library
                    scanned = library.sync(sub_id, sub_cfg, prune=True)
                    cloud_count = int(scanned.get("cloud") or 0)
                    # 1.0.45：夸克刚转存完目录索引常有几秒延迟，扫到 0 个文件就立刻写「已入库」会让卡片
                    # 空着「等待首集」直到下一个巡检周期。这里最多再等两轮（4 秒 × 2）把刚转的文件认出来。
                    for _ in range(2):
                        if cloud_count > 0 or not scanned.get("cloud_ok", True):
                            break
                        time.sleep(4)
                        scanned = library.sync(sub_id, sub_cfg, prune=True)
                        cloud_count = int(scanned.get("cloud") or 0)
                    unit = str(scanned.get("unit") or "集")
                    unknown = int(scanned.get("unrecognized") or 0)
                    if unknown:
                        samples = "、".join(str(x) for x in scanned.get("unrecognized_samples") or [])
                        record_activity(db, f"{title}：网盘端有 {unknown} 个视频没认出集数"
                                             f"（{samples}），已按能认出的集数统计")
                except Exception as exc:
                    log(f"入库扫描失败：{exc}")
                update_transfer_job(job_id, status="completed", progress=100, remote_folder=transfer["folder"],
                                    source_label=public_source_label(item.get("source"), item.get("source_label")),
                                    message=("转存完成 · 电影正片已入库" if is_movie else
                                             (f"转存完成：网盘端已入库 {cloud_count} {unit}" if cloud_count else
                                              # 夸克刚转存完时目录索引偶尔还没生效，先如实说明，别写「已入库」骗人。
                                              "转存完成：文件已到网盘，正在等待索引，稍后自动补全集数")))
                if is_movie:
                    break
                if cloud_count <= 0 and not is_movie:
                    _schedule_late_sync(sub_id, job_id, title)
                if eff_total <= 0:
                    # 1.0.43（BUG-142-01）：总集数还没拿到时「缺集」无从谈起。
                    # 1.0.42 在这里继续往下挑，一轮内把同一部剧的 4 条不同片源全转进同一个目录
                    # （15 集的《开端》被写成 176 个文件）。现在一条成功即收工，等豆瓣补齐总集数再判断缺集。
                    record_activity(db, f"{title}：总集数还没补全，本轮先只转存这一条片源；"
                                         f"补齐总集数后再按缺集继续")
                    break
                # 用真实入库结果判断下一条候选，片源缺集时还能继续补；
                # 只能并入不能覆盖，否则本轮刚提交的范围又丢了。
                _merge_owned(owned, _owned_episodes(db, sub_id, location))
                if _coverage_complete(owned, eff_total, sub_season):
                    covered_all = True
                    record_activity(db, f"{title}：首条片源已覆盖全部 {eff_total} 集，停止继续提交")
                    break
                continue
            except Exception as exc:
                db.rollback()  # 转存中途失败时把未提交的写入放掉，避免后面的日志被锁住
                failed += 1
                consecutive_failures += 1
                record_activity(db, f"{title} {quality}：转存失败：{exc}")
                if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                    record_activity(db, f"{title}：连续 {consecutive_failures} 条候选转存失败，本轮先停下，"
                                         f"检查网盘空间或授权后再试")
                    break
        rounds = attempt + 1
        if covered_all:
            owned_count, total_count, _ = _round_summary(db, sub_id, eff_total, active, location)
            total_count = eff_total or total_count
            summary = f"已提交覆盖全部 {total_count} 集，等待转存/下载完成"
            break
        if is_movie:
            owned_count = 1 if (saved or _owned_file_count(db, sub_id, location) >= 1) else 0
            total_count = 1 if owned_count else 0
            summary = "电影正片已入库" if owned_count else "电影正片尚未入库"
            break
        owned_count, total_count, summary = _round_summary(db, sub_id, eff_total, active, location)
        if eff_total <= 0 and saved:
            # 1.0.55：总集数未知时一条成功即收工（1.0.43 只跳出了候选循环，轮次循环还会再转 4 条不同分享）。
            break
        if not active:
            break
        if total_count and owned_count >= total_count:
            break
    if not local_mode and _coverage_complete(_owned_episodes(db, sub_id, "cloud"), eff_total, sub_season):
        db.execute("UPDATE subscriptions SET completed_at=CASE WHEN completed_at='' THEN CURRENT_TIMESTAMP ELSE completed_at END WHERE id=?",
                   (sub_id,))
    pending_count = _pending_downloads(db, sub_id) if local_mode else 0
    max_cov = max([coverage_end(x) for x in active] or [0])
    found_text = f"找到 {len(active)} 条可用片源" + (f"，覆盖到第 {max_cov} 集" if max_cov else "")
    wanted_text = "/".join(sub_cfg.get("qualities") or ["1080p"])
    if saved or failed:
        tail = f"；当前有 {pending_count} 个下载任务" if pending_count else ""
        record_activity(db, f"{title}：本次复检 {rounds} 次、尝试 {checked_total} 条候选，{summary}{tail}")
    elif not active:
        if search_meta.get("warning") or search_meta.get("errors"):
            record_activity(db, f"{title}：搜片服务暂未就绪或响应超时，尚未完成搜索，稍后自动重试")
        else:
            record_activity(db, f"{title}：已搜索完成，暂未找到可用片源")
    elif pending_count:
        tail = "缺集已纳入待下载" if last_uncovered else "当前片源已在下载队列或已入库"
        record_activity(db, f"{title}：{found_text}；已有 {pending_count} 个下载任务，{tail}")
    elif skipped and not last_uncovered:
        record_activity(db, f"{title}：已是最新，现有片源都已转存过")
    elif skipped_unprobed and not saved:
        # 1.0.43：探不出真实集数的候选宁可这轮不转，也别按标题盲转出一个同范围的重复任务。
        owned_count, total_count, summary = _round_summary(db, sub_id, eff_total, active, location)
        record_activity(db, f"{title}：{summary}；{skipped_unprobed} 条候选未能确认真实集数，"
                             f"本轮先跳过（避免重复转存同一范围，下一轮再试）")
    else:
        # 1.0.54：清晰度只是偏好后，这里不再代表「没命中清晰度」——而是候选都已在队列/已转存过或暂不满足转存条件。
        record_activity(db, f"{title}：找到 {len(active)} 条可用片源，暂无新的可转存片源（已转存过或等待更新）")
    # 1.0.50：云端模式本轮转存了但还没收齐、库里还有没试过的候选 → 90 秒后自动补跑一轮，
    # 不用等下一个巡检周期（之前只有本地下载结束会触发补齐）。
    if saved and not is_movie and not local_mode and not covered_all:
        # 1.0.53：本轮已「提交覆盖全部」就不再登记补跑（之前会多写一条自相矛盾的「仍未收齐…」提示并白跑一轮）。
        complete_now = _coverage_complete(_owned_episodes(db, sub_id, "cloud"), eff_total, sub_season)
        untried = db.execute(
            "SELECT 1 FROM resources WHERE subscription_id=? AND availability='active' "
            "AND transferred_at IS NULL LIMIT 1", (sub_id,)).fetchone()
        if should_gap_fill(sub_id, saved, complete_now, bool(untried)):
            request_rerun_after()
            record_activity(db, f"{title}：仍未收齐且还有没试过的片源，约 {GAP_FILL_DELAY_SECONDS} 秒后自动补跑一轮")
    db.execute("UPDATE subscriptions SET last_run_at=CURRENT_TIMESTAMP WHERE id=?", (sub_id,))
    db.commit()
    return {"title": title, "found": len(candidates), "active": len(active), "saved": saved,
            "failed": failed, "rounds": rounds, "owned": owned_count, "total": total_count}


def verify_round(cfg: dict) -> int:
    db = db_connect()
    sample = max(1, int(cfg.get("verify_sample") or 40))
    rows = db.execute("""SELECT * FROM resources WHERE availability='active' AND
      (last_checked_at IS NULL OR last_checked_at < datetime('now','-6 hours'))
      ORDER BY last_checked_at LIMIT ?""", (sample,)).fetchall()
    changed = 0
    for row in rows:
        active = verify_link(row["pan_type"], row["share_url"], row["passcode"])
        db.execute("UPDATE resources SET availability=?,last_checked_at=CURRENT_TIMESTAMP WHERE id=?",
                   ("active" if active else "dead", row["id"]))
        changed += int(not active)
    db.commit()
    return changed


_local_run_lock = FileLock(lambda: DATA_DIR / "run.lock")


def _acquire_run_lock():
    """同一时间只允许一轮巡检；后台周期和网页即时触发共用此锁。"""
    if os.name == "posix":
        import fcntl
        lock_path = DATA_DIR / "run.lock"
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return None
        return ("flock", fd)
    if not _local_run_lock.acquire(blocking=False):
        return None
    return ("thread", None)


def _release_run_lock(handle) -> None:
    if not handle:
        return
    kind, fd = handle
    if kind == "flock":
        import fcntl
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
    else:
        _local_run_lock.release()


def set_runtime_flag(name: str, value: str) -> None:
    """写一条运行时标志（runtime_flags），失败不影响主流程。"""
    try:
        with closing(db_connect()) as db:
            db.execute("INSERT INTO runtime_flags(name,value) VALUES (?,?) "
                       "ON CONFLICT(name) DO UPDATE SET value=excluded.value", (str(name), str(value)))
            db.commit()
    except Exception as exc:
        log(f"写运行时标志失败：{exc}")


def get_runtime_flag(name: str, default: str = "") -> str:
    try:
        with closing(db_connect()) as db:
            row = db.execute("SELECT value FROM runtime_flags WHERE name=?", (str(name),)).fetchone()
            return str(row["value"]) if row else default
    except Exception:
        return default


# 1.0.50：云端模式转存后仍有缺集时的自动补跑（避免等满一个巡检周期）。
GAP_FILL_DELAY_SECONDS = 90
_GAP_FILL_TS: dict[int, float] = {}


def should_gap_fill(sub_id: int, saved: int, complete: bool, has_untried: bool,
                    now: float | None = None) -> bool:
    """本轮转存了但还没收齐、库里还有没试过的候选 → 过一会儿自动补跑一轮（同一部剧 90 秒冷却）。"""
    if saved <= 0 or complete or not has_untried:
        return False
    moment = time.monotonic() if now is None else now
    if moment - _GAP_FILL_TS.get(int(sub_id), 0.0) < GAP_FILL_DELAY_SECONDS:
        return False
    _GAP_FILL_TS[int(sub_id)] = moment
    return True


def request_rerun_after(delay: float | None = None) -> float:
    """登记「到点补跑一轮」：只写 runtime_flags，由守护进程的分段休眠顺手兑现。

    不用后台 Timer 线程：进程退出/测试环境里悬空线程容易在临时目录销毁后乱跑。
    返回约定的执行时间戳（epoch 秒）。
    """
    wait = GAP_FILL_DELAY_SECONDS if delay is None else max(0.0, float(delay))
    due = time.time() + wait
    set_runtime_flag("rerun_at", str(int(due)))
    return due


def due_rerun(now: float | None = None) -> bool:
    """守护进程调用：补跑时间到了就清掉标志并返回 True。"""
    raw = get_runtime_flag("rerun_at", "").strip()
    if not raw.isdigit():
        return False
    if (time.time() if now is None else now) < int(raw):
        return False
    set_runtime_flag("rerun_at", "")
    return True


def trigger_run_now() -> bool:
    """网页添加追剧后立即在后台跑一轮，不阻塞接口返回。"""
    def worker():
        try:
            run_once()
        except Exception as exc:
            try:
                log_activity(f"即时巡检失败：{exc}")
            except Exception:
                log(f"即时巡检失败：{exc}")

    threading.Thread(target=worker, name="kuaiying-run-now", daemon=True).start()
    return True


def _request_rerun() -> None:
    """已有巡检在跑时记下「还要再跑一轮」，当前轮结束后立即补跑，不让新加的追剧等到下个周期。"""
    with closing(db_connect()) as db:
        db.execute("INSERT INTO runtime_flags(name,value) VALUES ('rerun','1') ON CONFLICT(name) DO UPDATE SET value='1'")


def _take_rerun() -> bool:
    with closing(db_connect()) as db, transaction(db):
        return bool(db.execute("DELETE FROM runtime_flags WHERE name='rerun'").rowcount)


def is_patrol_active() -> bool:
    """探测后台是否正在跑巡检（或已排队补跑），供前端区分「正在搜」和「搜完没结果」。"""
    try:
        with closing(db_connect()) as db:
            if db.execute("SELECT 1 FROM runtime_flags WHERE name='rerun'").fetchone():
                return True
    except Exception:
        pass
    handle = _acquire_run_lock()
    if handle is None:
        return True
    _release_run_lock(handle)
    return False


def run_once() -> list[dict]:
    lock = _acquire_run_lock()
    if lock is None:
        _request_rerun()
        log("已有巡检在运行，已登记为本轮结束后立即补跑")
        return []
    try:
        results = _run_once_unlocked()
        while _take_rerun():
            log("补跑巡检：处理本轮运行期间新加的追剧")
            results.extend(_run_once_unlocked())
        return results
    finally:
        _release_run_lock(lock)


def _run_once_unlocked() -> list[dict]:
    cfg = load_config()
    # 总集数在后台补，读列表接口不再等豆瓣。
    try:
        fill_episode_totals()
    except Exception as exc:
        log(f"补总集数失败：{exc}")
    db = db_connect()
    try:
        sweep = maintenance.maybe_daily_sweep(
            download_root_path(cfg), DATA_DIR / "cleanup-state.json",
            int(cfg.get("partial_min_age_hours") or 24),
            bool(cfg.get("auto_clean_partials", True)))
        if sweep and sweep.get("removed"):
            record_activity(db, f"本地清理：删除 {sweep['removed']} 个残留分片，"
                                f"释放 {sweep.get('removed_bytes', 0) / 1048576:.1f} MB")
    except Exception as exc:
        record_activity(db, f"本地分片清理失败：{exc}")
    rows = db.execute("SELECT * FROM subscriptions WHERE enabled=1 ORDER BY last_run_at IS NOT NULL,last_run_at,id").fetchall()
    if not rows:
        log("还没有追剧，请先添加剧名")
        return []
    results = []
    for row in rows:
        try:
            results.append(run_subscription(row, cfg, require_auth=True))
        except Exception as exc:
            record_activity(db, f"{row['title']}：本轮失败：{exc}")
            results.append({"title": row["title"], "error": str(exc)})
    dead = verify_round(cfg)
    if dead:
        record_activity(db, f"链接复核：发现 {dead} 条失效记录；不会删除你的网盘文件")
    checkpoint_db()
    return results


def recent_activity(limit: int = 80) -> list[dict]:
    db = db_connect()
    return [dict(r) for r in db.execute("SELECT * FROM activity ORDER BY id DESC LIMIT ?", (limit,)).fetchall()]
