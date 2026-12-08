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
from pathlib import Path

VERSION = "1.0.0"
PROTOCOL = "2024-11-05"


def _base_url() -> str:
    return (os.environ.get("KUAIYING_BASE_URL") or "http://127.0.0.1:8765").rstrip("/")


def _token() -> str:
    token = (os.environ.get("KUAIYING_KEY") or "").strip()
    if token:
        return token
    data_dir = Path(os.environ.get("KUAIYING_DATA_DIR") or (Path(__file__).parent / "data"))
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
    return {k: item.get(k) for k in keys if item.get(k) not in (None, "", 0, [])}


def tool_search(title: str, include_resources: bool = True) -> dict:
    title = str(title or "").strip()
    if not title:
        raise ValueError("title 不能为空")
    douban = _request("POST", "/api/search", {"title": title}, timeout=20)
    result = {"title": title, "douban": douban.get("douban", [])[:10],
              "douban_error": douban.get("douban_error", ""), "resources": []}
    if include_resources:
        try:
            resources = _request("POST", "/api/search/resources", {"title": title}, timeout=60)
            result["resources"] = [_short(x) for x in (resources.get("results") or [])[:20]]
            result["resource_error"] = resources.get("resource_error", "")
        except Exception as exc:
            result["resource_error"] = str(exc)
    return result


def tool_list_subscriptions() -> dict:
    state = _request("GET", "/api/state", timeout=20)
    return {"subscriptions": state.get("subscriptions", []),
            "jobs": state.get("jobs", [])[:20]}


def tool_add_subscription(title: str, douban_id: str = "") -> dict:
    title = str(title or "").strip()
    if not title:
        raise ValueError("title 不能为空")
    return _request("POST", "/api/subscriptions", {"title": title, "douban_id": douban_id})


def tool_list_jobs() -> dict:
    return _request("GET", "/api/jobs", timeout=20)


def tool_download_resource(resource_id: str, action: str = "download", title: str = "") -> dict:
    resource_id = str(resource_id or "").strip()
    if not resource_id:
        raise ValueError("resource_id 不能为空；请先调用 search 获取 id")
    if action not in ("transfer", "download"):
        raise ValueError("action 只能是 transfer 或 download")
    return _request("POST", "/api/jobs", {"id": resource_id, "action": action,
                                          "title": title or None}, timeout=20)


TOOLS = [
    {
        "name": "search",
        "description": "按剧名搜索豆瓣影片和已授权网盘的可用片源。返回结果中的 id 可用于 download_resource。",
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
        "description": "把一部影片加入追剧，后台会按当前清晰度和已授权网盘自动找片源。",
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
        if name == "download_resource":
            return _result(tool_download_resource(arguments.get("resource_id", ""),
                                                  arguments.get("action", "download"),
                                                  arguments.get("title", "")))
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
