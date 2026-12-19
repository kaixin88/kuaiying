#!/usr/bin/env python3
"""把 Windows Chrome 采集到的设备指纹合并进 NAS 的 `quark-web-state.json`。

会保留目标文件已有的 `web_cookies`（如已登录获得的 ctoken/__sdid）以及已有的 b_user_id（如存在且有效），
避免破坏现网登录态；只更新 `profile` 设备环境画像与设备辅助 ID。
"""
from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

PRESERVE_DEVICE_IDS = True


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
    parser = argparse.ArgumentParser(description="合并夸克设备指纹到 quark-web-state.json")
    parser.add_argument("captured", help="capture_windows_chrome_profile.py 生成的 JSON")
    parser.add_argument("--target", required=True, help="NAS 上的 data/auth/quark-web-state.json 路径")
    args = parser.parse_args()

    cap_path = Path(args.captured).expanduser()
    target_path = Path(args.target).expanduser()
    cap = json.loads(cap_path.read_text(encoding="utf-8"))
    if not isinstance(cap.get("profile"), dict) or not cap["profile"].get("cfp"):
        raise SystemExit("采集文件缺少 profile/cfp 字段，无法合并")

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
    out.setdefault("b_user_id", cap.get("b_user_id"))
    out.setdefault("wpk_wid", cap.get("wpk_wid"))
    out.setdefault("itrace_wid", cap.get("itrace_wid"))
    if not out.get("b_user_id"):
        out["b_user_id"] = cap.get("b_user_id")
    if not out.get("first_visit_ms"):
        out["first_visit_ms"] = cap.get("first_visit_ms") or int(time.time() * 1000) - 86400_000
    out["profile"] = dict(cap["profile"])
    out["web_cookies"] = merged_cookies
    out["profile_imported_at"] = int(time.time())
    out["profile_source"] = "windows-chrome-capture"

    atomic_write(target_path, out)
    print(f"已合并设备指纹 -> {target_path}")
    print(f"  cfp={out['profile'].get('cfp')}")
    print(f"  afp={out['profile'].get('afp')}")
    print(f"  uss={out['profile'].get('uss')}, wglr={out['profile'].get('wglr')}")
    print(f"  preserved_cookie_keys={sorted(merged_cookies.keys())}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
