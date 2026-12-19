#!/usr/bin/env python3
"""把已转存的网盘目录下载到 NAS，并在校验后清理本次临时目录。"""
from __future__ import annotations

import json
import os
import shutil
import threading
import time
import urllib.request
import uuid
from pathlib import Path

import gy_share
import core
import localfiles
from filelock import FileLock
from baidu_share import Baidu
from core import auth_env, load_auth, load_config, safe_filename
from drives.quark_cli import QuarkClient

Progress = None

# 全局下载槽：一次只下一个文件、按提交顺序排队（smartdl 口径）。
# 转存（云端秒传）不占用此槽，只有真正从网盘拉文件时才拿。
DOWNLOAD_LOCK = FileLock(lambda: core.DATA_DIR / "download.lock")
_context = threading.local()


def set_job(job: dict | None) -> None:
    _context.job = job


def _active_sub_id() -> int:
    job = getattr(_context, "job", None)
    if job and job.get("action") in ("download", "fetch"):
        return int(job.get("subscription_id") or 0)
    return 0


def _find_subscription_dir(root: Path, title: str, sub_id: int) -> Path | None:
    """追剧增量下载归口同一主目录，避免每更一集生成 (2)/(3)/(20) 碎片文件夹。"""
    if sub_id <= 0 or not root.is_dir():
        return None
    try:
        for path in sorted(root.iterdir(), key=lambda p: p.name):
            if not path.is_dir() or not localfiles.safe_path(path, root):
                continue
            owner = localfiles.read_json(path / localfiles.OWNER)
            if (owner.get("app") == "kuaiying" and owner.get("kind") == "download"
                    and int(owner.get("subscription_id") or 0) == sub_id):
                return path
        legacy = root / safe_filename(title)
        if legacy.is_dir() and localfiles.safe_path(legacy, root):
            owner = localfiles.read_json(legacy / localfiles.OWNER)
            if not owner:
                return legacy
    except OSError:
        return None
    return None


def _destination(root: Path, title: str) -> Path:
    root = core.assert_path_allowed(root)
    job = getattr(_context, "job", None)
    sub_id = _active_sub_id()
    destination = _find_subscription_dir(root, title, sub_id) if sub_id else None
    if destination is None:
        # Claim the name atomically even when an API is called outside the queue.
        while True:
            destination = fresh_destination(root, title)
            try:
                destination.mkdir(parents=True)
                break
            except FileExistsError:
                continue
    if not localfiles.safe_path(destination, root):
        raise PermissionError("下载目标目录越界或包含符号链接")
    if job:
        localfiles.mark(destination, job)
        core.update_transfer_job(job["id"], local_path=str(destination))
    return destination


def _download_threads() -> int:
    """每个文件的分片数，强制 4–6 段；用户设置只在区间内生效。"""
    try:
        job = getattr(_context, "job", None)
        cfg = json.loads(job.get("config_json") or "{}") if job else load_config()
        return max(4, min(6, int(cfg.get("download_threads") or 4)))
    except Exception:
        return 4


def clear_partials(root: Path) -> int:
    """调用方传入当前任务目录；不跟随符号链接或 junction。"""
    removed = 0
    try:
        for path in root.rglob("*.part"):
            try:
                if not localfiles.safe_path(path, root):
                    continue
                path.unlink()
                removed += 1
            except OSError:
                continue
    except OSError:
        return removed
    return removed


