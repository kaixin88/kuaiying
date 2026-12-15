#!/usr/bin/env python3
"""追剧已入库文件：扫网盘与本地、按集去重、生成可读列表。

只处理「快影自动追剧」自己创建的目录，不碰用户其它网盘/本地文件。
"""
from __future__ import annotations

import json
import os
import re
import shutil
from contextlib import closing
from pathlib import Path

import core
import maintenance
import localfiles
from drives.quark_cli import QuarkClient

# 媒体附件（字幕、海报、NFO、元数据和说明）都保留。
JUNK_EXTS = {".url", ".lnk"}


def _client() -> QuarkClient | None:
    cookie = (core.load_auth().get("quark") or {}).get("cookie")
    return QuarkClient(cookie=cookie) if cookie else None


def _children(client: QuarkClient, folder_id: str) -> list[dict]:
    rows, page = [], 1
    while True:
        result = client.list_files(folder_id, page=page, size=200)
        if result.get("status", 200) != 200 or result.get("code", 0) != 0 or not isinstance(result.get("data"), dict):
            raise RuntimeError("读取夸克目录失败，保留原入库记录")
        data = result["data"]
        items = data.get("list") or []
        rows.extend(items)
        if len(items) < 200:
            return rows
        page += 1


def _find_folder(client: QuarkClient, path: str) -> str | None:
    fid = "0"
    for part in [x for x in str(path or "").split("/") if x]:
        match = next((x for x in _children(client, fid)
                      if x.get("file_type") == 0 and x.get("file_name") == part), None)
        if not match:
            return None
        fid = str(match["fid"])
    return fid if fid != "0" else None


def _walk(client: QuarkClient, folder_id: str, prefix: str, depth: int,
          files: list[dict], dirs: list[dict]) -> None:
    for item in _children(client, folder_id):
        name = str(item.get("file_name") or "")
        relative = f"{prefix}/{name}" if prefix else name
        if item.get("file_type") == 0:
            dirs.append({"fid": str(item["fid"]), "path": relative, "depth": depth})
            _walk(client, str(item["fid"]), relative, depth + 1, files, dirs)
        elif item.get("file_type") == 1:
            files.append({"fid": str(item["fid"]), "name": name, "relative": relative,
                          "size": int(item.get("size") or 0)})


def _scan_cloud(sub: dict, cfg: dict, client: QuarkClient) -> tuple[list[dict], list[dict], bool, list[dict], list[str]]:
    """返回视频文件、目录、是否扫到目标目录、可清理的非视频文件、没认出集数的文件名样例。"""
    if (sub.get("target_drive") or cfg.get("target_drive")) != "quark":
        return [], [], False, [], []
    qualities = []
    try:
        qualities = json.loads(sub.get("qualities_json") or "[]")
    except json.JSONDecodeError:
        pass
    qualities = qualities or list(cfg.get("qualities") or [])
    root = str(cfg.get("save_root") or "/快影自动追剧").strip("/")
    found, all_dirs, junk, ok, unknown = [], [], [], True, []
    paths = [(f"/{root}/" + core.safe_filename(sub["title"] + " " + quality), quality) for quality in qualities]
    # 1.0.54：未标清晰度/回退清晰度的转存目录名可能只有剧名（没有「 1080p」后缀），也要纳入扫描。
    paths.append((f"/{root}/" + core.safe_filename(str(sub["title"])), qualities[0] if qualities else ""))
    paths += _job_cloud_paths(sub, "quark")
    for path, quality in dict.fromkeys(paths):
        fid = _find_folder(client, path)
        if not fid:
            continue
        ok = True
        files, dirs = [], []
        _walk(client, fid, path, 1, files, dirs)
        all_dirs.extend(dirs)
        is_movie = core.is_movie_subscription(sub)
        for item in files:
            ext = Path(item["name"]).suffix.lower()
            if ext not in maintenance.MEDIA_EXTS:
                if ext in JUNK_EXTS:
                    junk.append(item)
                continue
            if is_movie:
                item.update({"season": 1, "episode": 0, "quality": quality,
                             "path": item["relative"], "location": "cloud", "drive": "quark"})
                found.append(item)
                continue
            if not is_movie and core.is_extra_media_file(item["name"]):
                # 1.0.57：综艺附属视频（超前彩蛋/先导片/纯享版/加更/预告）不是正片，不计数也不入库。
                continue
            episode = maintenance._episode(item["name"])
            if not episode:
                # 名字里没写集数：先占位收着，交给 AI 补编号，补不上的只在日志里提示。
                item.update({"season": 1, "episode": 0, "quality": quality,
                             "path": item["relative"], "location": "cloud", "drive": "quark"})
                unknown.append(item)
                continue
            season, number, explicit = episode
            if not explicit:
                season = maintenance._season_hint(item["relative"]) or season
            item.update({"season": season, "episode": number, "quality": quality,
                         "path": item["relative"], "location": "cloud", "drive": "quark"})
            found.append(item)
    return found, all_dirs, ok, junk, unknown


