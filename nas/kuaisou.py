"""内部影视片源 Provider。

快搜不是 Pansou 的频道，接口也不是 Pansou 的 /api/search：
  1. GET /v1/catalog/search?kw=剧名  取豆瓣条目
  2. GET /v1/catalog/item/{douban_id} 取该条目的网盘资源

这里只负责把快搜资源转成 kuaiying 内部候选格式；是否采用、怎么排序由 core 统一处理。
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

import core
import maintenance

SOURCE = "kuaisou"
SOURCE_LABEL = ""
_CACHE: dict[str, tuple[float, object]] = {}
_LOCK = threading.Lock()


class KuaiSouError(RuntimeError):
    pass


def _base(cfg: dict | None) -> str:
    return str((cfg or {}).get("kuaisou_base_url") or "https://kuaisou.us.ci").rstrip("/")


def _cache_get(key: str):
    now = time.time()
    with _LOCK:
        hit = _CACHE.get(key)
        if hit and now - hit[0] < float(hit[2]):
            return hit[1]
        if hit:
            _CACHE.pop(key, None)
    return None


def _cache_put(key: str, value, ttl: int) -> None:
    with _LOCK:
        _CACHE[key] = (time.time(), value, max(30, int(ttl)))
        if len(_CACHE) > 1000:
            for old in sorted(_CACHE.items(), key=lambda x: x[1][0])[:200]:
                _CACHE.pop(old[0], None)


def _request_json(url: str, timeout: float, deadline: float | None = None) -> dict:
    """快搜在 Cloudflare 后面，Python 自带 TLS 偶发握手超时；优先用 curl。"""
    deadline = min(deadline or float("inf"), time.monotonic() + timeout)
    def remaining():
        return core.remaining_timeout({"_deadline": deadline}, timeout)
    timeout = remaining()
    curl = shutil.which("curl")
    if curl:
        cmd = [curl, "-fsS", "--connect-timeout", "8", "--max-time", str(timeout),
               "--compressed", "-H", "Accept: application/json",
               "-H", "Referer: https://kuaisou.us.ci/",
               "-H", "User-Agent: Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 "
                     "(KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36",
               url]
        last_error = ""
        for attempt in range(2):
            try:
                left = remaining()
                cmd[cmd.index("--max-time") + 1] = str(left)
                cmd[cmd.index("--connect-timeout") + 1] = str(min(8, left))
                proc = subprocess.run(cmd, capture_output=True, text=True,
                                      encoding="utf-8", errors="replace", timeout=left)
            except (OSError, subprocess.SubprocessError) as exc:
                last_error = str(exc)
            else:
                if proc.returncode == 0:
                    try:
                        data = json.loads(proc.stdout) if proc.stdout.strip() else {}
                    except json.JSONDecodeError as exc:
                        raise KuaiSouError(f"接口返回不是 JSON：{exc}") from exc
                    if isinstance(data, dict) and data.get("ok") is False:
                        raise KuaiSouError(str(data.get("code") or "接口返回失败"))
                    return data
                last_error = (proc.stderr or "接口请求失败").strip()[:120]
            if attempt == 0:
                time.sleep(min(0.8, remaining()))
        raise KuaiSouError(last_error or "接口请求失败")
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36",
        "Accept": "application/json",
        "Referer": "https://kuaisou.us.ci/",
    })
    try:
        with urllib.request.urlopen(req, timeout=remaining()) as resp:
            raw = resp.read().decode("utf-8", "replace")
        data = json.loads(raw) if raw.strip() else {}
        if isinstance(data, dict) and data.get("ok") is False:
            raise KuaiSouError(str(data.get("code") or "接口返回失败"))
        return data
    except KuaiSouError:
        raise
    except Exception as exc:
        raise KuaiSouError(str(exc)) from exc


def _search_catalog(title: str, cfg: dict | None) -> list[dict]:
    base = _base(cfg)
    timeout = int((cfg or {}).get("kuaisou_timeout") or 20)
    url = f"{base}/v1/catalog/search?" + urllib.parse.urlencode({"kw": title})
    data = _request_json(url, core.remaining_timeout(cfg or {}, timeout), (cfg or {}).get("_deadline"))
    items = data.get("items") if isinstance(data, dict) else []
    return [x for x in items or [] if isinstance(x, dict)]


def _item(douban_id: str, cfg: dict | None) -> dict | None:
    base = _base(cfg)
    timeout = int((cfg or {}).get("kuaisou_timeout") or 20)
    url = f"{base}/v1/catalog/item/{urllib.parse.quote(str(douban_id))}"
    data = _request_json(url, core.remaining_timeout(cfg or {}, timeout), (cfg or {}).get("_deadline"))
    item = data.get("item") if isinstance(data, dict) else None
    return item if isinstance(item, dict) else None


def _norm_title(text: str) -> str:
    return re.sub(r"[\s·・_-]+", "", str(text or "")).lower()


def _season_number(value, default: int = 1) -> int:
    """快搜偶尔把 season 写成字符串或中文，统一转成正整数。"""
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value if value > 0 else default
    text = str(value or "").strip()
    match = re.fullmatch(r"第?\s*([0-9零〇一二两三四五六七八九十]{1,3})\s*季?", text)
    if match:
        text = match.group(1)
    if text.isdigit():
        number = int(text)
        return number if number > 0 else default
    return maintenance.parse_chinese_int(text) or default


def _coverage(raw, title: str, episodes_count: int = 0) -> list[dict]:
    if isinstance(raw, list):
        out = []
        for part in raw:
            if not isinstance(part, dict):
                continue
            end = int(part.get("end") or 0)
            if end <= 0:
                continue
            out.append({"season": _season_number(part.get("season")),
                        "start": int(part.get("start") or 1), "end": end})
        if out:
            return out
    if isinstance(raw, dict):
        # 只认该分享实际扫出的最大集号 ep_max；绝不能把豆瓣总集数 ep_expected/episodes_count
        # 当成已更新集数，否则刚播 2 集但没扫出集号的链接会被误标成“全 40 集”导致后续断更。
        end = int(raw.get("ep_max") or 0)
        if end > 0:
            season = _season_number(raw.get("season"), 0) or maintenance._season_hint(title) or 1
            return [{"season": season, "start": 1, "end": end}]
    return core.coverage_of(title)


def _is_clean(raw) -> bool:
    if not isinstance(raw, dict):
        return True
    return int(raw.get("junk") or 0) <= 0 and int(raw.get("archives") or 0) <= 0


def _fresh(checked_at: str, hours: int = 6) -> bool:
    if not checked_at:
        return False
    try:
        value = datetime.fromisoformat(str(checked_at).replace("Z", "+00:00"))
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - value).total_seconds() <= hours * 3600
    except (TypeError, ValueError):
        return False


def normalize_resource(item: dict, resource: dict) -> dict | None:
    quality_text = str(resource.get("quality") or "")
    quality = core.quality_of(quality_text)
    if not quality:
        quality = core.quality_of(str(item.get("title") or ""))
    link = str(resource.get("share_url") or resource.get("url") or "").strip()
    if not link.startswith(("http://", "https://")):
        return None
    pan = core.detect_pan(link)
    if pan not in core.DRIVES:
        return None
    if str(resource.get("availability") or "active").lower() == "dead":
        return None
    if not _is_clean(resource.get("coverage")):
        return None
    title = str(item.get("title") or "").strip() or "未命名"
    coverage = _coverage(resource.get("coverage"), title,
                          int(item.get("episodes_count") or 0))
    label = core.coverage_label(coverage, title)
    raw_title = " ".join(x for x in [title, quality_text or quality, label] if x).strip()
    return {
        "title": title,
        "douban_id": str((item or {}).get("douban_id") or "").strip(),
        "signature": core.signature(pan, link),
        "pan_type": pan,
        "share_url": link,
        "passcode": str(resource.get("passcode") or ""),
        "raw_title": raw_title,
        "quality": quality,
        "coverage": coverage,
        "size_bytes": int(resource.get("size_bytes") or 0),
        "file_count": int(resource.get("file_count") or 0),
        "checked_at": str(resource.get("checked_at") or ""),
        "source": SOURCE,
        "source_label": SOURCE_LABEL,
        "source_priority": 0,
        "trusted": _fresh(str(resource.get("checked_at") or "")),
    }


def _collect(item: dict) -> list[dict]:
    resources = item.get("resources") if isinstance(item, dict) else []
    out = []
    for resource in resources or []:
        if isinstance(resource, dict):
            candidate = normalize_resource(item, resource)
            if candidate:
                out.append(candidate)
    return out


def _title_hit(entry_title: str, wanted: str) -> bool:
    """目录条目名与用户输入做包容匹配：带后缀的、只写半截的都算命中。"""
    name = _norm_title(entry_title)
    if not name or not wanted:
        return False
    return wanted in name or name in wanted


def search(title: str, douban_id: str = "", cfg: dict | None = None) -> list[dict]:
    """按豆瓣编号优先取快搜资源；没有编号时按片名搜，先精确再包容匹配。"""
    title = str(title or "").strip()
    douban_id = str(douban_id or "").strip()
    cfg = cfg or {}
    ttl = int(cfg.get("kuaisou_cache_seconds") or 600)
    key = _base(cfg) + (f":item:{douban_id}" if douban_id else f":search:{_norm_title(title)}")
    cached = _cache_get(key)
    if cached is not None:
        return list(cached)

    candidates = []
    strict = not bool((cfg or {}).get("same_name_sync", False))
    try:
        if douban_id:
            item = _item(douban_id, cfg)
            if item and _norm_title(item.get("title") or "") == _norm_title(title):
                candidates = _collect(dict(item, douban_id=str(item.get("douban_id") or douban_id)))
            elif item and not title:
                candidates = _collect(dict(item, douban_id=str(item.get("douban_id") or douban_id)))
        if not candidates and title:
            limit = max(1, min(8, int(cfg.get("kuaisou_max_items") or 3)))
            # 从严格到宽松：「逆徒 漫剧」→「逆徒」，逐个查目录，哪个先出结果就用哪个。
            for query in core.title_variants(title):
                wanted = _norm_title(query)
                entries = [x for x in _search_catalog(query, cfg)
                           if x.get("has_resources") or int(x.get("resource_count") or 0)]
                if douban_id and strict:
                    # 1.0.66：追剧已指定豆瓣条目时，目录兜底只认同一个条目（同一个 douban_id）。
                    # 以前这里按片名挑，会把同名但不同作品的短剧/老版/动画条目也倒出来，直接追错剧。
                    entries = [x for x in entries if str(x.get("douban_id") or "").strip() == douban_id]
                    picks = entries
                else:
                    picks = [x for x in entries if _norm_title(x.get("title") or "") == wanted]
                    if not picks:
                        picks = [x for x in entries if _title_hit(x.get("title") or "", wanted)][:limit]
                for entry in picks[:limit]:
                    entry_douban_id = str(entry.get("douban_id") or "").strip()
                    item = _item(entry_douban_id, cfg) if entry_douban_id else None
                    if item:
                        candidates.extend(_collect(dict(item, douban_id=str(item.get("douban_id") or entry_douban_id))))
                    if len(candidates) >= limit * 3:
                        break
                if candidates:
                    break
    except KuaiSouError:
        raise
    if candidates:
        _cache_put(key, candidates, ttl)
    return candidates


def search_all(title: str, cfg: dict | None = None) -> list[dict]:
    """不做片名判定，目录里搜到什么都倒出来；供「搜不到就放出全部结果」兜底。"""
    title = str(title or "").strip()
    if not title:
        return []
    cfg = cfg or {}
    key = f"{_base(cfg)}:all:{_norm_title(title)}"
    cached = _cache_get(key)
    if cached is not None:
        return list(cached)
    limit = max(1, min(6, int(cfg.get("kuaisou_max_items") or 3)))
    out: list[dict] = []
    try:
        entries = [x for x in _search_catalog(title, cfg)
                   if x.get("has_resources") or int(x.get("resource_count") or 0)]
    except KuaiSouError:
        raise
    for entry in entries[:limit]:
        if not entry.get("douban_id"):
            continue
        item = _item(str(entry.get("douban_id")), cfg)
        if item:
            out.extend(_collect(item))
    if out:
        _cache_put(key, out, int(cfg.get("kuaisou_cache_seconds") or 600))
    return out