def fresh_destination(root: Path, title: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    base = safe_filename(title)
    candidate = root / base
    index = 2
    while candidate.exists():
        candidate = root / f"{base} ({index})"
        index += 1
    return candidate


def _all_quark(client: QuarkClient, folder_id: str) -> list[dict]:
    rows = []
    page = 1
    while True:
        response = client.list_files(folder_id, page=page, size=200)
        if (response.get("status", 200) != 200 or response.get("code", 0) != 0
                or not isinstance(response.get("data"), dict)):
            raise RuntimeError("读取夸克文件列表失败")
        data = response.get("data") or {}
        items = data.get("list") or []
        rows.extend(items)
        if len(items) < 200:
            return rows
        page += 1


def _quark_is_dir(item: dict) -> bool:
    """夸克接口不同版本用 file_type=0 / dir=True / dir=1 表示目录，统一兼容。"""
    return (item.get("file_type") in (0, "0")
            or item.get("dir") is True or item.get("dir") == 1)


def _quark_folder(client: QuarkClient, path: str) -> str:
    folder = "0"
    for part in [x for x in path.split("/") if x]:
        match = next((x for x in _all_quark(client, folder)
                      if _quark_is_dir(x) and x.get("file_name") == part), None)
        if not match:
            raise RuntimeError("夸克转存目录不存在：" + path)
        folder = match["fid"]
    if folder == "0":
        raise RuntimeError("拒绝操作夸克根目录")
    return folder


def _quark_collect(client: QuarkClient, folder_id: str, prefix: str = "") -> list[dict]:
    result = []
    for item, name in localfiles.allocate_names(_all_quark(client, folder_id), "file_name", "fid"):
        relative = f"{prefix}/{name}" if prefix else name
        if _quark_is_dir(item):
            result.extend(_quark_collect(client, item["fid"], relative))
        else:
            result.append({"id": item["fid"], "relative": relative, "size": int(item.get("size") or 0)})
    return result


def _filter_subscription_files(files: list[dict], root: Path | None = None,
                               title: str = "") -> tuple[list[dict], dict | None]:
    """追剧增量下载过滤：剔除推广快捷方式、未勾选的 4K 子目录以及本地已落盘的旧集数（含综艺上/下集）。"""
    if not files:
        return files, None
    non_junk = [x for x in files if Path(x["relative"]).suffix.lower() not in {".url", ".lnk"}]
    if non_junk:
        files = non_junk
    sub_id = _active_sub_id()
    if not sub_id:
        return files, None
    cfg = load_config()
    eff_root = root.resolve() if root else core.download_root_path(cfg)
    try:
        db = core.db_connect()
        try:
            sub = db.execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
            if not sub or core.is_movie_subscription(sub):
                return files, None
            sub_dict = dict(sub)
            try:
                qualities = json.loads(sub_dict.get("qualities_json") or "[]")
            except json.JSONDecodeError:
                qualities = []
            wanted = qualities or list(cfg.get("qualities") or ["1080p"])
            rows = db.execute(
                """SELECT season,episode,name,path FROM subscription_files
                   WHERE subscription_id=? AND location='local' AND episode>0""",
                (sub_id,),
            ).fetchall()
        finally:
            db.close()
    except Exception:
        return files, None
    owned_triples: list[list] = []
    seen_triples: set[tuple[int, int, str]] = set()
    existing_dir: Path | None = None
    for row in rows:
        p = Path(str(row["path"] or ""))
        try:
            if p.is_file() and p.stat().st_size > 0:
                triple = (int(row["season"] or 1), int(row["episode"]),
                          core.maintenance._part(str(row["name"] or p.name)))
                if triple not in seen_triples:
                    seen_triples.add(triple)
                    owned_triples.append([triple[0], triple[1], triple[2]])
                if existing_dir is None:
                    existing_dir = localfiles.find_manifest_root(p, eff_root) or (
                        p.parent if p.parent.is_dir() else None)
        except OSError:
            continue
    # 磁盘实时兜底扫描：防止前一个任务刚落盘还未完成入库，或用户手工拷入的旧集被重复下载。
    try:
        import library
        for disk_row in library._scan_local(sub_dict, cfg):
            ep_no = int(disk_row.get("episode") or 0)
            if ep_no <= 0 or int(disk_row.get("size") or 0) <= 0:
                continue
            triple = (int(disk_row.get("season") or 1), ep_no,
                      core.maintenance._part(str(disk_row.get("name") or "")))
            if triple not in seen_triples:
                seen_triples.add(triple)
                owned_triples.append([triple[0], triple[1], triple[2]])
            if existing_dir is None:
                dp = Path(str(disk_row.get("path") or ""))
                existing_dir = localfiles.find_manifest_root(dp, eff_root) or (
                    dp.parent if dp.parent.is_dir() else None)
    except Exception:
        pass
    needed, meta = core.filter_share_entries(files, {
        "owned": owned_triples,
        "qualities": wanted,
        "sub_season": core.subscription_season(sub_dict.get("title") or ""),
        "is_movie": False,
    })
    if meta.get("all_owned"):
        # 本次转存目录中的所有剧集在本地均已存在：绝不因为子目录无独立 manifest 而退回全量重下！
        dest = existing_dir or _find_subscription_dir(eff_root, title or sub_dict["title"], sub_id)
        if dest is None:
            dest = eff_root / safe_filename(title or sub_dict["title"])
            dest.mkdir(parents=True, exist_ok=True)
        return [], {"path": str(dest), "files": 0,
                    "skipped_files": int(meta.get("skipped_media") or 0),
                    "bytes": 0, "all_owned": True}
    return needed, None


def _prepare_target(destination: Path, item: dict, sub_id: int, strict_manual: bool = True) -> tuple[Path | None, dict | None]:
    """同剧复用单目录时：已有同大小文件直接跳过网络下载；已有海报等附件不重复覆盖；同路径不同体积视频自动分流命名。"""
    import hashlib
    rel_parts = [p for p in str(item["relative"]).replace("\\", "/").split("/") if p]
    if not rel_parts or any(p in (".", "..") for p in rel_parts):
        raise PermissionError("远端相对路径不合法")
    target = destination.joinpath(*rel_parts)
    target.parent.mkdir(parents=True, exist_ok=True)
    if not localfiles.safe_path(target, destination):
        raise PermissionError("下载目标文件路径包含符号链接或超出目录范围")
    if not target.exists():
        return target, item
    if not sub_id:
        if strict_manual:
            raise RuntimeError("本地目标已存在，拒绝覆盖：" + item["relative"])
        return target, item
    if target.is_file():
        expected = int(item.get("size") or 0)
        actual = target.stat().st_size
        if expected > 0 and actual == expected:
            return None, item
        ext = Path(target.name).suffix.lower()
        if ext not in core.maintenance.MEDIA_EXTS:
            return None, None
        digest = hashlib.sha256(str(item.get("id") or item["relative"]).encode()).hexdigest()[:8]
        parts = item["relative"].split("/")
        parts[-1] = f"{target.stem}~{digest}{ext}"
        renamed = dict(item, relative="/".join(parts))
        return destination.joinpath(*parts), renamed
    raise RuntimeError("本地目标路径为目录，拒绝覆盖：" + item["relative"])


def _download_quark(remote_folder: str, root: Path, title: str, progress) -> dict:
    cookie = (load_auth().get("quark") or {}).get("cookie")
    if not cookie:
        raise RuntimeError("请先授权夸克网盘")
    client = QuarkClient(cookie=cookie)
    folder = _quark_folder(client, remote_folder)
    files = []
    for attempt in range(12):
        files = _quark_collect(client, folder)
        if files:
            break
        if progress:
            progress(0, 0, "等待夸克文件在目录中可见")
        time.sleep(5)
    if not files:
        raise RuntimeError("转存目录里没有可下载文件")
    files, shortcut = _filter_subscription_files(files, root, title)
    if shortcut is not None:
        return shortcut
    sub_id = _active_sub_id()
    job = getattr(_context, "job", None)
    destination = _destination(root, title)
    total = sum(x["size"] for x in files)
    done = 0
    threads = _download_threads()
    manifest_files = []
    for item in files:
        job = getattr(_context, "job", None)
        if job and core.job_canceled(job["id"]):
            raise RuntimeError("任务已取消")
        target, recorded = _prepare_target(destination, item, sub_id, strict_manual=True)
        if target is None:
            if recorded is not None:
                done += int(recorded.get("size") or 0)
                manifest_files.append(recorded)
            continue
        part = target.with_name(target.name + ".part")
        if progress:
            progress(done, total, recorded["relative"])
        client.download_file(recorded["id"], str(part), threads=threads, known_size=recorded["size"],
            progress=(lambda written, base=done, name=recorded["relative"]: progress(base + written, total, name)) if progress else None)
        actual = part.stat().st_size
        if actual != recorded["size"]:
            raise RuntimeError(f"文件大小校验失败：{recorded['relative']}（{actual}/{recorded['size']}）")
        part.replace(target)
        done += actual
        manifest_files.append(recorded)
        if progress:
            progress(done, total, recorded["relative"])
    if not manifest_files:
        return {"path": str(destination), "files": 0, "skipped_files": len(files), "bytes": 0, "all_owned": True}
    return localfiles.save_manifest(destination, manifest_files,
                                    job_uuid=str(job.get("job_uuid") or "") if job else "",
                                    merge=bool(sub_id))


def _cleanup_quark(remote_folder: str) -> None:
    cookie = (load_auth().get("quark") or {}).get("cookie")
    client = QuarkClient(cookie=cookie)
    folder = _quark_folder(client, remote_folder)
    result = client.delete_files([folder])
    if result.get("status") != 200:
        raise RuntimeError("夸克清理失败：" + json.dumps(result, ensure_ascii=False)[:500])


def _baidu_collect(client: Baidu, remote_folder: str, prefix: str = "") -> list[dict]:
    result = []
    for item, name in localfiles.allocate_names(client.list_own(remote_folder, with_dlink=True),
                                               "server_filename", "fs_id"):
        relative = f"{prefix}/{name}" if prefix else name
        if int(item.get("isdir") or 0) == 1:
            result.extend(_baidu_collect(client, item["path"], relative))
        else:
            if not item.get("dlink"):
                raise RuntimeError("百度没有返回文件下载地址：" + name)
            result.append({"id": item.get("fs_id"), "relative": relative, "size": int(item.get("size") or 0),
                           "url": item["dlink"]})
    return result


def _baidu_cookie() -> str:
    cookie = (load_auth().get("baidu") or {}).get("cookie")
    if not cookie:
        raise RuntimeError("请先授权百度网盘")
    return cookie


def _download_baidu(remote_folder: str, root: Path, title: str, progress) -> dict:
    cookie = _baidu_cookie()
    client = Baidu(cookie)
    if remote_folder.strip("/") == "":
        raise RuntimeError("拒绝操作百度根目录")
    files = _baidu_collect(client, remote_folder)
    if not files:
        raise RuntimeError("转存目录里没有可下载文件")
    files, shortcut = _filter_subscription_files(files, root, title)
    if shortcut is not None:
        return shortcut
    sub_id = _active_sub_id()
    job = getattr(_context, "job", None)
    destination = _destination(root, title)
    total = sum(x["size"] for x in files)
    done = 0
    manifest_files = []
    for item in files:
        job = getattr(_context, "job", None)
        if job and core.job_canceled(job["id"]):
            raise RuntimeError("任务已取消")
        target, recorded = _prepare_target(destination, item, sub_id, strict_manual=False)
        if target is None:
            if recorded is not None:
                done += int(recorded.get("size") or 0)
                manifest_files.append(recorded)
            continue
        part = target.with_name(target.name + ".part")
        if progress:
            progress(done, total, recorded["relative"])
        _baidu_write(client, recorded["url"], part, recorded["size"],
                     (lambda n, base=done, name=recorded["relative"]: progress(base + n, total, name)) if progress else None)
        actual = part.stat().st_size
        if actual != recorded["size"]:
            raise RuntimeError(f"文件大小校验失败：{recorded['relative']}（{actual}/{recorded['size']}）")
        part.replace(target)
        done += actual
        manifest_files.append(recorded)
        if progress:
            progress(done, total, recorded["relative"])
    if not manifest_files:
        return {"path": str(destination), "files": 0, "skipped_files": len(files), "bytes": 0, "all_owned": True}
    return localfiles.save_manifest(destination, manifest_files,
                                    job_uuid=str(job.get("job_uuid") or "") if job else "",
                                    merge=bool(sub_id))


def _baidu_parallel_write(client, url: str, part: Path, expected: int, progress=None) -> bool:
    """百度大文件多分片 Range 并发下载；不支持 206 时返回 False 退回单连接。"""
    from concurrent.futures import ThreadPoolExecutor
    segments = _download_threads()
    ranges = QuarkClient.split_ranges(expected, segments)
    if len(ranges) <= 1:
        return False
    base_headers = {"User-Agent": "netdisk;P2SP;2.2.91.136", "Referer": "https://pan.baidu.com/"}
    abort = threading.Event()
    progress_lock = threading.Lock()
    written = [0]

    def bump(n: int) -> None:
        with progress_lock:
            written[0] += n
            if progress:
                progress(written[0])

    def fetch(seg: tuple) -> None:
        start, end = seg
        pos = start
        for attempt in range(3):
            if abort.is_set():
                raise RuntimeError("任务已取消")
            req = urllib.request.Request(url, headers={**base_headers, "Range": f"bytes={pos}-{end}"})
            try:
                with client.opener.open(req, timeout=45) as resp:
                    status = getattr(resp, "status", None) or getattr(resp, "code", None)
                    if status != 206:
                        abort.set()
                        raise ValueError("range_unsupported")
                    with part.open("r+b") as fh:
                        fh.seek(pos)
                        while pos <= end:
                            if abort.is_set():
                                raise RuntimeError("任务已取消")
                            chunk = resp.read(min(1024 * 1024, end - pos + 1))
                            if not chunk:
                                break
                            fh.write(chunk)
                            pos += len(chunk)
                            bump(len(chunk))
                if pos <= end:
                    raise RuntimeError(f"百度分段提前结束：{pos}/{end}")
                return
            except ValueError as exc:
                if str(exc) == "range_unsupported":
                    raise
                if attempt == 2:
                    abort.set()
                    raise
            except Exception as exc:
                job = getattr(_context, "job", None)
                if abort.is_set() or "任务已取消" in str(exc) or (job and core.job_canceled(job["id"])):
                    abort.set()
                    raise RuntimeError("任务已取消") from exc
                if attempt == 2:
                    abort.set()
                    raise
                time.sleep(attempt + 1)

    try:
        with part.open("wb") as fh:
            fh.truncate(expected)
        with ThreadPoolExecutor(max_workers=len(ranges)) as pool:
            futures = [pool.submit(fetch, r) for r in ranges]
            errors = []
            for f in futures:
                try:
                    f.result()
                except Exception as exc:
                    errors.append(exc)
        # 一个分片发现不支持 206 时，其它分片可能被 abort 成“任务已取消”；
        # 必须优先识别 range_unsupported 并回退单连接，不能被取消异常掩盖。
        if any(isinstance(exc, ValueError) and str(exc) == "range_unsupported" for exc in errors):
            try:
                part.unlink(missing_ok=True)
            except OSError:
                pass
            return False
        if errors:
            raise errors[0]
        return True
    except ValueError as exc:
        if str(exc) == "range_unsupported":
            try:
                part.unlink(missing_ok=True)
            except OSError:
                pass
            return False
        raise


def _baidu_write(client, url, part: Path, expected: int, progress=None):
    if expected >= (16 << 20):
        if _baidu_parallel_write(client, url, part, expected, progress):
            return
    request = urllib.request.Request(url, headers={
        "User-Agent": "netdisk;P2SP;2.2.91.136", "Referer": "https://pan.baidu.com/"})
    for attempt in range(3):
        written = 0
        try:
            with client.opener.open(request, timeout=45) as response, part.open("wb") as output:
                while True:
                    job = getattr(_context, "job", None)
                    if job and core.job_canceled(job["id"]):
                        raise RuntimeError("任务已取消")
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    output.write(chunk)
                    written += len(chunk)
                    if progress:
                        progress(written)
            if written != expected:
                raise RuntimeError(f"文件大小校验失败：{part.name}（{written}/{expected}）")
            return
        except Exception:
            job = getattr(_context, "job", None)
            if attempt == 2 or (job and core.job_canceled(job["id"])):
                raise
            time.sleep(attempt + 1)


def _cleanup_baidu(remote_folder: str) -> None:
    if remote_folder.strip("/") == "":
        raise RuntimeError("拒绝清理百度根目录")
    client = Baidu(_baidu_cookie())
    result = client.req("/api/filemanager", {"opera": "delete", "channel": "chunlei", "web": 1,
        "app_id": 250528, "bdstoken": client.token(), "clienttype": 0},
        {"filelist": json.dumps([remote_folder], ensure_ascii=False)})
    if result.get("errno") != 0:
        raise RuntimeError("百度清理失败：" + str(result))


def _guangya_collect(folder_id: str, prefix: str = "", depth: int = 0) -> list[dict]:
    if depth > 5:
        return []
    result = []
    entries = list(gy_share.list_folder(folder_id))
    for item, name in localfiles.allocate_names(entries, "name", "id"):
        relative = f"{prefix}/{name}" if prefix else name
        if item.get("type") == "directory":
            result.extend(_guangya_collect(str(item["id"]), relative, depth + 1))
        elif item.get("type") == "file" and item.get("id"):
            result.append({"id": str(item["id"]), "relative": relative, "size": int(item.get("size") or 0)})
    return result


def _download_guangya(remote_folder: str, root: Path, title: str, progress) -> dict:
    parent = ""
    for part in [x for x in remote_folder.split("/") if x]:
        parent = gy_share.find_folder(part, parent)
        if not parent:
            raise RuntimeError("光鸭转存目录不存在：" + remote_folder)
    if not parent:
        raise RuntimeError("拒绝操作光鸭根目录")
    sub_id = _active_sub_id()
    job = getattr(_context, "job", None)
    if sub_id:
        try:
            remote_files = _guangya_collect(parent)
        except Exception:
            remote_files = []
        if remote_files:
            needed, shortcut = _filter_subscription_files(remote_files, root, title)
            if shortcut is not None:
                return shortcut
            if len(needed) < len(remote_files):
                destination = _destination(root, title)
                staging = root / ("." + safe_filename(title) + "-" + uuid.uuid4().hex[:8])
                staging.mkdir(parents=True)
                if job:
                    localfiles.mark(staging, job, "staging")
                ops = [{"id": f"dl-{i}", "type": "download", "remote_id": x["id"],
                        "local_dir": str(staging)} for i, x in enumerate(needed)]
                _, items = gy_share.run_ops(ops, scene="download", wait=7200)
                if not any(x.get("state") == "SUCCEEDED" for x in items):
                    raise RuntimeError("光鸭增量下载未完成，本地临时目录已保留供排查：" + str(staging))
                moved_manifest = []
                for item in needed:
                    fname = Path(item["relative"]).name
                    cand = next((p for p in staging.rglob("*") if p.is_file() and p.name == fname), None)
                    if not cand:
                        continue
                    target, recorded = _prepare_target(destination, {"id": item["id"], "relative": fname,
                                                                     "size": cand.stat().st_size},
                                                       sub_id, strict_manual=False)
                    if target is not None and recorded is not None:
                        shutil.move(str(cand), str(target))
                        moved_manifest.append(recorded)
                    elif recorded is not None:
                        moved_manifest.append(recorded)
                shutil.rmtree(staging, ignore_errors=True)
                if not moved_manifest:
                    return {"path": str(destination), "files": 0, "skipped_files": len(needed), "bytes": 0, "all_owned": True}
                return localfiles.save_manifest(destination, moved_manifest,
                                                job_uuid=str(job.get("job_uuid") or "") if job else "",
                                                merge=True)
    destination = (_find_subscription_dir(root, title, sub_id) if sub_id else None) or fresh_destination(root, title)
    staging = root / ("." + safe_filename(title) + "-" + uuid.uuid4().hex[:8])
    staging.mkdir(parents=True)
    if job:
        localfiles.mark(staging, job, "staging")
        core.update_transfer_job(job["id"], local_path=str(staging))
    if progress:
        progress(0, 0, "光鸭客户端正在下载")
    _, items = gy_share.run_ops([{"id": "download", "type": "download", "remote_id": parent,
                                  "local_dir": str(staging)}], scene="download", wait=7200)
    success = [x for x in items if x.get("state") == "SUCCEEDED"]
    files = [x for x in staging.rglob("*") if x.is_file() and not x.name.endswith(".part")
             and x.name not in (localfiles.OWNER, localfiles.MANIFEST)]
    if not success or not files:
        raise RuntimeError("光鸭下载未完成，本地临时目录已保留供排查：" + str(staging))
    entries = [x for x in staging.iterdir() if x.name != localfiles.OWNER]
    source = entries[0] if len(entries) == 1 else staging
    if destination.exists():
        # 复用已有追剧主目录：逐个合并新文件，不覆盖已有完整剧集。
        src_root = source if source.is_dir() else staging
        for f in src_root.rglob("*"):
            if not f.is_file() or f.name in (localfiles.OWNER, localfiles.MANIFEST) or f.name.endswith(".part"):
                continue
            rel = str(f.relative_to(src_root)).replace("\\", "/")
            dst = destination.joinpath(*rel.split("/"))
            if dst.exists():
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(f), str(dst))
    elif source.is_dir():
        shutil.move(str(source), str(destination))
    else:
        destination.mkdir()
        shutil.move(str(source), str(destination / source.name))
    shutil.rmtree(staging, ignore_errors=True)
    files = [x for x in destination.rglob("*") if x.is_file()
             and x.name not in (localfiles.OWNER, localfiles.MANIFEST)]
    size = sum(x.stat().st_size for x in files)
    count = len(files)
    if job:
        localfiles.mark(destination, job)
        core.update_transfer_job(job["id"], local_path=str(destination))
    if progress:
        progress(size, size, "下载完成")
    return {"path": str(destination), "files": count, "bytes": size}


