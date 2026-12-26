#!/usr/bin/env python3
"""光鸭网盘：仓库自带客户端，转存分享并建立自有分享，无需额外容器。"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
HOME_DIR = Path(os.environ.get("KUAIYING_HOME") or BASE_DIR).expanduser()
DATA_DIR = Path(os.environ.get("KUAIYING_DATA_DIR") or HOME_DIR / "data").expanduser()
CLI = BASE_DIR / "vendor" / "guangyapan" / "bin" / "guangyapan.mjs"
LOCAL_NODE = BASE_DIR / ".runtime" / "node" / "bin" / "node"
NODE_MIN_MAJOR = 20
NODE_CANDIDATES = (
    "/var/apps/nodejs_v24/target/bin/node",
    "/var/apps/nodejs_v22/target/bin/node",
    "/var/apps/nodejs_v20/target/bin/node",
    "/usr/local/bin/node",
    "/usr/bin/node",
)
PROFILE = DATA_DIR / "auth" / "guangya-profile"
STATE_ROOT = DATA_DIR / "auth" / "guangya-state"
_DEFAULT_PROFILE = PROFILE
_DEFAULT_STATE_ROOT = STATE_ROOT
TERMINAL = ("SUCCEEDED", "PARTIAL", "FAILED", "STOPPED")
_node_path = None


def _data_dir() -> Path:
    core_mod = sys.modules.get("core")
    if core_mod is not None and getattr(core_mod, "DATA_DIR", None):
        return Path(core_mod.DATA_DIR).expanduser()
    env_data = os.environ.get("KUAIYING_DATA_DIR")
    if env_data:
        return Path(env_data).expanduser()
    env_home = os.environ.get("KUAIYING_HOME")
    if env_home:
        return Path(env_home).expanduser() / "data"
    return DATA_DIR


def _profile_dir() -> Path:
    if PROFILE != _DEFAULT_PROFILE:
        return Path(PROFILE)
    return _data_dir() / "auth" / "guangya-profile"


def _state_root() -> Path:
    if STATE_ROOT != _DEFAULT_STATE_ROOT:
        return Path(STATE_ROOT)
    env_state = os.environ.get("GUANGYAPAN_DRIVE_STATE_ROOT")
    if env_state and "core" not in sys.modules:
        return Path(env_state).expanduser()
    return _data_dir() / "auth" / "guangya-state"


def _node_candidates() -> list[str]:
    values = []
    found = shutil.which("node")
    if found:
        values.append(found)
    for item in (*NODE_CANDIDATES, str(LOCAL_NODE)):
        if Path(item).is_file() and item not in values:
            values.append(item)
    return values


def _node_version(candidate: str) -> tuple[int, str]:
    try:
        version = subprocess.check_output(
            [candidate, "-p", "process.versions.node"],
            text=True, encoding="utf-8", errors="replace",
            timeout=5, stderr=subprocess.DEVNULL
        ).strip()
        return int(version.split(".")[0]), version
    except Exception:
        return 0, ""


def node_status(refresh: bool = False) -> dict:
    """只在用户真正使用光鸭时探测 Node；导入本模块不会启动 Node。"""
    global _node_path
    if _node_path and not refresh and Path(_node_path).is_file():
        major, version = _node_version(_node_path)
        if major >= NODE_MIN_MAJOR:
            return {"ok": True, "path": _node_path, "version": version, "major": major,
                    "message": f"Node.js {version} 已就绪"}
        _node_path = None
    found = []
    for candidate in _node_candidates():
        major, version = _node_version(candidate)
        if major:
            found.append({"path": candidate, "version": version, "major": major})
        if major >= NODE_MIN_MAJOR:
            _node_path = candidate
            return {"ok": True, "path": candidate, "version": version, "major": major,
                    "message": f"Node.js {version} 已就绪"}
    detail = "；".join(f"{item['path']} 为 {item['version']}" for item in found) or "未找到 node"
    return {"ok": False, "path": "", "version": "", "major": 0, "found": found,
            "message": f"光鸭功能需要 Node.js {NODE_MIN_MAJOR}+（当前{detail}）。"
                       "请到飞牛应用中心安装 Node.js v24，或安装系统 Node.js 20+ 后重试。"}


def ensure_node() -> str:
    status = node_status()
    if not status["ok"]:
        raise RuntimeError(status["message"])
    return status["path"]


_UUID_PATTERN = re.compile(r"^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$")


def _credentials_record_ok(path: Path) -> bool:
    """判断单个凭证文件是否代表「已授权」。

    1.0.66：光鸭官方客户端（vendor/guangyapan 1.0.3）的 Linux 凭证文件带 backend 字段：
      - {"version":1,"generation":N,"backend":"file","credentials":{"accessToken":...,"refreshToken":...,"accountId":...}}
        无桌面 DBus 时（fnOS 默认）令牌直接写在这个嵌套结构里；
      - {"version":1,"generation":N,"backend":"secret-service","entry":"<uuid>"}
        有系统密钥环时令牌存在 secret-tool 里，文件里只有条目编号；
      - {"version":1,"generation":N,"backend":"revoked"} 或带 "pending":true：已退出 / 写入未完成，不算授权。
    旧版扁平 {"accessToken":...} 以及 Windows 的 credentials.dpapi.json（{"version":1,"protected":...}）继续兼容。
    以前只认顶层 accessToken/refreshToken，对新格式永远返回 False → 扫码授权成功页面仍显示未授权。
    """
    try:
        if not path.is_file() or path.stat().st_size <= 0:
            return False
        if path.with_name(path.name + ".logged-out").exists():
            return False
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    if path.name.endswith(".dpapi.json"):
        if data.get("pending") is True:
            return False
        return bool(str(data.get("protected") or "").strip())
    if data.get("pending") is True:
        return False
    backend = str(data.get("backend") or "").strip().lower()
    if backend == "revoked":
        return False
    if backend == "file":
        creds = data.get("credentials")
        return isinstance(creds, dict) and bool(creds.get("accessToken") or creds.get("refreshToken"))
    if backend == "secret-service":
        return bool(_UUID_PATTERN.match(str(data.get("entry") or "").strip().lower()))
    if backend in ("keychain", "legacy"):
        # macOS 钥匙串记录：entry 是钥匙串条目 uuid；legacy 用固定 service/account，同样说明保存过登录。
        return True if backend == "legacy" else bool(_UUID_PATTERN.match(str(data.get("entry") or "").strip().lower()))
    nested = data.get("credentials")
    if isinstance(nested, dict) and (nested.get("accessToken") or nested.get("refreshToken")):
        return True
    return bool(data.get("accessToken") or data.get("refreshToken"))


def has_credentials() -> bool:
    """只看本机是否存有光鸭令牌，不启动 Node，供页面状态轮询使用。"""
    state_root = _state_root()
    paths = list(state_root.glob("agents/*/account/credentials.json"))
    paths += list(state_root.glob("agents/*/account/credentials.dpapi.json"))
    return any(_credentials_record_ok(path) for path in paths)


def clear_local_auth() -> None:
    for path in (_profile_dir(), _state_root()):
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)


def _env(device_login: bool = False) -> dict:
    env = os.environ.copy()
    env["GUANGYAPAN_DRIVE_STATE_ROOT"] = str(_state_root())
    if device_login:
        env["GUANGYAPAN_DRIVE_LOGIN_MODE"] = "device"
    return env


def _run_raw(command: str, device_login: bool = False, timeout: int = 60) -> subprocess.CompletedProcess:
    node = ensure_node()
    profile = _profile_dir()
    profile.mkdir(parents=True, exist_ok=True)
    return subprocess.run([node, str(CLI), command, "--agent-name", "KuaiYing",
                           "--agent-profile-dir", str(profile)], capture_output=True,
                          text=True, encoding="utf-8", errors="replace",
                          timeout=timeout, env=_env(device_login))


def _json_out(proc: subprocess.CompletedProcess) -> dict:
    try:
        return json.loads((proc.stdout or "").strip())
    except json.JSONDecodeError:
        return {"code": "BAD_OUTPUT", "stdout": (proc.stdout or "")[-1500:],
                "stderr": (proc.stderr or "")[-800:]}


def prepare() -> dict:
    data = _json_out(_run_raw("prepare"))
    if not data.get("data", {}).get("cli_path"):
        raise RuntimeError("光鸭客户端初始化失败：" + json.dumps(data, ensure_ascii=False)[:1000])
    return data


def base(command: str, prepared: dict | None = None) -> list[str]:
    p = prepared or prepare()
    d = p["data"]
    return [ensure_node(), d["cli_path"], command, "--skill-version", d["instructions_version"],
            "--agent-name", "KuaiYing", "--agent-profile-dir", str(_profile_dir())]


def run_command(command: str, device_login: bool = False, timeout: int = 60) -> dict:
    proc = subprocess.run(base(command), capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout,
                          env=_env(device_login))
    return _json_out(proc)


def logout() -> dict:
    """优先通知官方客户端退出；Node 不可用时也能清掉本机授权。"""
    try:
        return run_command("logout", timeout=60)
    except Exception:
        clear_local_auth()
        return {"code": "OK", "data": {"logged_in": False}, "local_only": True}


def run_ops(ops, scene="organize", wait=60):
    prepared = prepare()
    payload = {"version": 1, "request_id": str(uuid.uuid4()), "scene": scene,
               "user_task_id": str(uuid.uuid4()), "operations": ops}
    proc = subprocess.run(base("run", prepared), input=json.dumps(payload), capture_output=True,
                          text=True, encoding="utf-8", errors="replace", timeout=240, env=_env())
    result = _json_out(proc)
    data = result.get("data") or {}
    batch_id = result.get("batch_id") or data.get("batch_id")
    if not batch_id:
        return result, data.get("items") or []
    status = result
    for _ in range(max(1, int(wait))):
        status = _json_out(subprocess.run(base("status", prepared) + ["--batch-id", batch_id],
                                         capture_output=True, text=True,
                                         encoding="utf-8", errors="replace", timeout=120, env=_env()))
        if status.get("batch_state") in TERMINAL:
            return status, (status.get("data") or {}).get("items") or []
        time.sleep(1.5)
    return status, (status.get("data") or {}).get("items") or []


def _files(items):
    for item in items:
        for file in ((item.get("result") or {}).get("items") or []):
            yield file


def find_folder(name, parent=""):
    for file in list_folder(parent):
        if file.get("type") == "directory" and (file.get("name") or "").strip() == name:
            return file.get("id")
    return None


def list_folder(parent=""):
    page = 0
    while True:
        _, items = run_ops([{"id": "ls", "type": "list", "remote_parent_id": parent,
                             "page": page, "page_size": 100}], scene="browse", wait=8)
        if not items or any(item.get("state") != "SUCCEEDED" for item in items):
            raise RuntimeError("读取光鸭目录失败或尚未完成")
        yield from _files(items)
        if not any((item.get("result") or {}).get("has_more") for item in items):
            return
        page += 1


def ensure_folder(name, parent=""):
    found = find_folder(name, parent)
    if found:
        return found
    result, items = run_ops([{"id": "mk", "type": "create_folder", "remote_parent_id": parent,
                              "name": name}], scene="organize", wait=30)
    for item in items:
        file_id = (item.get("result") or {}).get("fileId")
        if file_id:
            return file_id
    raise RuntimeError("创建光鸭目录失败：" + json.dumps(result, ensure_ascii=False)[:600])


def ensure_path(path: str) -> str:
    parent = ""
    for part in [x for x in path.replace("\\", "/").split("/") if x.strip()]:
        parent = ensure_folder(part.strip(), parent)
    return parent


def list_ids(folder):
    return [f.get("id") for f in list_folder(folder)
            if f.get("type") in ("file", "directory") and f.get("id")]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--probe", action="store_true")
    parser.add_argument("--url")
    parser.add_argument("--title", default="")
    parser.add_argument("--code", default=None)
    parser.add_argument("--folder", default="/快影自动追剧")
    parser.add_argument("--no-share", action="store_true")
    args = parser.parse_args()
    if args.probe:
        if not has_credentials():
            print(json.dumps({"ok": False, "authorized": False, "reason": "not_authorized",
                              "message": "尚未授权光鸭"}, ensure_ascii=False))
            return
        status = node_status()
        if not status["ok"]:
            print(json.dumps({"ok": False, "authorized": True, "reason": "node_missing",
                              "message": status["message"]}, ensure_ascii=False))
            return
        _, items = run_ops([{"id": "r", "type": "account_rights"}], scene="account_rights", wait=5)
        rights = (items[0].get("result") if items else {}) or {}
        space = rights.get("space") or {}
        print(json.dumps({"ok": bool(space), "probe": True, "remaining_bytes": space.get("remaining_bytes"),
                          "used_bytes": space.get("used_bytes"), "total_bytes": space.get("total_bytes")},
                         ensure_ascii=False))
        return
    if not args.url:
        print(json.dumps({"ok": False, "error": "need --url"}, ensure_ascii=False))
        return
    try:
        from core import safe_filename
        target_path = args.folder.rstrip("/") + "/" + safe_filename(args.title or "未命名")
        folder = ensure_path(target_path)
        op = {"id": "save", "type": "save_share", "share_url": args.url, "target_parent_id": folder}
        if args.code:
            op["code"] = args.code
        result, items = run_ops([op], scene="restore", wait=240)
        if not [i for i in items if i.get("state") == "SUCCEEDED"]:
            print(json.dumps({"ok": False, "stage": "save_share", "resp": result}, ensure_ascii=False))
            return
        ids = []
        for _ in range(36):
            ids = list_ids(folder)
            if ids:
                break
            time.sleep(5)
        if not ids:
            print(json.dumps({"ok": False, "stage": "list_empty"}, ensure_ascii=False))
            return
        if args.no_share:
            print(json.dumps({"ok": True, "files": len(ids), "folder": target_path}, ensure_ascii=False))
            return
        result, items = run_ops([{"id": "share", "type": "create_share", "remote_ids": ids[:100],
                                  "title": args.title or None, "validity_seconds": 0}], scene="share", wait=240)
        share = None
        for item in items:
            value = item.get("result") or {}
            if value.get("shareUrl"):
                share = {"url": value.get("shareUrl"), "title": value.get("title"), "code": value.get("code")}
        print(json.dumps({"ok": bool(share), "share": share, "files": len(ids), "folder": target_path,
                          "resp": None if share else result}, ensure_ascii=False))
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