def _dedupe(files: list[dict], preferred_qualities: list[str] | None = None) -> tuple[list[dict], list[dict]]:
    """同季同集保留一个；先剔除未勾选的高码率，再按单集体积、最后按用户清晰度顺序。电影（集号为 0）不动。

    综艺的一期上下两段算不同文件，不能互相判重删掉。
    """
    groups: dict[tuple[int, int, str], list[dict]] = {}
    keep, removed = [], []
    identities = set()
    for item in files:
        identity = item.get("fid") or item.get("path")
        if identity:
            key = (item.get("drive") or "", str(identity))
            if key in identities:
                continue  # 多个扫描入口指向同一文件，不能把它自己当重复文件删除。
            identities.add(key)
        if int(item.get("episode") or 0) <= 0 or item.get("episode_source") == "ai":
            keep.append(item)
            continue
        # 1.0.60：同一期里「正片/沉浸版/抢鲜版/抢先版」是同一集的不同版本，同一分段只留一份：
        # 组内优先正片（带「正片」字样），其次非版本词，再按体积；避免同一期存多份占空间。
        key = (int(item["season"]), int(item["episode"]), maintenance._part(item["name"]))
        groups.setdefault(key, []).append(item)
    wanted = [q for q in (preferred_qualities or []) if q in core.QUALITY_RANK]
    for items in groups.values():
        if wanted:
            def _keep_key(x):
                q_rank = core.preferred_quality_rank(x, wanted)
                size = int(x.get("size") or 0)
                # 已知正常 0、已知偏大 1、未知 2；未知体积不能压过已知的 1080p。
                size_tier = 2 if size <= 0 else (0 if size <= int(2 * 1024 ** 3) else 1)
                nm = str(x.get("name") or "")
                # 同一期多个版本：正片(0) > 普通(1) > 抢鲜/抢先/沉浸/纯享(2)
                variant = 0 if "正片" in nm else (2 if any(w in nm for w in ("抢鲜", "抢先", "沉浸", "纯享", "先导", "花絮")) else 1)
                return (variant, 1 if q_rank[0] == 3 else 0, size_tier, q_rank[0], q_rank[1], -size)
            items.sort(key=_keep_key)
        else:
            items.sort(key=lambda x: (core.QUALITY_RANK.get(x.get("quality") or "", 9),
                                      -(int(x.get("size") or 0))))
        keep.append(items[0])
        removed.extend(items[1:])
    return keep, removed


def _delete_cloud(client: QuarkClient, fids: list[str]) -> tuple[int, int]:
    removed = removed_bytes = 0
    for start in range(0, len(fids), 100):
        batch = fids[start:start + 100]
        result = client.delete_files(batch)
        if result.get("status") != 200:
            continue
        removed += len(batch)
    return removed, removed_bytes


def _prune_cloud(client: QuarkClient, files: list[dict], dirs: list[dict]) -> dict:
    for folder in sorted(dirs, key=lambda x: -x["depth"]):
        try:
            if not _children(client, folder["fid"]):
                client.delete_files([folder["fid"]])
        except Exception:
            continue
    return {"removed": 0, "removed_bytes": 0}


# ---------- 百度网盘：转存目录结构是「保存目录/剧名 清晰度」，和夸克一致 ----------

def _baidu_client():
    try:
        from baidu_share import Baidu
        cookie = (core.load_auth().get("baidu") or {}).get("cookie")
        return Baidu(cookie) if cookie else None
    except Exception:
        return None


def _baidu_delete(client, paths: list[str], root: str) -> int:
    """只允许删除快影自己保存目录下的文件；返回删除数量。"""
    prefix = root.rstrip("/") + "/"
    safe = [p for p in paths if str(p).startswith(prefix) and str(p) != prefix.rstrip("/")]
    return _baidu_delete_paths(client, safe)


def _baidu_delete_paths(client, paths: list[str]) -> int:
    """删除指定目录/文件；根目录和一级目录一律不碰。"""
    safe = []
    for path in paths:
        text = str(path or "").strip()
        if text.startswith("/") and len([x for x in text.split("/") if x]) >= 2:
            safe.append(text)
    removed = 0
    for start in range(0, len(safe), 100):
        batch = safe[start:start + 100]
        try:
            result = client.req("/api/filemanager", {"opera": "delete", "channel": "chunlei", "web": 1,
                "app_id": 250528, "bdstoken": client.token(), "clienttype": 0},
                {"filelist": json.dumps(batch, ensure_ascii=False)})
        except Exception:
            continue
        if result.get("errno") == 0:
            removed += len(batch)
    return removed


def _walk_baidu(client, path: str, prefix: str, depth: int,
                files: list[dict], dirs: list[dict], entries: list | None = None) -> None:
    if entries is None:
        entries = client.list_own(path)
    for item in entries or []:
        name = str(item.get("server_filename") or "未命名")
        relative = f"{prefix}/{name}" if prefix else name
        full = str(item.get("path") or (path.rstrip("/") + "/" + name))
        if int(item.get("isdir") or 0) == 1:
            dirs.append({"fid": full, "path": relative, "depth": depth})
            _walk_baidu(client, full, relative, depth + 1, files, dirs)
        else:
            files.append({"fid": full, "name": name, "relative": relative,
                          "size": int(item.get("size") or 0)})


def _scan_cloud_baidu(sub: dict, cfg: dict, client) -> tuple[list[dict], list[dict], bool, list[dict], list[str]]:
    qualities = []
    try:
        qualities = json.loads(sub.get("qualities_json") or "[]")
    except json.JSONDecodeError:
        pass
    qualities = qualities or list(cfg.get("qualities") or [])
    root = str(cfg.get("save_root") or "/快影自动追剧").strip("/")
    found, all_dirs, junk, ok, unknown = [], [], [], True, []
    paths = []
    for quality in qualities:
        # 和转存脚本保持同一套目录名：非法字符替换成空格。
        folder_name = re.sub(r'[\\/:*?"<>|]+', " ", f"{sub['title']} {quality}").strip()
        path = f"/{root}/{folder_name}"
        paths.append((path, quality))
    bare = re.sub(r'[\\/:*?"<>|]+', " ", str(sub["title"])).strip()
    paths.append((f"/{root}/{bare}", qualities[0] if qualities else ""))
    paths += _job_cloud_paths(sub, "baidu")
    for path, quality in dict.fromkeys(paths):
        try:
            entries = client.list_own(path)
        except FileNotFoundError:
            continue
        except Exception:
            ok = False
            continue
        files, dirs = [], []
        _walk_baidu(client, path, path, 1, files, dirs, entries)
        all_dirs.extend(dirs)
        is_movie = core.is_movie_subscription(sub)
        for item in files:
            ext = Path(item["name"]).suffix.lower()
            if ext not in maintenance.MEDIA_EXTS:
                if ext in JUNK_EXTS:
                    junk.append(item)
                continue
            if is_movie:
                item.update({"season": 1, "episode": 0, "quality": quality,
                             "path": item["relative"], "location": "cloud", "drive": "baidu"})
                found.append(item)
                continue
            episode = maintenance._episode(item["name"])
            if not episode:
                # 名字里没写集数：先占位收着，交给 AI 补编号，补不上的只在日志里提示。
                item.update({"season": 1, "episode": 0, "quality": quality,
                             "path": item["relative"], "location": "cloud", "drive": "baidu"})
                unknown.append(item)
                continue
            season, number, explicit = episode
            if not explicit:
                season = maintenance._season_hint(item["relative"]) or season
            item.update({"season": season, "episode": number, "quality": quality,
                         "path": item["relative"], "location": "cloud", "drive": "baidu"})
            found.append(item)
    return found, all_dirs, ok, junk, unknown


