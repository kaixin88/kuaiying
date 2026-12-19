#!/usr/bin/env python3
"""在 Windows 桌面版 Microsoft Edge 打开一次百度网盘分享页，采集基础浏览器会话标识（不导出登录票据）。

用途：让 NAS 端的 `data/auth/baidu-web-state.json` 使用与本机真实 Windows Edge 一致的
BAIDUID、__bid_n、屏幕参数与非敏感访客标识（绝不导出 BDUSS / STOKEN 等登录 Cookie）。

依赖：仅开发/采集机需要（不打入 fpk 安装包）：`pip install playwright` + 已安装 Microsoft Edge。
运行示例：
    python tools/capture_windows_edge_baidu_profile.py --out baidu-web-state.windows.json
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

DEFAULT_SHARE_URL = "https://pan.baidu.com/s/1ALHofUbw1FAbWQfcJwxK-Q?pwd=9ecf"


def main() -> int:
    parser = argparse.ArgumentParser(description="从真实 Windows Edge 采集百度网盘浏览器环境标识")
    parser.add_argument("--share-url", default=DEFAULT_SHARE_URL)
    parser.add_argument("--out", default="baidu-web-state.windows.json")
    parser.add_argument("--channel", default="msedge", help="Playwright channel，默认本机 Microsoft Edge")
    parser.add_argument("--wait-seconds", type=float, default=8.0)
    parser.add_argument("--headed", action="store_true", help="在屏幕可见位置打开窗口（默认移到屏幕外避免打扰）")
    args = parser.parse_args()

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("缺少 playwright，请先在 Windows 采集机执行：pip install playwright", file=sys.stderr)
        return 2

    work_dir = Path(tempfile.mkdtemp(prefix="baidu_profile_capture_"))
    try:
        with sync_playwright() as p:
            launch_args = [
                "--disable-blink-features=AutomationControlled",
                "--no-first-run",
                "--no-default-browser-check",
                "--window-size=1440,900",
            ]
            if not args.headed:
                launch_args.append("--window-position=-2400,-2400")
            ctx = p.chromium.launch_persistent_context(
                user_data_dir=str(work_dir),
                channel=args.channel,
                headless=False,
                no_viewport=True,
                ignore_default_args=["--enable-automation"],
                args=launch_args,
            )
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(args.share_url, wait_until="domcontentloaded", timeout=30000)
            time.sleep(max(3.0, args.wait_seconds))
            env_info = page.evaluate("""() => ({
                ua: navigator.userAgent,
                dpr: window.devicePixelRatio || 1,
                screen: window.screen.width + 'x' + window.screen.height
            })""")
            cookies = ctx.cookies()
            ctx.close()
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

    safe_keys = {"BAIDUID", "BAIDUID_BFESS", "__bid_n", "PANWEB", "csrfToken", "ndut_fmt"}
    web_cookies = {}
    for c in cookies:
        dom = str(c.get("domain") or "")
        name = str(c.get("name") or "")
        val = str(c.get("value") or "")
        if "baidu.com" in dom and name in safe_keys and val:
            web_cookies[name] = val

    if not web_cookies.get("BAIDUID"):
        print("未捕获到 BAIDUID，请检查网络或增大 --wait-seconds。", file=sys.stderr)
        return 1

    out_data = {
        "baiduid": web_cookies["BAIDUID"],
        "bid_n": web_cookies.get("__bid_n", ""),
        "first_visit_sec": int(time.time()) - 86400 * 7,
        "screen": env_info.get("screen", "1920x1080"),
        "dpr": env_info.get("dpr", 1),
        "ua": env_info.get("ua", ""),
        "web_cookies": web_cookies,
        "captured_at": int(time.time()),
        "profile_source": "windows-edge-capture",
    }
    out_path = Path(args.out).resolve()
    out_path.write_text(json.dumps(out_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"已生成百度浏览器环境状态文件：{out_path}")
    print("下一步：上传到 NAS 后用 tools/merge_baidu_device_profile.py 合并到 data/auth/baidu-web-state.json。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
