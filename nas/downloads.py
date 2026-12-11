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
from baidu_share import Baidu, cookie_str
from core import auth_env, load_auth, load_config, safe_filename
from drives.quark_cli import QuarkClient

Progress = None

# 全局下载槽：一次只下一个文件、按提交顺序排队（smartdl 口径）。
# 转存（云端秒传）不占用此槽，只有真正从网盘拉文件时才拿。
DOWNLOAD_LOCK = threading.Lock()


def _download_threads() -> int:
    """每个文件的分片数，强制 4–6 段；用户设置只在区间内生效。"""
    try:
        return max(4, min(6, int(load_config().get("download_threads") or 4)))
    except Exception:
        return 4


def clear_partials(root: Path) -> int:
    """取消任务后清掉没下完的 .part 分片；全局同时只跑一个下载，不会误删别的任务。"""
    removed = 0
    try:
        for path in root.rglob("*.part"):
            try:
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
        data = client.list_files(folder_id, page=page, size=200).get("data") or {}
        items = data.get("list") or []
        rows.extend(items)
        if len(items) < 200:
            return rows
        page += 1


def _quark_folder(client: QuarkClient, path: str) -> str:
    folder = "0"
    for part in [x for x in path.split("/") if x]:
        match = next((x for x in _all_quark(client, folder)
                      if x.get("file_type") == 0 and x.get("file_name") == part), None)
        if not match:
            raise RuntimeError("夸克转存目录不存在：" + path)
        folder = match["fid"]
    if folder == "0":
        raise RuntimeError("拒绝操作夸克根目录")
    return folder