def _prune_baidu(client, dirs: list[dict], root: str) -> int:
    removed = 0
    for folder in sorted(dirs, key=lambda x: -x["depth"]):
        try:
            if not client.list_own(folder["fid"]):
                removed += _baidu_delete(client, [folder["fid"]], root)
        except Exception:
            continue
    return removed


def _job_cloud_paths(sub, drive):
    with closing(core.db_connect()) as db:
        rows = db.execute("""SELECT remote_folder,quality FROM transfer_jobs WHERE subscription_id=?
            AND target_drive=? AND remote_folder<>'' AND cleanup_status<>'done'
            AND action<>'fetch'""", (sub["id"], drive)).fetchall()
    return [(r["remote_folder"], r["quality"] or "") for r in rows]


def _local_targets(sub: dict, cfg: dict) -> tuple[set[Path], set[Path]]:
    roots, allowed = set(), {core.download_root_path(cfg)}
    with closing(core.db_connect()) as db:
        jobs = db.execute("""SELECT local_path,download_root FROM transfer_jobs WHERE
            (subscription_id=? OR (subscription_id IS NULL AND title=?))
            AND action IN ('download','fetch') AND local_path<>''""", (sub["id"], sub["title"])).fetchall()
    for job in jobs:
        if job["download_root"]:
            try:
                value = core.validate_download_root(job["download_root"])
                base = Path(value).expanduser()
                allowed.add((base if base.is_absolute() else core.HOME_DIR / base).resolve())
            except ValueError:
                continue
        roots.add(Path(job["local_path"]))
    try:
        base = core.download_root_path(cfg)
        if base.is_dir():
            for path in base.iterdir():
                owner = localfiles.read_json(path / localfiles.OWNER)
                if owner:
                    matches = owner.get("app") == "kuaiying" and owner.get("subscription_id") == sub["id"]
                else:
                    matches = localfiles.legacy_name(path.name, sub["title"])
                if path.is_dir() and matches:
                    roots.add(path)
    except Exception:
        pass
    return roots, allowed


def _scan_local(sub: dict, cfg: dict) -> list[dict]:
    roots, allowed = _local_targets(sub, cfg)
    is_movie = core.is_movie_subscription(sub)
    rows = []
    seen = set()
    for root in roots:
        if not any(localfiles.safe_path(root, base) for base in allowed):
            continue
        root = core._safe_resolve(root)
        entries = [(root.parent, [], [root.name])] if root.is_file() else os.walk(root)
        for current, names, filenames in entries:
            names[:] = [n for n in names if not localfiles.is_link(Path(current, n))]
            for name in filenames:
                path = Path(current, name)
                if localfiles.is_link(path) or path in seen:
                    continue
                seen.add(path)
                if path.suffix.lower() not in maintenance.MEDIA_EXTS:
                    continue
                try:
                    size = path.stat().st_size
                except OSError:
                    continue
                if is_movie:
                    rows.append({"name": name, "path": str(path), "season": 1,
                                 "episode": 0, "size": size, "location": "local",
                                 "drive": "nas", "quality": "", "fid": ""})
                    continue
                episode = maintenance._episode(name)
                if not episode:
                    # 1.0.50：综艺日期命名（20261212期.mp4）先收着，由 _assign_date_episodes 统一排期号；
                    # 其它认不出集号的文件仍按老规矩跳过。
                    if core._variety_dates(name):
                        rows.append({"name": name, "path": str(path), "season": 1, "episode": 0,
                                     "size": size, "location": "local", "drive": "nas",
                                     "quality": "", "fid": ""})
                    continue
                season, number, explicit = episode
                if not explicit:
                    season = maintenance._season_hint(str(path.relative_to(root.parent if root.is_file() else root))) or season
                rows.append({"name": name, "path": str(path), "season": season,
                             "episode": number, "size": size, "location": "local",
                             "drive": "nas", "quality": "", "fid": ""})
    return rows