def _quark_locate(client: QuarkClient, remote_path: str) -> tuple[str, str]:
    """按完整路径在夸克里找目录或单个文件，返回 ("dir" | "file", fid)。"""
    parts = [x for x in str(remote_path or "").replace("\\", "/").split("/") if x]
    if not parts:
        raise RuntimeError("拒绝操作夸克根目录")
    folder = "0"
    for index, part in enumerate(parts):
        entries = _all_quark(client, folder)
        dirs = [x for x in entries if _quark_is_dir(x) and x.get("file_name") == part]
        files = [x for x in entries if not _quark_is_dir(x) and x.get("file_name") == part]
        last = index == len(parts) - 1
        if dirs:
            if last:
                return "dir", dirs[0]["fid"]
            folder = dirs[0]["fid"]
            continue
        if files and last:
            return "file", files[0]["fid"]
        raise RuntimeError("夸克网盘里找不到：" + remote_path)
    raise RuntimeError("夸克网盘里找不到：" + remote_path)


def _download_quark_one(remote_path: str, root: Path, title: str, progress) -> dict:
    cookie = (load_auth().get("quark") or {}).get("cookie")
    if not cookie:
        raise RuntimeError("请先授权夸克网盘")
    client = QuarkClient(cookie=cookie)
    kind, fid = _quark_locate(client, remote_path)
    if kind == "dir":
        return _download_quark(remote_path, root, title, progress)
    name = safe_filename(Path(str(remote_path).replace("\\", "/")).name or "未命名")
    sub_id = _active_sub_id()
    job = getattr(_context, "job", None)
    destination = _destination(root, title or Path(name).stem)
    target = destination / name
    if sub_id and target.is_file() and target.stat().st_size > 0:
        size = target.stat().st_size
        result = localfiles.save_manifest(destination, [{"id": fid, "relative": name, "size": size}],
                                          job_uuid=str(job.get("job_uuid") or "") if job else "",
                                          merge=True)
        result["path"] = str(target)
        return result
    part = target.with_name(target.name + ".part")
    expected = {"total": 0}

    def _total(size) -> None:
        expected["total"] = int(size or 0)
        if progress:
            progress(0, expected["total"], name)

    if progress:
        progress(0, 0, name)
    client.download_file(fid, str(part), threads=_download_threads(), total_cb=_total,
        progress=(lambda written, _name=name: progress(written, expected["total"], _name)) if progress else None)
    got = part.stat().st_size
    if expected["total"] and got != expected["total"]:
        raise RuntimeError(f"文件大小校验失败：{name}（{got}/{expected['total']}）")
    part.replace(target)
    size = target.stat().st_size
    if progress:
        progress(size, size, name)
    result = localfiles.save_manifest(destination, [{"id": fid, "relative": name, "size": size}],
                                      job_uuid=str(job.get("job_uuid") or "") if job else "",
                                      merge=bool(sub_id))
    result["path"] = str(target)
    return result


