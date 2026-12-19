#!/usr/bin/env python3
"""在 Windows 桌面版 Google Chrome 里真实打开一次夸克分享页，采集 ACS 环境上下文环境报文里的设备指纹。

用途：让 NAS 端 1.0.63 的 `quark-web-state.json` 使用与本机真实 Windows Chrome 一致的
Canvas/WebGL/Audio/字体等设备哈希与屏幕参数，而不是固定模板值。

依赖：仅开发/采集机需要（不进入 fpk 安装包）：`pip install playwright` + 已安装 Google Chrome。
运行示例：
    python tools/capture_windows_chrome_profile.py --out quark-web-state.windows.json

采集完成后把生成的 JSON 传到 NAS 并用 `tools/merge_quark_device_profile.py` 合并到：
    /vol1/@appdata/KuaiyingAuto/data/auth/quark-web-state.json
脚本只采集设备环境指纹，不导出你的夸克登录 Cookie。
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import time
import urllib.parse
import uuid
from pathlib import Path

PROFILE_EXCLUDE = {"dtm", "wdr", "hle", "ucid", "guid"}
DEFAULT_SHARE_URL = "https://pan.quark.cn/s/7a3b5cb256f2"


def parse_acs_args(post_data: str) -> dict:
    """解析 ACS 报文最后一段 `key=value,key=value`（value 已经过 encodeURIComponent）。"""
    parts = str(post_data or "").split("||")
    if not parts:
        return {}
    last = parts[-1].strip()
    out = {}
    for pair in last.split(","):
        if "=" not in pair:
            continue
        k, v = pair.split("=", 1)
        k = k.strip()
        if k:
            out[k] = urllib.parse.unquote(v)
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="从真实 Windows Chrome 采集夸克 ACS 设备指纹")
    parser.add_argument("--share-url", default=DEFAULT_SHARE_URL)
    parser.add_argument("--out", default="quark-web-state.windows.json")
    parser.add_argument("--channel", default="chrome", help="Playwright channel，默认本机已安装的 Google Chrome")
    parser.add_argument("--wait-seconds", type=float, default=8.0)
    parser.add_argument("--headed", action="store_true", help="在屏幕可见位置打开窗口（默认移到屏幕外避免打扰）")
    args = parser.parse_args()

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("缺少 playwright，请先在 Windows 采集机执行：pip install playwright", file=sys.stderr)
        return 2

    captured = {"acs_args": None, "acs_url": ""}
    work_dir = Path(tempfile.mkdtemp(prefix="quark_profile_capture_"))
    try:
        with sync_playwright() as p:
            launch_args = [
                "--disable-blink-features=AutomationControlled",
                "--no-first-run",
                "--no-default-browser-check",
                "--window-size=1440,900",
            ]
            if not args.headed:
                launch_args.extend(["--window-position=-2400,-2400"])
            ctx = p.chromium.launch_persistent_context(
                user_data_dir=str(work_dir),
                channel=args.channel,
                headless=False,
                no_viewport=True,
                ignore_default_args=["--enable-automation"],
                args=launch_args,
            )
            page = ctx.pages[0] if ctx.pages else ctx.new_page()

            def on_request(req):
                if captured["acs_args"] is not None:
                    return
                url = req.url
                if "dw-data-channel.quark.cn/api/v1/web/report" in url and "type=acs" in url:
                    parsed = parse_acs_args(req.post_data or "")
                    if parsed.get("cfp"):
                        captured["acs_args"] = parsed
                        captured["acs_url"] = url

            page.on("request", on_request)
            page.goto(args.share_url, wait_until="domcontentloaded", timeout=45000)
            deadline = time.time() + max(3.0, args.wait_seconds)
            while captured["acs_args"] is None and time.time() < deadline:
                page.wait_for_timeout(300)

            cookies = ctx.cookies()
            cookie_map = {}
            for c in cookies:
                if "quark.cn" in str(c.get("domain") or ""):
                    cookie_map.setdefault(str(c["name"]), str(c.get("value") or ""))
            ls_map = page.evaluate("""() => {
                const out = {};
                try {
                    for (let i = 0; i < localStorage.length; i++) {
                        const k = localStorage.key(i);
                        out[k] = String(localStorage.getItem(k) || "");
                    }
                } catch (e) {}
                return out;
            }""")
            webdriver_val = page.evaluate("navigator.webdriver")
            ua = page.evaluate("navigator.userAgent")
            ctx.close()
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

    acs = captured["acs_args"]
    if not acs:
        print("未捕获到夸克 ACS 环境报告（可能网络慢或被拦截），请重试或增大 --wait-seconds。", file=sys.stderr)
        return 1

    profile = {k: v for k, v in acs.items() if k not in PROFILE_EXCLUDE and v != ""}
    b_user_id = cookie_map.get("b-user-id") or str(uuid.uuid4())
    wpk_wid = cookie_map.get("__wpkreporterwid_") or str(uuid.uuid4())
    itrace_wid = cookie_map.get("__itrace_wid") or str(uuid.uuid4())
    try:
        first_visit_ms = int(ls_map.get("__first_visit_time__") or 0)
    except (TypeError, ValueError):
        first_visit_ms = 0
    if first_visit_ms <= 0:
        first_visit_ms = int(time.time() * 1000) - 2 * 86400_000

    # 仅保存设备侧生成的网页 Cookie（不含登录态 __pus/__puus 等），方便首次设备标识一致
    safe_web_keys = ("ctoken", "web-grey-id", "web-grey-id.sig", "grey-id", "grey-id.sig",
                     "isQuark", "isQuark.sig", "__sdid", "b-user-id", "xlly_s")
    web_cookies = {k: cookie_map[k] for k in safe_web_keys if cookie_map.get(k)}

    state = {
        "b_user_id": b_user_id,
        "wpk_wid": wpk_wid,
        "itrace_wid": itrace_wid,
        "first_visit_ms": first_visit_ms,
        "profile": profile,
        "mac_sha256": None,
        "mac_sha256_disabled": False,
        "web_cookies": web_cookies,
        "captured_at": int(time.time()),
        "captured_by": "tools/capture_windows_chrome_profile.py",
        "captured_user_agent": ua,
        "captured_webdriver": webdriver_val,
    }
    out_path = Path(args.out).expanduser().resolve()
    out_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"已采集真实 Windows Chrome 设备指纹 -> {out_path}")
    print(f"  UA: {ua}")
    print(f"  webdriver={webdriver_val}, uss={profile.get('uss')}, dpr={profile.get('dpr')}, "
          f"wglr={profile.get('wglr')}")
    print(f"  cfp={profile.get('cfp')}")
    print(f"  afp={profile.get('afp')}")
    print("下一步：上传到 NAS 后执行 merge_quark_device_profile.py 合并并重启快影。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