def _assign_date_episodes(files: list[dict]) -> int:
    """把综艺「按日期命名」的视频按日期从早到晚映射成「第 1、2、3…期」（1.0.50）。

    以前这类文件 episode 恒为 0：已收期数永远算 0、完结判定失效、不同分享里的同一期也无法判重。
    同一批文件排序后映射稳定（新日期只会追加到末尾）；同一天上下两段日期相同 → 同一期号，靠 _part() 区分。
    返回映射的文件数。
    """
    dated: list[tuple[str, dict]] = []
    for item in files:
        if int(item.get("episode") or 0) > 0 or item.get("episode_source") == "ai":
            continue
        text = str(item.get("name") or "") + " " + str(item.get("path") or "")
        dates = core._variety_dates(text)
        if dates:
            dated.append((min(dates), item))
    if not dated:
        return 0
    # 1.0.58：已经有「第N期」正片分段的日期（如 第1期上/下 在 20261010 和 20261011），
    # 同日里没写期号的视频（花絮/标题向视频）不再按日期塞进同一期，否则会被当成第1期的另一份文件。
    explicit_dates: set[str] = set()
    for f in files:
        ep = int(f.get("episode") or 0)
        if ep > 0 and f.get("episode_source") != "date":
            dates = core._variety_dates(str(f.get("name") or "") + " " + str(f.get("path") or ""))
            if dates:
                explicit_dates.update(dates)
    dated = [(d, it) for d, it in dated if d not in explicit_dates]
    if not dated:
        return 0
    order = {date: idx + 1 for idx, date in enumerate(sorted({d for d, _ in dated}))}
    for date, item in dated:
        item["season"] = 1
        item["episode"] = order[date]
        item["episode_source"] = "date"
    return len(dated)


def _store(sub_id: int, cloud: list[dict], local: list[dict], cloud_ok: bool) -> None:
    with closing(core.db_connect()) as db, core.transaction(db):
        _store_rows(db, sub_id, cloud, local, cloud_ok)


def _store_rows(db, sub_id, cloud, local, cloud_ok):
    if not db.execute("SELECT 1 FROM subscriptions WHERE id=?", (sub_id,)).fetchone():
        return
    old_cloud_eps = set()
    old_cloud_total = 0
    if cloud_ok:
        for r in db.execute(
            "SELECT season,episode FROM subscription_files WHERE subscription_id=? AND location='cloud'",
            (sub_id,),
        ).fetchall():
            old_cloud_total += 1
            if int(r["episode"] or 0) > 0:
                old_cloud_eps.add((int(r["season"] or 1), int(r["episode"])))
    seen = set()
    for item in cloud + local:
        path = item["path"]
        seen.add((item["location"], path))
        db.execute("""INSERT INTO subscription_files(subscription_id,location,drive,path,name,
          season,episode,quality,size_bytes,seen_at) VALUES (?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)
          ON CONFLICT(subscription_id,location,path) DO UPDATE SET name=excluded.name,
          drive=excluded.drive,
          season=excluded.season,episode=excluded.episode,quality=excluded.quality,
          size_bytes=excluded.size_bytes,seen_at=CURRENT_TIMESTAMP""",
          (sub_id, item["location"], item.get("drive") or "", path, item["name"],
           int(item.get("season") or 1), int(item.get("episode") or 0),
           item.get("quality") or "", int(item.get("size") or 0)))
    for row in db.execute("""SELECT id,location,path FROM subscription_files
          WHERE subscription_id=? AND (location='local' OR location='cloud')""", (sub_id,)).fetchall():
        if (row["location"], row["path"]) not in seen and (row["location"] == "local" or cloud_ok):
            db.execute("DELETE FROM subscription_files WHERE id=?", (row["id"],))
    if cloud_ok:
        new_cloud_eps = {
            (int(x.get("season") or 1), int(x.get("episode") or 0))
            for x in cloud if int(x.get("episode") or 0) > 0
        }
        lost_eps = old_cloud_eps - new_cloud_eps
        # 只有「某一集真的在云端被彻底删光了」或「整部电影/剧集云端目录被删空」才定向释放相关片源；
        # prune=True 删掉同集重复副本时该集仍在 new_cloud_eps 中，绝不能连坐清空整部剧的 transferred_at。
        if lost_eps or (old_cloud_total > 0 and not cloud):
            db.execute("UPDATE subscriptions SET completed_at='' WHERE id=?", (sub_id,))
            if not cloud:
                db.execute("UPDATE resources SET transferred_at=NULL WHERE subscription_id=?", (sub_id,))
            else:
                for res in db.execute(
                    "SELECT id,coverage_json FROM resources WHERE subscription_id=? AND transferred_at IS NOT NULL",
                    (sub_id,),
                ).fetchall():
                    try:
                        cov = json.loads(res["coverage_json"] or "[]")
                    except Exception:
                        cov = []
                    hit = False
                    for part in cov:
                        s = int(part.get("season") or 1)
                        start = int(part.get("start") or 1)
                        end = int(part.get("end") or 0)
                        if any(ls == s and start <= le <= end for ls, le in lost_eps):
                            hit = True
                            break
                    if hit:
                        db.execute("UPDATE resources SET transferred_at=NULL WHERE id=?", (res["id"],))


def reconcile_local(sub_id: int, cfg: dict):
    """巡检前只对账本地，云端暂时不可用不影响本地缺集计算。"""
    with closing(core.db_connect()) as db:
        row = db.execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
    if row:
        _store(sub_id, [], _scan_local(dict(row), cfg), False)


def _ensure_auto_job(sub: dict, cfg: dict, episodes: int) -> None:
    """仅当该追剧没有任何转存/下载任务记录时（兼容老库历史云端文件），补一条云端汇总记录；
    绝不在已有本地下载任务时额外衍生出第二条『云端转存已完成』任务卡。
    """
    if not episodes:
        return
    db = core.db_connect()
    is_movie = core.is_movie_subscription(sub)
    marker = "电影正片已入库" if is_movie else f"网盘端已入库 {episodes} 集"
    exists = db.execute("""SELECT id FROM transfer_jobs
      WHERE (subscription_id=? OR title=?) AND action IN ('transfer','download','fetch')
      LIMIT 1""", (int(sub["id"]), sub["title"])).fetchone()
    if exists:
        return
    qualities = []
    try:
        qualities = json.loads(sub.get("qualities_json") or "[]")
    except json.JSONDecodeError:
        pass
    quality = (qualities or list(cfg.get("qualities") or ["1080p"]))[0]
    folder = f"{str(cfg.get('save_root') or '/快影自动追剧').rstrip('/')}/{sub['title']} {quality}".strip()
    drive = sub.get("target_drive") or cfg.get("target_drive") or "quark"
    candidate = {"pan_type": drive, "share_url": "",
                 "passcode": "", "quality": quality, "raw_title": sub["title"]}
    job_id = core.create_transfer_job(candidate, sub["title"], "transfer",
                                      drive, False,
                                      subscription_id=int(sub["id"]))
    core.update_transfer_job(job_id, status="completed", remote_folder=folder, message=marker)


