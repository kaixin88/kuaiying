#!/usr/bin/env python3
"""光鸭网盘：仓库自带客户端，转存分享并建立自有分享，无需额外容器。"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
HOME_DIR = Path(os.environ.get("KUAIYING_HOME") or BASE_DIR).expanduser()
DATA_DIR = Path(os.environ.get("KUAIYING_DATA_DIR") or HOME_DIR / "data").expanduser()
CLI = BASE_DIR / "vendor" / "guangyapan" / "bin" / "guangyapan.mjs"
LOCAL_NODE = BASE_DIR / ".runtime" / "node" / "bin" / "node"


def resolve_node() -> str:
    candidates = [shutil.which("node"), str(LOCAL_NODE) if LOCAL_NODE.exists() else None]
    for candidate in [x for x in candidates if x]:
        try:
            major = int(subprocess.check_output([candidate, "-p", "process.versions.node.split('.')[0]"],
                                                text=True, timeout=5).strip())
            if major >= 20:
                return candidate
        except Exception:
            pass
    return str(LOCAL_NODE) if LOCAL_NODE.exists() else (shutil.which("node") or "node")


NODE = resolve_node()
PROFILE = DATA_DIR / "auth" / "guangya-profile"
STATE_ROOT = DATA_DIR / "auth" / "guangya-state"
TERMINAL = ("SUCCEEDED", "PARTIAL", "FAILED", "STOPPED")


def _env(device_login: bool = False) -> dict:
    env = os.environ.copy()
    env["GUANGYAPAN_DRIVE_STATE_ROOT"] = str(STATE_ROOT)
    if device_login:
        env["GUANGYAPAN_DRIVE_LOGIN_MODE"] = "device"
    return env


def _run_raw(command: str, device_login: bool = False, timeout: int = 60) -> subprocess.CompletedProcess:
    PROFILE.mkdir(parents=True, exist_ok=True)
    return subprocess.run([NODE, str(CLI), command, "--agent-name", "KuaiYing",
                           "--agent-profile-dir", str(PROFILE)], capture_output=True,
                          text=True, timeout=timeout, env=_env(device_login))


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
    return [NODE, d["cli_path"], command, "--skill-version", d["instructions_version"],
            "--agent-name", "KuaiYing", "--agent-profile-dir", str(PROFILE)]


def run_command(command: str, device_login: bool = False, timeout: int = 60) -> dict:
    proc = subprocess.run(base(command), capture_output=True, text=True, timeout=timeout,
                          env=_env(device_login))
    return _json_out(proc)


def run_ops(ops, scene="organize", wait=60):
    prepared = prepare()
    payload = {"version": 1, "request_id": str(uuid.uuid4()), "scene": scene,
               "user_task_id": str(uuid.uuid4()), "operations": ops}
    proc = subprocess.run(base("run", prepared), input=json.dumps(payload), capture_output=True,
                          text=True, timeout=240, env=_env())
    result = _json_out(proc)
    data = result.get("data") or {}
    batch_id = result.get("batch_id") or data.get("batch_id")
    if not batch_id:
        return result, data.get("items") or []
    status = result
    for _ in range(max(1, int(wait))):
        status = _json_out(subprocess.run(base("status", prepared) + ["--batch-id", batch_id],
                                         capture_output=True, text=True, timeout=120, env=_env()))
        if status.get("batch_state") in TERMINAL:
            return status, (status.get("data") or {}).get("items") or []
        time.sleep(1.5)
    return status, (status.get("data") or {}).get("items") or []


def _files(items):
    for item in items:
        for file in ((item.get("result") or {}).get("items") or []):
            yield file


def find_folder(name, parent=""):
    _, items = run_ops([{"id": "ls", "type": "list", "remote_parent_id": parent,
                         "page_size": 100}], scene="browse", wait=8)
    for file in _files(items):
        if file.get("type") == "directory" and (file.get("name") or "").strip() == name:
            return file.get("id")
    return None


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
    _, items = run_ops([{"id": "ls", "type": "list", "remote_parent_id": folder,
                         "page_size": 100}], scene="browse", wait=8)
    return [f.get("id") for f in _files(items) if f.get("type") == "file"]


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
        target_path = args.folder.rstrip("/") + "/" + (args.title or "未命名")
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
