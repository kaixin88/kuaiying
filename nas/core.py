#!/usr/bin/env python3
"""快影自动追剧本机核心：配置、聚合检索、校验、转存和本地记录。"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
CONFIG_FILE = BASE_DIR / "config.json"
DB_FILE = DATA_DIR / "kuaiying.db"
AUTH_FILE = DATA_DIR / "auth" / "cookies.json"
DRIVES = ("quark", "guangya", "baidu")
DRIVE_NAMES = {"quark": "夸克", "guangya": "光鸭", "baidu": "百度"}
QUALITY_RANK = {"remux": 0, "2160p": 1, "1080p": 2, "720p": 3, "480p": 4}
QUALITY_LABEL = {"remux": "原盘", "2160p": "4K", "1080p": "1080P", "720p": "720P", "480p": "标清"}
# 清晰度判定顺序很重要：原盘先认，再认 4K，最后才看 1080
QUALITY_RULES = (
    ("remux", r"remux|untouched|bdmv|原盘|蓝光原盘|iso镜像|iso\b"),
    ("2160p", r"2160p|4k|uhd|3840\s*[x×*]\s*2160"),
    ("1080p", r"1080p|1080i|1920\s*[x×*]\s*1080|fhd|全高清"),
    ("720p", r"720p|1280\s*[x×*]\s*720"),
    ("480p", r"480p|854\s*[x×*]\s*480|640\s*[x×*]\s*480"),
)
# 画质加分项与扣分项（参考巡影的选源口径：覆盖优先，体积=质量，避开枪版/样片）
QUALITY_BONUS = {"hdr": 4, "dv": 3, "60fps": 2, "10bit": 2, "高码": 3, "中字": 2, "国语": 1, "内封": 1}
QUALITY_PENALTY = {"枪版": -45, "ts版": -45, "cam": -45, "样片": -30, "预告": -30, "花絮": -30, "试看": -20}
DEFAULT_CONFIG = {
    "source_drives": list(DRIVES),
    "target_drive": "quark",
    "qualities": ["2160p", "1080p"],
    "search_services": [],
    "aipan_enabled": True,
    "aipan_pages": 40,
    "aipan_night_pages": 8,
    "aipan_detail_limit": 6,
    "duanju_enabled": True,
    "duanju_hour": 3,
    "duanju_minute": 10,
    "save_root": "/快影自动追剧",
    "interval_minutes": 60,
    "request_timeout": 25,
    "verify_links": True,
    "verify_sample": 40,
    "download_root": "downloads",
    "cleanup_after_download": False,
}
PAN_HOSTS = {
    "pan.quark.cn": "quark", "drive.quark.cn": "quark",
    "pan.baidu.com": "baidu", "yun.baidu.com": "baidu",
    "guangyapan.com": "guangya", "www.guangyapan.com": "guangya",
    "aliyundrive.com": "aliyun", "alipan.com": "aliyun",
    "115.com": "115", "cloud.189.cn": "tianyi", "caiyun.139.com": "mobile",
    "123pan.com": "123", "pan.xunlei.com": "xunlei", "drive.uc.cn": "uc",
}
BAD_WORDS = ("预告", "花絮", "样片", "特辑", "解说", "原声带")


def log(message: str) -> None:
    print(time.strftime("[%Y-%m-%d %H:%M:%S] ") + str(message), flush=True)


def atomic_json(path: Path, value: dict, private: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)
    if private:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_FILE.exists():
        try:
            user = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(user, dict):
                cfg.update(user)
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"config.json 无法读取：{exc}") from exc
    cfg["source_drives"] = [x for x in cfg.get("source_drives", []) if x in DRIVES] or list(DRIVES)
    if cfg.get("target_drive") not in DRIVES:
        cfg["target_drive"] = "quark"
    qualities = cfg.get("qualities") or ["1080p"]
    cfg["qualities"] = [q for q in qualities if q in QUALITY_RANK] or ["1080p"]
    cfg["interval_minutes"] = max(5, int(cfg.get("interval_minutes") or 60))
    return cfg


def save_config(cfg: dict) -> None:
    clean = {k: cfg[k] for k in DEFAULT_CONFIG if k in cfg}
    atomic_json(CONFIG_FILE, clean)


def download_root_path(cfg: dict | None = None) -> Path:
    value = str((cfg or load_config()).get("download_root") or "downloads").strip()
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = BASE_DIR / path
    path.mkdir(parents=True, exist_ok=True)
    return path.resolve()


def safe_filename(value: str, fallback: str = "未命名") -> str:
    value = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", str(value or "")).strip(" .")
    value = value.replace("..", "·")
    return (value or fallback)[:120]


def init_config(force: bool = False) -> None:
    if CONFIG_FILE.exists() and not force:
        return
    save_config(dict(DEFAULT_CONFIG))


def load_auth() -> dict:
    try:
        return json.loads(AUTH_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_drive_cookie(drive: str, cookie: str) -> None:
    if drive not in ("quark", "baidu"):
        raise ValueError("该网盘不使用 Cookie 授权")
    cookie = cookie.strip()
    if "=" not in cookie:
        raise ValueError("Cookie 格式不正确")
    if drive == "baidu" and "BDUSS=" not in cookie:
        raise ValueError("百度 Cookie 至少需要 BDUSS")
    data = load_auth()
    data[drive] = {"cookie": cookie, "updated_at": int(time.time())}
    atomic_json(AUTH_FILE, data, private=True)


def clear_drive_auth(drive: str) -> None:
    data = load_auth()
    data.pop(drive, None)
    atomic_json(AUTH_FILE, data, private=True)


def auth_env() -> dict:
    env = os.environ.copy()
    auth = load_auth()
    env["KUAIYING_AUTH_FILE"] = str(AUTH_FILE)
    if (auth.get("quark") or {}).get("cookie"):
        env["QUARK_COOKIE"] = auth["quark"]["cookie"]
    if (auth.get("baidu") or {}).get("cookie"):
        env["BAIDU_COOKIE"] = auth["baidu"]["cookie"]
    env["GUANGYAPAN_DRIVE_STATE_ROOT"] = str(DATA_DIR / "auth" / "guangya-state")
    return env


class AutoCloseConnection(sqlite3.Connection):
    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


def db_connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB_FILE, factory=AutoCloseConnection)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript("""
    CREATE TABLE IF NOT EXISTS subscriptions (
      id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL UNIQUE,
      enabled INTEGER NOT NULL DEFAULT 1, qualities_json TEXT,
      target_drive TEXT, last_run_at TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS resources (
      id INTEGER PRIMARY KEY AUTOINCREMENT, subscription_id INTEGER NOT NULL,
      signature TEXT NOT NULL, pan_type TEXT NOT NULL, share_url TEXT NOT NULL,
      passcode TEXT NOT NULL DEFAULT '', raw_title TEXT NOT NULL DEFAULT '', quality TEXT,
      coverage_json TEXT NOT NULL DEFAULT '[]', availability TEXT NOT NULL DEFAULT 'active',
      last_checked_at TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
      UNIQUE(subscription_id,signature),
      FOREIGN KEY(subscription_id) REFERENCES subscriptions(id) ON DELETE CASCADE
    );
    CREATE TABLE IF NOT EXISTS own_shares (
      id INTEGER PRIMARY KEY AUTOINCREMENT, resource_id INTEGER NOT NULL UNIQUE,
      drive TEXT NOT NULL, share_url TEXT NOT NULL, passcode TEXT NOT NULL DEFAULT '',
      folder TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
      FOREIGN KEY(resource_id) REFERENCES resources(id) ON DELETE CASCADE
    );
    CREATE TABLE IF NOT EXISTS activity (
      id INTEGER PRIMARY KEY AUTOINCREMENT, message TEXT NOT NULL,
      created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS transfer_jobs (
      id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, raw_title TEXT NOT NULL DEFAULT '',
      quality TEXT, source_pan TEXT NOT NULL, source_url TEXT NOT NULL, source_passcode TEXT NOT NULL DEFAULT '',
      target_drive TEXT NOT NULL, action TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
      own_url TEXT NOT NULL DEFAULT '', own_passcode TEXT NOT NULL DEFAULT '', remote_folder TEXT NOT NULL DEFAULT '',
      download_root TEXT NOT NULL DEFAULT '', local_path TEXT NOT NULL DEFAULT '',
      cleanup_requested INTEGER NOT NULL DEFAULT 0, cleanup_status TEXT NOT NULL DEFAULT 'not_requested',
      progress INTEGER NOT NULL DEFAULT 0, downloaded_bytes INTEGER NOT NULL DEFAULT 0,
      total_bytes INTEGER NOT NULL DEFAULT 0, message TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '',
      created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS aipan_index (
      movie_id TEXT PRIMARY KEY, title TEXT NOT NULL, year INTEGER, score REAL,
      updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS short_dramas (
      id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, board TEXT NOT NULL,
      board_label TEXT NOT NULL DEFAULT '', rank INTEGER NOT NULL, title TEXT NOT NULL,
      drama_url TEXT NOT NULL, extra TEXT NOT NULL DEFAULT '', episodes INTEGER,
      quark_url TEXT NOT NULL DEFAULT '', cover TEXT NOT NULL DEFAULT '',
      snapshot_date TEXT NOT NULL, captured_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
      UNIQUE(source,board,snapshot_date,drama_url)
    );
    """)
    try:
        db.execute("ALTER TABLE resources ADD COLUMN provider TEXT NOT NULL DEFAULT ''")
    except sqlite3.OperationalError:
        pass  # 老库已有该列
    return db


def record_activity(db: sqlite3.Connection, message: str) -> None:
    db.execute("INSERT INTO activity(message) VALUES (?)", (message,))
    db.execute("DELETE FROM activity WHERE id NOT IN (SELECT id FROM activity ORDER BY id DESC LIMIT 300)")
    db.commit()
    log(message)


def log_activity(message: str) -> None:
    db = db_connect()
    record_activity(db, message)


def list_activity(limit: int = 100) -> list[dict]:
    db = db_connect()
    return [dict(r) for r in db.execute("SELECT * FROM activity ORDER BY id DESC LIMIT ?", (limit,)).fetchall()]


def list_resources(limit: int = 300) -> list[dict]:
    db = db_connect()
    rows = db.execute("""SELECT r.*,s.title FROM resources r JOIN subscriptions s ON s.id=r.subscription_id
      ORDER BY r.id DESC LIMIT ?""", (limit,)).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        try:
            coverage = json.loads(item.get("coverage_json") or "[]")
        except json.JSONDecodeError:
            coverage = []
        item["coverage"] = coverage_text({"coverage": coverage})
        item["quality_label"] = QUALITY_LABEL.get(item.get("quality") or "", item.get("quality") or "")
        out.append(item)
    return out


def add_subscription(title: str, qualities: list[str] | None = None, target_drive: str | None = None) -> int:
    title = title.strip()
    if not title:
        raise ValueError("剧名不能为空")
    db = db_connect()
    cur = db.execute("INSERT INTO subscriptions(title,qualities_json,target_drive) VALUES (?,?,?) "
                     "ON CONFLICT(title) DO UPDATE SET enabled=1,qualities_json=excluded.qualities_json,"
                     "target_drive=excluded.target_drive",
                     (title, json.dumps(qualities, ensure_ascii=False) if qualities else None, target_drive))
    db.commit()
    row = db.execute("SELECT id FROM subscriptions WHERE title=?", (title,)).fetchone()
    record_activity(db, f"已添加追剧：{title}")
    return int(row["id"])


def list_subscriptions() -> list[dict]:
    db = db_connect()
    rows = db.execute("""SELECT s.*,
      (SELECT COUNT(*) FROM resources r WHERE r.subscription_id=s.id AND r.availability='active') resources,
      (SELECT COUNT(*) FROM own_shares o JOIN resources r ON r.id=o.resource_id
       WHERE r.subscription_id=s.id) own_shares
      FROM subscriptions s ORDER BY s.id DESC""").fetchall()
    return [dict(r) for r in rows]


def list_shares(subscription_id: int | None = None) -> list[dict]:
    db = db_connect()
    where = "WHERE s.id=?" if subscription_id is not None else ""
    params = (subscription_id,) if subscription_id is not None else ()
    rows = db.execute(f"""SELECT o.*,s.title,r.quality,r.raw_title FROM own_shares o
      JOIN resources r ON r.id=o.resource_id JOIN subscriptions s ON s.id=r.subscription_id
      {where} ORDER BY o.id DESC LIMIT 300""", params).fetchall()
    return [dict(r) for r in rows]


def create_transfer_job(candidate: dict, title: str, action: str, target_drive: str,
                        cleanup: bool, download_root: str = "") -> int:
    db = db_connect()
    cur = db.execute("""INSERT INTO transfer_jobs(title,raw_title,quality,source_pan,source_url,source_passcode,
      target_drive,action,cleanup_requested,cleanup_status,download_root,message)
      VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
      (title, candidate.get("raw_title") or "", candidate.get("quality") or "", candidate["pan_type"],
       candidate["share_url"], candidate.get("passcode") or "", target_drive, action, int(cleanup),
       "pending" if cleanup else "not_requested", download_root, "等待开始"))
    db.commit()
    return int(cur.lastrowid)


def update_transfer_job(job_id: int, **fields) -> None:
    allowed = {"status", "own_url", "own_passcode", "remote_folder", "local_path", "cleanup_status",
               "progress", "downloaded_bytes", "total_bytes", "message", "error", "download_root"}
    values = {k: v for k, v in fields.items() if k in allowed}
    if not values:
        return
    values["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    columns = ",".join(f"{k}=?" for k in values)
    db = db_connect()
    db.execute(f"UPDATE transfer_jobs SET {columns} WHERE id=?", (*values.values(), job_id))
    db.commit()


def get_transfer_job(job_id: int) -> dict | None:
    db = db_connect()
    row = db.execute("SELECT * FROM transfer_jobs WHERE id=?", (job_id,)).fetchone()
    return dict(row) if row else None


def list_transfer_jobs(limit: int = 60) -> list[dict]:
    db = db_connect()
    return [dict(r) for r in db.execute("SELECT * FROM transfer_jobs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()]


def list_manual_shares() -> list[dict]:
    db = db_connect()
    rows = db.execute("""SELECT id,title,quality,target_drive drive,own_url share_url,own_passcode passcode,
      remote_folder folder,created_at,cleanup_status FROM transfer_jobs
      WHERE own_url!='' AND cleanup_status!='done' ORDER BY id DESC LIMIT 300""").fetchall()
    return [dict(r) for r in rows]


def remove_subscription(sub_id: int) -> None:
    db = db_connect()
    row = db.execute("SELECT title FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
    db.execute("DELETE FROM subscriptions WHERE id=?", (sub_id,))
    db.commit()
    if row:
        record_activity(db, f"已移除追剧：{row['title']}（不删除网盘文件）")


def detect_pan(url: str, fallback: str | None = None) -> str | None:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    for known, pan in PAN_HOSTS.items():
        if host == known or host.endswith("." + known):
            return pan
    aliases = {"guangyapan": "guangya", "guangya": "guangya", "quark": "quark", "baidu": "baidu"}
    return aliases.get((fallback or "").lower(), fallback)


def signature(pan: str, url: str) -> str:
    clean = url.split("?")[0].rstrip("/")
    key = [p for p in clean.split("/") if p][-1] if clean else clean
    return f"{pan}:{key}"


def quality_of(text: str) -> str | None:
    value = (text or "").lower()
    for quality, pattern in QUALITY_RULES:
        if re.search(pattern, value):
            return quality
    return None


def quality_flags(text: str) -> set[str]:
    value = (text or "").lower()
    flags = set()
    patterns = {
        "hdr": r"\bhdr(?:10|10\+)?\b",
        "dv": r"\bdv\b|dolby\s*vision|杜比视界",
        "60fps": r"60\s*fps",
        "10bit": r"10\s*bit",
        "高码": r"高码|高码率|hevc|h\.?265|x265",
        "中字": r"中字|中文字幕|简中|繁中|双语字幕",
        "国语": r"国语|国配",
        "内封": r"内封|内嵌字幕",
    }
    for key, pattern in patterns.items():
        if re.search(pattern, value):
            flags.add(key)
    for word in ("枪版", "ts版", "cam", "样片", "预告", "花絮", "试看", "hdrip", "dvdscr"):
        if word in value:
            flags.add(word)
    return flags



def quality_score(text: str, quality: str | None) -> int:
    """同一覆盖范围下的择优分：清晰度为主，画质标签加减分。"""
    score = (100 - QUALITY_RANK.get(quality or "", 5) * 10)
    flags = quality_flags(text)
    for key, bonus in QUALITY_BONUS.items():
        if key in flags:
            score += bonus
    for key, penalty in QUALITY_PENALTY.items():
        if key in flags:
            score += penalty
    return score


def coverage_of(text: str) -> list[dict]:
    """解析资源标题能覆盖到第几集；识别不出来就当作不覆盖（宁缺勿滥）。"""
    text = text or ""
    season_match = re.search(r"第\s*(\d+)\s*季|\bs(\d{1,2})\b", text, re.I)
    season = int(season_match.group(1) or season_match.group(2)) if season_match else 1
    strict = bool(season_match) and season > 1  # 第 2 季起必须标题明写季号
    full = re.search(r"全\s*(\d{1,4})\s*集|全集|完结|打包", text)
    if full:
        end = int(full.group(1)) if full.group(1) else 999
        return [{"season": season, "start": 1, "end": end, "complete": True,
                 "strict_season": strict, "kind": "full"}]
    upto = re.search(r"(?:更新|更|已更)(?:新)?(?:至|到)\s*(?:第\s*)?(?:ep|e|p)?\s*(\d{1,4})\s*(?:集|话|期)?", text, re.I)
    if upto:
        return [{"season": season, "start": 1, "end": int(upto.group(1)), "complete": False,
                 "strict_season": strict, "kind": "upto"}]
    ranges = []
    for m in re.finditer(r"(?:s(\d{1,2})\s*)?(?:e|p)?\s*(\d{1,3})\s*[-~至到]\s*(?:s\d{1,2}\s*)?(?:e|p)?\s*(\d{1,3})", text, re.I):
        a, b = int(m.group(2)), int(m.group(3))
        if 0 < a < b <= 500:
            ranges.append({"season": int(m.group(1) or season), "start": a, "end": b,
                           "complete": False, "strict_season": strict, "kind": "range"})
    if ranges:
        return ranges
    single = re.search(r"(?:s(\d{1,2})\s*)?(?:e|第)\s*(\d{1,3})\s*(?:集)?", text, re.I)
    if single:
        return [{"season": int(single.group(1) or season), "start": int(single.group(2)),
                 "end": int(single.group(2)), "complete": False, "strict_season": strict, "kind": "single"}]
    loose = re.search(r"(\d{1,4})\s*集", text)
    if loose:
        return [{"season": season, "start": 1, "end": int(loose.group(1)), "complete": True,
                 "strict_season": strict, "kind": "full"}]
    return []


def coverage_end(item: dict) -> int:
    return max([int(x.get("end") or 0) for x in item.get("coverage") or []] or [0])


def coverage_text(item: dict) -> str:
    parts = []
    for span in item.get("coverage") or []:
        start, end = int(span.get("start") or 0), int(span.get("end") or 0)
        kind = span.get("kind") or ("full" if span.get("complete") else "")
        if not end:
            continue
        if kind == "full":
            parts.append("全集待定" if end >= 999 else f"全{end}集")
        elif kind == "upto":
            parts.append(f"更新至{end}集")
        elif kind == "range":
            parts.append(f"{start}-{end}集")
        elif kind == "single":
            parts.append(f"第{end}集")
        elif start <= 1:
            parts.append(f"更新至{end}集")
        else:
            parts.append(f"{start}-{end}集" if start != end else f"第{end}集")
    return " / ".join(parts)



def _iter_provider_items(data: dict):
    if isinstance(data, dict) and isinstance(data.get("data"), dict):
        data = data["data"]
    merged = data.get("merged_by_type") if isinstance(data, dict) else None
    if isinstance(merged, dict):
        for pan, items in merged.items():
            for item in items or []:
                if isinstance(item, dict):
                    yield pan, item
        return
    items = data.get("items") or data.get("list") or data.get("results") if isinstance(data, dict) else data
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict):
                yield item.get("pan_type") or item.get("type") or "", item


def candidates_from_response(data: dict, title: str, provider: str = "") -> list[dict]:
    out = []
    wanted = re.sub(r"[\s·・_-]+", "", title).lower()
    for pan_key, item in _iter_provider_items(data):
        link = item.get("url") or item.get("link") or item.get("share_url") or ""
        if isinstance(link, list):
            link = link[0] if link else ""
        if not str(link).startswith(("http://", "https://")):
            continue
        note = str(item.get("note") or item.get("title") or item.get("name") or "")
        pan = detect_pan(str(link), pan_key)
        normalized = re.sub(r"[\s·・_-]+", "", note).lower()
        if not pan or any(x in note.lower() for x in BAD_WORDS):
            continue
        if wanted and wanted not in normalized:
            continue
        size = item.get("size") or item.get("size_bytes") or 0
        size_bytes = int(size) if str(size).isdigit() else 0
        if isinstance(size, str) and not size.isdigit():
            size_bytes = aipan_size(size)
        out.append({
            "signature": signature(pan, str(link)), "pan_type": pan, "share_url": str(link),
            "passcode": str(item.get("password") or item.get("passcode") or ""),
            "raw_title": note, "quality": quality_of(note), "coverage": coverage_of(note),
            "size_bytes": size_bytes, "provider": provider or str(item.get("provider") or ""),
            "flags": sorted(quality_flags(note)), "title": note,
        })
    return out


def aipan_size(text: str) -> int:
    """把「8.7 GB」这类体积文本折算成字节，用于同清晰度内比大小。"""
    units = {"tb": 1024 ** 4, "gb": 1024 ** 3, "mb": 1024 ** 2, "kb": 1024, "b": 1}
    match = re.match(r"\s*([\d.]+)\s*(TB|GB|MB|KB|B)\b", text or "", re.I)
    if not match:
        return 0
    return int(float(match.group(1)) * units[match.group(2).lower()])



def http_json(url: str, method: str = "GET", body: dict | None = None,
              headers: dict | None = None, timeout: int = 25) -> dict:
    payload = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=payload, method=method, headers=headers or {})
    if payload:
        req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", "kuaiying-nas/1.0")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "replace")
    return json.loads(raw) if raw.strip() else {}


def search_one(service, title: str, drives: list[str], timeout: int) -> list[dict]:
    if isinstance(service, str):
        service = {"url": service}
    base = str(service.get("url") or "").strip()
    if not base:
        return []
    if "{query}" in base:
        url = base.replace("{query}", urllib.parse.quote(title))
    else:
        endpoint = base.rstrip("/")
        if not endpoint.endswith("/api/search"):
            endpoint += "/api/search"
        url = endpoint + "?" + urllib.parse.urlencode({"kw": title, "pan_types": ",".join(drives)})
    headers = dict(service.get("headers") or {})
    if service.get("token"):
        headers["Authorization"] = "Bearer " + str(service["token"])
    data = http_json(url, headers=headers, timeout=timeout)
    provider = str(service.get("name") or urllib.parse.urlparse(base).hostname or base)
    return candidates_from_response(data, title, provider)


def merge_candidates(target: dict[str, dict], rows: list[dict]) -> None:
    """同一分享链接可能被多个来源重复给出：保留信息最全的那份，不重复占位。"""
    for row in rows:
        key = row["signature"]
        old = target.get(key)
        if old is None:
            target[key] = row
            continue
        if QUALITY_RANK.get(row.get("quality") or "", 9) < QUALITY_RANK.get(old.get("quality") or "", 9):
            old["quality"] = row["quality"]
        if coverage_end(row) > coverage_end(old):
            old["coverage"] = row["coverage"]
        if (row.get("size_bytes") or 0) > (old.get("size_bytes") or 0):
            old["size_bytes"] = row["size_bytes"]
        if len(row.get("raw_title") or "") > len(old.get("raw_title") or ""):
            old["raw_title"] = row["raw_title"]
        if row.get("passcode") and not old.get("passcode"):
            old["passcode"] = row["passcode"]
        providers = {p for p in (old.get("provider") or "").split("/") if p}
        if row.get("provider"):
            providers.add(row["provider"])
        old["provider"] = "/".join(sorted(providers))


def rank_candidates(rows: list[dict], cfg: dict | None = None) -> list[dict]:
    """排序口径（与巡影一致）：覆盖优先 → 清晰度与画质分 → 体积。"""
    def key(item: dict):
        return (coverage_end(item),
                quality_score(item.get("raw_title") or "", item.get("quality")),
                item.get("size_bytes") or 0)
    ordered = sorted(rows, key=key, reverse=True)
    wanted = (cfg or {}).get("qualities") or []
    if not wanted:
        return ordered
    preferred = [r for r in ordered if r.get("quality") in wanted]
    rest = [r for r in ordered if r.get("quality") not in wanted]
    return preferred + rest


def pick_best(rows: list[dict], qualities: list[str]) -> list[dict]:
    """按目标清晰度逐档挑一条：同档里覆盖最全、画质分最高、体积最大者优先。"""
    picks = []
    for quality in qualities:
        group = [r for r in rows if r.get("quality") == quality]
        if not group:
            continue
        group = rank_candidates(group)
        picks.append(group[0])
    return picks


def aggregate_search(title: str, cfg: dict, db=None, log_fn=None) -> list[dict]:
    """先爱盼成品源，清晰度达标就只取它；不够再按配置的聚合服务补，最后合并择优。"""
    logger = log_fn or log
    db = db or db_connect()
    found: dict[str, dict] = {}
    errors: list[str] = []
    if cfg.get("aipan_enabled", True):
        try:
            import aipan

            if not aipan.index_count(db)["count"]:
                # 首次别等太久：先铺最近 12 页，全量留给夜间或手动「刷新索引」
                aipan.refresh_index(db, pages=min(12, int(cfg.get("aipan_pages") or 40)), log=logger)
            merge_candidates(found, [r for r in aipan.candidates(db, title, cfg, log=logger)
                                     if r["pan_type"] in cfg["source_drives"]])
            if not found:  # 索引没收录，多半是新片：补刷最近几页再来一次
                aipan.refresh_index(db, pages=3, log=logger)
                merge_candidates(found, [r for r in aipan.candidates(db, title, cfg, log=logger)
                                         if r["pan_type"] in cfg["source_drives"]])
        except Exception as exc:
            errors.append(f"爱盼：{exc}")
        available = {r.get("quality") for r in found.values()}
        if found and set(cfg["qualities"]).issubset(available):
            logger(f"{title}：爱盼已给出 {'/'.join(sorted(x or '未知' for x in available))}，直接取用")
            return rank_candidates(list(found.values()), cfg)
    services = cfg.get("search_services") or []
    if not services and not found:
        raise RuntimeError("爱盼没有收录这条，且还没有配置聚合搜索服务：请到「设置」添加服务地址，或先刷新爱盼索引")
    for service in services:
        try:
            rows = search_one(service, title, cfg["source_drives"], int(cfg.get("request_timeout", 25)))
            merge_candidates(found, [r for r in rows if r["pan_type"] in cfg["source_drives"]])
            available = {r.get("quality") for r in found.values() if r["pan_type"] in cfg["source_drives"]}
            if found and set(cfg["qualities"]).issubset(available):
                break
        except Exception as exc:  # 单服务失败不阻断后续服务
            errors.append(f"{service.get('name') if isinstance(service, dict) else service}: {exc}")
            continue
    if not found and errors:
        logger("部分来源不可用：" + "；".join(errors))
    return rank_candidates(list(found.values()), cfg)



def verify_link(pan: str, url: str, passcode: str = "") -> bool:
    """分享是否还能打开：夸克走官方 token 接口，其他盘看页面关键字；网络抖动重试一次。"""
    for attempt in range(2):
        if pan == "quark":
            match = re.search(r"/s/([A-Za-z0-9]+)", url or "")
            if not match:
                return False
            try:
                data = http_json("https://drive.quark.cn/1/clouddrive/share/sharepage/token?pr=ucpro&fr=pc",
                                 "POST", {"pwd_id": match.group(1), "passcode": passcode or ""},
                                 {"User-Agent": "Mozilla/5.0"}, 12)
                expired = (data.get("data") or {}).get("expired_at")
                if data.get("code") == 0 and data.get("data"):
                    return not (isinstance(expired, (int, float)) and expired < time.time() * 1000)
                return False
            except Exception:
                time.sleep(0.5 + attempt)
                continue
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=12) as resp:
                html = resp.read(60000).decode("utf-8", "replace")
            dead_words = ("分享已失效", "分享不存在", "取消分享", "页面不存在", "已过期",
                          "链接已失效", "分享已取消", "违规", "被封禁", "无法访问")
            return not any(x in html for x in dead_words)
        except Exception:
            time.sleep(0.5 + attempt)
    return False



def save_to_drive(drive: str, candidate: dict, title: str, cfg: dict) -> dict:
    scripts = {"quark": "qshare.py", "guangya": "gy_share.py", "baidu": "baidu_share.py"}
    cmd = [sys.executable, str(BASE_DIR / scripts[drive]), "--url", candidate["share_url"],
           "--title", title + (" " + candidate["quality"] if candidate.get("quality") else ""),
           "--folder", cfg.get("save_root") or "/快影自动追剧"]
    passcode = candidate.get("passcode") or ""
    if passcode:
        cmd += ["--passcode" if drive != "guangya" else "--code", passcode]
    proc = subprocess.run(cmd, cwd=BASE_DIR, env=auth_env(), capture_output=True, text=True, timeout=600)
    lines = [x for x in proc.stdout.splitlines() if x.strip()]
    try:
        result = json.loads(lines[-1]) if lines else {"ok": False, "error": proc.stderr[-1000:]}
    except json.JSONDecodeError:
        result = {"ok": False, "error": (proc.stdout + proc.stderr)[-1500:]}
    if not result.get("ok"):
        raise RuntimeError(str(result.get("error") or result.get("stage") or result)[:800])
    share = result.get("share") or {}
    url = result.get("share_url") or share.get("url")
    if not url:
        raise RuntimeError("网盘已转存，但没有返回分享链接：" + str(result)[:500])
    return {"drive": drive, "share_url": url,
            "passcode": result.get("passcode") or share.get("code") or "",
            "folder": result.get("folder") or cfg.get("save_root") or ""}


def store_resources(db: sqlite3.Connection, sub_id: int, candidates: list[dict], verify: bool) -> list[dict]:
    kept = []
    for item in candidates:
        if item["pan_type"] not in DRIVES:
            continue
        active = verify_link(item["pan_type"], item["share_url"], item.get("passcode") or "") if verify else True
        db.execute("""INSERT INTO resources(subscription_id,signature,pan_type,share_url,passcode,raw_title,
          quality,coverage_json,availability,last_checked_at,provider) VALUES (?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP,?)
          ON CONFLICT(subscription_id,signature) DO UPDATE SET share_url=excluded.share_url,passcode=excluded.passcode,
          raw_title=excluded.raw_title,quality=excluded.quality,coverage_json=excluded.coverage_json,
          availability=excluded.availability,last_checked_at=CURRENT_TIMESTAMP,provider=excluded.provider""",
          (sub_id, item["signature"], item["pan_type"], item["share_url"], item.get("passcode") or "",
           item.get("raw_title") or "", item.get("quality"), json.dumps(item.get("coverage") or []),
           "active" if active else "dead", item.get("provider") or ""))
        db.commit()
        if active:
            kept.append(item)
    return kept


def run_subscription(row: sqlite3.Row | dict, cfg: dict) -> dict:
    db = db_connect()
    title = row["title"]
    sub_cfg = dict(cfg)
    if row["qualities_json"] if isinstance(row, sqlite3.Row) else row.get("qualities_json"):
        raw = row["qualities_json"] if isinstance(row, sqlite3.Row) else row.get("qualities_json")
        sub_cfg["qualities"] = json.loads(raw)
    target = row["target_drive"] if isinstance(row, sqlite3.Row) else row.get("target_drive")
    sub_cfg["target_drive"] = target or cfg["target_drive"]
    candidates = aggregate_search(title, sub_cfg, db=db)
    active = store_resources(db, int(row["id"]), candidates, bool(cfg.get("verify_links", True)))
    saved, failed = 0, 0
    # 逐档挑最优的一条：不是把整档全转一遍，覆盖最全的先进网盘
    for item in pick_best(active, sub_cfg["qualities"]):
        resource = db.execute("SELECT * FROM resources WHERE subscription_id=? AND signature=?",
                              (int(row["id"]), item["signature"])).fetchone()
        if not resource or db.execute("SELECT 1 FROM own_shares WHERE resource_id=?", (resource["id"],)).fetchone():
            continue
        try:
            share = save_to_drive(sub_cfg["target_drive"], item, title, sub_cfg)
            db.execute("""INSERT INTO own_shares(resource_id,drive,share_url,passcode,folder) VALUES (?,?,?,?,?)
              ON CONFLICT(resource_id) DO UPDATE SET share_url=excluded.share_url,passcode=excluded.passcode,
              folder=excluded.folder,created_at=CURRENT_TIMESTAMP""",
              (resource["id"], share["drive"], share["share_url"], share["passcode"], share["folder"]))
            db.commit()
            saved += 1
            record_activity(db, f"{title} {item.get('quality') or ''}：已转存到{DRIVE_NAMES[share['drive']]}并建立分享"
                                 f"（{coverage_text(item) or '覆盖未知'} · 来源 {item.get('provider') or '聚合'}）")
        except Exception as exc:
            failed += 1
            record_activity(db, f"{title} {item.get('quality') or ''}：转存失败：{exc}")
    db.execute("UPDATE subscriptions SET last_run_at=CURRENT_TIMESTAMP WHERE id=?", (row["id"],))
    db.commit()
    return {"title": title, "found": len(candidates), "active": len(active), "saved": saved, "failed": failed}



def verify_round(cfg: dict) -> int:
    db = db_connect()
    sample = max(1, int(cfg.get("verify_sample") or 40))
    rows = db.execute("""SELECT * FROM resources WHERE availability='active' AND
      (last_checked_at IS NULL OR last_checked_at < datetime('now','-6 hours'))
      ORDER BY last_checked_at LIMIT ?""", (sample,)).fetchall()
    if not rows:
        return 0
    changed = 0
    with ThreadPoolExecutor(max_workers=min(6, len(rows))) as pool:
        checks = list(pool.map(lambda r: (r["id"], verify_link(r["pan_type"], r["share_url"], r["passcode"])), rows))
    for resource_id, active in checks:
        db.execute("UPDATE resources SET availability=?,last_checked_at=CURRENT_TIMESTAMP WHERE id=?",
                   ("active" if active else "dead", resource_id))
        changed += int(not active)
    db.commit()
    return changed


NIGHT_FLAG = DATA_DIR / "night-run.txt"


def maybe_night_jobs(cfg: dict | None = None, force: bool = False) -> bool:
    """每天凌晨跑一次：短剧热搜/热播入库 + 爱盼索引增量。跑过就记账，不重复。"""
    cfg = cfg or load_config()
    if not cfg.get("duanju_enabled", True):
        return False
    now = time.localtime()
    target = (int(cfg.get("duanju_hour") or 3), int(cfg.get("duanju_minute") or 10))
    stamp = time.strftime("%Y-%m-%d", now)
    try:
        done = NIGHT_FLAG.read_text(encoding="utf-8").strip()
    except OSError:
        done = ""
    if done == stamp and not force:
        return False
    if not force:
        hour_now, minute_now = now.tm_hour, now.tm_min
        if (hour_now, minute_now) < target:
            return False  # 还没到点
        if hour_now >= target[0] + 4:
            NIGHT_FLAG.parent.mkdir(parents=True, exist_ok=True)
            NIGHT_FLAG.write_text(stamp, encoding="utf-8")
            log(f"凌晨窗口（{target[0]:02d}:{target[1]:02d} 起 4 小时内）已过，今天跳过；需要时点「立即采集」")
            return False
    NIGHT_FLAG.parent.mkdir(parents=True, exist_ok=True)
    NIGHT_FLAG.write_text(stamp, encoding="utf-8")
    log_activity(f"凌晨例行任务：抓短剧榜单（{target[0]:02d}:{target[1]:02d} 之后第一次运行）")
    import duanju

    duanju.collect_round(log=log)
    return True


def list_short_dramas(board: str | None = None, limit: int = 40) -> list[dict]:
    import duanju

    db = db_connect()
    return duanju.latest(db, board, limit)


def run_once() -> list[dict]:
    cfg = load_config()
    try:
        maybe_night_jobs(cfg)
    except Exception as exc:
        log(f"凌晨例行任务失败，不影响本轮追剧：{exc}")
    db = db_connect()
    rows = db.execute("SELECT * FROM subscriptions WHERE enabled=1 ORDER BY last_run_at IS NOT NULL,last_run_at,id").fetchall()
    if not rows:
        log("还没有追剧，请先添加剧名")
        return []
    results = []
    for row in rows:
        try:
            results.append(run_subscription(row, cfg))
        except Exception as exc:
            record_activity(db, f"{row['title']}：本轮失败：{exc}")
            results.append({"title": row["title"], "error": str(exc)})
    dead = verify_round(cfg)
    if dead:
        record_activity(db, f"链接复核：发现 {dead} 条失效记录；不会删除你的网盘文件")
    return results


def recent_activity(limit: int = 80) -> list[dict]:
    db = db_connect()
    return [dict(r) for r in db.execute("SELECT * FROM activity ORDER BY id DESC LIMIT ?", (limit,)).fetchall()]