def _reconcile_auto_job(sub: dict, episodes: int) -> None:
    """任务页的自动入库记录改按实际文件数显示，不再用片源标题的“更至 N 集”。"""
    if not episodes:
        return
    db = core.db_connect()
    row = db.execute("""SELECT id FROM transfer_jobs WHERE title=? AND action='transfer'
      AND status='completed' AND message LIKE '网盘端已入库%' ORDER BY id DESC LIMIT 1""",
                     (sub["title"],)).fetchone()
    if row:
        core.update_transfer_job(int(row["id"]), message=f"网盘端已入库 {episodes} 集")


def sync(sub_id: int, cfg: dict | None = None, prune: bool = False) -> dict:
    cfg = cfg or core.load_config()
    sub = core.db_connect().execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
    if not sub:
        raise ValueError("追剧不存在")
    sub = dict(sub)
    drive = sub.get("target_drive") or cfg.get("target_drive")
    try:
        if drive == "baidu":
            client = _baidu_client()
            if client:
                cloud, dirs, cloud_ok, junk, unknown = _scan_cloud_baidu(sub, cfg, client)
            else:
                cloud, dirs, cloud_ok, junk, unknown = [], [], False, [], []
        else:
            client = _client() if drive == "quark" else None
            cloud, dirs, cloud_ok, junk, unknown = _scan_cloud(sub, cfg, client) if client else ([], [], False, [], [])
    except Exception as exc:
        core.log(f"云端扫描失败，保留原记录：{exc}")
        cloud, dirs, cloud_ok, junk, unknown = [], [], False, [], []
    # 名字里认不出集数的（综艺日期命名、乱命名）：有 AI 就让它补编号，没有就留空只做提示。
    if unknown:
        try:
            import ai
            guessed = ai.guess_episodes(cfg, str(sub.get("title") or ""),
                                        [str(x.get("name") or "") for x in unknown])
        except Exception:
            guessed = {}
        for item in unknown:
            number = int(guessed.get(str(item.get("name") or "")) or 0)
            if 0 < number < 1000:
                # AI 建议只用于展示，不参与拥有集数或删除判断。
                item["suggested_episode"] = number
                item["episode_source"] = "ai"
    cloud.extend(unknown)
    # 默认目录和历史任务路径可能指向同一目录，实际文件只登记一次。
    cloud = list({(item.get("drive"), item["path"]): item for item in cloud}.values())
    local = _scan_local(sub, cfg)
    # 1.0.50：综艺日期命名的文件在云端去重之前统一编期号，跨目录的同一期才能在 _dedupe 里判重。
    dated = _assign_date_episodes(cloud + local)
    if dated:
        unknown = [x for x in unknown if int(x.get("episode") or 0) <= 0]
    duplicates = []
    if cloud:
        sub_qualities = []
        try:
            sub_qualities = json.loads(sub.get("qualities_json") or "[]")
        except json.JSONDecodeError:
            pass
        sub_qualities = sub_qualities or list(cfg.get("qualities") or [])
        _, duplicates = _dedupe(cloud, sub_qualities)
    removed = {"removed": 0, "removed_bytes": 0}
    if prune and client and cloud_ok and (duplicates or junk):
        fids = [x["fid"] for x in duplicates] + [x["fid"] for x in junk]
        removed_bytes = sum(int(x.get("size") or 0) for x in duplicates + junk)
        if drive == "baidu":
            root = "/" + str(cfg.get("save_root") or "/快影自动追剧").strip("/")
            count = _baidu_delete(client, fids, root)
            empty = _prune_baidu(client, dirs, root)
        else:
            count = _delete_cloud(client, fids)[0]
            empty = _prune_cloud(client, cloud, dirs).get("removed", 0)
        removed = {"removed": count, "removed_bytes": removed_bytes, "empty_folders": empty}
        # 只有删除接口确认全部成功，才从实际文件索引中移除。
        if count == len(fids):
            cloud = [item for item in cloud if item not in duplicates]
    _store(sub_id, cloud, local, cloud_ok)
    db = core.db_connect()
    is_movie = core.is_movie_subscription(sub)
    if is_movie:
        cloud_count = db.execute("""SELECT COUNT(*) c FROM subscription_files
          WHERE subscription_id=? AND location='cloud'""", (sub_id,)).fetchone()["c"]
        local_count = db.execute("""SELECT COUNT(*) c FROM subscription_files
          WHERE subscription_id=? AND location='local'""", (sub_id,)).fetchone()["c"]
    else:
        cloud_count = db.execute("""SELECT COUNT(DISTINCT season||'-'||episode) c FROM subscription_files
          WHERE subscription_id=? AND location='cloud' AND episode>0""", (sub_id,)).fetchone()["c"]
        local_count = db.execute("""SELECT COUNT(DISTINCT season||'-'||episode) c FROM subscription_files
          WHERE subscription_id=? AND location='local' AND episode>0""", (sub_id,)).fetchone()["c"]
    try:
        _ensure_auto_job(sub, cfg, cloud_count)
        if not is_movie:
            _reconcile_auto_job(sub, cloud_count)
    except Exception:
        pass
    # 电影按「部」计，综艺按「期」计，电视剧按「集」计。
    unit = "部" if is_movie else ("期" if any("期" in str(x.get("name") or "") for x in (cloud + local)) else "集")
    return {"cloud": cloud_count, "local": local_count, "duplicates": len(duplicates),
            "removed": removed, "cloud_ok": cloud_ok, "unit": unit,
             "unrecognized": len(unknown),
            "episode_suggestions": [{"name": x["name"], "episode": x["suggested_episode"]}
                                    for x in unknown if x.get("suggested_episode")],
            "unrecognized_samples": [str(x.get("name") or "") for x in unknown[:3]]}


