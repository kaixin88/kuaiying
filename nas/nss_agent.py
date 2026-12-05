#!/usr/bin/env python3
"""影视好搜 · NAS 巡检代理（单文件，仅标准库）。

两种工作方式，按 agent.json 里的 mode 选择：

* ``crawl``  – 从云端取作品清单，向上游聚合接口查候选，再把链接推回云端；
* ``mirror`` – 直接读 nas-series 的 SQLite（titles/resources），整库镜像到云端。

用法：
    python3 nss_agent.py --once            # 跑一轮（适合 cron/systemd timer）
    python3 nss_agent.py                   # 常驻，按 interval_minutes 循环
    python3 nss_agent.py --config x.json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

PAN_HOSTS = {
    "pan.quark.cn": "quark", "pan.baidu.com": "baidu", "yun.baidu.com": "baidu",
    "aliyundrive.com": "aliyun", "alipan.com": "aliyun", "115.com": "115",
    "115cdn.com": "115", "cloud.189.cn": "tianyi", "caiyun.139.com": "mobile",
    "yun.139.com": "mobile", "123pan.com": "123", "pan.xunlei.com": "xunlei",
    "drive.uc.cn": "uc", "uc.cn": "uc",
}
BAD = ("预告", "花絮", "样片", "特辑", "解说", "ost", "原声带")


def log(msg: str) -> None:
    print(time.strftime("[%Y-%m-%d %H:%M:%S] ") + msg, flush=True)


def http_json(url: str, *, method: str = "GET", body: dict | None = None,
              headers: dict | None = None, timeout: int = 30) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    if body is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "replace")
    return json.loads(raw) if raw.strip() else {}


def detect_pan(url: str, fallback: str | None = None) -> str | None:
    host = urllib.parse.urlparse(url).hostname or ""
    for known, pan in PAN_HOSTS.items():
        if host.endswith(known):
            return pan
    return fallback


def signature(pan: str, url: str) -> str:
    cleaned = url.split("?")[0].rstrip("/")
    key = [p for p in cleaned.split("/") if p][-1] if cleaned else cleaned
    return f"{pan}:{key}"


PAN_ALIAS = {"guangyapan": "guangya", "guangya": "guangya"}


def allowed_pan(cfg: dict, pan: str | None) -> bool:
    """只收白名单网盘，默认夸克 + 光鸭。"""
    if not pan:
        return False
    wanted = cfg.get("providers") or ["quark", "guangya"]
    return PAN_ALIAS.get(pan, pan) in wanted


def verify_quark(url: str, passcode: str = "") -> bool:
    """夸克分享有效性：token 接口 code=0 且未过期。"""
    m = re.search(r"/s/([A-Za-z0-9]+)", url or "")
    if not m:
        return False
    body = {"pwd_id": m.group(1), "passcode": passcode or ""}
    try:
        data = http_json("https://drive.quark.cn/1/clouddrive/share/sharepage/token?pr=ucpro&fr=pc",
                         method="POST", body=body, timeout=12,
                         headers={"User-Agent": "Mozilla/5.0"})
    except Exception:  # noqa: BLE001
        return False
    if data.get("code") != 0 or not data.get("data"):
        return False
    exp = (data.get("data") or {}).get("expired_at")
    if isinstance(exp, (int, float)) and exp < time.time() * 1000:
        return False
    return True


def verify_http(url: str) -> bool:
    """通用兜底：能打开且页面没有失效字样。"""
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            html = resp.read(20000).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return False
    return not any(k in html for k in ("分享已失效", "分享不存在", "取消分享", "页面不存在", "已过期"))


def verify_link(pan: str, url: str, passcode: str = "") -> bool:
    if PAN_ALIAS.get(pan, pan) == "quark":
        return verify_quark(url, passcode)
    return verify_http(url)


def quality_of(text: str) -> str | None:
    t = text.lower()
    if "remux" in t:
        return "remux"
    for key, label in (("2160p", "2160p"), ("4k", "2160p"), ("1080p", "1080p"), ("720p", "720p")):
        if key in t:
            return label
    return None


def coverage_of(text: str, season: int = 1) -> list[dict]:
    sm = re.search(r"(?:第\s*(\d+)\s*季|s(\d{1,2})\b)", text, re.I)
    if sm:
        season = int(sm.group(1) or sm.group(2))
    full = re.search(r"(?:全\s*(\d{1,3})\s*集|全集)", text)
    if full and full.group(1):
        return [{"season": season, "start": 1, "end": int(full.group(1))}]
    upto = re.search(r"更新(?:至|到)\s*(?:第\s*)?(\d{1,3})\s*(?:集|话)", text)
    if upto:
        return [{"season": season, "start": 1, "end": int(upto.group(1))}]
    ranges = []
    for m in re.finditer(r"(?:s(\d{1,2})\s*)?(?:e|p)?\s*(\d{1,3})\s*[-~至到]\s*(?:s\d{1,2}\s*)?(?:e|p)?\s*(\d{1,3})", text, re.I):
        s, a, b = int(m.group(1) or season), int(m.group(2)), int(m.group(3))
        if 0 < a < b <= 200:
            ranges.append({"season": s, "start": a, "end": b})
    if ranges:
        return ranges
    single = re.search(r"(?:s(\d{1,2})\s*)?(?:e|第)\s*(\d{1,3})\s*(?:集)?", text, re.I)
    if single:
        return [{"season": int(single.group(1) or season), "start": int(single.group(2)), "end": int(single.group(2))}]
    return []


TIER_RANK = {"2160p": 0, "1080p": 1, "720p": 2}


def tier_of(quality: str | None) -> str:
    q = (quality or "").lower()
    if "2160" in q or "4k" in q or "uhd" in q or "remux" in q:
        return "2160p"
    if "1080" in q:
        return "1080p"
    if "720" in q:
        return "720p"
    return "1080p"


def best_per_tier(cands: list[dict]) -> list[dict]:
    """每部作品最多三档清晰度，每档只留集数覆盖最全的一条；同覆盖优先夸克。"""
    best: dict[str, dict] = {}
    for c in cands:
        k = tier_of(c.get("quality"))
        end = max([int(x.get("end") or 0) for x in (c.get("coverage") or [])] or [0])
        cur = best.get(k)
        cur_end = max([int(x.get("end") or 0) for x in (cur.get("coverage") or [])] or [0]) if cur else -1
        if cur is None or end > cur_end or (end == cur_end and c.get("pan_type") == "quark" and cur.get("pan_type") != "quark"):
            best[k] = c
    return [best[k] for k in sorted(best, key=lambda x: TIER_RANK.get(x, 9))][:3]


def clean(title: str) -> bool:
    return not any(b in (title or "").lower() for b in BAD)


def candidates_from_response(data: dict, title: str = "") -> list[dict]:
    out = []
    if isinstance(data, dict) and isinstance(data.get("data"), dict):
        data = data["data"]  # PanSou wraps the payload in {"code":0,"data":{...}}
    merged = data.get("merged_by_type") if isinstance(data, dict) else None
    norm = re.sub(r"\s+", "", (title or "")).lower()
    if isinstance(merged, dict):
        for pan_key, items in merged.items():
            for item in items or []:
                link = item.get("url") or item.get("link") or ""
                if isinstance(link, list):
                    link = link[0] if link else ""
                if not str(link).startswith("http"):
                    continue
                note = item.get("note") or item.get("title") or ""
                pan = detect_pan(link, pan_key if pan_key in PAN_HOSTS.values() else None)
                if not pan or not clean(note):
                    continue
                if norm and norm not in re.sub(r"\s+", "", note).lower():
                    continue  # PanSou 会带回同名无关条目，按标题过滤
                if norm and re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", note.lower()) == re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", norm):
                    continue  # 只有剧名的裸链接：没有清晰度/集数信息，按垃圾过滤
                out.append({
                    "signature": signature(pan, link),
                    "pan_type": pan,
                    "share_url": link,
                    "passcode": item.get("password") or "",
                    "raw_title": note,
                    "quality": quality_of(note),
                    "size_bytes": int(item.get("size") or 0) if str(item.get("size") or "0").isdigit() else 0,
                    "file_count": int(item.get("file_count") or 0),
                    "coverage": coverage_of(note),
                    "source": "index",
                    "availability": "active",
                    "_image": (item.get("images") or [None])[0],
                })
    return out


def supabase_headers(cfg: dict) -> dict:
    key = cfg["supabase_key"]
    return {"apikey": key, "Authorization": f"Bearer {key}"}


def push(cfg: dict, payload: dict) -> dict:
    if cfg.get("supabase_url"):
        url = cfg["supabase_url"].rstrip("/") + "/rest/v1/rpc/push_snapshot"
        return http_json(url, method="POST", body={"payload": payload}, headers=supabase_headers(cfg))
    url = cfg["cloud_base"].rstrip("/") + "/v1/node/push"
    return http_json(url, method="POST", body=payload,
                     headers={"X-NODE-Token": cfg["node_token"]})


def cloud_titles(cfg: dict, limit: int = 50) -> list[dict]:
    if cfg.get("supabase_url"):
        url = (cfg["supabase_url"].rstrip("/")
               + f"/rest/v1/titles?select=id,title,year,type,tmdb_id,season_count&order=updated_at.desc&limit={limit}")
        return http_json(url, headers=supabase_headers(cfg)) or []
    url = cfg["cloud_base"].rstrip("/") + f"/v1/node/titles?limit={limit}"
    data = http_json(url, headers={"X-NODE-Token": cfg["node_token"]})
    return data.get("items") or []


def verify_round(cfg: dict) -> int:
    """复核云端的旧链接，失效的标 dead；默认每轮 40 条。"""
    if not cfg.get("supabase_url") or cfg.get("verify") is False:
        return 0
    base = cfg["supabase_url"].rstrip("/")
    cutoff = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 6 * 3600))
    query = (f"/rest/v1/resources?select=id,share_url,passcode,pan_type"
             "&pan_type=in.(quark,guangya,guangyapan)"
             f"&or=(checked_at.is.null,checked_at.lt.{cutoff})"
             f"&limit={int(cfg.get('verify_batch', 40))}")
    try:
        rows = http_json(base + query, headers=supabase_headers(cfg)) or []
    except Exception as exc:  # noqa: BLE001
        log(f"读取待复核链接失败: {exc}")
        return 0
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    checked = dead = 0
    for r in rows:
        good = verify_link(r["pan_type"], r["share_url"], r.get("passcode") or "")
        body = {"availability": "active" if good else "dead", "checked_at": now_iso}
        try:
            http_json(f"{base}/rest/v1/resources?id=eq.{r['id']}", method="PATCH", body=body,
                      headers={**supabase_headers(cfg), "Prefer": "return=minimal"})
            checked += 1
            dead += (not good)
        except Exception as exc:  # noqa: BLE001
            log(f"更新链接 {r['id']} 失败: {exc}")
    if checked:
        log(f"复核 {checked} 条，判失效 {dead} 条")
    return checked



OWN_QUALITY = "1080p"
OWN_POLICY_TITLE_TYPES = ("movie", "tv", "variety", "anime")
HEAT_FLOOR = 1.0          # 低于此分不接管
OWN_FALLBACK_DAYS = 27    # 自有分享第 27 天开始重建
QUOTA_FLOOR_BYTES = 1 << 40  # 1TB


def _heat_map(cfg: dict, base: str) -> dict:
    try:
        rows = http_json(f"{base}/rest/v1/title_heat?select=title_id,score,searches_7d,news_score,hits",
                         headers=supabase_headers(cfg)) or []
        return {int(r["title_id"]): r for r in rows}
    except Exception:  # noqa: BLE001
        return {}


def own_share_round(cfg: dict) -> int:
    """只接管 1080p：把第三方分享转存进本人网盘，用自有分享替换索引链接。

    顺序：热度分高的先转；短剧与热度低于 HEAT_FLOOR 的不接管。
    夸克走 qshare.py，百度走 baidu_share.py，光鸭走 gy_share.py；三者都只读各自的 Cookie/登录态，不依赖外部容器。
    """
    if not cfg.get("own_share") or not cfg.get("supabase_url"):
        return 0
    import subprocess

    base = cfg["supabase_url"].rstrip("/")
    batch = int(cfg.get("own_batch", 2))
    qscript = cfg.get("own_script", "/vol1/1000/apps/kuaiying/qshare.py")
    gscript = cfg.get("own_guangya_script", "/vol1/1000/apps/kuaiying/gy_share.py")
    bscript = cfg.get("own_baidu_script", "/vol1/1000/apps/kuaiying/baidu_share.py")
    query = ("/rest/v1/resources?select=id,title_id,share_url,passcode,quality_key,quality,pan_type"
             f"&quality_key=eq.{OWN_QUALITY}&availability=eq.active&source=neq.own"
             "&own_state=neq.retired&pan_type=in.(" + ",".join(cfg.get("own_pans", ["quark","baidu"])) + ")&limit=200")
    try:
        rows = http_json(base + query, headers=supabase_headers(cfg)) or []
    except Exception as exc:  # noqa: BLE001
        log(f"读取待转存链接失败: {exc}")
        return 0
    hmap = _heat_map(cfg, base)
    heat_ready = len(hmap) >= int(cfg.get("heat_min_rows", 10))
    rows.sort(key=lambda r: -(float((hmap.get(int(r["title_id"])) or {}).get("score") or 0)))

    done = 0
    env = dict(os.environ)
    if cfg.get("quark_cookie"):
        env["QUARK_COOKIE"] = cfg["quark_cookie"]
    if cfg.get("baidu_cookie"):
        env["BAIDU_COOKIE"] = cfg["baidu_cookie"]
    for r in rows:
        if done >= batch:
            break
        try:
            meta = http_json(f"{base}/rest/v1/titles?select=title,type&id=eq.{r['title_id']}",
                             headers=supabase_headers(cfg)) or []
            title = (meta[0].get("title") if meta else "") or "未命名"
            ttype = (meta[0].get("type") if meta else "") or ""
            if ttype == "short" or ttype not in OWN_POLICY_TITLE_TYPES:
                continue
            score = float((hmap.get(int(r["title_id"])) or {}).get("score") or 0)
            if heat_ready and score < float(cfg.get("heat_floor", HEAT_FLOOR)):
                continue
            label = f"{title} {r.get('quality') or r.get('quality_key') or ''}".strip()
            if r.get("pan_type") == "baidu":
                cmd = ["python3", bscript, "--url", r["share_url"], "--title", label]
                if r.get("passcode"):
                    cmd += ["--dir", f"/快影自动追剧/{label}"]
            elif r.get("pan_type") == "guangya":
                cmd = ["python3", gscript, "--url", r["share_url"], "--title", label]
                if r.get("passcode"):
                    cmd += ["--code", r["passcode"]]
            else:
                cmd = ["python3", qscript, "--url", r["share_url"],
                       "--passcode", r.get("passcode") or "", "--title", label,
                       "--folder", cfg.get("own_folder", "/自动转存/影视好搜")]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=900, env=env,
                                  cwd="/vol1/1000/apps/yingshihaosou")
            out = (proc.stdout or "").strip().splitlines()
            data = json.loads(out[-1]) if out else {"ok": False, "error": "no output"}
            if not data.get("ok"):
                log(f"转存失败 {title}: {str(data)[:180]}")
                continue
            if r.get("pan_type") == "guangya":
                share = data.get("share") or {}
                url = share.get("url")
                sig = "own:gy:" + (url.rsplit("/", 1)[-1] if url else "")
                pwd = share.get("code")
            else:
                url = data["share_url"]
                sig = f"own:{data['pwd_id']}"
                pwd = data.get("passcode") or None
            now = time.time()
            body = {"share_url": url, "signature": sig, "source": "own", "passcode": pwd,
                    "availability": "active", "own_state": "owned",
                    "fallback_share_url": r["share_url"],
                    "fallback_passcode": r.get("passcode"),
                    "own_since": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                    "own_expire_at": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                   time.gmtime(now + OWN_FALLBACK_DAYS * 86400)),
                    "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))}
            http_json(f"{base}/rest/v1/resources?id=eq.{r['id']}", method="PATCH", body=body,
                      headers={**supabase_headers(cfg), "Prefer": "return=minimal"})
            done += 1
            log(f"已转存并生成自有分享 {title}: {url}")
        except Exception as exc:  # noqa: BLE001
            log(f"转存异常 {r.get('id')}: {exc}")
    return done


def own_health_round(cfg: dict) -> int:
    """自有分享治理：刷新热度 -> 判配额 -> 到期/失效回收 -> 按规则退出自有。"""
    if not cfg.get("own_share") or not cfg.get("supabase_url"):
        return 0
    import subprocess

    base = cfg["supabase_url"].rstrip("/")
    env = dict(os.environ)
    if cfg.get("quark_cookie"):
        env["QUARK_COOKIE"] = cfg["quark_cookie"]
    if cfg.get("baidu_cookie"):
        env["BAIDU_COOKIE"] = cfg["baidu_cookie"]
    try:
        http_json(f"{base}/rest/v1/rpc/refresh_heat", method="POST", body={},
                  headers=supabase_headers(cfg))
    except Exception as exc:  # noqa: BLE001
        log(f"刷新热度失败: {exc}")

    # 配额：夸克剩余空间
    pressure = False
    try:
        proc = subprocess.run(["python3", cfg.get("own_script",
                                                 "/vol1/1000/apps/yingshihaosou/qshare.py"), "--space"],
                              capture_output=True, text=True, timeout=120, env=env)
        d = json.loads((proc.stdout or "").strip().splitlines()[-1])
        space = d.get("space") or {}
        free = space.get("free_capacity") or space.get("free_size") or 0
        if d.get("ok") and free:
            pressure = int(free) < QUOTA_FLOOR_BYTES
            log(f"夸克剩余 {int(free) / (1 << 40):.2f}TB，配额压力={pressure}")
    except Exception as exc:  # noqa: BLE001
        log(f"读取剩余空间失败: {exc}")

    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    # 到期/失效：回退到原始索引链接，下一轮重新转存
    try:
        due = http_json(base + "/rest/v1/own_expiring?select=id,title,share_url,pan_type,"
                        "passcode,own_expire_at,fallback_share_url,fallback_passcode",
                        headers=supabase_headers(cfg)) or []
    except Exception as exc:  # noqa: BLE001
        log(f"读取到期自有分享失败: {exc}")
        due = []
    recycled = 0
    for r in due[:20]:
        good = verify_link(r["pan_type"], r["share_url"], "")
        expire = r.get("own_expire_at") or "9999-12-31"
        if not good or expire < now_iso[:10]:
            body = {"share_url": r.get("fallback_share_url") or r["share_url"],
                    "passcode": r.get("fallback_passcode"), "source": "index",
                    "own_state": "expired", "own_expire_at": None, "availability": "active",
                    "checked_at": now_iso}
            try:
                http_json(f"{base}/rest/v1/resources?id=eq.{r['id']}", method="PATCH", body=body,
                          headers={**supabase_headers(cfg), "Prefer": "return=minimal"})
                recycled += 1
                log(f"自有分享到期/失效，已回退 {r.get('title')}")
            except Exception as exc:  # noqa: BLE001
                log(f"回退失败 {r['id']}: {exc}")

    # 退场：冷剧与配额压力
    try:
        cand = http_json(f"{base}/rest/v1/rpc/pick_retire",
                         method="POST",
                         body={"p_quota_pressure": pressure, "p_limit": 30},
                         headers=supabase_headers(cfg)) or []
    except Exception as exc:  # noqa: BLE001
        log(f"退场候选计算失败: {exc}")
        cand = []
    for c in cand:
        rid = c.get("resource_id")
        try:
            body = {"own_state": "retired", "retire_reason": c.get("reason"),
                    "source": "index", "checked_at": now_iso}
            row = http_json(f"{base}/rest/v1/resources?select=fallback_share_url,fallback_passcode"
                            f"&id=eq.{rid}", headers=supabase_headers(cfg)) or []
            if row and row[0].get("fallback_share_url"):
                body["share_url"] = row[0]["fallback_share_url"]
                body["passcode"] = row[0].get("fallback_passcode")
            http_json(f"{base}/rest/v1/resources?id=eq.{rid}", method="PATCH", body=body,
                      headers={**supabase_headers(cfg), "Prefer": "return=minimal"})
            recycled += 1
            log(f"退出自有 {c.get('title')}（{c.get('reason')}，热度 {c.get('score')}）")
        except Exception as exc:  # noqa: BLE001
            log(f"退场失败 {rid}: {exc}")
    return recycled



def crawl_round(cfg: dict) -> tuple[int, int]:
    base = (cfg.get("upstream_base") or "").rstrip("/")
    titles = cloud_titles(cfg, int(cfg.get("max_titles", 30)))
    if not base:
        log(f"未配置 upstream_base，跳过巡检（云端 {len(titles)} 部作品待维护）")
        return 0, 0
    total_titles = total_res = 0
    headers = {"Accept": "application/json"}
    if cfg.get("upstream_key"):
        headers["Authorization"] = f"Bearer {cfg['upstream_key']}"
    for item in titles:
        kw = item.get("title") or ""
        if not kw:
            continue
        query = urllib.parse.urlencode({"kw": kw, "res": "merge", "src": "all"})
        try:
            data = http_json(f"{base}/api/search?{query}", headers=headers, timeout=int(cfg.get("timeout", 25)))
        except Exception as exc:  # noqa: BLE001
            log(f"搜索失败 {kw}: {exc}")
            continue
        cands = [c for c in candidates_from_response(data, kw) if allowed_pan(cfg, c.get("pan_type"))]
        if not cands:
            log(f"无候选 {kw}（仅收 {'/'.join(cfg.get('providers') or ['quark', 'guangya'])}）")
            continue
        checked = []
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        for c in cands[:20]:
            good = verify_link(c["pan_type"], c["share_url"], c.get("passcode") or "")
            c["checked_at"] = now_iso
            c["availability"] = "active" if good else "dead"
            if good:
                checked.append(c)
        if not checked:
            log(f"候选全部失效 {kw}（{len(cands)} 条）")
            continue
        cands = best_per_tier(checked)
        poster = next((c.get("_image") for c in cands if c.get("_image")), None)
        clean_cands = [{k: v for k, v in c.items() if not k.startswith("_")} for c in cands]
        payload = {
            "node_id": cfg.get("node_id") or "nas-agent",
            "node_name": cfg.get("node_name") or "NAS 巡检节点",
            "titles": [{
                "title": kw, "year": item.get("year"), "type": item.get("type") or "tv",
                "tmdb_id": item.get("tmdb_id"), "season_count": item.get("season_count") or 0,
                "poster_url": poster,
                "source_node": cfg.get("node_id") or "nas-agent",
                "resources": clean_cands,
            }],
        }
        try:
            push(cfg, payload)
            total_titles += 1
            total_res += len(cands)
            log(f"推送 {kw}: {len(cands)} 条")
        except Exception as exc:  # noqa: BLE001
            log(f"推送失败 {kw}: {exc}")
    return total_titles, total_res


def mirror_round(cfg: dict) -> tuple[int, int]:
    db_path = cfg.get("nas_db") or ""
    if not db_path or not Path(db_path).exists():
        log(f"找不到本地数据库: {db_path}")
        return 0, 0
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    titles = conn.execute(
        """select m.id, m.title, m.original_title, m.year, m.type, m.poster_url, m.overview,
                  m.airing_status, m.total_seasons, m.external_ids
           from media_items m order by m.updated_at desc limit ?""",
        (int(cfg.get("max_titles", 100)),),
    ).fetchall()
    payload_titles = []
    for t in titles:
        rows = conn.execute(
            """select signature, pan_type, share_url, passcode, raw_title, quality, size_bytes,
                      file_count, coverage, availability, last_checked_at, expires_at
               from resources where media_id = ? and availability != 'dead'""",
            (t["id"],),
        ).fetchall()
        if not rows:
            continue
        ext = {}
        try:
            ext = json.loads(t["external_ids"] or "{}")
        except ValueError:
            pass
        payload_titles.append({
            "tmdb_id": ext.get("tmdb"), "title": t["title"], "original_title": t["original_title"],
            "year": t["year"], "type": t["type"], "poster_url": t["poster_url"],
            "overview": t["overview"], "airing_status": t["airing_status"],
            "season_count": t["total_seasons"],
            "source_node": cfg.get("node_id") or "nas-agent",
            "resources": [{
                "signature": r["signature"], "pan_type": r["pan_type"], "share_url": r["share_url"],
                "passcode": r["passcode"], "raw_title": r["raw_title"], "quality": r["quality"],
                "size_bytes": r["size_bytes"] or 0, "file_count": r["file_count"] or 0,
                "coverage": json.loads(r["coverage"] or "[]"), "source": "own" if str(r["signature"]).startswith("own:") else "index",
                "availability": r["availability"], "checked_at": r["last_checked_at"], "expires_at": r["expires_at"],
            } for r in rows],
        })
    conn.close()
    if not payload_titles:
        log("本地库里没有可同步的资源")
        return 0, 0
    total = 0
    batch = int(cfg.get("batch_size", 40))
    node = {"node_id": cfg.get("node_id") or "nas-agent", "node_name": cfg.get("node_name") or "NAS 巡检节点"}
    for start in range(0, len(payload_titles), batch):
        chunk = payload_titles[start:start + batch]
        push(cfg, {**node, "titles": chunk})
        total += sum(len(t["resources"]) for t in chunk)
    log(f"镜像完成: {len(payload_titles)} 部 / {total} 条链接")
    return len(payload_titles), total


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(Path(__file__).with_name("agent.json")))
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--own-only", action="store_true")
    args = ap.parse_args()
    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    mode = cfg.get("mode", "crawl")
    while True:
        try:
            if mode == "mirror":
                mirror_round(cfg)
            elif args.own_only:
                own_health_round(cfg)
                own_share_round(cfg)
            else:
                own_health_round(cfg)
                own_share_round(cfg)
                crawl_round(cfg)
            verify_round(cfg)
        except Exception as exc:  # noqa: BLE001
            log(f"本轮失败: {exc}")
        if args.once:
            break
        time.sleep(max(5, int(cfg.get("interval_minutes", 60))) * 60)


if __name__ == "__main__":
    main()
