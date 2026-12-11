#!/usr/bin/env python3
"""网页搜索产生的转存、下载与清理任务。"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import core
import downloads

TEMP_REMOTE_ROOT = "/快影自动追剧/临时下载"
_last_progress = {}


def _candidate(job: dict) -> dict:
    return {"title": job["title"], "raw_title": job.get("raw_title") or job["title"],
            "quality": job.get("quality") or "", "pan_type": job["source_pan"],
            "share_url": job["source_url"], "passcode": job.get("source_passcode") or ""}


def _progress(job_id: int, done: int, total: int, current: str) -> None:
    if core.job_canceled(job_id):
        raise RuntimeError("任务已取消")
    now = time.monotonic()
    if now - _last_progress.get(job_id, 0) < 0.7 and (not total or done < total):
        return
    _last_progress[job_id] = now
    percent = min(99, round(done * 100 / total)) if total else 1
    core.update_transfer_job(job_id, status="downloading", progress=percent,
        downloaded_bytes=int(done), total_bytes=int(total), message="正在下载 " + str(current)[-150:])


def _wait_download_slot(job_id: int) -> bool:
    """全局下载槽：同一时间只下一个文件，后来者保持排队状态，按提交顺序进入。

    返回 False 表示排队期间任务被取消，调用方应直接退出。
    """
    if downloads.DOWNLOAD_LOCK.acquire(blocking=False):
        return True
    core.update_transfer_job(job_id, status="queued", message="排队中：全局同时只下一个文件，前一个下完就轮到它")
    while not core.job_canceled(job_id):
        if downloads.DOWNLOAD_LOCK.acquire(timeout=2):
            return True
    return False


def _cleanup(job_id: int, drive: str, folder: str) -> tuple[bool, str]:
    expected = TEMP_REMOTE_ROOT.rstrip("/") + "/"
    if not folder.startswith(expected) or len(folder) <= len(expected):
        return False, "安全保护：只允许清理本次任务创建的临时转存目录"
    core.update_transfer_job(job_id, status="cleaning", message="本地文件已核验，正在清理本次网盘转存")
    try:
        downloads.cleanup_remote(drive, folder)
        return True, "本次临时网盘目录已清理"
    except Exception as exc:
        return False, str(exc)


def run_job(job_id: int) -> None:
    job = core.get_transfer_job(job_id)
    if not job:
        return
    if core.job_canceled(job_id):
        return
    cfg = core.load_config()
    os.environ.update(core.auth_env())
    core.update_transfer_job(job_id, status="transferring", progress=2, message="正在转存到 " + job["target_drive"])
    remote_title = job["title"]
    remote_root = cfg.get("save_root") or "/快影自动追剧"
    cleanup = bool(job.get("cleanup_requested"))
    if job["action"] == "download":
        remote_root = TEMP_REMOTE_ROOT if cleanup else remote_root.rstrip("/") + "/NAS下载"
        remote_title = f"{job['title']} · {'临时下载' if cleanup else '下载'} {job_id}"
    remote_cfg = dict(cfg)
    remote_cfg["save_root"] = remote_root
    try:
        transfer = core.save_to_drive(job["target_drive"], _candidate(job), remote_title, remote_cfg)
        core.update_transfer_job(job_id, own_url="", own_passcode="",
            remote_folder=transfer.get("folder") or "", progress=8, message="网盘转存完成")
        if job["action"] == "transfer":
            core.update_transfer_job(job_id, status="completed", progress=100, message="已转存到网盘")
            core.log_activity(f"网页转存成功：{job['title']}")
            return
        if core.job_canceled(job_id):
            return
        root = core.safe_job_download_root(job.get("download_root"), cfg)
        core.update_transfer_job(job_id, download_root=str(root), progress=5,
            message="转存完成，等待下载")
        if not _wait_download_slot(job_id):
            return
        try:
            core.update_transfer_job(job_id, status="downloading", progress=5,
                message="转存完成，开始下载到 NAS")
            local = downloads.download_remote(job["target_drive"], transfer["folder"], root,
                                              f"{job['title']} {job.get('quality') or ''}".strip(),
                                              lambda d, t, c: _progress(job_id, d, t, c))
        finally:
            downloads.DOWNLOAD_LOCK.release()
        if not local.get("files") or not Path(local["path"]).is_dir():
            raise RuntimeError("下载结果为空，已保留网盘文件")
        core.update_transfer_job(job_id, local_path=local["path"], progress=100,
            downloaded_bytes=local.get("bytes") or 0, message="本地文件下载并核验完成")
        cleanup_ok = None
        cleanup_message = "网盘转存已保留"
        if cleanup:
            cleanup_ok, cleanup_message = _cleanup(job_id, job["target_drive"], transfer["folder"])
            core.update_transfer_job(job_id, cleanup_status="done" if cleanup_ok else "failed")
        message = f"下载完成：{local['files']} 个文件。{cleanup_message}"
        core.update_transfer_job(job_id, status="completed", progress=100, error="" if cleanup_ok is not False else cleanup_message,
            message=message)
        core.log_activity(f"网页下载成功：{job['title']}，{local['files']} 个文件；{cleanup_message}")
    except Exception as exc:
        message = str(exc)
        if "任务已取消" in message:
            try:
                removed = downloads.clear_partials(core.safe_job_download_root(job.get("download_root"), cfg))
            except Exception:
                removed = 0
            message = f"任务已取消" + (f"，已清理 {removed} 个未完成分片" if removed else "")
        core.update_transfer_job(job_id, status="error", error=message, message=message)
        core.log_activity(f"网页任务失败：{job['title']}，{message}")
        # 自动追剧提交的下载失败：撤销已处理标记，下一轮巡检重新尝试。
        core.release_subscription_resource(job.get("subscription_id"), job.get("source_url") or "")


def start_job(candidate: dict, title: str, action: str, drive: str, cleanup: bool,
              download_root: str = "", subscription_id: int | None = None) -> dict:
    if action not in ("transfer", "download"):
        raise ValueError("未知任务类型")
    if drive not in core.DRIVES:
        raise ValueError("未知网盘")
    if cleanup and (action != "download" or drive == "guangya"):
        raise ValueError("光鸭暂不支持下载后自动清理，请关闭清理选项")
    if action == "download":
        if download_root:
            download_root = core.validate_download_root(download_root)
        root = Path(download_root).expanduser() if download_root else core.download_root_path()
        if not root.is_absolute():
            root = core.HOME_DIR / root
        root.mkdir(parents=True, exist_ok=True)
        download_root = str(root.resolve())
    else:
        cleanup = False
        download_root = ""
    duplicate = core.find_duplicate_job(title, candidate.get("share_url") or "", action,
                                        include_completed=False)
    if duplicate:
        # 进行中的相同任务直接复用；已完成的不拦，允许用户重新转存或重新下载。
        duplicate = dict(duplicate)
        duplicate["duplicate"] = True
        return duplicate
    job_id = core.create_transfer_job(candidate, title, action, drive, cleanup, download_root,
                                      subscription_id=subscription_id)
    threading.Thread(target=run_job, args=(job_id,), daemon=True).start()
    return core.get_transfer_job(job_id)


def run_fetch(job_id: int) -> None:
    """把已经在网盘里的文件（或目录）下载到 NAS，不重新转存。"""
    job = core.get_transfer_job(job_id)
    if not job:
        return
    if core.job_canceled(job_id):
        return
    cfg = core.load_config()
    os.environ.update(core.auth_env())
    try:
        root = core.safe_job_download_root(job.get("download_root"), cfg)
        core.update_transfer_job(job_id, download_root=str(root), progress=3, message="等待下载")
        if not _wait_download_slot(job_id):
            return
        try:
            core.update_transfer_job(job_id, status="downloading", progress=3,
                message="正在从网盘下载到 NAS")
            local = downloads.download_any(job["target_drive"], job["source_url"],
                                           str(job.get("quality") or "") or "file", root, job["title"],
                                           lambda d, t, c: _progress(job_id, d, t, c))
        finally:
            downloads.DOWNLOAD_LOCK.release()
        core.update_transfer_job(job_id, local_path=local["path"], status="completed", progress=100,
            downloaded_bytes=local.get("bytes") or 0,
            message=f"已下载到 NAS：{local['files']} 个文件")
        core.log_activity(f"已从网盘下载到 NAS：{job['title']}，{local['files']} 个文件")
        if job.get("subscription_id"):
            try:
                import library
                library.sync(int(job["subscription_id"]), cfg, prune=False)
            except Exception as exc:
                core.log(f"下载后入库扫描失败：{exc}")
    except Exception as exc:
        message = str(exc)
        if "任务已取消" in message:
            try:
                removed = downloads.clear_partials(core.safe_job_download_root(job.get("download_root"), cfg))
            except Exception:
                removed = 0
            message = "任务已取消" + (f"，已清理 {removed} 个未完成分片" if removed else "")
        core.update_transfer_job(job_id, status="error", error=message, message=message)
        core.log_activity(f"从网盘下载失败：{job['title']}，{message}")


def start_fetch(drive: str, remote_path: str, mode: str, title: str, download_root: str = "",
                subscription_id: int | None = None) -> dict:
    """用户点「下载」时创建的任务：直接从网盘已有文件下载，不再转存分享。"""
    if drive not in core.DRIVES:
        raise ValueError("未知网盘")
    remote_path = str(remote_path or "").strip()
    if not remote_path:
        raise ValueError("缺少网盘文件路径")
    mode = "folder" if mode == "folder" else "file"
    if download_root:
        download_root = core.validate_download_root(download_root)
    root = Path(download_root).expanduser() if download_root else core.download_root_path()
    if not root.is_absolute():
        root = core.HOME_DIR / root
    root.mkdir(parents=True, exist_ok=True)
    candidate = {"pan_type": drive, "share_url": remote_path, "raw_title": title, "quality": mode}
    duplicate = core.find_duplicate_job(title, remote_path, "fetch", include_completed=False)
    if duplicate:
        duplicate = dict(duplicate)
        duplicate["duplicate"] = True
        return duplicate
    job_id = core.create_transfer_job(candidate, title, "fetch", drive, False, str(root.resolve()),
                                      subscription_id=subscription_id)
    threading.Thread(target=run_fetch, args=(job_id,), daemon=True).start()
    return core.get_transfer_job(job_id)


def retry_cleanup(job_id: int) -> dict:
    job = core.get_transfer_job(job_id)
    if not job or job.get("status") != "completed" or not job.get("local_path"):
        raise ValueError("只有已完成下载的任务可以重试清理")
    if not job.get("cleanup_requested") or job.get("cleanup_status") == "done":
        raise ValueError("该任务无需清理")
    if not Path(job["local_path"]).is_dir():
        raise ValueError("本地下载目录已不存在，不能清理网盘")
    def worker():
        ok, message = _cleanup(job_id, job["target_drive"], job["remote_folder"])
        core.update_transfer_job(job_id, status="completed", cleanup_status="done" if ok else "failed",
            error="" if ok else message, message=("清理完成" if ok else "本地文件仍在，但网盘清理失败：" + message))
    threading.Thread(target=worker, daemon=True).start()
    return core.get_transfer_job(job_id)