def detail(sub_id: int, refresh: bool = True, prune: bool = False) -> dict:
    cfg = core.load_config()
    summary = sync(sub_id, cfg, prune=prune) if refresh else {}
    db = core.db_connect()
    sub = dict(db.execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone())
    rows = [dict(x) for x in db.execute("""SELECT location,drive,path,name,season,episode,
      quality,size_bytes FROM subscription_files WHERE subscription_id=? ORDER BY
      CASE location WHEN 'cloud' THEN 0 ELSE 1 END,season,episode,name""", (sub_id,)).fetchall()]
    return {"subscription": sub, "files": rows, "summary": summary}


def clean(sub_id: int) -> dict:
    result = sync(sub_id, core.load_config(), prune=True)
    core.log_activity(f"清理 {sub_id} 的重复集：删除 {result['removed'].get('removed', 0)} 个文件")
    return result


# ---------- 任务删除：用户不必记得文件在云端还是本地，逐个尝试，找不到就跳过 ----------

JOB_RUNNING = ("queued", "transferring", "downloading", "cleaning")


def _sub_of_job(job: dict) -> dict | None:
    if not job.get("subscription_id"):
        return None
    row = core.db_connect().execute("SELECT * FROM subscriptions WHERE id=?",
                                     (int(job["subscription_id"]),)).fetchone()
    return dict(row) if row else None


def _delete_job_cloud(job: dict, sub: dict | None, cfg: dict) -> tuple[int, list[str]]:
    drive = str(job.get("target_drive") or "")
    folder = str(job.get("remote_folder") or "").strip()
    name = core.DRIVE_NAMES.get(drive, drive) or "该"
    if drive == "guangya":
        return 0, [f"光鸭网盘的文件需要在光鸭客户端里删除"]
    client = _baidu_client() if drive == "baidu" else (_client() if drive == "quark" else None)
    if not client:
        return 0, [f"没有{name}网盘的授权，云端文件没有删除"]
    targets: dict[str, int] = {}
    errors = []

    def add_folder(path: str) -> None:
        """按目录路径定位；找不到（已被删）就跳过。"""
        normalized = path.replace("\\", "/")
        root = str(cfg.get("save_root") or "/快影自动追剧").rstrip("/")
        if (".." in normalized.split("/") or not any(normalized.startswith(base + "/")
                for base in (root, "/快影自动追剧/临时下载"))):
            return
        try:
            if drive == "baidu":
                targets.setdefault(path, 0)
            else:
                fid = _find_folder(client, path)
                if fid:
                    targets.setdefault(fid, 0)
        except Exception as exc:
            errors.append(f"{name}目录核对失败，文件没有删除：{exc}")

    if folder:
        add_folder(folder)
    if sub and not targets:
        # 兼容历史汇总任务（未单独记录有效 remote_folder 时按本剧目录定位）。
        try:
            qualities = json.loads(sub.get("qualities_json") or "[]")
        except json.JSONDecodeError:
            qualities = []
        qualities = qualities or list(cfg.get("qualities") or [])
        root = "/" + str(cfg.get("save_root") or "/快影自动追剧").strip("/")
        for quality in qualities:
            folder_name = f"{sub['title']} {quality}".strip()
            if drive == "baidu":
                folder_name = re.sub(r'[\\/:*?"<>|]+', " ", folder_name).strip()
            else:
                folder_name = core.safe_filename(folder_name)
            if folder_name:
                add_folder(f"{root}/{folder_name}")
    removed = 0
    for key in targets:
        files, dirs = [], []
        try:
            if drive == "baidu":
                _walk_baidu(client, key, "", 1, files, dirs)
                if not files:
                    continue  # 目录不存在或已经是空的
                ok = _baidu_delete_paths(client, [key]) > 0
            else:
                _walk(client, key, "", 1, files, dirs)
                ok = client.delete_files([key]).get("status") == 200
            if ok:
                removed += len(files)
            else:
                errors.append(f"{name}文件没能删除：{key}")
        except FileNotFoundError:
            continue
        except Exception as exc:
            errors.append(f"{name}文件没能删除：{exc}")
    notes = errors or ([] if removed else [f"{name}网盘里没有找到这个任务的文件（可能已删除，或当时选的是下载到 NAS）"])
    return removed, notes


def _whole_dir_delete_blocker(job: dict, resolved: Path, mfiles: list) -> str:
    """整目录删除前的归属证明：证明不了这个目录只属于本任务，就返回拒绝原因（空串表示可以删）。

    清单条目带了 job_uuid 的情况已在调用方按条目精准删除；走到这里说明清单里没有本任务的条目，
    只剩三种可能：老清单没打标、目录根本没清单、目录其实属于别的任务。
    """
    target_uuid = str(job.get("job_uuid") or "").strip()
    owner_meta = localfiles.read_json(resolved / localfiles.OWNER)
    owner_uuids = set()
    if owner_meta.get("app") == "kuaiying":
        for value in [owner_meta.get("job_uuid"), *(owner_meta.get("job_uuids") or [])]:
            value = str(value or "").strip()
            if value:
                owner_uuids.add(value)
    if owner_uuids and target_uuid not in owner_uuids:
        return "（目录属于其他下载任务，未删除）"
    if owner_uuids - {target_uuid}:
        return f"（目录同时属于其他 {len(owner_uuids - {target_uuid})} 个下载任务，未整目录删除）"
    if mfiles:
        # 清单里有文件却没有一条属于本任务：老清单没打标，或清单是别的任务写的。
        # 只有归属文件能证明目录自始至终只属于本任务，才允许按整目录删除。
        if not (target_uuid and owner_uuids == {target_uuid}):
            return "（清单无法证明文件属于本任务，未删除）"
    if target_uuid:
        try:
            with closing(core.db_connect()) as db:
                shared = db.execute("""SELECT 1 FROM transfer_jobs WHERE id<>? AND job_uuid<>?
                    AND local_path=? LIMIT 1""", (int(job.get("id") or 0), target_uuid,
                                                  str(job.get("local_path") or ""))).fetchone()
        except Exception:
            shared = None
        if shared:
            return "（目录被多个任务共用，未整目录删除）"
    return ""


