#!/usr/bin/env python3
"""把 Windows Edge 采集到的浏览器基础状态安全合并进 NAS 的 `baidu-web-state.json`。

保留现网已有的登录伴随 Cookie（如 STOKEN / PANPSC），不触碰用户 `cookies.json` 的 BDUSS。
"""
from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path


def atomic_write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def main() -> int:
    parser = argparse.ArgumentParser(description="合并百度设备状态到 baidu-web-state.json")
    parser.add_argument("captured", help="capture_windows_edge_baidu_profile.py 生成的 JSON")
    parser.add_argument("--target", required=True, help="NAS 上的 data/auth/baidu-web-state.json 路径")
    args = parser.parse_args()

    cap = json.loads(Path(args.captured).expanduser().read_text(encoding="utf-8"))
    if not cap.get("baiduid"):
        raise SystemExit("采集文件缺少 baiduid 字段，无法合并")

    target_path = Path(args.target).expanduser()
    target = {}
    if target_path.exists():
        try:
            target = json.loads(target_path.read_text(encoding="utf-8-sig"))
            if not isinstance(target, dict):
                target = {}
        except Exception:
            target = {}

    old_cookies = target.get("web_cookies") if isinstance(target.get("web_cookies"), dict) else {}
    new_cookies = cap.get("web_cookies") if isinstance(cap.get("web_cookies"), dict) else {}
    merged_cookies = dict(old_cookies)
    for k, v in new_cookies.items():
        merged_cookies.setdefault(k, v)

    out = dict(target)
    out["baiduid"] = out.get("baiduid") or cap["baiduid"]
    if cap.get("bid_n"):
        out["bid_n"] = cap["bid_n"]
    for key in ("screen", "dpr", "ua"):
        if cap.get(key):
            out[key] = cap[key]
    out.setdefault("first_visit_sec", cap.get("first_visit_sec") or int(time.time()) - 86400 * 7)
    out["web_cookies"] = merged_cookies
    out["profile_imported_at"] = int(time.time())
    out["profile_source"] = "windows-edge-capture"

    atomic_write(target_path, out)
    print(f"已合并百度浏览器状态 -> {target_path}")
    print(f"  baiduid={out['baiduid']}")
    print(f"  preserved_cookie_keys={sorted(merged_cookies.keys())}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
