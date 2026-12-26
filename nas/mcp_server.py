#!/usr/bin/env python3
"""本地智能体 MCP 桥：只通过 stdio 与本机 Agent 通信，不开放新的网络端口。

Agent 通过现有网页 API 操作快影。需要设置 KUAIYING_BASE_URL 和 KUAIYING_KEY；
如果不设置 KEY，会读取本机 data/ui-token.txt（Docker 为 /data/ui-token.txt）。
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

VERSION = "1.0.66"
PROTOCOL = "2024-11-05"
MAX_TITLE_LENGTH = 60


def _base_url() -> str:
    return (os.environ.get("KUAIYING_BASE_URL") or "http://127.0.0.1:8765").rstrip("/")


def _token() -> str:
    token = (os.environ.get("KUAIYING_KEY") or "").strip()
    if token:
        return token
    raw_dir = os.environ.get("KUAIYING_DATA_DIR")
    data_dir = Path(raw_dir) if raw_dir else (Path("/data") if Path("/data/ui-token.txt").exists() else (Path(__file__).parent / "data"))
    try:
        return (data_dir / "ui-token.txt").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _request(method: str, path: str, payload: dict | None = None, timeout: int = 45) -> dict:
    url = _base_url() + path
    data = None
    headers = {"Accept": "application/json", "Authorization": "Bearer " + _token()}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            message = json.loads(body).get("error") or body
        except Exception:
            message = body
        raise RuntimeError(f"快影接口返回 {exc.code}：{message}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"连不上快影：{exc.reason}；请确认 KUAIYING_BASE_URL 和网页服务") from exc


def _short(item: dict) -> dict:
    keys = ("id", "title", "raw_title", "quality", "pan", "coverage_label", "size_bytes",
            "share_url", "passcode", "source_label", "file_count")
    out = {k: item.get(k) for k in keys if item.get(k) not in (None, "", 0, [])}
    if out.get("source_label") == "快搜" or item.get("source") == "kuaisou":
        out.pop("source_label", None)
    return out


def _title(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError("title 不能为空")
    if len(text) > MAX_TITLE_LENGTH:
        raise ValueError(f"片名太长（{len(text)} 字），请只传片名，最多 {MAX_TITLE_LENGTH} 字")
    return text


def tool_search(title: str, include_resources: bool = True) -> dict:
    title = _title(title)
    # 豆瓣与片源并行查：片源可能慢，AI 也不该为豆瓣再串行多等一轮。
    with ThreadPoolExecutor(max_workers=2) as pool:
        douban_future = pool.submit(_request, "POST", "/api/search", {"title": title}, timeout=25)
        resources_future = (pool.submit(_request, "POST", "/api/search/resources",
                                        {"title": title}, timeout=28)
                            if include_resources else None)
        douban = douban_future.result()
        result = {"title": title, "douban": douban.get("douban", [])[:10],
                  "douban_error": douban.get("douban_error", ""), "resources": []}
        if resources_future is not None:
            try:
                resources = resources_future.result()
                result["resources"] = [_short(x) for x in (resources.get("results") or [])[:20]]
                result["resource_error"] = resources.get("resource_error", "")
                result["search_state"] = resources.get("search_state", "done")
                result["searching"] = bool(resources.get("searching"))
                if result["searching"]:
                    result["hint"] = "片源仍在后台查询；稍后再次调用 search 同一片名即可取结果，不要重复换关键词。"
            except Exception as exc:
                result["resource_error"] = str(exc)
                result["search_state"] = "service_error"
    return result


def tool_list_subscriptions() -> dict:
    state = _request("GET", "/api/state", timeout=20)
    return {"subscriptions": state.get("subscriptions", []),
            "jobs": state.get("jobs", [])[:20]}


def tool_add_subscription(title: str, douban_id: str = "") -> dict:
    title = _title(title)
    return _request("POST", "/api/subscriptions", {"title": title, "douban_id": douban_id})


def tool_list_jobs() -> dict:
    return _request("GET", "/api/jobs", timeout=20)


def tool_get_settings() -> dict:
    state = _request("GET", "/api/state", timeout=20)
    return {"config": state.get("config", {}),
            "resolved_download_root": state.get("resolved_download_root", "")}


def tool_update_settings(settings: dict) -> dict:
    if not isinstance(settings, dict) or not settings:
        raise ValueError("settings 不能为空；先调用 get_settings 查看当前配置")
    allowed = {"target_drive", "save_root", "download_root", "subscription_save_mode",
               "qualities", "cleanup_after_download", "interval_minutes", "verify_sample",
               "quiet_hours_enabled", "quiet_hours_start", "quiet_hours_end",
               "random_minute_enabled", "random_minute", "same_name_sync"}
    unknown = sorted(set(settings) - allowed)
    if unknown:
        raise ValueError("不支持的设置项：" + ", ".join(unknown))
    return _request("POST", "/api/settings", settings, timeout=20)


def tool_list_storage() -> dict:
    return _request("GET", "/api/storage", timeout=20)


def tool_download_resource(resource_id: str, action: str = "download", title: str = "") -> dict:
    resource_id = str(resource_id or "").strip()
    if not resource_id:
        raise ValueError("resource_id 不能为空；请先调用 search 获取 id")
    if action not in ("transfer", "download"):
        raise ValueError("action 只能是 transfer 或 download")
    return _request("POST", "/api/jobs", {"id": resource_id, "action": action,
                                          "title": title or None}, timeout=20)


def tool_cancel_job(job_id: int) -> dict:
    try:
        value = int(job_id)
    except (TypeError, ValueError):
        raise ValueError("job_id 必须是正整数")
    if value <= 0:
        raise ValueError("job_id 必须是正整数")
    return _request("POST", f"/api/jobs/{value}/cancel", {}, timeout=20)


TOOLS = [
    {
        "name": "search",
        "description": "按剧名搜索豆瓣影片和已授权网盘的可用片源。返回结果中的 id 可用于 download_resource。片源最多等约 20 秒；若返回 searching=true，说明后台还在查，稍后再次调用同一片名即可，不要连续换关键词重试。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "剧名或影片名"},
                "include_resources": {"type": "boolean", "default": True,
                                      "description": "是否同时查网盘片源，默认 true"},
            },
            "required": ["title"],
        },
    },
    {
        "name": "list_subscriptions",
        "description": "查看我的追剧清单、进度和最近的下载/转存任务。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "add_subscription",
        "description": "把一部影片加入追剧，立即返回（run_now=queued），找片源、转存和下载都在后台按巡检节奏完成；不需要等结果，之后用 list_subscriptions / list_jobs 查进度。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "剧名或影片名"},
                "douban_id": {"type": "string", "description": "豆瓣条目编号，可选"},
            },
            "required": ["title"],
        },
    },
    {
        "name": "list_jobs",
        "description": "查看下载、转存和清理任务的状态与进度。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_settings",
        "description": "读取快影当前设置，包括默认保存位置、网盘、目录、清晰度和追剧间隔；API Key 只返回是否已保存。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "update_settings",
        "description": "修改快影设置。download_root 只能从 list_storage 返回的可写目录里选；interval_minutes 最小 20；quiet_hours_* 是夜间不自动巡检时段（默认 0-7 点），random_minute* 是避开整点的随机巡检分钟（默认开启）；下载目录为空或越界会直接报错，不会静默改写。执行前先调用 get_settings 并向用户确认。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "settings": {
                    "type": "object",
                    "description": "要修改的设置项；只传需要改的字段",
                    "properties": {
                        "target_drive": {"type": "string", "enum": ["quark", "guangya", "baidu"]},
                        "save_root": {"type": "string", "description": "网盘保存目录，例如 /快影自动追剧"},
                        "download_root": {"type": "string", "description": "NAS 下载目录，可先调用 list_storage 查看可写目录"},
                        "subscription_save_mode": {"type": "string", "enum": ["cloud", "local"], "description": "cloud=只转存网盘；local=转存后下载到 NAS"},
                        "qualities": {"type": "array", "items": {"type": "string", "enum": ["2160p", "1080p", "720p", "remux"]}},
                        "cleanup_after_download": {"type": "boolean"},
                        "interval_minutes": {"type": "integer", "minimum": 20},
                        "verify_sample": {"type": "integer", "minimum": 1},
                        "quiet_hours_enabled": {"type": "boolean", "description": "夜间免打扰：默认开启，该时段不自动巡检"},
                        "quiet_hours_start": {"type": "integer", "minimum": 0, "maximum": 23, "description": "免打扰开始小时，默认 0"},
                        "quiet_hours_end": {"type": "integer", "minimum": 0, "maximum": 23, "description": "免打扰结束小时（不含），默认 7"},
                        "random_minute_enabled": {"type": "boolean", "description": "随机分钟巡检：默认开启，避开整点"},
                        "random_minute": {"type": "integer", "minimum": -1, "maximum": 59, "description": "固定的巡检分钟 0-59；-1 表示自动随机抽取"},
                        "same_name_sync": {"type": "boolean", "description": "是否同步追同名剧：默认 false，只追所选豆瓣条目；true 时片名相同就一起追，容易追错"},
                    },
                    "additionalProperties": False,
                },
            },
            "required": ["settings"],
        },
        "annotations": {"destructiveHint": True},
    },
    {
        "name": "list_storage",
        "description": "列出快影进程当前能看到的磁盘/目录，以及是否可写，用于给 download_root 选路径。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "download_resource",
        "description": "把搜索结果中的某条片源转存到网盘或下载到 NAS。属于写操作，执行前请让用户确认。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "resource_id": {"type": "string", "description": "search 返回的片源 id"},
                "action": {"type": "string", "enum": ["transfer", "download"], "default": "download"},
                "title": {"type": "string", "description": "本次任务显示的剧名，可选"},
            },
            "required": ["resource_id"],
        },
        "annotations": {"destructiveHint": True},
    },
    {
        "name": "cancel_job",
        "description": "取消单个正在排队、转存或下载的任务，并清理该任务所属的未完成分片。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "integer", "minimum": 1, "description": "list_jobs 返回的任务编号 id"},
            },
            "required": ["job_id"],
        },
        "annotations": {"destructiveHint": True},
    },
]


def _result(value: dict) -> dict:
    return {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}],
            "isError": False}


def _error(message: str) -> dict:
    return {"content": [{"type": "text", "text": message}], "isError": True}


def call_tool(name: str, arguments: dict) -> dict:
    try:
        if name == "search":
            return _result(tool_search(arguments.get("title", ""),
                                       bool(arguments.get("include_resources", True))))
        if name == "list_subscriptions":
            return _result(tool_list_subscriptions())
        if name == "add_subscription":
            return _result(tool_add_subscription(arguments.get("title", ""),
                                                 arguments.get("douban_id", "")))
        if name == "list_jobs":
            return _result(tool_list_jobs())
        if name == "get_settings":
            return _result(tool_get_settings())
        if name == "update_settings":
            return _result(tool_update_settings(arguments.get("settings") or {}))
        if name == "list_storage":
            return _result(tool_list_storage())
        if name == "download_resource":
            return _result(tool_download_resource(arguments.get("resource_id", ""),
                                                  arguments.get("action", "download"),
                                                  arguments.get("title", "")))
        if name == "cancel_job":
            return _result(tool_cancel_job(arguments.get("job_id")))
        return _error(f"未知工具：{name}")
    except Exception as exc:
        return _error(str(exc))


def handle(message: dict):
    method = message.get("method")
    request_id = message.get("id")
    if method == "initialize":
        params = message.get("params") or {}
        return {"jsonrpc": "2.0", "id": request_id, "result": {
            "protocolVersion": params.get("protocolVersion") or PROTOCOL,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "kuaiying", "version": VERSION},
        }}
    if method == "notifications/initialized":
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = message.get("params") or {}
        return {"jsonrpc": "2.0", "id": request_id,
                "result": call_tool(str(params.get("name") or ""), params.get("arguments") or {})}
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": f"不支持的方法：{method}"}}


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
            response = handle(message)
        except Exception as exc:
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()



