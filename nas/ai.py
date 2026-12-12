#!/usr/bin/env python3
"""可选的 AI 片源清洗：只走 OpenAI 兼容接口，不配置就不启用。

原则参考 smartdl：确定性的链接去重、失效检查永远先跑；AI 只做软判断，
负责剔除明显错剧/同名不同作品/重复分享，不参与删除本地文件。
"""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request

# 同一个片名、同一组候选在短时间内重复搜索时复用结果，省网关 token。
_CACHE: dict[tuple, tuple[float, list[int], dict]] = {}
_COOLDOWN: dict[str, float] = {}
_CACHE_TTL = 600
_FAIL_COOLDOWN = 60


def reset_runtime_state() -> None:
    """测试或多槽切换时清空进程内缓存。"""
    _CACHE.clear()
    _COOLDOWN.clear()
    _EP_CACHE.clear()


def _endpoint(cfg: dict) -> str:
    base = str(cfg.get("ai_base_url") or "").strip().rstrip("/")
    if not base:
        return ""
    return base if base.endswith("/chat/completions") else base + "/chat/completions"


def configured(cfg: dict) -> bool:
    return bool(cfg.get("ai_clean_enabled") and cfg.get("ai_api_key")
                and cfg.get("ai_model") and _endpoint(cfg))


def _content_from_response(data: dict) -> str:
    try:
        message = data["choices"][0]["message"] or {}
    except (KeyError, IndexError, TypeError) as exc:
        raise RuntimeError("AI 返回格式不正确") from exc
    content = message.get("content")
    if isinstance(content, list):
        content = "".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
    text = str(content or "").strip()
    if not text:
        # 少数推理模型把正文放在 reasoning_content；只有正文为空时才兜底。
        text = str(message.get("reasoning_content") or "").strip()
    if not text:
        raise RuntimeError("AI 返回内容为空")
    return text


def _post(cfg: dict, body: bytes, timeout: int) -> str:
    url = _endpoint(cfg)
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json",
        "Authorization": "Bearer " + str(cfg.get("ai_api_key") or ""),
        "User-Agent": "kuaiying-nas/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


RETRY_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}


def chat(cfg: dict, messages: list[dict], timeout: int = 30) -> str:
    import core
    url = _endpoint(cfg)
    if not url:
        raise RuntimeError("没有配置 AI 接口地址")
    body = json.dumps({"model": cfg.get("ai_model"), "messages": messages,
                       "temperature": 0, "max_tokens": 1200}, ensure_ascii=False).encode()
    last_error = "AI 请求失败"
    # 网关/上游偶发 429/5xx 时短暂退避一次；仍然失败就交给本地规则兜底。
    for attempt in range(2):
        try:
            raw = _post(cfg, body, core.remaining_timeout(cfg, timeout))
            try:
                return _content_from_response(json.loads(raw))
            except json.JSONDecodeError as exc:
                raise RuntimeError("AI 返回不是 JSON") from exc
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read(500).decode("utf-8", "replace")
            except Exception:
                pass
            last_error = f"AI 请求失败：HTTP {exc.code}" + (f"：{detail[:160]}" if detail else "")
            if exc.code not in RETRY_STATUS or attempt == 1:
                raise RuntimeError(last_error) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = f"AI 请求失败：{exc}"
            if attempt == 1:
                raise RuntimeError(last_error) from exc
        time.sleep(min(0.8, core.remaining_timeout(cfg, 0.8)) if attempt == 0 else 0)
    raise RuntimeError(last_error)


def _json_object(text: str) -> dict:
    text = (text or "").strip()
    if "```" in text:
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text).strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise RuntimeError("AI 没有返回 JSON 对象")
    value = json.loads(text[start:end + 1])
    if not isinstance(value, dict):
        raise RuntimeError("AI 返回的 JSON 不是对象")
    return value


PROMPT = """你是影视网盘资源清洗器。目标作品：{title}

下面是从多个网盘搜到的候选分享（只含标题、清晰度、覆盖集数、大小、网盘）：
{items}

请完成两件事：
1. 剔除明显不是目标作品的候选：同名但不同作品、动画/真人同名、旧电影/新剧、短剧、预告/花絮/解说/原声带、音频或非视频资源。
2. 同一作品、同一清晰度、同一集数覆盖的多条重复分享，只保留最值得用的一条（优先体积更大、集数更完整、标题更干净）。

规则：
- 不确定的保留，宁可多留，不要错杀。
- 不要因为清晰度不同而删除；那是可选版本。
- 只返回 JSON，不要解释。格式：
{{"keep":[1,3,5],"drop":[{{"id":2,"reason":"另一部同名电影"}}]}}
keep 里必须包含所有应保留的 id；如果全都明显不对，keep 可以为空数组。"""


def _cache_key(title: str, rows: list[dict], cfg: dict) -> tuple:
    signature = []
    for row in rows:
        signature.append((
            str(row.get("raw_title") or "")[:180],
            str(row.get("quality") or ""),
            str(row.get("coverage_label") or ""),
            int(row.get("size_bytes") or 0),
            str(row.get("pan_type") or ""),
        ))
    return (_endpoint(cfg), str(cfg.get("ai_model") or ""), title, tuple(signature))