def _quark_collect(client: QuarkClient, folder_id: str, prefix: str = "") -> list[dict]:
    result = []
    for item in _all_quark(client, folder_id):
        name = safe_filename(item.get("file_name") or "未命名")
        relative = f"{prefix}/{name}" if prefix else name
        if item.get("file_type") == 0:
            result.extend(_quark_collect(client, item["fid"], relative))
        else:
            result.append({"id": item["fid"], "relative": relative, "size": int(item.get("size") or 0)})
    return result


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
    destination = fresh_destination(root, title)
    destination.mkdir(parents=True)
    total = sum(x["size"] for x in files)
    done = 0
    threads = _download_threads()
    for item in files:
        target = destination.joinpath(*item["relative"].split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() and (not item["size"] or target.stat().st_size == item["size"]):
            done += target.stat().st_size
            continue
        part = target.with_name(target.name + ".part")
        if progress:
            progress(done, total, item["relative"])
        client.download_file(item["id"], str(part), threads=threads,
            progress=(lambda written, base=done, name=item["relative"]: progress(base + written, total, name)) if progress else None)
        actual = part.stat().st_size
        if item["size"] and actual != item["size"]:
            raise RuntimeError(f"文件大小校验失败：{item['relative']}（{actual}/{item['size']}）")
        part.replace(target)
        done += actual
        if progress:
            progress(done, total, item["relative"])
    return {"path": str(destination), "files": len(files), "bytes": done}


def _cleanup_quark(remote_folder: str) -> None:
    cookie = (load_auth().get("quark") or {}).get("cookie")
    client = QuarkClient(cookie=cookie)
    folder = _quark_folder(client, remote_folder)
    result = client.delete_files([folder])
    if result.get("status") != 200:
        raise RuntimeError("夸克清理失败：" + json.dumps(result, ensure_ascii=False)[:500])


def _baidu_collect(client: Baidu, remote_folder: str, prefix: str = "") -> list[dict]:
    result = []
    for item in client.list_own(remote_folder, with_dlink=True):
        name = safe_filename(item.get("server_filename") or "未命名")
        relative = f"{prefix}/{name}" if prefix else name
        if int(item.get("isdir") or 0) == 1:
            result.extend(_baidu_collect(client, item["path"], relative))
        else:
            if not item.get("dlink"):
                raise RuntimeError("百度没有返回文件下载地址：" + name)
            result.append({"id": item.get("fs_id"), "relative": relative, "size": int(item.get("size") or 0),
                           "url": item["dlink"]})
    return result


def _download_baidu(remote_folder: str, root: Path, title: str, progress) -> dict:
    cookie = cookie_str()
    client = Baidu(cookie)
    if remote_folder.strip("/") == "":
        raise RuntimeError("拒绝操作百度根目录")
    files = _baidu_collect(client, remote_folder)
    if not files:
        raise RuntimeError("转存目录里没有可下载文件")
    destination = fresh_destination(root, title)
    destination.mkdir(parents=True)
    total = sum(x["size"] for x in files)
    done = 0
    for item in files:
        target = destination.joinpath(*item["relative"].split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        part = target.with_name(target.name + ".part")
        if progress:
            progress(done, total, item["relative"])
        request = urllib.request.Request(item["url"], headers={
            "User-Agent": "netdisk;P2SP;2.2.91.136", "Referer": "https://pan.baidu.com/"})
        with client.opener.open(request, timeout=120) as response, part.open("wb") as output:
            current_size = 0
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                output.write(chunk)
                current_size += len(chunk)
                if progress:
                    progress(done + current_size, total, item["relative"])
        actual = part.stat().st_size
        if item["size"] and actual != item["size"]:
            raise RuntimeError(f"文件大小校验失败：{item['relative']}（{actual}/{item['size']}）")
        part.replace(target)
        done += actual
        if progress:
            progress(done, total, item["relative"])
    return {"path": str(destination), "files": len(files), "bytes": done}


def _cleanup_baidu(remote_folder: str) -> None:
    if remote_folder.strip("/") == "":
        raise RuntimeError("拒绝清理百度根目录")
    client = Baidu(cookie_str())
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
    if progress:
        progress(0, 0, "光鸭客户端正在下载")
    _, items = gy_share.run_ops([{"id": "download", "type": "download", "remote_id": parent,
                                  "local_dir": str(staging)}], scene="download", wait=7200)
    success = [x for x in items if x.get("state") == "SUCCEEDED"]
    files = [x for x in staging.rglob("*") if x.is_file() and not x.name.endswith(".part")]
    if not success or not files:
        raise RuntimeError("光鸭下载未完成，本地临时目录已保留供排查：" + str(staging))
    entries = [x for x in staging.iterdir()]
    source = entries[0] if len(entries) == 1 else staging
    if source.is_dir():
        shutil.move(str(source), str(destination))
    else:
        destination.mkdir()
        shutil.move(str(source), str(destination / source.name))
    shutil.rmtree(staging, ignore_errors=True)
    size = sum(x.stat().st_size for x in destination.rglob("*") if x.is_file())
    count = len([x for x in destination.rglob("*") if x.is_file()])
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
        dirs = [x for x in entries if x.get("file_type") == 0 and x.get("file_name") == part]
        files = [x for x in entries if x.get("file_type") != 0 and x.get("file_name") == part]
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
    destination = root / safe_filename(title or Path(name).stem)
    destination.mkdir(parents=True, exist_ok=True)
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
    return {"path": str(target), "files": 1, "bytes": size}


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
    client = Baidu(cookie_str())
    kind, info = _baidu_locate(client, remote_path)
    if kind == "dir":
        return _download_baidu(remote_path, root, title, progress)
    name = safe_filename(info.get("server_filename") or "未命名")
    destination = root / safe_filename(title or Path(name).stem)
    destination.mkdir(parents=True, exist_ok=True)
    target = destination / name
    part = target.with_name(target.name + ".part")
    if progress:
        progress(0, 0, name)
    request = urllib.request.Request(info["dlink"], headers={
        "User-Agent": "netdisk;P2SP;2.2.91.136", "Referer": "https://pan.baidu.com/"})
    written = 0
    last_error = None
    for attempt in range(1, 4):
        written = 0
        try:
            # timeout=45：服务端断流（长时间不吐字节）会抛异常并重试，不会挂死。
            with client.opener.open(request, timeout=45) as response, part.open("wb") as output:
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    output.write(chunk)
                    written += len(chunk)
                    if progress:
                        progress(written, int(info.get("size") or 0), name)
            last_error = None
            break
        except Exception as exc:
            last_error = exc
            if attempt >= 3:
                break
            time.sleep(2 * attempt)
    if last_error is not None:
        raise RuntimeError(f"下载中断（已写入 {written} 字节）：{last_error}")
    size = part.stat().st_size
    expected = int(info.get("size") or 0)
    if expected and size != expected:
        raise RuntimeError(f"文件大小校验失败：{name}（{size}/{expected}）")
    part.replace(target)
    if progress:
        progress(size, expected or size, name)
    return {"path": str(target), "files": 1, "bytes": size}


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