def _baidu_locate(client: Baidu, remote_path: str) -> tuple[str, dict]:
    """按完整路径在百度网盘里找目录或文件，文件返回带 dlink 的条目。"""
    parts = [x for x in str(remote_path or "").replace("\\", "/").split("/") if x]
    if not parts:
        raise RuntimeError("拒绝操作百度根目录")
    parent = "/" + "/".join(parts[:-1]) if len(parts) > 1 else "/"
    name = parts[-1]
    for item in client.list_own(parent, with_dlink=True):
        if item.get("server_filename") != name:
            continue
        if int(item.get("isdir") or 0) == 1:
            return "dir", item
        if not item.get("dlink"):
            raise RuntimeError("百度没有返回文件下载地址：" + name)
        return "file", item
    raise RuntimeError("百度网盘里找不到：" + remote_path)


def _download_baidu_one(remote_path: str, root: Path, title: str, progress) -> dict:
    client = Baidu(_baidu_cookie())
    kind, info = _baidu_locate(client, remote_path)
    if kind == "dir":
        return _download_baidu(remote_path, root, title, progress)
    name = safe_filename(info.get("server_filename") or "未命名")
    expected = int(info.get("size") or 0)
    sub_id = _active_sub_id()
    job = getattr(_context, "job", None)
    destination = _destination(root, title or Path(name).stem)
    target = destination / name
    if sub_id and target.is_file() and target.stat().st_size > 0 and (not expected or target.stat().st_size == expected):
        size = target.stat().st_size
        result = localfiles.save_manifest(destination, [{"id": info.get("fs_id") or remote_path,
            "relative": name, "size": size}],
            job_uuid=str(job.get("job_uuid") or "") if job else "", merge=True)
        result["path"] = str(target)
        return result
    part = target.with_name(target.name + ".part")
    if progress:
        progress(0, 0, name)
    _baidu_write(client, info["dlink"], part, expected,
                 (lambda n: progress(n, expected, name)) if progress else None)
    size = part.stat().st_size
    if expected and size != expected:
        raise RuntimeError(f"文件大小校验失败：{name}（{size}/{expected}）")
    part.replace(target)
    if progress:
        progress(size, expected or size, name)
    result = localfiles.save_manifest(destination, [{"id": info.get("fs_id") or remote_path,
        "relative": name, "size": expected}],
        job_uuid=str(job.get("job_uuid") or "") if job else "", merge=bool(sub_id))
    result["path"] = str(target)
    return result