def _delete_job_local(job: dict, sub: dict | None, cfg: dict) -> tuple[int, list[str]]:
    paths: set[Path] = set()
    allowed: set[Path] = {core.download_root_path(cfg)}
    if str(job.get("download_root") or "").strip():
        try:
            raw = core.validate_download_root(job["download_root"])
            path = Path(raw).expanduser()
            allowed.add((path if path.is_absolute() else core.HOME_DIR / path).resolve())
        except ValueError:
            pass
    if str(job.get("local_path") or "").strip():
        paths.add(Path(job["local_path"]))
        if sub:
            _, bases = _local_targets(sub, cfg)
            allowed.update(bases)
    elif sub and job.get("action") != "fetch":
        owned, bases = _local_targets(sub, cfg)
        paths.update(owned)
        allowed.update(bases)
    removed, skipped, failed = 0, [], []
    for path in sorted(paths):
        try:
            resolved = path.expanduser().resolve()
        except OSError:
            continue
        if not path.exists() and not localfiles.is_link(path):
            continue
        if not any(localfiles.safe_path(path, root) for root in allowed):
            skipped.append(str(resolved))
            continue
        try:
            if resolved.is_file():
                count = 1
                resolved.unlink()
                if resolved.exists():
                    failed.append(str(resolved))
                    continue
                removed += count
            else:
                # 整棵目录含链接时拒绝递归删除。
                if any(localfiles.is_link(p) for p in resolved.rglob("*")):
                    skipped.append(str(resolved))
                    continue
                target_uuid = str(job.get("job_uuid") or "").strip()
                manifest = localfiles.read_json(resolved / localfiles.MANIFEST)
                mfiles = [x for x in (manifest.get("files") or []) if isinstance(x, dict)]
                own_entries = [x for x in mfiles if target_uuid and x.get("job_uuid") == target_uuid]
                other_entries = [x for x in mfiles if x.get("job_uuid") and x.get("job_uuid") != target_uuid]
                if other_entries and not own_entries:
                    # 升级前的老清单没有 job_uuid，无法证明共享目录里哪些文件属于本任务；
                    # 这种情况下宁可拒绝删除，也不能把其他增量任务已落盘的剧集一起删掉。
                    skipped.append(str(resolved) + "（共享目录缺少本任务清单，未删除）")
                    continue
                if own_entries:
                    # 同一追剧主目录合并了多次增量下载：只精准删除本次任务写入的文件，保留早期集数。
                    # 清单里凡是带了 job_uuid 的条目都按条目删，绝不对带清单的目录做整目录删除，
                    # 否则清单里没登记的文件（用户自己放进去的、或老版本无标记任务下载的）会被一起删掉。
                    del_count = 0
                    for entry in own_entries:
                        target_file = resolved.joinpath(*str(entry.get("relative") or "").split("/"))
                        if localfiles.safe_path(target_file, resolved) and target_file.is_file():
                            target_file.unlink()
                            del_count += 1
                            parent_dir = target_file.parent
                            while parent_dir != resolved and localfiles.safe_path(parent_dir, resolved):
                                try:
                                    parent_dir.rmdir()
                                except OSError:
                                    break
                                parent_dir = parent_dir.parent
                    manifest["files"] = other_entries
                    core.atomic_json(resolved / localfiles.MANIFEST, manifest)
                    owner_meta = localfiles.read_json(resolved / localfiles.OWNER)
                    if owner_meta:
                        uuids = [u for u in (owner_meta.get("job_uuids") or []) if u != target_uuid]
                        owner_meta["job_uuids"] = uuids
                        if owner_meta.get("job_uuid") == target_uuid:
                            owner_meta["job_uuid"] = uuids[-1] if uuids else ""
                        core.atomic_json(resolved / localfiles.OWNER, owner_meta)
                    removed += del_count
                    # 目录里已经没有任何媒体或说明文件（只剩清单/归属两个元数据文件）才移除目录本身。
                    leftovers = [p for p in resolved.rglob("*") if p.is_file()
                                 and p.name not in (localfiles.OWNER, localfiles.MANIFEST)]
                    if not other_entries and not leftovers:
                        shutil.rmtree(resolved, ignore_errors=True)
                    continue
                blocker = _whole_dir_delete_blocker(job, resolved, mfiles)
                if blocker:
                    skipped.append(str(resolved) + blocker)
                    continue
                count = sum(1 for p in resolved.rglob("*") if p.is_file()
                            and p.name not in (localfiles.OWNER, localfiles.MANIFEST))
                shutil.rmtree(resolved)
                if resolved.exists():
                    failed.append(str(resolved))
                    continue
                removed += count
        except OSError:
            failed.append(str(resolved))
            continue
    notes = [] if removed else ["NAS 上没有找到这个任务的文件（可能已删除，或当时选的是转存到网盘）"]
    if skipped:
        notes.append("为安全起见没有删除这些文件夹：" + "、".join(skipped))
    if failed:
        notes.append("有文件没能删除（可能正在被播放或占用）：" + "、".join(failed))
    return removed, notes


