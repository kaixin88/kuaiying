#!/usr/bin/env python3
"""可选的 AI 片源清洗：只走 OpenAI 兼容接口，不配置就不启用。

原则参考 smartdl：确定性的链接去重、失效检查永远先跑；AI 只做软判断，
负责剔除明显错剧/同名不同作品/重复分享，不参与删除本地文件。
"""
from __future__ import annotations

import json
import re
import urllib.request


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
        return str(data["choices"][0]["message"]["content"] or "").strip()
    except (KeyError, IndexError, TypeError) as exc:
        raise RuntimeError("AI 返回格式不正确") from exc


def chat(cfg: dict, messages: list[dict], timeout: int = 30) -> str:
    url = _endpoint(cfg)
    if not url:
        raise RuntimeError("没有配置 AI 接口地址")
    body = json.dumps({"model": cfg.get("ai_model"), "messages": messages,
                       "temperature": 0, "max_tokens": 800}, ensure_ascii=False).encode()
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json",
        "Authorization": "Bearer " + str(cfg.get("ai_api_key") or ""),
        "User-Agent": "kuaiying-nas/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except Exception as exc:
        raise RuntimeError(f"AI 请求失败：{exc}") from exc
    try:
        return _content_from_response(json.loads(raw))
    except json.JSONDecodeError as exc:
        raise RuntimeError("AI 返回不是 JSON") from exc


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


def clean_candidates(title: str, rows: list[dict], cfg: dict) -> tuple[list[dict], dict]:
    """返回 (清洗后的候选, 元信息)。未配置 AI 时原样返回。"""
    meta = {"used": False, "before": len(rows), "after": len(rows),
            "dropped": 0, "error": "", "model": str(cfg.get("ai_model") or "")}
    if not configured(cfg) or len(rows) < max(1, int(cfg.get("ai_min_candidates") or 3)):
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
        kept = [rows[number - 1] for number in ids]
        meta.update({"used": True, "after": len(kept), "dropped": len(rows) - len(kept)})
        return kept, meta
    except Exception as exc:
        # AI 是可选增强：网络/格式失败时退回本地规则结果，不影响搜索。
        meta["error"] = str(exc)[:240]
        return rows, meta
