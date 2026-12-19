#!/usr/bin/env python3
"""网页搜索产生的转存、下载与清理任务。"""
from __future__ import annotations

import os
import random
import threading
import time
import uuid
from contextlib import closing
from functools import wraps
from pathlib import Path

import core
import downloads
import localfiles
from filelock import FileLock

TEMP_REMOTE_ROOT = "/快影自动追剧/临时下载"
# 下载完成后的网盘临时目录不立即删除，随机延迟 10–60 分钟再清理。
CLEANUP_DELAY_MIN_SECONDS = 10 * 60
CLEANUP_DELAY_MAX_SECONDS = 60 * 60
_last_progress = {}


def cleanup_delay_seconds() -> int:
    return random.randint(CLEANUP_DELAY_MIN_SECONDS, CLEANUP_DELAY_MAX_SECONDS)


def _job_lock(job_id):
    return FileLock(lambda: core.DATA_DIR / "workers" / f"{job_id}.lock")


def _executor(function):
    """Hold an OS lock for the entire execution; fence every write by UUID/worker."""
    @wraps(function)
    def execute(job_id):
        lock = _job_lock(job_id)
        if not lock.acquire(blocking=False):
            return
        stop = threading.Event()
        heartbeat = None
        try:
            job = core.get_transfer_job(job_id)
            if not job or job.get("status") not in ("queued", "transferring", "downloading", "cleaning"):
                return
            worker = uuid.uuid4().hex
            with closing(core.db_connect()) as db:
                db.execute("""UPDATE transfer_jobs SET worker_id=?,heartbeat=?,attempts=attempts+1
                    WHERE id=? AND job_uuid=? AND cancel_requested=0""",
                    (worker, time.time(), job_id, job["job_uuid"]))
            core._job_context.identity = (job_id, job["job_uuid"], worker)
            downloads.set_job(job)

            def beat():
                while not stop.wait(5):
                    try:
                        with closing(core.db_connect()) as db:
                            db.execute("UPDATE transfer_jobs SET heartbeat=? WHERE id=? AND job_uuid=? AND worker_id=?",
                                       (time.time(), job_id, job["job_uuid"], worker))
                    except Exception as exc:
                        core.log(f"任务 #{job_id} 心跳更新失败：{exc}")
            heartbeat = threading.Thread(target=beat, name=f"job-heartbeat-{job_id}", daemon=True)
            heartbeat.start()
            return function(job_id)
        finally:
            stop.set()
            if heartbeat:
                heartbeat.join(1)
            core._job_context.identity = None
            downloads.set_job(None)
            _last_progress.pop(job_id, None)
            lock.release()
    return execute


def recover_interrupted(grace_seconds=10) -> int:
    """A free per-job OS lock proves no other process is still executing it."""
    recovered = 0
    with core.JOB_SUBMIT_LOCK, closing(core.db_connect()) as db:
        rows = db.execute("""SELECT * FROM transfer_jobs WHERE status IN
            ('queued','transferring','downloading','cleaning') AND
            (heartbeat>0 OR created_at <= datetime('now', ?))""", (f"-{max(0, int(grace_seconds))} seconds",)).fetchall()
        for row in rows:
            lock = _job_lock(row["id"])
            if not lock.acquire(blocking=False):
                continue
            try:
                changed = db.execute("""UPDATE transfer_jobs SET status='error',worker_id='',
                    message='执行已中断，请重试任务',error='服务重启或执行器退出，原网盘文件已保留',
                    updated_at=CURRENT_TIMESTAMP WHERE id=? AND job_uuid=? AND status IN
                    ('queued','transferring','downloading','cleaning')""", (row["id"], row["job_uuid"])).rowcount
                if changed:
                    recovered += 1
                    # 只有尚未完成网盘转存（或临时转存已清掉）的任务才释放链接标记；
                    # 若网盘转存已完成（remote_folder 非空），保留标记并在下次巡检直接断点续下该目录，避免重复转存。
                    has_remote = bool(str(row["remote_folder"] or "").strip()) and str(row["cleanup_status"] or "") != "done"
                    if not has_remote:
                        core.release_subscription_resource(row["subscription_id"], row["source_url"])
            finally:
                lock.release()
    return recovered


_service_lock = threading.Lock()
_service_started = False


def start_recovery_service():
    global _service_started
    with _service_lock:
        if _service_started:
            return
        _service_started = True

    def service():
        while True:
            try:
                recover_interrupted()
                process_due_cleanups()
                with closing(core.db_connect()) as db:
                    pending = db.execute("""SELECT id,subscription_id FROM transfer_jobs WHERE
                        sync_pending=1 AND status='completed' AND subscription_id IS NOT NULL""").fetchall()
                for row in pending:
                    _sync_library(dict(row), core.load_config())
            except Exception as exc:
                core.log(f"任务恢复检查失败：{exc}")
            threading.Event().wait(10)
    threading.Thread(target=service, name="job-recovery", daemon=True).start()


_gap_fill_ts: dict[int, float] = {}