def delete_job_files(job_id: int, scope: str = "all") -> dict:
    """删除一个任务（追剧任务则按整部剧）的云端和/或本地文件，并移除这条任务记录。"""
    if scope not in ("cloud", "local", "all"):
        raise ValueError("未知的删除范围")
    job = core.get_transfer_job(int(job_id))
    if not job:
        raise ValueError("任务不存在")
    if job.get("status") in JOB_RUNNING:
        raise ValueError("任务还在进行中，结束后才能删除")
    cfg = core.load_config()
    sub = _sub_of_job(job)
    if sub:
        with closing(core.db_connect()) as db:
            running = db.execute("""SELECT 1 FROM transfer_jobs WHERE subscription_id=?
                AND status IN ('queued','transferring','downloading','cleaning') LIMIT 1""", (sub["id"],)).fetchone()
        if running:
            raise ValueError("这部剧还有任务进行中，结束后才能删除文件")
    result = {"cloud": 0, "local": 0, "notes": []}
    if scope in ("cloud", "all"):
        if str(job.get("action") or "") == "fetch":
            # 从网盘下载的任务只读，不动网盘里的原始文件。
            result["notes"].append("这是从网盘下载的任务，网盘里的文件没有删除")
        else:
            result["cloud"], notes = _delete_job_cloud(job, sub, cfg)
            result["notes"] += notes
    if scope in ("local", "all"):
        result["local"], notes = _delete_job_local(job, sub, cfg)
        result["notes"] += notes
    db = core.db_connect()
    if sub and (result["cloud"] or result["local"]):
        if job.get("action") == "fetch":
            local_raw = str(job.get("local_path") or "").strip()
            if local_raw:
                target_local = Path(local_raw)
                for row in db.execute("SELECT id,path FROM subscription_files WHERE subscription_id=? AND location='local'",
                                      (sub["id"],)).fetchall():
                    row_path = Path(row["path"])
                    if row_path == target_local or target_local in row_path.parents:
                        db.execute("DELETE FROM subscription_files WHERE id=?", (row["id"],))
        else:
            for row in db.execute("SELECT id,path FROM subscription_files WHERE subscription_id=? AND location='local'",
                                  (sub["id"],)).fetchall():
                if not Path(row["path"]).exists():
                    db.execute("DELETE FROM subscription_files WHERE id=?", (row["id"],))
            if result["cloud"]:
                remote_folder = str(job.get("remote_folder") or "").strip().replace("\\", "/").rstrip("/")
                save_root = str(cfg.get("save_root") or "/快影自动追剧").rstrip("/")
                if remote_folder and any(remote_folder.startswith(b + "/") for b in (save_root, "/快影自动追剧/临时下载")):
                    for row in db.execute(
                        "SELECT id,path FROM subscription_files WHERE subscription_id=? AND location='cloud'",
                        (sub["id"],),
                    ).fetchall():
                        rpath = str(row["path"] or "").replace("\\", "/")
                        if rpath == remote_folder or rpath.startswith(remote_folder + "/"):
                            db.execute("DELETE FROM subscription_files WHERE id=?", (row["id"],))
                else:
                    db.execute("DELETE FROM subscription_files WHERE subscription_id=? AND location='cloud'", (sub["id"],))
        # 撤销本次任务对应链接的「已处理」标记（汇总任务则整部撤销），下次巡检发现缺集会重新补齐。
        if str(job.get("source_url") or "").strip():
            core.release_subscription_resource(int(sub["id"]), str(job["source_url"]))
        else:
            db.execute("UPDATE resources SET transferred_at=NULL WHERE subscription_id=?", (int(sub["id"]),))
    blocked = any(any(word in note for word in ("安全", "失败", "没能删除", "没有删除下载", "授权", "需要在光鸭", "没有删除下载目录"))
                  for note in result["notes"])
    if not blocked:
        db.execute("DELETE FROM transfer_jobs WHERE id=?", (int(job_id),))
    result["record_retained"] = blocked
    db.commit()
    if result["cloud"] or result["local"]:
        core.log_activity(f"删除「{job['title']}」的文件：云端 {result['cloud']} 个，本地 {result['local']} 个")
    elif blocked:
        core.log_activity(f"保留任务记录「{job['title']}」：文件未完全删除，可重试")
    else:
        core.log_activity(f"移除任务记录「{job['title']}」：没有找到可删除的文件")
    return result


def delete_subscription_job_group(job_id: int, scope: str = "all") -> dict:
    """合并追剧任务卡片删除：依次清理该追剧下全部已结束子任务对应的云端/本地文件与任务记录。"""
    job = core.get_transfer_job(int(job_id))
    if not job:
        raise ValueError("任务不存在")
    sub_id = int(job.get("subscription_id") or 0)
    if not sub_id:
        return delete_job_files(job_id, scope)
    with closing(core.db_connect()) as db:
        rows = db.execute("SELECT id,status FROM transfer_jobs WHERE subscription_id=? ORDER BY id ASC",
                          (sub_id,)).fetchall()
    if not rows:
        raise ValueError("任务不存在")
    if any(r["status"] in JOB_RUNNING for r in rows):
        raise ValueError("这部剧还有任务进行中，结束后才能删除文件")
    agg = {"cloud": 0, "local": 0, "notes": [], "record_retained": False}
    seen_notes: set[str] = set()
    for row in rows:
        res = delete_job_files(int(row["id"]), scope)
        agg["cloud"] += int(res.get("cloud") or 0)
        agg["local"] += int(res.get("local") or 0)
        if res.get("record_retained"):
            agg["record_retained"] = True
        for note in res.get("notes") or []:
            if note not in seen_notes:
                seen_notes.add(note)
                agg["notes"].append(note)
    return agg
