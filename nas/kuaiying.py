#!/usr/bin/env python3
"""快影自动追剧：普通 NAS 用户命令行入口。"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime

import auth
import core
from core import (DRIVES, DRIVE_NAMES, add_subscription, aggregate_search, auth_env, detect_pan,
                  init_config, list_subscriptions, load_config, quality_of, remove_subscription,
                  run_once, save_to_drive)


def cmd_run(args):
    import jobs
    daemon_lock = None
    if args.daemon:
        from filelock import FileLock
        daemon_lock = FileLock(lambda: core.DATA_DIR / "run-daemon.lock")
        if not daemon_lock.acquire(blocking=False):
            print("已有追剧守护进程在运行，本次退出", flush=True)
            return
    try:
        jobs.recover_interrupted(grace_seconds=10)
        jobs.start_recovery_service()
        if args.daemon:
            # 1.0.48：不再「启动就跑一轮、然后纯 sleep 间隔」。
            # 先看现在是不是夜间免打扰（默认 0–7 点）：是的话连启动这一轮也不抓，直接等到免打扰结束后的第一格；
            # 不是的话立刻巡检一轮，之后每次巡检时刻都按 core.next_patrol_at 排（随机分钟 + 免打扰）。
            def _run_round() -> None:
                # 1.0.50：单轮异常不能把守护进程带崩（以前 run_once 抛错守护进程就退出，追剧从此静默停更）。
                try:
                    run_once()
                except Exception as exc:  # noqa: BLE001
                    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} 本轮巡检异常（守护进程继续）：{exc}", flush=True)
                    try:
                        core.log_activity(f"本轮巡检异常：{exc}")
                    except Exception:
                        pass

            def _publish(next_at: datetime) -> None:
                # 把「下次自动巡检」写进 runtime_flags，网页「我的追剧」直接显示，不用猜。
                core.set_runtime_flag("next_patrol", next_at.strftime("%Y-%m-%d %H:%M"))

            base = datetime.now()
            cfg = load_config()
            if core.in_quiet_hours(base, cfg):
                # next_patrol_at 已把免打扰时段顺延掉：拿到的是免打扰结束后的第一格
                nxt = core.next_patrol_at(base, cfg)
                _publish(nxt)
                print(f"夜间免打扰中，首轮巡检顺延到 {nxt:%m-%d %H:%M}（{core.describe_patrol(cfg)}）", flush=True)
            else:
                _run_round()
                base = datetime.now()
                cfg = load_config()
                nxt = core.next_patrol_at(base, cfg)
                _publish(nxt)
                print(f"本轮结束，下次巡检 {nxt:%m-%d %H:%M}（{core.describe_patrol(cfg)}）", flush=True)
            while True:
                now = datetime.now()
                # 1.0.50：缺集补跑的约定时间到了就立刻跑一轮（run_subscription 写 rerun_at，这里兑现）。
                if core.due_rerun():
                    nxt = now
                if now >= nxt:
                    _run_round()
                    base = datetime.now()
                    cfg = load_config()
                    nxt = core.next_patrol_at(base, cfg)
                    _publish(nxt)
                    print(f"本轮结束，下次巡检 {nxt:%m-%d %H:%M}（{core.describe_patrol(cfg)}）", flush=True)
                    continue
                # 分段睡：休眠中用户改了设置（免打扰/随机分钟/间隔）能立刻按新设置重排下一次。
                time.sleep(min(20.0, max(1.0, (nxt - now).total_seconds())))
                cfg = load_config()
                fresh = core.next_patrol_at(base, cfg)
                if fresh != nxt:
                    nxt = fresh
                    _publish(nxt)
                    print(f"设置已生效，下次巡检改排到 {nxt:%m-%d %H:%M}（{core.describe_patrol(cfg)}）", flush=True)
        else:
            results = run_once()
            print(json.dumps(results, ensure_ascii=False, indent=2))
    finally:
        if daemon_lock:
            daemon_lock.release()


def main():
    parser = argparse.ArgumentParser(prog="kuaiying", description="快影自动追剧")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="生成本机默认配置")
    ui = sub.add_parser("ui", help="打开搜索、转存、下载与追剧用户网页")
    # 默认只绑定本机回环，避免网页服务在无鉴权的情况下被局域网直接访问；
    # 需要对外提供服务时显式传 --host 0.0.0.0，并自行配置网关/密钥。
    ui.add_argument("--host", default="127.0.0.1")
    ui.add_argument("--port", type=int, default=8765)
    login = sub.add_parser("login", help="授权网盘")
    login.add_argument("drive", choices=DRIVES)
    login.add_argument("--method", choices=("qr", "cookie", "sms"), default="qr")
    login.add_argument("--cookie", help="Cookie 文本；省略则安全提示输入")
    logout = sub.add_parser("logout", help="清除本机网盘授权")
    logout.add_argument("drive", choices=DRIVES)
    status = sub.add_parser("auth-status", help="检测网盘授权")
    status.add_argument("drive", choices=DRIVES, nargs="?")
    add = sub.add_parser("add", help="添加电影、剧集或综艺")
    add.add_argument("title")
    add.add_argument("--qualities", help="如 2160p,1080p；默认沿用全局设置")
    add.add_argument("--drive", choices=DRIVES, help="本剧接收转存的网盘")
    sub.add_parser("list", help="查看本机追剧清单")
    remove = sub.add_parser("remove", help="移除追剧，不删除网盘文件")
    remove.add_argument("id", type=int)
    search = sub.add_parser("search", help="立即从聚合服务搜索，不转存")
    search.add_argument("title")
    save = sub.add_parser("save", help="把一条分享转存到自己的网盘")
    save.add_argument("url")
    save.add_argument("--title", required=True)
    save.add_argument("--passcode", default="")
    save.add_argument("--drive", choices=DRIVES)
    save.add_argument("--quality", default="")
    run = sub.add_parser("run", help="执行自动追剧")
    run.add_argument("--once", action="store_true", help="只运行一轮（默认）")
    run.add_argument("--daemon", action="store_true", help="按设置间隔持续运行")
    sub.add_parser("mcp", help="启动本地智能体 MCP 服务（stdio，不开放网络端口）")
    args = parser.parse_args()

    if args.command == "init":
        init_config()
        print("配置已就绪：config.json。下一步运行 python3 kuaiying.py ui")
    elif args.command == "ui":
        init_config()
        from web import serve
        serve(args.host, args.port)
    elif args.command == "login":
        auth.login_interactive(args.drive, args.method, args.cookie)
    elif args.command == "logout":
        auth.logout(args.drive)
    elif args.command == "auth-status":
        drives = [args.drive] if args.drive else list(DRIVES)
        result = {d: auth.probe(d) for d in drives}
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.command == "add":
        qualities = args.qualities.split(",") if args.qualities else None
        sub_id = add_subscription(args.title, qualities, args.drive)
        print(f"已添加，编号 {sub_id}")
    elif args.command == "list":
        rows = list_subscriptions()
        if not rows:
            print("还没有追剧。使用 add 添加，或运行 ui 在浏览器中操作。")
        for row in rows:
            print(f"{row['id']:>3}  {row['title']}  片源 {row['resources']}  最近 {row['last_run_at'] or '-'}")
    elif args.command == "remove":
        remove_subscription(args.id)
    elif args.command == "search":
        rows = aggregate_search(args.title, load_config())
        if not rows:
            print("没有找到符合当前网盘和名称条件的资源")
        for row in rows:
            print(f"[{DRIVE_NAMES.get(row['pan_type'], row['pan_type'])} {row.get('quality') or '未知'}] {row['raw_title']}\n  {row['share_url']} {row.get('passcode') or ''}")
    elif args.command == "save":
        cfg = load_config()
        detected = detect_pan(args.url)
        drive = args.drive or detected or cfg["target_drive"]
        candidate = {"pan_type": detected or drive, "share_url": args.url, "passcode": args.passcode,
                     "quality": args.quality or quality_of(args.title) or ""}
        result = save_to_drive(drive, candidate, args.title, cfg)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.command == "run":
        init_config()
        cmd_run(args)
    elif args.command == "mcp":
        init_config()
        from mcp_server import main as mcp_main
        mcp_main()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        raise SystemExit(130)
    except Exception as exc:
        print("错误：" + str(exc), file=sys.stderr)
        raise SystemExit(1)
