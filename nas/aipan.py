#!/usr/bin/env python3
"""爱盼成品源：站内最新索引 + 详情页解析，直接产出可转存的候选。

爱盼是服务端渲染站，详情页 /movie/<id> 一次请求就能拿到「网盘 / 标题 / 体积 / 直链」，
所以优先来这里取现成的，不再自己爬分享链接、也不用手工清洗标题。
站内搜索页是客户端渲染，抓不到结果，改为缓存 /browse/latest 分页索引后本地匹配。
"""
from __future__ import annotations

import html as htmllib
import json
import re
import time
import urllib.error
import urllib.request

HOSTS = ("https://aipan.win", "https://www.aipan.me", "https://aipan.me")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
BROWSE_PATH = "/browse/latest"
PAN_LABEL = {"夸克": "quark", "百度": "baidu", "光鸭": "guangya", "光鸭云盘": "guangya",
             "阿里": "aliyun", "迅雷": "xunlei", "UC": "uc", "115": "115"}
SIZE_UNITS = {"B": 1, "KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3, "TB": 1024 ** 4}


def clean(text: str) -> str:
    return re.sub(r"\s+", " ", htmllib.unescape(re.sub(r"<[^>]+>", "", text or ""))).strip()


def fetch(path: str, timeout: int = 20, retries: int = 2) -> str:
    """依次尝试主站与备用域名，返回页面 HTML。"""
    last = None
    for host in HOSTS:
        for attempt in range(retries):
            try:
                req = urllib.request.Request(host + path, headers={
                    "User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
                    "Accept": "text/html,application/xhtml+xml"})
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    return resp.read().decode("utf-8", "replace")
            except Exception as exc:  # 域名被墙或临时 5xx 时换下一个
                last = exc
                time.sleep(0.6 + attempt)
    raise RuntimeError(f"爱盼请求失败 {path}：{last}")


def parse_list(page_html: str) -> list[dict]:
    """解析列表卡片：/movie/<id> + 片名 + 「2026 · 9」。"""
    items = []
    for chunk in page_html.split('<a class="v2-cd"')[1:]:
        head = re.match(r'\s+href="/movie/([^"]+)"', chunk)
        if not head:
            continue
        name = re.search(r'<span class="n">(.+?)</span>', chunk, re.S)
        meta = re.search(r'<span class="m">(.+?)</span>', chunk, re.S)
        if not name:
            continue
        title = clean(name.group(1))
        if not title:
            continue
        meta_text = clean(meta.group(1)) if meta else ""
        year, score = None, None
        parts = [p.strip() for p in meta_text.split("·")]
        if parts and parts[0][:4].isdigit():
            year = int(parts[0][:4])
        if len(parts) > 1:
            try:
                score = float(parts[1])
            except ValueError:
                score = None
        items.append({"movie_id": head.group(1), "title": title, "year": year, "score": score})
    return items


def parse_size(text: str) -> int:
    match = re.match(r"([\d.]+)\s*(TB|GB|MB|KB|B)", (text or "").strip(), re.I)
    if not match:
        return 0
    return int(float(match.group(1)) * SIZE_UNITS[match.group(2).upper()])


def parse_rows(detail_html: str) -> list[dict]:
    """解析详情页每一行网盘资源：盘名、标题（含清晰度/集数）、体积、直链。"""
    rows = []
    for chunk in detail_html.split('<div class="v2d-rrow">')[1:]:
        chunk = chunk.split('<div class="v2d-rrow">')[0]
        href = re.search(r'href="(https?://[^"]+)"', chunk)
        title = re.search(r'<span class="t">(.+?)</span>', chunk, re.S)
        size = re.search(r'<span class="sz">(.+?)</span>', chunk, re.S)
        label = re.search(r'alt="([^"]+)"', chunk)
        if not href or not title:
            continue
        pan_label = clean(label.group(1)) if label else ""
        pan = PAN_LABEL.get(pan_label)
        if not pan:
            for key, value in PAN_LABEL.items():
                if key in pan_label:
                    pan = value
                    break
        if not pan:
            continue  # 磁力、UC 以外的陌生盘先跳过，交给通用链
        query = urllib.parse.parse_qs(urllib.parse.urlparse(href.group(1)).query)
        passcode = (query.get("pwd") or query.get("password") or query.get("pwd_id") or [""])[0]
        rows.append({"pan_type": pan, "share_url": href.group(1),
                     "raw_title": clean(title.group(1)), "passcode": passcode,
                     "size_text": clean(size.group(1)) if size else "",
                     "size_bytes": parse_size(clean(size.group(1)) if size else "")})
    return rows


def parse_detail(detail_html: str, movie_id: str = "") -> dict:
    title = ""
    head = re.search(r"<h1[^>]*>(.*?)</h1>", detail_html, re.S)
    if head:
        title = clean(head.group(1))
    og = re.search(r'property="og:title" content="([^"]*)"', detail_html)
    year = None
    if og:
        ym = re.search(r"（(\d{4})）", og.group(1))
        year = int(ym.group(1)) if ym else None
        if not title:
            title = clean(re.split(r"（\d{4}）|4K|1080P|夸克|百度|网盘", og.group(1))[0])
    poster = re.search(r'property="og:image" content="([^"]*)"', detail_html)
    desc = re.search(r'property="og:description" content="([^"]*)"', detail_html)
    quality_badge = ""
    badge = re.search(r'<span class="v2d-q">(.+?)</span>', detail_html, re.S)
    if badge:
        quality_badge = clean(badge.group(1))
    return {"movie_id": movie_id, "title": title, "year": year,
            "poster": htmllib.unescape(poster.group(1)) if poster else "",
            "summary": clean(desc.group(1)) if desc else "",
            "quality_badge": quality_badge, "rows": parse_rows(detail_html)}


def refresh_index(db, pages: int = 40, log=None) -> int:
    """抓 /browse/latest 前 N 页写入本地索引；返回新增/更新条数。"""
    total, seen = 0, set()
    for page in range(1, max(1, pages) + 1):
        path = BROWSE_PATH if page == 1 else f"{BROWSE_PATH}?page={page}"
        try:
            items = parse_list(fetch(path))
        except Exception as exc:
            if log:
                log(f"爱盼索引第 {page} 页失败：{exc}")
            break
        if not items:
            break
        fresh = 0
        for item in items:
            if item["movie_id"] in seen:
                continue
            seen.add(item["movie_id"])
            db.execute("""INSERT INTO aipan_index(movie_id,title,year,score,updated_at)
              VALUES (?,?,?,?,CURRENT_TIMESTAMP) ON CONFLICT(movie_id) DO UPDATE SET
              title=excluded.title,year=excluded.year,score=excluded.score,updated_at=CURRENT_TIMESTAMP""",
              (item["movie_id"], item["title"], item["year"], item["score"]))
            fresh += 1
        db.commit()
        total += fresh
        if fresh == 0:
            break  # 没有新条目，后面的页都是旧片
    if log:
        log(f"爱盼索引刷新完成：{total} 条（{pages} 页上限）")
    return total


def _normalize(text: str) -> str:
    return re.sub(r"[\s·・_\-—:：()（）\[\]【】!！,，.。'\"《》]+", "", (text or "")).lower()


def lookup(db, title: str, limit: int = 8) -> list[dict]:
    """本地索引匹配：先精确包含，再逐字命中率兜底。"""
    wanted = _normalize(title)
    if not wanted:
        return []
    rows = [dict(r) for r in db.execute("SELECT * FROM aipan_index").fetchall()]
    hits = []
    for row in rows:
        name = _normalize(row["title"])
        if not name:
            continue
        if wanted == name:
            hits.append((3, row))
        elif wanted in name or name in wanted:
            hits.append((2, row))
        else:
            common = sum(1 for ch in set(wanted) if ch in name)
            if common >= max(3, int(len(wanted) * 0.8)):
                hits.append((1, row))
    hits.sort(key=lambda x: (-x[0], -(x[1].get("score") or 0), -(x[1].get("year") or 0)))
    return [row for _, row in hits[:limit]]


def candidates(db, title: str, cfg: dict, log=None) -> list[dict]:
    """爱盼侧候选：索引命中后抓详情页，格式对齐 core 的 candidate。"""
    import core  # 延迟导入，避免与 core 互相 import

    hits = lookup(db, title, limit=int(cfg.get("aipan_detail_limit") or 6))
    out = []
    for hit in hits:
        try:
            page = fetch(f"/movie/{hit['movie_id']}", timeout=int(cfg.get("request_timeout") or 25))
            detail = parse_detail(page, hit["movie_id"])
        except Exception as exc:
            if log:
                log(f"爱盼详情失败 {hit['movie_id']}：{exc}")
            continue
        shown_title = detail["title"] or hit["title"]
        for row in detail["rows"]:
            if row["pan_type"] not in cfg["source_drives"]:
                continue
            note = row["raw_title"] or shown_title
            out.append({
                "signature": core.signature(row["pan_type"], row["share_url"]),
                "pan_type": row["pan_type"], "share_url": row["share_url"],
                "passcode": row.get("passcode") or "", "raw_title": note, "quality": core.quality_of(note),
                "coverage": core.coverage_of(note),
                "size_bytes": row["size_bytes"] or 0, "size_text": row["size_text"],
                "provider": "爱盼", "title": shown_title, "year": detail["year"] or hit["year"],
                "poster": detail["poster"], "summary": detail["summary"],
                "flags": sorted(core.quality_flags(note)),
            })
        time.sleep(0.15)  # 客气一点，别把对方站压垮
    return out


def index_count(db) -> dict:
    row = db.execute("SELECT COUNT(*) n, MAX(updated_at) t FROM aipan_index").fetchone()
    return {"count": int(row["n"] or 0), "updated_at": row["t"]}


if __name__ == "__main__":  # 手工验证：python3 aipan.py 此刻的生活
    import sys

    sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
    import core

    cfg = core.load_config()
    db = core.db_connect()
    print(json.dumps(candidates(db, sys.argv[1] if len(sys.argv) > 1 else "此刻的生活", cfg,
                                log=core.log), ensure_ascii=False, indent=2)[:4000])
