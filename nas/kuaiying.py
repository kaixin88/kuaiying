#!/usr/bin/env python3
"""快影自动追剧：普通 NAS 用户命令行入口。"""
from __future__ import annotations

import argparse
import json
import sys
import time

import auth
from core import (DRIVES, DRIVE_NAMES, add_subscription, aggregate_search, auth_env, init_config,
                  list_subscriptions, load_config, remove_subscription, run_once, save_to_drive, quality_of,
                  list_shares)


def cmd_run(args):
    if args.daemon:
        while True:
            run_once()
            minutes = load_config()["interval_minutes"]
            print(f"本轮结束，{minutes} 分钟后继续", flush=True)
            time.sleep(minutes * 60)
    else:
        results = run_once()
        print(json.dumps(results, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser(prog="kuaiying", description="快影自动追剧 · NAS 用户端")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="生成本机默认配置")
    ui = sub.add_parser("ui", help="打开搜索、转存、下载与追剧用户网页")
    ui.add_argument("--host", default="0.0.0.0")
    ui.add_argument("--port", type=int, default=8765)
    login = sub.add_parser("login", help="授权网盘")
    login.add_argument("drive", choices=DRIVES)
    login.add_argument("--method", choices=("qr", "password", "cookie", "sms"), default="qr")
    login.add_argument("--cookie", help="Cookie 文本；省略则安全提示输入")
    login.add_argument("--username", help="账号；省略则提示输入")
    login.add_argument("--password", help="不建议在命令行传密码；省略则安全提示输入")
    logout = sub.add_parser("logout", help="清除本机网盘授权")
    logout.add_argument("drive", choices=DRIVES)
    status = sub.add_parser("auth-status", help="检测网盘授权")
    status.add_argument("drive", choices=DRIVES, nargs="?")
    add = sub.add_parser("add", help="添加电影、剧集或综艺")
    add.add_argument("title")
    add.add_argument("--qualities", help="如 2160p,1080p；默认沿用全局设置")
    add.add_argument("--drive", choices=DRIVES, help="本剧接收转存的网盘")
    sub.add_parser("list", help="查看本机追剧清单")
    shares = sub.add_parser("shares", help="查看已生成的自有分享")
    shares.add_argument("--id", type=int, help="只看某个追剧编号")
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
    duanju = sub.add_parser("duanju", help="采集短剧热搜 / 热播榜单")
    duanju.add_argument("--boards", default="hot,hotsearch,new", help="hot,hotsearch,new")
    duanju.add_argument("--no-links", action="store_true", help="不抓详情页的夸克直链")
    aipan = sub.add_parser("aipan", help="刷新爱盼站内索引")
    aipan.add_argument("--pages", type=int, default=0)
    sub.add_parser("night", help="手工执行一次凌晨任务（短剧 + 爱盼索引）")
    args = parser.parse_args()

    if args.command == "init":
        init_config()
        print("配置已就绪：config.json。下一步运行 python3 kuaiying.py ui")
    elif args.command == "ui":
        init_config()
        from web import serve
        serve(args.host, args.port)
    elif args.command == "login":
        auth.login_interactive(args.drive, args.method, args.cookie, args.username, args.password)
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
            print(f"{row['id']:>3}  {row['title']}  片源 {row['resources']}  自有分享 {row['own_shares']}  最近 {row['last_run_at'] or '-'}")
    elif args.command == "shares":
        rows = list_shares(args.id)
        if not rows:
            print("还没有自有分享")
        for row in rows:
            print(f"[{row['title']} {row.get('quality') or ''} · {DRIVE_NAMES.get(row['drive'], row['drive'])}]\n"
                  f"  {row['share_url']}  提取码：{row['passcode'] or '无'}")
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
        candidate = {"share_url": args.url, "passcode": args.passcode,
                     "quality": args.quality or quality_of(args.title) or ""}
        result = save_to_drive(args.drive or cfg["target_drive"], candidate, args.title, cfg)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.command == "run":
        init_config()
        cmd_run(args)
    elif args.command == "duanju":
        import duanju as duanju_mod
        from core import db_connect, list_short_dramas

        stats = duanju_mod.collect(db_connect(), [b.strip() for b in args.boards.split(",") if b.strip()],
                                   with_links=not args.no_links, log=print)
        print(json.dumps(stats, ensure_ascii=False))
        for row in list_short_dramas(limit=12):
            print(f"{row['board_label']} #{row['rank']:>2} {row['title']}  {row['quark_url']}")
    elif args.command == "aipan":
        import aipan as aipan_mod
        from core import db_connect

        cfg = load_config()
        pages = args.pages or int(cfg.get("aipan_pages") or 40)
        print(json.dumps({"indexed": aipan_mod.refresh_index(db_connect(), pages=pages, log=print),
                          **aipan_mod.index_count(db_connect())}, ensure_ascii=False))
    elif args.command == "night":
        from core import maybe_night_jobs

        print("已执行" if maybe_night_jobs(load_config(), force=True) else "配置里关掉了凌晨任务")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        raise SystemExit(130)
    except Exception as exc:
        print("错误：" + str(exc), file=sys.stderr)
        raise SystemExit(1)