def clean_candidates(title: str, rows: list[dict], cfg: dict) -> tuple[list[dict], dict]:
    """返回 (清洗后的候选, 元信息)。未配置 AI 时原样返回。"""
    meta = {"used": False, "before": len(rows), "after": len(rows),
            "dropped": 0, "error": "", "model": str(cfg.get("ai_model") or ""),
            "cached": False}
    if not configured(cfg) or len(rows) < max(1, int(cfg.get("ai_min_candidates") or 3)):
        return rows, meta
    endpoint = _endpoint(cfg)
    now = time.time()
    cache_key = _cache_key(title, rows, cfg)
    hit = _CACHE.get(cache_key)
    if hit and now - hit[0] < _CACHE_TTL:
        cached_meta = dict(hit[2])
        cached_meta["cached"] = True
        return [rows[number - 1] for number in hit[1]], cached_meta
    if _COOLDOWN.get(endpoint, 0) > now:
        meta["error"] = "AI 上次请求失败，正在短暂冷却；已使用本地规则"
        return rows, meta
    items = []
    for index, row in enumerate(rows, 1):
        size = int(row.get("size_bytes") or 0)
        items.append({"id": index,
                      "name": str(row.get("raw_title") or "")[:180],
                      "quality": row.get("quality") or "",
                      "coverage": row.get("coverage_label") or "",
                      "size_mb": round(size / 1048576) if size else 0,
                      "pan": row.get("pan_type") or ""})
    prompt = PROMPT.format(title=title,
                           items=json.dumps(items, ensure_ascii=False, indent=1))
    try:
        content = chat(cfg, [{"role": "user", "content": prompt}],
                       timeout=max(10, int(cfg.get("ai_timeout") or 30)))
        data = _json_object(content)
        keep = data.get("keep")
        if not isinstance(keep, list):
            raise RuntimeError("AI 返回缺少 keep 列表")
        ids = []
        for value in keep:
            try:
                number = int(value)
            except (TypeError, ValueError):
                continue
            if 1 <= number <= len(rows) and number not in ids:
                ids.append(number)
        # 空 keep 只有在 AI 逐条给出 drop 理由时才认；否则按格式异常回退，
        # 防止模型偶发输出空数组把整页结果清空。
        if not ids:
            drops = data.get("drop")
            if not (isinstance(drops, list) and len(drops) >= len(rows)):
                raise RuntimeError("AI 返回空 keep 但缺少逐条剔除理由")
        kept = [rows[number - 1] for number in ids]
        meta.update({"used": True, "after": len(kept), "dropped": len(rows) - len(kept)})
        if len(_CACHE) > 200:
            oldest = min(_CACHE, key=lambda key: _CACHE[key][0])
            _CACHE.pop(oldest, None)
        _CACHE[cache_key] = (now, ids, dict(meta))
        _COOLDOWN.pop(endpoint, None)
        return kept, meta
    except Exception as exc:
        # AI 是可选增强：网络/格式失败时退回本地规则结果，不影响搜索。
        _COOLDOWN[endpoint] = time.time() + _FAIL_COOLDOWN
        meta["error"] = str(exc)[:240]
        return rows, meta


EPISODE_PROMPT = """你是影视文件名解析器。目标作品：{title}

下面是网盘里已经转存、但文件名没写清第几集或第几期的视频文件：
{names}

请推断每个文件是第几集或第几期（综艺按「期」）：
- 文件名里的日期（2024-01-05、20240105）不是集数；同一天拆成多个文件时给同一个编号。
- 「上」「下」「上集」「下集」只是同一期的两段，编号必须相同。
- 确实判断不出来的给 0。

只返回 JSON 数组，不要解释。格式：
[{{"name":"原文件名","no":3}},{{"name":"另一个.mkv","no":0}}]"""

_EP_CACHE: dict[tuple, tuple[float, dict]] = {}


def _json_array(text: str) -> list:
    text = (text or "").strip()
    if "```" in text:
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text).strip()
    start, end = text.find("["), text.rfind("]")
    if start < 0 or end <= start:
        raise RuntimeError("AI 没有返回 JSON 数组")
    value = json.loads(text[start:end + 1])
    if not isinstance(value, list):
        raise RuntimeError("AI 返回的 JSON 不是数组")
    return value


def guess_episodes(cfg: dict, title: str, names: list) -> dict:
    """让 AI 给认不出集数的文件名补编号；未配置或失败时返回空字典。"""
    if not configured(cfg):
        return {}
    picked = [str(x) for x in names if str(x or "").strip()][:40]
    if not picked:
        return {}
    endpoint = _endpoint(cfg)
    now = time.time()
    key = (endpoint, str(cfg.get("ai_model") or ""), title, tuple(picked))
    hit = _EP_CACHE.get(key)
    if hit and now - hit[0] < _CACHE_TTL:
        return dict(hit[1])
    cool = endpoint + ":episode"
    if _COOLDOWN.get(cool, 0) > now:
        return {}
    prompt = EPISODE_PROMPT.format(title=title, names=json.dumps(picked, ensure_ascii=False, indent=1))
    try:
        content = chat(cfg, [{"role": "user", "content": prompt}],
                       timeout=max(10, int(cfg.get("ai_timeout") or 30)))
        rows = _json_array(content)
    except Exception:
        # AI 只做增强，失败就退回本地规则，不让扫描阻塞。
        _COOLDOWN[cool] = time.time() + _FAIL_COOLDOWN
        return {}
    result = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or "")
        try:
            number = int(row.get("no") or row.get("episode") or 0)
        except (TypeError, ValueError):
            continue
        if name in picked and 0 < number < 1000:
            result[name] = number
    if len(_EP_CACHE) > 100:
        _EP_CACHE.pop(min(_EP_CACHE, key=lambda item: _EP_CACHE[item][0]), None)
    _EP_CACHE[key] = (now, dict(result))
    _COOLDOWN.pop(cool, None)
    return result
