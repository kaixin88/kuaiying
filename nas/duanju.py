#!/usr/bin/env python3
"""短剧榜单采集：每天凌晨抓 www.hddj.cc 的热播榜、热门搜索和最近更新，落到本地库。

只做采集与留存，不碰网盘、不做转存；以后在任何展示位都能直接读这些榜单。
"""
from __future__ import annotations

import re
import time
import urllib.request
from datetime import datetime

SITE = "https://www.hddj.cc"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
BOARDS = {"hot": ("/hot.html", "热播榜"), "hotsearch": ("/hotsearch.html", "热搜"),
          "new": ("/new.html", "最近更新")}
ITEM_RE = re.compile(r'<li>(?:<i>(\d+)</i>)?<a href="(/duanju/[^"]+)"[^>]*>([^<]+)</a><span>([^<]*)</span></li>')
EPISODE_RE = re.compile(r"（?\s*(\d{1,4})\s*集")
QUARK_RE = re.compile(r"https://pan\.quark\.cn/s/[A-Za-z0-9]+")


def fetch(path: str, timeout: int = 20, retries: int = 2) -> str:
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(SITE + path, headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", "replace")
        except Exception as exc:
            last = exc
            time.sleep(1 + attempt)
    raise RuntimeError(f"短剧站请求失败 {path}：{last}")


def parse_board(page_html: str) -> list[dict]:
    items = []
    for order, match in enumerate(ITEM_RE.finditer(page_html or ""), start=1):
        rank, path, title, extra = match.groups()
        title = re.sub(r"\s+", " ", title).strip()
        if not title:
            continue
        episode = EPISODE_RE.search(title)
        items.append({"rank": int(rank) if rank else order, "path": path, "title": title,
                      "extra": extra.strip(), "episodes": int(episode.group(1)) if episode else None})
    return items


def detail_links(path: str, timeout: int = 15) -> tuple[str, str]:
    """顺手把详情页里的夸克直链带上，方便以后直接转存；失败不影响榜单入库。"""
    try:
        page = fetch(path, timeout=timeout, retries=1)
    except Exception:
        return "", ""
    quark = QUARK_RE.search(page)
    cover = re.search(r'<img[^>]+src="([^"]+)"[^>]*class="[^"]*(?:poster|cover)', page)
    if not cover:
        cover = re.search(r'property="og:image" content="([^"]+)"', page)
    return (quark.group(0) if quark else "", cover.group(1) if cover else "")


def collect(db, boards: list[str] | None = None, with_links: bool = True, log=None) -> dict:
    """采集一次，写 short_dramas；同一天重复跑会覆盖名次，保留历史快照。"""
    today = datetime.now().strftime("%Y-%m-%d")
    stats = {}
    for board in boards or list(BOARDS):
        path, label = BOARDS[board]
        try:
            items = parse_board(fetch(path))
        except Exception as exc:
            if log:
                log(f"短剧{label}抓取失败：{exc}")
            stats[board] = 0
            continue
        saved = 0
        for item in items:
            quark, cover = detail_links(item["path"]) if with_links else ("", "")
            db.execute("""INSERT INTO short_dramas(source,board,board_label,rank,title,drama_url,extra,
              episodes,quark_url,cover,snapshot_date,captured_at) VALUES
              ('hddj',?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)
              ON CONFLICT(source,board,snapshot_date,drama_url) DO UPDATE SET
              rank=excluded.rank,title=excluded.title,extra=excluded.extra,episodes=excluded.episodes,
              quark_url=CASE WHEN excluded.quark_url!='' THEN excluded.quark_url ELSE short_dramas.quark_url END,
              cover=CASE WHEN excluded.cover!='' THEN excluded.cover ELSE short_dramas.cover END,
              captured_at=CURRENT_TIMESTAMP""",
              (board, label, item["rank"], item["title"], SITE + item["path"], item["extra"],
               item["episodes"], quark, cover, today))
            saved += 1
        db.commit()
        stats[board] = saved
        if log:
            log(f"短剧{label}：{saved} 条已入库")
    db.execute("DELETE FROM short_dramas WHERE snapshot_date < date('now','-45 day')")
    db.commit()
    return stats


def latest(db, board: str | None = None, limit: int = 40) -> list[dict]:
    where = "WHERE board=?" if board else ""
    params = (board, limit) if board else (limit,)
    rows = db.execute(f"""SELECT * FROM short_dramas {where}
      ORDER BY snapshot_date DESC, rank ASC LIMIT ?""", params).fetchall()
    return [dict(r) for r in rows]


def collect_round(log=None) -> None:
    """给定时任务用：采集榜单 + 刷新爱盼索引（增量页数少一点，凌晨跑）。"""
    import core

    db = core.db_connect()
    try:
        stats = collect(db, with_links=True, log=log or core.log)
        if log:
            log("短剧采集完成：" + "，".join(f"{BOARDS[k][1]} {v} 条" for k, v in stats.items()))
    except Exception as exc:
        if log:
            log(f"短剧采集失败：{exc}")
    cfg = core.load_config()
    if cfg.get("aipan_enabled", True):
        import aipan

        try:
            aipan.refresh_index(db, pages=int(cfg.get("aipan_night_pages") or 8), log=log or core.log)
        except Exception as exc:
            if log:
                log(f"爱盼夜间索引失败：{exc}")


if __name__ == "__main__":
    import pathlib
    import sys

    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
    import core

    print(collect_round(log=core.log))
    db = core.db_connect()
    for row in latest(db, limit=10):
        print(row["board"], row["rank"], row["title"], row["quark_url"][:40])