def _sync_library(job, cfg, prune_cloud: bool = False):
    if not job.get("subscription_id"):
        return
    sub_id = int(job["subscription_id"])
    core.update_transfer_job(job["id"], sync_pending=1)
    import library
    try:
        library.sync(sub_id, cfg, prune=prune_cloud)
        core.update_transfer_job(job["id"], sync_pending=0)
        need_gap_fill = False
        with closing(core.db_connect()) as db:
            sub = db.execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
            if sub:
                local_mode = cfg.get("subscription_save_mode") == "local"
                loc = "local" if local_mode else "cloud"
                if core.is_movie_subscription(sub):
                    done = core._owned_file_count(db, sub_id, loc) >= 1
                else:
                    eff_total = int(sub["episode_total"] or 0) or core._explicit_full_total(db, sub_id)
                    other_pending = db.execute(
                        """SELECT COUNT(*) n FROM transfer_jobs WHERE subscription_id=? AND id<>?
                           AND action='download' AND status IN ('queued','transferring','downloading','cleaning')""",
                        (sub_id, int(job["id"])),
                    ).fetchone()["n"]
                    owned_map = core._owned_episodes(db, sub_id, loc)
                    done = (core._coverage_complete(owned_map, eff_total, core.subscription_season(sub["title"]))
                            and int(other_pending or 0) == 0)
                    # 本批全部下载结束后若中间仍有缺集（例如片源实际缺了 8-11 集），且库里还有未试过的可用候选，立即触发补齐。
                    if (local_mode and not done and int(other_pending or 0) == 0
                            and int(sub["enabled"] or 0) == 1 and str(job.get("action") or "") == "download"):
                        has_untried = db.execute(
                            """SELECT 1 FROM resources WHERE subscription_id=? AND availability='active'
                               AND transferred_at IS NULL LIMIT 1""",
                            (sub_id,),
                        ).fetchone()
                        now = time.monotonic()
                        if has_untried and now - _gap_fill_ts.get(sub_id, 0.0) > 90:
                            _gap_fill_ts[sub_id] = now
                            need_gap_fill = True
                if done:
                    db.execute("UPDATE subscriptions SET completed_at=CASE WHEN completed_at='' "
                               "THEN CURRENT_TIMESTAMP ELSE completed_at END WHERE id=?", (sub_id,))
                    db.commit()
        if need_gap_fill:
            core.trigger_run_now()
    except Exception as exc:
        core.log(f"下载已完成，入库扫描将重试：{exc}")


def _reconcile_local_fast(job, cfg) -> None:
    """在释放全局下载锁前先把刚落盘的文件写入 subscription_files，消除相邻排队任务重下同一集的竞态。"""
    if not job.get("subscription_id"):
        return
    try:
        import library
        library.reconcile_local(int(job["subscription_id"]), cfg)
    except Exception as exc:
        core.log(f"锁内本地入库对账失败：{exc}")


def _cancel_partials(job, cfg):
    current = core.get_transfer_job(job["id"])
    # A reset removes the record: do not infer a new task's directory from its ID.
    if not current or current.get("job_uuid") != job.get("job_uuid"):
        return 0
    raw = str(current.get("local_path") or "").strip()
    if not raw:
        return 0
    path = Path(raw)
    target_dir = path.parent if path.is_file() else path
    root = core.safe_job_download_root(job.get("download_root"), cfg)
    owner = localfiles.read_json(target_dir / localfiles.OWNER)
    if (target_dir.is_dir() and localfiles.safe_path(target_dir, root) and
            localfiles.owns_job(owner, job.get("job_uuid"))):
        return downloads.clear_partials(target_dir)
    return 0


def _cleanup_canceled_temp(job: dict) -> str:
    """取消开启了自动清理的下载任务时，顺带回收本次在 /临时下载 下新建的网盘目录。"""
    folder = str(job.get("remote_folder") or "").strip()
    expected = TEMP_REMOTE_ROOT.rstrip("/") + "/"
    if not job.get("cleanup_requested") or not folder.startswith(expected) or len(folder) <= len(expected):
        return ""
    if ".." in folder.split("/"):
        return ""
    try:
        downloads.cleanup_remote(str(job.get("target_drive") or ""), folder)
        return "done"
    except Exception:
        return "failed"


def _finalize_canceled_job(job_id: int, job: dict, cfg: dict, removed: int = 0) -> None:
    """工作线程检测到取消信号退出前，把仍在表中的任务收敛为明确的已取消状态。"""
    current = core.get_transfer_job(job_id)
    if not current or current.get("job_uuid") != job.get("job_uuid"):
        return  # 已被移除追剧或清空记录删掉，不再回写
    try:
        removed += _cancel_partials(job, cfg)
    except Exception:
        pass
    temp_state = _cleanup_canceled_temp(current)
    suffix = ""
    if removed:
        suffix += f"，已清理 {removed} 个未完成分片"
    if temp_state == "done":
        suffix += "，已清理临时网盘转存"
    elif current.get("remote_folder") and not current.get("cleanup_requested"):
        suffix += "（网盘转存已完成并保留）"
    message = "任务已取消" + suffix
    extra = {"cleanup_status": "done"} if temp_state == "done" else {}
    core.update_transfer_job(job_id, allow_canceled=True, status="error",
                             error=message, message=message, **extra)
    # 已转存且保留在网盘的任务不要撤销资源标记，否则下一轮巡检会重复转存同一分享。
    if not current.get("remote_folder") or temp_state == "done":
        core.release_subscription_resource(current.get("subscription_id"), current.get("source_url") or "")
    core.log_activity(f"已取消任务：{job['title']}")


def _candidate(job: dict) -> dict:
    return {"title": job["title"], "raw_title": job.get("raw_title") or job["title"],
            "quality": job.get("quality") or "", "pan_type": job["source_pan"],
            "share_url": job["source_url"], "passcode": job.get("source_passcode") or ""}


def _progress(job_id: int, done: int, total: int, current: str, transferred: bool = False) -> None:
    if core.job_canceled(job_id):
        raise RuntimeError("任务已取消")
    now = time.monotonic()
    if now - _last_progress.get(job_id, 0) < 0.7 and (not total or done < total):
        return
    _last_progress[job_id] = now
    if transferred:
        percent = min(99, 10 + round(done * 89 / total)) if total else 10
        prefix = "网盘已转存 · 正在下载 "
    else:
        percent = min(99, round(done * 100 / total)) if total else 1
        prefix = "正在下载 "
    core.update_transfer_job(job_id, status="downloading", progress=percent,
        downloaded_bytes=int(done), total_bytes=int(total), message=prefix + str(current)[-140:])


