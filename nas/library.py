#!/usr/bin/env python3
"""追剧已入库文件：扫网盘与本地、按集去重、生成可读列表。

只处理「快影自动追剧」自己创建的目录，不碰用户其它网盘/本地文件。
"""
from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path

import core
import maintenance
from drives.quark_cli import QuarkClient

JUNK_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".ico", ".svg",
             ".txt", ".nfo", ".url", ".html", ".htm", ".xml", ".json", ".md",
             ".srt", ".ass", ".ssa", ".sub", ".idx", ".cue", ".db", ".lnk",
             ".doc", ".docx", ".pdf", ".zip", ".rar", ".7z"}


def _client() -> QuarkClient | None:
    cookie = (core.load_auth().get("quark") or {}).get("cookie")
    return QuarkClient(cookie=cookie) if cookie else None


def _children(client: QuarkClient, folder_id: str) -> list[dict]:
    rows, page = [], 1
    while True:
        data = client.list_files(folder_id, page=page, size=200).get("data") or {}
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
    found, all_dirs, junk, ok, unknown = [], [], [], False, []
    for quality in qualities:
        folder_name = f"{sub['title']} {quality}".strip()
        path = f"/{root}/{folder_name}"
        fid = _find_folder(client, path)
        if not fid:
            continue
        ok = True
        files, dirs = [], []
        _walk(client, fid, f"/{root}/{folder_name}", 1, files, dirs)
        all_dirs.extend(dirs)
        for item in files:
            ext = Path(item["name"]).suffix.lower()
            if ext not in maintenance.MEDIA_EXTS:
                if ext in JUNK_EXTS:
                    junk.append(item)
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


def _dedupe(files: list[dict]) -> tuple[list[dict], list[dict]]:
    """同季同集保留一个；优先 2160p，再比体积。电影（集号为 0）不动。

    综艺的一期上下两段算不同文件，不能互相判重删掉。
    """
    groups: dict[tuple[int, int, str], list[dict]] = {}
    keep, removed = [], []
    for item in files:
        if int(item.get("episode") or 0) <= 0:
            keep.append(item)
            continue
        key = (int(item["season"]), int(item["episode"]), maintenance._part(item["name"]))
        groups.setdefault(key, []).append(item)
    for items in groups.values():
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
    found, all_dirs, junk, ok, unknown = [], [], [], False, []
    for quality in qualities:
        # 和转存脚本保持同一套目录名：非法字符替换成空格。
        folder_name = re.sub(r'[\\/:*?"<>|]+', " ", f"{sub['title']} {quality}").strip()
        path = f"/{root}/{folder_name}"
        try:
            entries = client.list_own(path)
        except Exception:
            continue
        if not entries:
            continue
        ok = True
        files, dirs = [], []
        _walk_baidu(client, path, f"/{root}/{folder_name}", 1, files, dirs, entries)
        all_dirs.extend(dirs)
        for item in files:
            ext = Path(item["name"]).suffix.lower()
            if ext not in maintenance.MEDIA_EXTS:
                if ext in JUNK_EXTS:
                    junk.append(item)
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


def _scan_local(sub: dict, cfg: dict) -> list[dict]:
    roots = []
    for job in core.db_connect().execute(
            """SELECT local_path FROM transfer_jobs WHERE title=? AND action='download'
               AND status='completed' AND local_path<>''""", (sub["title"],)).fetchall():
        path = Path(job["local_path"])
        if path.is_dir():
            roots.append(path)
    try:
        base = core.download_root_path(cfg)
        if base.is_dir():
            for path in base.iterdir():
                # 只认本剧自己的下载目录（“剧名 清晰度”），不把《剧名 第二季》等其它剧算进来。
                if path.is_dir() and (path.name == sub["title"] or path.name.startswith(sub["title"] + " ")):
                    roots.append(path)
    except Exception:
        pass
    rows = []
    seen = set()
    for root in roots:
        root = root.resolve()
        if root in seen:
            continue
        seen.add(root)
        for current, names, filenames in os.walk(root):
            for name in filenames:
                path = Path(current, name)
                if path.suffix.lower() not in maintenance.MEDIA_EXTS:
                    continue
                episode = maintenance._episode(name)
                if not episode:
                    continue
                season, number, explicit = episode
                if not explicit:
                    season = maintenance._season_hint(str(path.relative_to(root))) or season
                try:
                    size = path.stat().st_size
                except OSError:
                    continue
                rows.append({"name": name, "path": str(path), "season": season,
                             "episode": number, "size": size, "location": "local",
                             "drive": "nas", "quality": "", "fid": ""})
    return rows