def download_any(drive: str, remote_path: str, mode: str, root: Path, title: str,
                 progress=None) -> dict:
    """从已入库的网盘位置下载：mode=file 下单个文件，mode=folder 下整个目录。"""
    remote_path = str(remote_path or "").strip()
    if not remote_path:
        raise RuntimeError("缺少网盘文件路径")
    checked_root = core.assert_path_allowed(root)
    if drive == "quark":
        if mode == "folder":
            return _download_quark(remote_path, checked_root, title, progress)
        return _download_quark_one(remote_path, checked_root, title, progress)
    if drive == "baidu":
        if mode == "folder":
            return _download_baidu(remote_path, checked_root, title, progress)
        return _download_baidu_one(remote_path, checked_root, title, progress)
    if drive == "guangya":
        return _download_guangya(remote_path, checked_root, title, progress)
    raise RuntimeError("未知下载网盘")


def inspect_remote(drive: str, remote_folder: str) -> dict:
    """转存完成后读真实目录：总大小、文件数、认得出的集数。"""
    try:
        if drive == "quark":
            client = QuarkClient()
            folder = _quark_folder(client, remote_folder)
            files = _quark_collect(client, folder)
        elif drive == "baidu":
            files = _baidu_collect(Baidu(_baidu_cookie()), remote_folder)
        else:
            return {}
        episodes = set()
        for item in files:
            parsed = core.maintenance._episode(Path(item["relative"]).name)
            if parsed:
                episodes.add((int(parsed[0]), int(parsed[1])))
        return {"files": len(files), "bytes": sum(int(x.get("size") or 0) for x in files),
                "episodes": len(episodes)}
    except Exception:
        return {}


def download_remote(drive: str, remote_folder: str, root: Path, title: str, progress=None) -> dict:
    handlers = {"quark": _download_quark, "baidu": _download_baidu, "guangya": _download_guangya}
    if drive not in handlers:
        raise RuntimeError("未知下载网盘")
    checked_root = core.assert_path_allowed(root)
    return handlers[drive](remote_folder, checked_root, title, progress)


def cleanup_remote(drive: str, remote_folder: str) -> None:
    if drive == "quark":
        _cleanup_quark(remote_folder)
    elif drive == "baidu":
        _cleanup_baidu(remote_folder)
    elif drive == "guangya":
        raise RuntimeError("光鸭当前不支持自动清理普通转存文件")
    else:
        raise RuntimeError("未知网盘")