def _wait_download_slot(job_id: int) -> bool:
    """全局下载槽：只串行化「往 NAS 拉文件」，云端转存绝不等待此锁。

    返回 False 表示排队期间任务被取消，调用方应直接退出。
    """
    current_job = core.get_transfer_job(job_id) or {}
    transferred = bool(current_job.get("action") == "download" and current_job.get("remote_folder"))
    wait_msg = ("转存完成（网盘可直接观看）· NAS 下载排队中，前一个下完自动开始"
                if transferred else "下载排队中：全局同时只下一个文件，前一个下完就轮到它")
    core.update_transfer_job(job_id, status="queued", message=wait_msg)
    while not core.job_canceled(job_id):
        with closing(core.db_connect()) as db:
            # 只有真正已进入下载等待或正在下载/清理的前序任务才占位；
            # 还在云端转存中（transferring）的任务不阻塞已就绪的下载任务。
            older = db.execute("""SELECT 1 FROM transfer_jobs WHERE id<? AND cancel_requested=0 AND (
                (action='fetch' AND status IN ('queued','downloading','cleaning')) OR
                (action='download' AND remote_folder<>'' AND status IN ('queued','downloading','cleaning'))
            ) LIMIT 1""", (job_id,)).fetchone()
        if not older and downloads.DOWNLOAD_LOCK.acquire(timeout=0.2):
            if core.job_canceled(job_id):
                downloads.DOWNLOAD_LOCK.release()
                return False
            return True
        threading.Event().wait(0.2)
    return False


def _has_verified_local_episodes(sub_id: int, cfg: dict) -> bool:
    root = core.download_root_path(cfg)
    with closing(core.db_connect()) as db:
        rows = db.execute("SELECT path FROM subscription_files WHERE subscription_id=? AND location='local' AND episode>0",
                          (int(sub_id),)).fetchall()
    for row in rows:
        p = Path(str(row["path"] or ""))
        try:
            if p.is_file() and p.stat().st_size > 0 and localfiles.safe_path(p, root):
                return True
        except OSError:
            continue
    return False


def _cleanup_all_owned_for_job(job: dict) -> bool:
    """延迟清理时重新判断：本地无新增文件、但既有剧集已经核验通过。"""
    local_path = Path(str(job.get("local_path") or ""))
    if not str(job.get("local_path") or "").strip():
        return False
    manifest_root = local_path.parent if local_path.is_file() else local_path
    if localfiles.verify_manifest(manifest_root, job_uuid=str(job.get("job_uuid") or "")):
        return False
    if job.get("subscription_id"):
        return _has_verified_local_episodes(int(job["subscription_id"]), core.load_config())
    return False


def _schedule_delayed_cleanup(job_id: int, delay: int | None = None) -> tuple[float, int]:
    seconds = cleanup_delay_seconds() if delay is None else int(delay)
    due_at = round(time.time() + seconds, 3)
    core.update_transfer_job(job_id, cleanup_status="pending", cleanup_due_at=due_at)
    return due_at, seconds


def _run_delayed_cleanup(job_id: int, now: float | None = None) -> bool:
    """到点后复用 _cleanup 的清单核验与安全路径保护，清理本次任务的临时网盘目录。"""
    lock = _job_lock(job_id)
    if not lock.acquire(blocking=False):
        return False
    try:
        current = core.get_transfer_job(job_id)
        if not current:
            return False
        due_at = float(current.get("cleanup_due_at") or 0)
        if (current.get("status") != "completed" or not current.get("cleanup_requested")
                or current.get("cleanup_status") != "pending"
                or not str(current.get("remote_folder") or "").strip()
                or due_at <= 0 or due_at > (time.time() if now is None else now)):
            return False
        worker_id = uuid.uuid4().hex
        with closing(core.db_connect()) as db:
            db.execute("UPDATE transfer_jobs SET worker_id=?,heartbeat=? WHERE id=? AND job_uuid=?",
                       (worker_id, time.time(), job_id, current["job_uuid"]))
        core._job_context.identity = (job_id, current["job_uuid"], worker_id)
        try:
            ok, message = _cleanup(job_id, current["target_drive"], current["remote_folder"],
                                   all_owned=_cleanup_all_owned_for_job(current))
            if ok:
                core.update_transfer_job(job_id, status="completed", cleanup_status="done", error="",
                                         message="下载完成；已自动清理网盘临时目录")
                core.log_activity(f"已延迟清理网盘临时目录：{current['title']}")
            else:
                core.update_transfer_job(job_id, status="completed", cleanup_status="failed",
                                         error=message, message="本地文件仍在，但网盘清理失败：" + message)
                core.log_activity(f"延迟清理网盘临时目录失败：{current['title']}，{message}")
            return bool(ok)
        finally:
            core._job_context.identity = None
    finally:
        lock.release()


def _ensure_cleanup_schedules(now: float | None = None) -> None:
    """兼容升级前已下载完成但还没排期的任务：补一个 10–60 分钟后的清理时间，绝不立即删除。"""
    now = time.time() if now is None else now
    with closing(core.db_connect()) as db:
        rows = db.execute("""SELECT id FROM transfer_jobs WHERE action='download' AND status='completed'
            AND cleanup_requested=1 AND cleanup_status='pending' AND remote_folder<>''
            AND COALESCE(cleanup_due_at,0)<=0""").fetchall()
        for row in rows:
            due_at = round(now + cleanup_delay_seconds(), 3)
            db.execute("""UPDATE transfer_jobs SET cleanup_due_at=? WHERE id=?
                AND COALESCE(cleanup_due_at,0)<=0""", (due_at, int(row["id"])))


