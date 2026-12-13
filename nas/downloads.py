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


def _destination(root: Path, title: str) -> Path:
    # Claim the name atomically even when an API is called outside the queue.
    while True:
        destination = fresh_destination(root, title)
        try:
            destination.mkdir(parents=True)
            break
        except FileExistsError:
            continue
    job = getattr(_context, "job", None)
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


def _filter_subscription_files(files: list[dict]) -> tuple[list[dict], dict | None]:
    """追剧增量下载过滤：剔除推广快捷方式、未勾选的 4K 子目录以及本地已落盘的旧集数。"""
    if not files:
        return files, None
    non_junk = [x for x in files if Path(x["relative"]).suffix.lower() not in {".url", ".lnk"}]
    if non_junk:
        files = non_junk
    job = getattr(_context, "job", None)
    sub_id = int(job.get("subscription_id") or 0) if job and job.get("action") == "download" else 0
    if not sub_id:
        return files, None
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
            wanted = qualities or list(load_config().get("qualities") or ["1080p"])
            # 合集分享里同时有 4K 与 1080P 子目录时，若用户没选 4K，只保留非 4K 文件。
            allowed_q = [
                x for x in files
                if not core.is_higher_unselected_quality(core.quality_of(x["relative"]), wanted)
            ]
            if any(Path(x["relative"]).suffix.lower() in core.maintenance.MEDIA_EXTS for x in allowed_q):
                files = allowed_q
            rows = db.execute(
                """SELECT season,episode,path FROM subscription_files
                   WHERE subscription_id=? AND location='local' AND episode>0""",
                (sub_id,),
            ).fetchall()
        finally:
            db.close()
    except Exception:
        return files, None
    owned_eps: set[tuple[int, int]] = set()
    existing_dir: Path | None = None
    for row in rows:
        p = Path(str(row["path"] or ""))
        try:
            if p.is_file() and p.stat().st_size > 0:
                owned_eps.add((int(row["season"] or 1), int(row["episode"])))
                if existing_dir is None and p.parent.is_dir():
                    existing_dir = p.parent
        except OSError:
            continue
    if not owned_eps:
        return files, None
    needed = []
    skipped_media = 0
    for item in files:
        name = Path(item["relative"]).name
        ext = Path(name).suffix.lower()
        ep = core.maintenance._episode(name)
        if ep and not core.maintenance._part(name):
            season = ep[0] if ep[2] else (core.maintenance._season_hint(item["relative"]) or ep[0])
            if (int(season), int(ep[1])) in owned_eps:
                if ext in core.maintenance.MEDIA_EXTS:
                    skipped_media += 1
                continue
        needed.append(item)
    has_media_left = any(Path(x["relative"]).suffix.lower() in core.maintenance.MEDIA_EXTS for x in needed)
    if not has_media_left and skipped_media > 0 and existing_dir and localfiles.verify_manifest(existing_dir):
        return [], {"path": str(existing_dir), "files": skipped_media, "bytes": 0}
    return (needed if has_media_left else files), None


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
    files, shortcut = _filter_subscription_files(files)
    if shortcut is not None:
        return shortcut
    destination = _destination(root, title)
    total = sum(x["size"] for x in files)
    done = 0
    threads = _download_threads()
    for item in files:
        job = getattr(_context, "job", None)
        if job and core.job_canceled(job["id"]):
            raise RuntimeError("任务已取消")
        target = destination.joinpath(*item["relative"].split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            raise RuntimeError("本地目标已存在，拒绝覆盖：" + item["relative"])
        part = target.with_name(target.name + ".part")
        if progress:
            progress(done, total, item["relative"])
        client.download_file(item["id"], str(part), threads=threads, known_size=item["size"],
            progress=(lambda written, base=done, name=item["relative"]: progress(base + written, total, name)) if progress else None)
        actual = part.stat().st_size
        if actual != item["size"]:
            raise RuntimeError(f"文件大小校验失败：{item['relative']}（{actual}/{item['size']}）")
        part.replace(target)
        done += actual
        if progress:
            progress(done, total, item["relative"])
    return localfiles.save_manifest(destination, files)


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
    files, shortcut = _filter_subscription_files(files)
    if shortcut is not None:
        return shortcut
    destination = _destination(root, title)
    total = sum(x["size"] for x in files)
    done = 0
    for item in files:
        job = getattr(_context, "job", None)
        if job and core.job_canceled(job["id"]):
            raise RuntimeError("任务已取消")
        target = destination.joinpath(*item["relative"].split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        part = target.with_name(target.name + ".part")
        if progress:
            progress(done, total, item["relative"])
        _baidu_write(client, item["url"], part, item["size"],
                     (lambda n, base=done, name=item["relative"]: progress(base + n, total, name)) if progress else None)
        actual = part.stat().st_size
        if actual != item["size"]:
            raise RuntimeError(f"文件大小校验失败：{item['relative']}（{actual}/{item['size']}）")
        part.replace(target)
        done += actual
        if progress:
            progress(done, total, item["relative"])
    return localfiles.save_manifest(destination, files)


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


def _download_guangya(remote_folder: str, root: Path, title: str, progress) -> dict:
    parent = ""
    for part in [x for x in remote_folder.split("/") if x]:
        parent = gy_share.find_folder(part, parent)
        if not parent:
            raise RuntimeError("光鸭转存目录不存在：" + remote_folder)
    if not parent:
        raise RuntimeError("拒绝操作光鸭根目录")
    destination = fresh_destination(root, title)
    staging = root / ("." + safe_filename(title) + "-" + uuid.uuid4().hex[:8])
    staging.mkdir(parents=True)
    job = getattr(_context, "job", None)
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
    if source.is_dir():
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
    destination = _destination(root, title or Path(name).stem)
    target = destination / name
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
    result = localfiles.save_manifest(destination, [{"id": fid, "relative": name, "size": size}])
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
    destination = _destination(root, title or Path(name).stem)
    target = destination / name
    part = target.with_name(target.name + ".part")
    if progress:
        progress(0, 0, name)
    _baidu_write(client, info["dlink"], part, int(info.get("size") or 0),
                 (lambda n: progress(n, int(info.get("size") or 0), name)) if progress else None)
    size = part.stat().st_size
    expected = int(info.get("size") or 0)
    if expected and size != expected:
        raise RuntimeError(f"文件大小校验失败：{name}（{size}/{expected}）")
    part.replace(target)
    if progress:
        progress(size, expected or size, name)
    result = localfiles.save_manifest(destination, [{"id": info.get("fs_id") or remote_path,
        "relative": name, "size": expected}])
    result["path"] = str(target)
    return result


def download_any(drive: str, remote_path: str, mode: str, root: Path, title: str,
                 progress=None) -> dict:
    """从已入库的网盘位置下载：mode=file 下单个文件，mode=folder 下整个目录。"""
    remote_path = str(remote_path or "").strip()
    if not remote_path:
        raise RuntimeError("缺少网盘文件路径")
    if drive == "quark":
        if mode == "folder":
            return _download_quark(remote_path, root.resolve(), title, progress)
        return _download_quark_one(remote_path, root.resolve(), title, progress)
    if drive == "baidu":
        if mode == "folder":
            return _download_baidu(remote_path, root.resolve(), title, progress)
        return _download_baidu_one(remote_path, root.resolve(), title, progress)
    if drive == "guangya":
        return _download_guangya(remote_path, root.resolve(), title, progress)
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
    return handlers[drive](remote_folder, root.resolve(), title, progress)


def cleanup_remote(drive: str, remote_folder: str) -> None:
    if drive == "quark":
        _cleanup_quark(remote_folder)
    elif drive == "baidu":
        _cleanup_baidu(remote_folder)
    elif drive == "guangya":
        raise RuntimeError("光鸭当前不支持自动清理普通转存文件")
    else:
        raise RuntimeError("未知网盘")
