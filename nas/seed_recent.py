#!/usr/bin/env python3
"""从上游站点首页（最近更新池）抓取片单，写入 titles 表，供巡检代理铺量。

首页卡片自带「更新至X集 / 已完结 / 上映日期」状态，正好用来区分在播与完结；
在播的排前面，完结/已上映的排后面。
"""
import json, re, ssl, sys, time, urllib.request, urllib.parse

UP = "https://4k01.pianku.online/"
CFG = "/vol1/1000/apps/yingshihaosou/agent.json"

CARD_RE = re.compile(
    r'<a href="/voddetail/(\d+)\.html" title="(.*?)">.*?'
    r'<img src="(.*?)".*?'
    r'<span class="remarks">(.*?)</span>.*?'
    r'<p class="subtitle">(.*?)</p>', re.S)

TYPE_MAP = {
    "国产剧": "tv", "美剧": "tv", "英剧": "tv", "韩剧": "tv", "日剧": "tv",
    "港剧": "tv", "台剧": "tv", "泰剧": "tv", "海外剧": "tv", "连续剧": "tv",
    "动漫": "anime", "国创": "anime", "动画片": "anime", "番剧": "anime",
    "综艺": "variety",
    "剧情片": "movie", "喜剧片": "movie", "动作片": "movie", "爱情片": "movie",
    "科幻片": "movie", "恐怖片": "movie", "纪录片": "movie", "电影": "movie",
    "战争片": "movie", "悬疑片": "movie", "犯罪片": "movie", "奇幻片": "movie",
}


def fetch(url):
    ctx = ssl.create_default_context()
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X)"})
    return urllib.request.urlopen(req, timeout=30, context=ctx).read().decode("utf-8", "ignore")


def classify(sub, remarks):
    kind = sub.split("/")[0].strip()
    year = None
    m = re.search(r"(19|20)\d{2}", sub)
    if m:
        year = int(m.group(0))
    ttype = "tv"
    for k, v in TYPE_MAP.items():
        if k in kind:
            ttype = v
            break
    airing = "airing" if ("更新至" in remarks or "更新" in remarks) else "ended"
    if "上映" in remarks:
        airing = "ended"
    return ttype, year, airing


def main():
    cfg = json.load(open(CFG))
    base = cfg["supabase_url"].rstrip("/")
    key = cfg["supabase_key"]
    hdrs = {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json"}

    html = fetch(UP)
    cards = CARD_RE.findall(html)
    rows, seen = [], set()
    for vid, title, poster, remarks, sub in cards:
        title = re.sub(r"<[^>]+>", "", title).strip()
        if not title or title in seen:
            continue
        seen.add(title)
        ttype, year, airing = classify(sub, remarks)
        rows.append({"title": title, "year": year, "type": ttype, "poster_url": poster,
                     "airing_status": airing, "remark": remarks.strip(),
                     "title_key": re.sub(r"\s+", "", title).lower()})
    rows.sort(key=lambda r: (0 if r["airing_status"] == "airing" else 1, -len(r["remark"])))
    print(f"解析到 {len(rows)} 部，其中在播 {sum(1 for r in rows if r['airing_status']=='airing')} 部")

    # 已有标题去重
    existing = json.loads(urllib.request.urlopen(urllib.request.Request(
        base + "/rest/v1/titles?select=title_key", headers=hdrs)).read().decode())
    ex = {e["title_key"] for e in existing}
    to_add = [r for r in rows if r["title_key"] not in ex]
    for r in to_add:
        r.pop("remark", None)
    if to_add:
        req = urllib.request.Request(base + "/rest/v1/titles", data=json.dumps(to_add).encode(),
                                     headers={**hdrs, "Prefer": "return=minimal"}, method="POST")
        urllib.request.urlopen(req)
    print(f"新增 {len(to_add)} 部，已存在 {len(rows) - len(to_add)} 部")
    print(json.dumps([r["title"] for r in rows[:20]], ensure_ascii=False))


if __name__ == "__main__":
    main()