def process_due_cleanups(now: float | None = None, background: bool = True) -> int:
    """由后台恢复服务每 10 秒调用：只处理已到期的延迟清理任务。"""
    now = time.time() if now is None else now
    _ensure_cleanup_schedules(now)
    with closing(core.db_connect()) as db:
        rows = db.execute("""SELECT id FROM transfer_jobs WHERE action='download' AND status='completed'
            AND cleanup_requested=1 AND cleanup_status='pending' AND remote_folder<>''
            AND cleanup_due_at>0 AND cleanup_due_at<=? ORDER BY id ASC LIMIT 20""", (now,)).fetchall()
    started = 0
    for row in rows:
        jid = int(row["id"])
        if background:
            threading.Thread(target=_run_delayed_cleanup, args=(jid, now),
                             name=f"delayed-cleanup-{jid}", daemon=True).start()
            started += 1
        elif _run_delayed_cleanup(jid, now=now):
            started += 1
    return started


def _cleanup(job_id: int, drive: str, folder: str, all_owned: bool = False) -> tuple[bool, str]:
    expected = TEMP_REMOTE_ROOT.rstrip("/") + "/"
    if not folder.startswith(expected) or len(folder) <= len(expected):
        return False, "安全保护：只允许清理本次任务创建的临时转存目录"
    if ".." in folder.split("/") or core.job_canceled(job_id):
        return False, "任务已取消或清理路径不安全"
    job = core.get_transfer_job(job_id)
    if not job or folder != job.get("remote_folder"):
        return False, "文件清单核验失败，已保留网盘文件"
    if all_owned and job.get("subscription_id"):
        if not _has_verified_local_episodes(int(job["subscription_id"]), core.load_config()):
            return False, "本地既有剧集核验失败，已保留网盘文件"
    else:
        local_path = Path(job.get("local_path") or "")
        # 单文件下载的 local_path 是文件本身，清单在同级目录；目录下载则直接用目录。
        manifest_root = local_path.parent if local_path.is_file() else local_path
        owner = localfiles.read_json(manifest_root / localfiles.OWNER)
        if (not localfiles.verify_manifest(manifest_root, job_uuid=str(job.get("job_uuid") or ""))
                or (owner and not localfiles.owns_job(owner, job.get("job_uuid")))):
            return False, "文件清单核验失败，已保留网盘文件"
    if core.job_canceled(job_id):
        return False, "任务已取消，已保留网盘文件"
    core.update_transfer_job(job_id, status="cleaning", message="本地文件已核验，正在清理本次网盘转存")
    try:
        downloads.cleanup_remote(drive, folder)
        return True, "本次临时网盘目录已清理"
    except Exception as exc:
        return False, str(exc)


def _job_is_movie(job: dict) -> bool:
    sub_id = job.get("subscription_id")
    if sub_id:
        with closing(core.db_connect()) as db:
            row = db.execute("SELECT * FROM subscriptions WHERE id=?", (int(sub_id),)).fetchone()
        if row:
            return core.is_movie_subscription(row)
    return not core.coverage_of(job.get("raw_title") or "")


def _remote_size_verdict(job: dict, info: dict) -> dict:
    """转存后用真实文件大小判断是否超大盘；读不到大小就不拦。"""
    size = int(info.get("bytes") or 0)
    if size <= 0:
        return {}
    movie = _job_is_movie(job)
    episodes = int(info.get("episodes") or 0)
    if not episodes:
        episodes = core.coverage_count({"coverage": core.coverage_of(job.get("raw_title") or "")})
    coverage = [] if movie else ([{"season": 1, "start": 1, "end": episodes}] if episodes else [])
    tier = core.candidate_size_tier({
        "size_bytes": size, "coverage": coverage,
        "file_count": int(info.get("files") or 0),
    }, movie)
    per_episode = size / episodes if episodes else size
    return {"oversized": tier == 1, "bytes": size, "files": int(info.get("files") or 0),
            "episodes": episodes, "per_episode": per_episode, "movie": movie}