def _store(sub_id: int, cloud: list[dict], local: list[dict], cloud_ok: bool) -> None:
    db = core.db_connect()
    seen = set()
    for item in cloud + local:
        path = item["path"]
        seen.add((item["location"], path))
        db.execute("""INSERT INTO subscription_files(subscription_id,location,drive,path,name,
          season,episode,quality,size_bytes,seen_at) VALUES (?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)
          ON CONFLICT(subscription_id,location,path) DO UPDATE SET name=excluded.name,
          season=excluded.season,episode=excluded.episode,quality=excluded.quality,
          size_bytes=excluded.size_bytes,seen_at=CURRENT_TIMESTAMP""",
          (sub_id, item["location"], item.get("drive") or "", path, item["name"],
           int(item.get("season") or 1), int(item.get("episode") or 0),
           item.get("quality") or "", int(item.get("size") or 0)))
    for row in db.execute("""SELECT id,location,path FROM subscription_files
          WHERE subscription_id=? AND (location='local' OR location='cloud')""", (sub_id,)).fetchall():
        if (row["location"], row["path"]) not in seen and (row["location"] == "local" or cloud_ok):
            db.execute("DELETE FROM subscription_files WHERE id=?", (row["id"],))
    db.commit()


def _ensure_auto_job(sub: dict, cfg: dict, episodes: int) -> None:
    """历史自动转存在任务页留一条汇总记录，新转存仍会逐条记录。"""
    if not episodes:
        return
    db = core.db_connect()
    marker = f"网盘端已入库 {episodes} 集"
    exists = db.execute("""SELECT id FROM transfer_jobs WHERE title=? AND action='transfer'
      LIMIT 1""", (sub["title"],)).fetchone()
    if exists:
        return
    qualities = []
    try:
        qualities = json.loads(sub.get("qualities_json") or "[]")
    except json.JSONDecodeError:
        pass
    quality = (qualities or list(cfg.get("qualities") or []))[0]
    folder = f"{str(cfg.get('save_root') or '/快影自动追剧').rstrip('/')}/{sub['title']} {quality}".strip()
    candidate = {"pan_type": sub.get("target_drive") or "quark", "share_url": "",
                 "passcode": "", "quality": quality, "raw_title": sub["title"]}
    job_id = core.create_transfer_job(candidate, sub["title"], "transfer",
                                      sub.get("target_drive") or "quark", False,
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
    if drive == "baidu":
        client = _baidu_client()
        if client:
            cloud, dirs, cloud_ok, junk, unknown = _scan_cloud_baidu(sub, cfg, client)
        else:
            cloud, dirs, cloud_ok, junk, unknown = [], [], False, [], []
    else:
        client = _client() if drive == "quark" else None
        cloud, dirs, cloud_ok, junk, unknown = _scan_cloud(sub, cfg, client) if client else ([], [], False, [], [])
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
                item["episode"] = number
                cloud.append(item)
        unknown = [x for x in unknown if not int(x.get("episode") or 0)]
    duplicates = []
    if cloud:
        cloud, duplicates = _dedupe(cloud)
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
    local = _scan_local(sub, cfg)
    _store(sub_id, cloud, local, cloud_ok)
    db = core.db_connect()
    cloud_count = db.execute("""SELECT COUNT(DISTINCT season||'-'||episode) c FROM subscription_files
      WHERE subscription_id=? AND location='cloud' AND episode>0""", (sub_id,)).fetchone()["c"]
    local_count = db.execute("""SELECT COUNT(DISTINCT season||'-'||episode) c FROM subscription_files
      WHERE subscription_id=? AND location='local' AND episode>0""", (sub_id,)).fetchone()["c"]
    try:
        _ensure_auto_job(sub, cfg, cloud_count)
        _reconcile_auto_job(sub, cloud_count)
    except Exception:
        pass
    # 综艺按「期」计，电视剧按「集」计：整剧文件名里出现「第X期」就用期做单位。
    unit = "期" if any("期" in str(x.get("name") or "") for x in (cloud + local)) else "集"
    return {"cloud": cloud_count, "local": local_count, "duplicates": len(duplicates),
            "removed": removed, "cloud_ok": cloud_ok, "unit": unit,
            "unrecognized": len(unknown),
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

    def add_folder(path: str) -> None:
        """按目录路径定位；找不到（已被删）就跳过。"""
        try:
            if drive == "baidu":
                targets.setdefault(path, 0)
            else:
                fid = _find_folder(client, path)
                if fid:
                    targets.setdefault(fid, 0)
        except Exception:
            pass

    if sub:
        # 追剧产生的文件按整部剧处理：各清晰度目录一起删（目录名和转存时保持一致）。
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
            if folder_name:
                add_folder(f"{root}/{folder_name}")
    if folder:
        add_folder(folder)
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
        except Exception:
            continue
    notes = [] if removed else [f"{name}网盘里没有找到这个任务的文件（可能已删除，或当时选的是下载到 NAS）"]
    return removed, notes


def _delete_job_local(job: dict, sub: dict | None, cfg: dict) -> tuple[int, list[str]]:
    paths: set[Path] = set()
    allowed: set[Path] = {core.download_root_path(cfg)}
    if str(job.get("download_root") or "").strip():
        allowed.add(Path(job["download_root"]).expanduser().resolve())
    if str(job.get("local_path") or "").strip():
        paths.add(Path(job["local_path"]))
    if sub:
        for row in core.db_connect().execute("""SELECT local_path,download_root FROM transfer_jobs
          WHERE subscription_id=? AND action='download'""", (int(sub["id"]),)).fetchall():
            if str(row["local_path"] or "").strip():
                paths.add(Path(row["local_path"]))
            if str(row["download_root"] or "").strip():
                allowed.add(Path(row["download_root"]).expanduser().resolve())
        try:
            for path in core.download_root_path(cfg).iterdir():
                # 和入库扫描用同一规则：只认本剧自己的下载目录（“剧名 清晰度”）。
                if path.is_dir() and (path.name == sub["title"] or path.name.startswith(sub["title"] + " ")):
                    paths.add(path)
        except OSError:
            pass
    removed, skipped, failed = 0, [], []
    for path in sorted(paths):
        try:
            resolved = path.expanduser().resolve()
        except OSError:
            continue
        if not resolved.is_dir():
            continue
        if not any(resolved != root and resolved.is_relative_to(root) for root in allowed):
            skipped.append(str(resolved))
            continue
        count = sum(len(names) for _, _, names in os.walk(resolved))
        shutil.rmtree(resolved, ignore_errors=True)
        if resolved.exists():
            failed.append(str(resolved))
            continue
        removed += count
    notes = [] if removed else ["NAS 上没有找到这个任务的文件（可能已删除，或当时选的是转存到网盘）"]
    if skipped:
        notes.append("为安全起见没有删除下载目录以外的文件夹：" + "、".join(skipped))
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
        locations = [loc for loc, key in (("cloud", "cloud"), ("local", "local")) if result[key]]
        db.execute(f"""DELETE FROM subscription_files WHERE subscription_id=? AND location IN
          ({','.join('?' * len(locations))})""", (int(sub["id"]), *locations))
        # 撤销「已处理」标记：还在追剧的剧，下次巡检发现缺集会重新转存或下载。
        db.execute("UPDATE resources SET transferred_at=NULL WHERE subscription_id=?", (int(sub["id"]),))
    db.execute("DELETE FROM transfer_jobs WHERE id=?", (int(job_id),))
    db.commit()
    if result["cloud"] or result["local"]:
        core.log_activity(f"删除「{job['title']}」的文件：云端 {result['cloud']} 个，本地 {result['local']} 个")
    else:
        core.log_activity(f"移除任务记录「{job['title']}」：没有找到可删除的文件")
    return result