@_executor
def run_job(job_id: int) -> None:
    job = core.get_transfer_job(job_id)
    if not job:
        return
    cfg = core.load_config()
    cfg.update(json_config(job))
    if core.job_canceled(job_id):
        _finalize_canceled_job(job_id, job, cfg)
        return
    cleanup = bool(job.get("cleanup_requested"))
    drive_label = core.DRIVE_NAMES.get(job["target_drive"], job["target_drive"])
    existing_remote = str(job.get("remote_folder") or "").strip()
    reuse_existing_remote = bool(
        job["action"] == "download" and existing_remote and str(job.get("cleanup_status") or "") != "done"
    )
    removed_partials = 0
    try:
        if reuse_existing_remote:
            # 上次云端转存已成功，仅本地下载中断或失败：直接复用网盘已有目录，绝不二次重复转存。
            transfer = {"drive": job["target_drive"], "folder": existing_remote, "share_url": "", "passcode": ""}
        else:
            core.update_transfer_job(job_id, status="transferring", progress=2, message="正在转存到 " + job["target_drive"])
            remote_title = job["title"]
            remote_root = cfg.get("save_root") or "/快影自动追剧"
            if job["action"] == "download":
                remote_root = TEMP_REMOTE_ROOT if cleanup else remote_root.rstrip("/") + "/NAS下载"
                remote_title = f"{job['title']} · {'临时下载' if cleanup else '下载'} {job_id}"
            remote_cfg = dict(cfg)
            remote_cfg["save_root"] = remote_root
            if job["action"] == "download" and job.get("subscription_id") and not _job_is_movie(job):
                import json
                sub_id = int(job["subscription_id"])
                with closing(core.db_connect()) as db:
                    sub_row = db.execute("SELECT qualities_json,title FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
                    sub_q = json.loads((sub_row["qualities_json"] if sub_row else "") or "[]") if sub_row else []
                    owned_local = core._owned_triples(db, sub_id, "local")
                remote_cfg["_filter_spec"] = {
                    "owned": owned_local,
                    "qualities": sub_q or list(cfg.get("qualities") or ["1080p"]),
                    "sub_season": core.subscription_season(sub_row["title"] if sub_row else job["title"]),
                    "is_movie": False,
                }
            transfer = core.save_to_drive(job["target_drive"], _candidate(job), remote_title, remote_cfg)
            if core.job_canceled(job_id):
                core.update_transfer_job(job_id, allow_canceled=True, remote_folder=transfer.get("folder") or "")
                _finalize_canceled_job(job_id, job, cfg)
                return
            if transfer.get("skipped_all_owned"):
                if job.get("subscription_id") and (transfer.get("real_coverage") or transfer.get("no_valid_episodes")):
                    import json
                    with closing(core.db_connect()) as db:
                        rcov = transfer.get("real_coverage") or []
                        ver = core.content_version({"coverage": rcov, "file_count": 0})
                        sig = core.signature(job["source_pan"], job["source_url"])
                        db.execute("UPDATE resources SET coverage_json=?,content_version=?,transferred_at=CURRENT_TIMESTAMP "
                                   "WHERE subscription_id=? AND signature=?",
                                   (json.dumps(rcov, ensure_ascii=False), ver,
                                    int(job["subscription_id"]), sig))
                        db.commit()
                msg = ("分享内无有效正片剧集（如纯片头片尾或非所选清晰度），已自动跳过"
                       if transfer.get("no_valid_episodes")
                       else "经核对分享目录内剧集本地均已拥有，已跳过重复转存与下载")
                core.update_transfer_job(job_id, status="completed", progress=100, cleanup_status="not_requested",
                                         message=msg)
                core.log_activity(f"{job['title']}：{msg}")
                if transfer.get("no_valid_episodes") and job.get("subscription_id"):
                    core.trigger_run_now()
                return
            if job.get("subscription_id") and transfer.get("real_coverage"):
                import json
                with closing(core.db_connect()) as db:
                    rcov = transfer["real_coverage"]
                    ver = core.content_version({"coverage": rcov, "file_count": 0})
                    sig = core.signature(job["source_pan"], job["source_url"])
                    db.execute("UPDATE resources SET coverage_json=?,content_version=? "
                               "WHERE subscription_id=? AND signature=?",
                               (json.dumps(rcov, ensure_ascii=False), ver,
                                int(job["subscription_id"]), sig))
                    db.commit()
            transfer_note = ""
            if transfer.get("flattened"):
                transfer_note = f"（网盘未能建子目录 {'、'.join(transfer['flattened'])}，文件已平铺到任务目录）"
                core.log_activity(f"{job['title']}：{transfer_note.lstrip('（').rstrip('）')}")
            core.update_transfer_job(job_id, own_url="", own_passcode="",
                remote_folder=transfer.get("folder") or "", progress=10,
                message=f"转存完成（已存入{drive_label}网盘）{transfer_note}")
            if job["action"] == "download" and job.get("subscription_id"):
                # 自动追剧下先转存再按真实目录大小判定；手动下载尊重用户自己的选择，不强制删盘。
                verdict = _remote_size_verdict(
                    job, downloads.inspect_remote(job["target_drive"], transfer["folder"]))
                if verdict.get("oversized"):
                    if verdict.get("movie"):
                        size_text = f"{verdict['bytes'] / 1024 ** 3:.2f}GB"
                    else:
                        per_ep = verdict.get("per_episode") or verdict["bytes"]
                        size_text = f"{per_ep / 1024 ** 3:.2f}GB/集（总计 {verdict['bytes'] / 1024 ** 3:.1f}GB）"
                    sub_id = int(job.get("subscription_id") or 0)
                    # 1.0.52：偏大只作偏好。只有「库里还有别的候选」且「没超过回退预算」时才删掉重找；
                    # 否则说明确实只有偏大的片源——直接接受并继续下载，不再反复转存/删除/搜索。
                    retry_oversize = (core.oversize_alternatives_left(sub_id, job.get("source_url") or "")
                                      and core.oversize_retry_budget_left(sub_id))
                    if retry_oversize:
                        cleanup_error = ""
                        try:
                            downloads.cleanup_remote(job["target_drive"], transfer["folder"])
                        except Exception as exc:
                            cleanup_error = f"；删除转存失败：{exc}"
                        core.mark_resource_oversize(sub_id, job.get("source_url") or "")
                        message = (f"片源偏大（{size_text}，{verdict.get('episodes') or verdict.get('files')} "
                                   f"{'部' if verdict.get('movie') else '集'}），先找找有没有更小体积的片源{cleanup_error}")
                        core.update_transfer_job(job_id, status="error", progress=8, remote_folder="",
                                                 error=message, message=message)
                        core.log_activity(f"{job['title']}：{message}")
                        core.trigger_run_now()
                        return
                    core.log_activity(f"{job['title']}：没有更小体积的可替代片源，改用偏大体积片源（{size_text}）继续下载")
            if job["action"] == "transfer":
                _sync_library(job, cfg, prune_cloud=bool(job.get("subscription_id")))
                core.update_transfer_job(job_id, status="completed", progress=100,
                                         message=f"转存完成 · 已存入{drive_label}网盘")
                core.log_activity(f"网页转存成功：{job['title']}")
                return
            if not cleanup and job.get("subscription_id"):
                # 转存只需几十秒：不等后续漫长的本地下载，先把云端已转存集数入库展示。
                threading.Thread(target=_sync_library, args=(dict(job, id=job_id), cfg), daemon=True).start()
        if core.job_canceled(job_id):
            _finalize_canceled_job(job_id, job, cfg)
            return
        root = core.safe_job_download_root(job.get("download_root"), cfg)
        core.update_transfer_job(job_id, download_root=str(root), status="queued", progress=10,
            message=f"转存完成（已存入{drive_label}网盘）· 下载排队中")
        core.log_activity(f"{job['title']}：已转存，下载排队中（任务 #{job_id}）")
        if not _wait_download_slot(job_id):
            _finalize_canceled_job(job_id, job, cfg)
            return
        try:
            core.update_transfer_job(job_id, status="downloading", progress=10,
                message="转存完成 · 开始下载到 NAS")
            local = downloads.download_remote(job["target_drive"], transfer["folder"], root,
                                              f"{job['title']} {job.get('quality') or ''}".strip(),
                                              lambda d, t, c: _progress(job_id, d, t, c, transferred=True))
            # 释放全局下载锁前先把刚落盘的集数对账进 subscription_files，防止下一个排队任务重复下载同集。
            if local and Path(str(local.get("path") or "")).exists():
                _reconcile_local_fast(job, cfg)
        except Exception:
            if core.job_canceled(job_id):
                try:
                    removed_partials += _cancel_partials(job, cfg)
                except Exception:
                    pass
            raise
        finally:
            downloads.DOWNLOAD_LOCK.release()
        all_owned = bool(local.get("all_owned"))
        if (not all_owned and not local.get("files")) or not Path(local["path"]).is_dir():
            raise RuntimeError("下载结果为空，已保留网盘文件")
        if core.job_canceled(job_id):
            _finalize_canceled_job(job_id, job, cfg, removed_partials)
            return
        core.update_transfer_job(job_id, local_path=local["path"], progress=100,
            downloaded_bytes=local.get("bytes") or 0,
            message=("本地已有全部剧集，无需重复下载" if all_owned else "本地文件下载并核验完成"))
        _sync_library(job, cfg, prune_cloud=bool(not cleanup and job.get("subscription_id")))
        cleanup_ok = None
        cleanup_message = "网盘转存已保留"
        if cleanup:
            due_at, delay = _schedule_delayed_cleanup(job_id)
            minutes = max(1, round(delay / 60))
            due_text = time.strftime("%H:%M", time.localtime(due_at))
            cleanup_message = f"将在约 {minutes} 分钟后（{due_text}）自动清理网盘临时目录"
        if all_owned:
            message = f"本地已有全部 {local.get('skipped_files') or 0} 集，已跳过重复下载。{cleanup_message}"
        else:
            message = f"下载完成：{local['files']} 个文件。{cleanup_message}"
        core.update_transfer_job(job_id, status="completed", progress=100, error="",
            message=message)
        core.log_activity(f"网页下载成功：{job['title']}，{local.get('files') or 0} 个新增文件；{cleanup_message}")
    except Exception as exc:
        message = str(exc)
        if core.job_canceled(job_id) or "任务已取消" in message:
            _finalize_canceled_job(job_id, job, cfg, removed_partials)
            return
        core.update_transfer_job(job_id, status="error", error=message, message=message)
        core.log_activity(f"网页任务失败：{job['title']}，{message}")
        # 只有网盘尚未转存成功（或临时目录已清理）时才释放链接标记；
        # 已转存到网盘的保留标记，下次巡检直接从已有 remote_folder 续下，不重复转存。
        latest = core.get_transfer_job(job_id) or {}
        has_remote = bool(str(latest.get("remote_folder") or "").strip()) and str(latest.get("cleanup_status") or "") != "done"
        if not core.job_canceled(job_id) and not has_remote:
            core.release_subscription_resource(job.get("subscription_id"), job.get("source_url") or "")


def json_config(job):
    import json
    return json.loads(job.get("config_json") or "{}")


def start_job(candidate: dict, title: str, action: str, drive: str, cleanup: bool,
              download_root: str = "", subscription_id: int | None = None) -> dict:
    if action not in ("transfer", "download"):
        raise ValueError("未知任务类型")
    if drive not in core.DRIVES:
        raise ValueError("未知网盘")
    if action != "download":
        cleanup = False
    if cleanup and drive == "guangya":
        raise ValueError("光鸭暂不支持下载后自动清理，请关闭清理选项")
    if candidate.get("pan_type") != drive or core.detect_pan(candidate.get("share_url") or "") != drive:
        raise ValueError("分享所属网盘与接收网盘不一致")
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
    return _submit(candidate, title, action, drive, cleanup, download_root, subscription_id, run_job)


def _submit(candidate, title, action, drive, cleanup, root, sub_id, runner):
    key = core.task_key(candidate, title, action, drive, root, sub_id)
    with core.JOB_SUBMIT_LOCK:
        with closing(core.db_connect()) as db:
            existing = db.execute("""SELECT * FROM transfer_jobs WHERE task_key=? AND status IN
                ('queued','transferring','downloading','cleaning')""", (key,)).fetchone()
        if existing:
            return dict(existing, duplicate=True)
        job_id = core.create_transfer_job(candidate, title, action, drive, cleanup, root,
                                           subscription_id=sub_id, task_key=key)
        threading.Thread(target=runner, args=(job_id,), daemon=True).start()
        return core.get_transfer_job(job_id)


@_executor
def run_fetch(job_id: int) -> None:
    """把已经在网盘里的文件（或目录）下载到 NAS，不重新转存。"""
    job = core.get_transfer_job(job_id)
    if not job:
        return
    cfg = core.load_config()
    cfg.update(json_config(job))
    if core.job_canceled(job_id):
        _finalize_canceled_job(job_id, job, cfg)
        return
    removed_partials = 0
    try:
        root = core.safe_job_download_root(job.get("download_root"), cfg)
        core.update_transfer_job(job_id, download_root=str(root), progress=3, message="等待下载")
        if not _wait_download_slot(job_id):
            _finalize_canceled_job(job_id, job, cfg)
            return
        try:
            core.update_transfer_job(job_id, status="downloading", progress=3,
                message="正在从网盘下载到 NAS")
            local = downloads.download_any(job["target_drive"], job["source_url"],
                                           str(job.get("quality") or "") or "file", root, job["title"],
                                           lambda d, t, c: _progress(job_id, d, t, c))
            if local and Path(str(local.get("path") or "")).exists():
                _reconcile_local_fast(job, cfg)
        except Exception:
            if core.job_canceled(job_id):
                try:
                    removed_partials += _cancel_partials(job, cfg)
                except Exception:
                    pass
            raise
        finally:
            downloads.DOWNLOAD_LOCK.release()
        if core.job_canceled(job_id):
            _finalize_canceled_job(job_id, job, cfg, removed_partials)
            return
        if local.get("all_owned"):
            msg = f"本地已有全部 {local.get('skipped_files') or 0} 集，已跳过重复下载"
        else:
            msg = f"已下载到 NAS：{local['files']} 个文件"
        core.update_transfer_job(job_id, local_path=local["path"], progress=100,
            downloaded_bytes=local.get("bytes") or 0,
            message=msg)
        _sync_library(job, cfg)
        core.update_transfer_job(job_id, status="completed", progress=100)
        core.log_activity(f"已从网盘下载到 NAS：{job['title']}，{local.get('files') or 0} 个新增文件")
    except Exception as exc:
        message = str(exc)
        if core.job_canceled(job_id) or "任务已取消" in message:
            _finalize_canceled_job(job_id, job, cfg, removed_partials)
            return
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
    return _submit(candidate, title, "fetch", drive, False, str(root.resolve()), subscription_id, run_fetch)


def cancel_job(job_id: int) -> dict:
    """取消单个排队或运行中的任务，并安全清理该任务所属的未完成分片。"""
    job_id = int(job_id)
    job = core.get_transfer_job(job_id)
    if not job:
        raise ValueError("任务不存在")
    if job.get("status") not in ("queued", "transferring", "downloading", "cleaning"):
        raise ValueError("任务已结束，无需取消")
    cfg = core.load_config()
    lock = _job_lock(job_id)
    if lock.acquire(blocking=False):
        try:
            current = core.get_transfer_job(job_id)
            if not current or current.get("job_uuid") != job.get("job_uuid"):
                raise ValueError("任务不存在")
            if current.get("status") not in ("queued", "transferring", "downloading", "cleaning"):
                return current
            with closing(core.db_connect()) as db:
                db.execute("UPDATE transfer_jobs SET cancel_requested=1 WHERE id=? AND job_uuid=?",
                           (job_id, job["job_uuid"]))
            removed = _cancel_partials(current, cfg)
            temp_state = _cleanup_canceled_temp(current)
            suffix = ""
            if removed:
                suffix += f"，已清理 {removed} 个未完成分片"
            if temp_state == "done":
                suffix += "，已清理临时网盘转存"
            elif current.get("remote_folder") and not current.get("cleanup_requested"):
                suffix += "（网盘转存已完成并保留）"
            message = "任务已取消" + suffix
            cleanup_sql = ",cleanup_status='done'" if temp_state == "done" else ""
            with closing(core.db_connect()) as db:
                db.execute(f"""UPDATE transfer_jobs SET status='error',worker_id='',cancel_requested=1,
                    error=?,message=?{cleanup_sql},updated_at=CURRENT_TIMESTAMP WHERE id=? AND job_uuid=?""",
                           (message, message, job_id, job["job_uuid"]))
            if not current.get("remote_folder") or temp_state == "done":
                core.release_subscription_resource(current.get("subscription_id"), current.get("source_url") or "")
            core.log_activity(f"已取消任务：{job['title']}")
            return core.get_transfer_job(job_id) or current
        finally:
            lock.release()
    with closing(core.db_connect()) as db:
        db.execute("""UPDATE transfer_jobs SET cancel_requested=1,message='正在取消任务…',
            updated_at=CURRENT_TIMESTAMP WHERE id=? AND job_uuid=? AND status IN
            ('queued','transferring','downloading','cleaning')""", (job_id, job["job_uuid"]))
    deadline = time.monotonic() + 1.2
    while time.monotonic() < deadline:
        latest = core.get_transfer_job(job_id)
        if not latest or latest.get("status") in ("error", "completed"):
            return latest or job
        threading.Event().wait(0.05)
    return core.get_transfer_job(job_id) or job


def _requeue_existing_remote_download(job: dict) -> dict | None:
    """复用已完成网盘转存（remote_folder 仍在）的失败任务直接续下，不再重复转存分享。"""
    job_id = int(job["id"])
    with core.JOB_SUBMIT_LOCK, closing(core.db_connect()) as db:
        cur = db.execute("SELECT * FROM transfer_jobs WHERE id=? AND job_uuid=? AND status='error'",
                         (job_id, job["job_uuid"])).fetchone()
        if not cur:
            return None
        if cur["task_key"]:
            active_same = db.execute(
                """SELECT * FROM transfer_jobs WHERE task_key=? AND status IN
                   ('queued','transferring','downloading','cleaning')""",
                (cur["task_key"],),
            ).fetchone()
            if active_same:
                return dict(active_same, duplicate=True)
        db.execute(
            """UPDATE transfer_jobs SET status='queued',cancel_requested=0,worker_id='',
               error='',message='复用已转存网盘目录，重新排队下载',updated_at=CURRENT_TIMESTAMP
               WHERE id=? AND job_uuid=? AND status='error'""",
            (job_id, job["job_uuid"]),
        )
    threading.Thread(target=run_job, args=(job_id,), daemon=True).start()
    return core.get_transfer_job(job_id)


def resume_interrupted_subscription_downloads(sub_id: int) -> int:
    """自动追剧巡检恢复：已转存到网盘但本地下载中断的任务，直接从原 remote_folder 续下。"""
    if not sub_id:
        return 0
    with closing(core.db_connect()) as db:
        rows = db.execute(
            """SELECT * FROM transfer_jobs WHERE subscription_id=? AND action='download'
               AND status='error' AND cancel_requested=0 AND remote_folder<>''
               AND cleanup_status<>'done' AND error NOT LIKE '%片源过大%'
               ORDER BY id ASC LIMIT 5""",
            (int(sub_id),),
        ).fetchall()
    resumed = 0
    for row in rows:
        requeued = _requeue_existing_remote_download(dict(row))
        if requeued and not requeued.get("duplicate"):
            resumed += 1
    return resumed


def retry_job(job_id: int) -> dict:
    job = core.get_transfer_job(job_id)
    if not job or job.get("status") != "error":
        raise ValueError("只有失败或中断的任务可以重试")
    if job["action"] == "fetch":
        return start_fetch(job["target_drive"], job["source_url"], job["quality"], job["title"],
                           job["download_root"], job.get("subscription_id"))
    if (job["action"] == "download" and str(job.get("remote_folder") or "").strip()
            and str(job.get("cleanup_status") or "") != "done"
            and "片源过大" not in str(job.get("error") or "")):
        requeued = _requeue_existing_remote_download(job)
        if requeued:
            return requeued
    return start_job(_candidate(job), job["title"], job["action"], job["target_drive"],
                     bool(job["cleanup_requested"]), job["download_root"], job.get("subscription_id"))


def cancel_subscription_group(job_id: int) -> dict:
    """合并追剧任务卡片取消：一次性取消该追剧下所有排队/运行中的子任务。"""
    job = core.get_transfer_job(int(job_id))
    if not job:
        raise ValueError("任务不存在")
    sub_id = int(job.get("subscription_id") or 0)
    if not sub_id:
        return cancel_job(int(job_id))
    with closing(core.db_connect()) as db:
        rows = db.execute(
            """SELECT id FROM transfer_jobs WHERE subscription_id=?
               AND status IN ('queued','transferring','downloading','cleaning') ORDER BY id ASC""",
            (sub_id,),
        ).fetchall()
    if not rows:
        raise ValueError("任务已结束，无需取消")
    last = job
    for r in rows:
        try:
            last = cancel_job(int(r["id"]))
        except Exception:
            continue
    return last


def retry_subscription_group(job_id: int) -> dict:
    """合并追剧任务卡片重试：一次性重试该追剧下所有失败的子任务。"""
    job = core.get_transfer_job(int(job_id))
    if not job:
        raise ValueError("任务不存在")
    sub_id = int(job.get("subscription_id") or 0)
    if not sub_id:
        return retry_job(int(job_id))
    with closing(core.db_connect()) as db:
        rows = db.execute(
            """SELECT id,error,message FROM transfer_jobs WHERE subscription_id=?
               AND status='error' ORDER BY id ASC""",
            (sub_id,),
        ).fetchall()
    targets = [int(r["id"]) for r in rows
               if not ("片源过大" in f"{r['message'] or ''}{r['error'] or ''}")]
    if not targets:
        return retry_job(int(job_id))
    last = job
    for tid in targets:
        last = retry_job(tid)
    return last


def retry_cleanup(job_id: int) -> dict:
    job = core.get_transfer_job(job_id)
    if not job or job.get("status") != "completed" or not job.get("local_path"):
        raise ValueError("只有已完成下载的任务可以重试清理")
    if job.get("action") == "fetch":
        raise ValueError("fetch 任务下载的是网盘已有文件，不会自动清理云端；如需删除请到网盘操作")
    if not job.get("cleanup_requested") or job.get("cleanup_status") == "done":
        raise ValueError("该任务无需清理")
    local_path = Path(job["local_path"])
    manifest_root = local_path.parent if local_path.is_file() else local_path
    if not localfiles.verify_manifest(manifest_root, job_uuid=str(job.get("job_uuid") or "")):
        raise ValueError("本地文件清单核验失败，不能清理网盘")
    def worker():
        lock = _job_lock(job_id)
        if not lock.acquire(blocking=False):
            return
        try:
            current = core.get_transfer_job(job_id)
            if not current or current["job_uuid"] != job["job_uuid"] or current["status"] != "completed":
                return
            worker_id = uuid.uuid4().hex
            with closing(core.db_connect()) as db:
                db.execute("UPDATE transfer_jobs SET worker_id=?,heartbeat=? WHERE id=? AND job_uuid=?",
                           (worker_id, time.time(), job_id, job["job_uuid"]))
            core._job_context.identity = (job_id, job["job_uuid"], worker_id)
            ok, message = _cleanup(job_id, current["target_drive"], current["remote_folder"],
                                   all_owned=_cleanup_all_owned_for_job(current))
            core.update_transfer_job(job_id, status="completed", cleanup_status="done" if ok else "failed",
                error="" if ok else message, message=("清理完成" if ok else "本地文件仍在，但网盘清理失败：" + message))
        finally:
            core._job_context.identity = None
            lock.release()
    threading.Thread(target=worker, daemon=True).start()
    return core.get_transfer_job(job_id)
