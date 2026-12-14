"""版本升级后的收尾清理：老化任务、孤儿记录、下载目录残留，以及「只保留授权」的重置。

这里只动三类东西：库里的业务记录、本应用自己在下载根下建的临时目录、SQLite 的空闲页。
网盘授权（data/auth）和设置（config.json）任何一项都不会被碰。
"""
from __future__ import annotations

import shutil
import time
from pathlib import Path

import core
import localfiles
import maintenance
from contextlib import closing

FINISHED = ("completed", "error")
TEMP_DIR_HOURS = 24


def clean_jobs(keep_days: int = 0) -> dict:
    """删掉已结束（完成/失败）的任务记录；keep_days>0 时只删更早的。"""
    db = core.db_connect()
    if int(keep_days or 0) > 0:
        cur = db.execute("""DELETE FROM transfer_jobs WHERE status IN ('completed','error')
          AND updated_at < datetime('now', ?)""", (f"-{int(keep_days)} days",))
    else:
        cur = db.execute("DELETE FROM transfer_jobs WHERE status IN ('completed','error')")
    deleted = int(cur.rowcount or 0)
    db.commit()
    return {"deleted": deleted}


def _temp_dirs(cfg: dict) -> list[dict]:
    """只回收有归属标记、任务已失效且整棵目录过期的 staging。"""
    try:
        root = core.download_root_path(cfg)
    except (OSError, ValueError):
        return []
    out = []
    if not root.is_dir():
        return out
    deadline = time.time() - TEMP_DIR_HOURS * 3600
    for path in root.iterdir():
        if not path.is_dir() or not localfiles.safe_path(path, root):
            continue
        owner = localfiles.read_json(path / localfiles.OWNER)
        if owner.get("app") != "kuaiying" or owner.get("kind") != "staging" or not owner.get("job_uuid"):
            continue
        with closing(core.db_connect()) as db:
            job = db.execute("SELECT status FROM transfer_jobs WHERE job_uuid=?", (owner["job_uuid"],)).fetchone()
        if job and job["status"] not in FINISHED:
            continue
        import jobs
        worker_lock = jobs._job_lock(int(owner.get("job_id") or 0))
        if not worker_lock.acquire(blocking=False):
            continue
        worker_lock.release()
        try:
            mtime = path.stat().st_mtime
            entries = list(path.rglob("*"))
            if any(localfiles.is_link(f) for f in entries):
                continue
            files = [f for f in entries if f.is_file()]
            # 完整媒体以及未知用户文件始终保留。
            if any(f.name != localfiles.OWNER and not maintenance.is_partial(f.name) for f in files):
                continue
            mtime = max([mtime] + [f.stat().st_mtime for f in entries])
            size = sum(f.stat().st_size for f in files)
        except OSError:
            continue
        if mtime <= deadline:
            out.append({"path": str(path), "bytes": size, "mtime": int(mtime)})
    return out


def _count(db, sql: str) -> int:
    return int(db.execute(sql).fetchone()[0])


def clean_owned_partials(cfg: dict | None = None) -> dict:
    """清掉本应用自己的 staging/下载目录里的 .part，不碰完整媒体和用户目录。

    重置记录会先删任务行，之后仍可能留下执行器中断产生的孤儿分片；
    这里按 .kuaiying-owner.json 的 app/kind 标记回收，不认识的文件一律保留。
    """
    cfg = cfg or core.load_config()
    try:
        root = core.download_root_path(cfg)
    except (OSError, ValueError):
        return {"removed": 0, "bytes": 0}
    removed = 0
    freed = 0
    if not root.is_dir():
        return {"removed": removed, "bytes": freed}
    try:
        owners = list(root.rglob(localfiles.OWNER))
    except OSError:
        return {"removed": removed, "bytes": freed}
    for owner_file in owners:
        folder = owner_file.parent
        try:
            if not localfiles.safe_path(folder, root):
                continue
            owner = localfiles.read_json(owner_file)
            if owner.get("app") != "kuaiying" or owner.get("kind") not in ("download", "staging"):
                continue
            for path in folder.rglob("*.part"):
                try:
                    if not localfiles.safe_path(path, folder) or not path.is_file():
                        continue
                    size = path.stat().st_size
                    path.unlink()
                    removed += 1
                    freed += size
                except OSError:
                    continue
        except OSError:
            continue
    return {"removed": removed, "bytes": freed}


def scan(cfg: dict | None = None) -> dict:
    """检查残留：孤儿记录、已结束任务、临时目录、库文件大小。"""
    cfg = cfg or core.load_config()
    db = core.db_connect()
    orphans = {
        "files": _count(db, "SELECT COUNT(*) FROM subscription_files "
                            "WHERE subscription_id NOT IN (SELECT id FROM subscriptions)"),
        "resources": _count(db, "SELECT COUNT(*) FROM resources "
                                "WHERE subscription_id NOT IN (SELECT id FROM subscriptions)"),
        "shares": _count(db, "SELECT COUNT(*) FROM own_shares "
                             "WHERE resource_id NOT IN (SELECT id FROM resources)"),
        "job_links": _count(db, "SELECT COUNT(*) FROM transfer_jobs WHERE subscription_id IS NOT NULL "
                                "AND subscription_id NOT IN (SELECT id FROM subscriptions)"),
    }
    finished = _count(db, "SELECT COUNT(*) FROM transfer_jobs WHERE status IN ('completed','error')")
    temp_dirs = _temp_dirs(cfg)
    sizes = {"db_bytes": 0, "wal_bytes": 0}
    for key, suffix in (("db_bytes", ""), ("wal_bytes", "-wal")):
        path = Path(str(core.DB_FILE) + suffix)
        try:
            sizes[key] = path.stat().st_size
        except OSError:
            sizes[key] = 0
    return {"orphans": orphans, "finished_jobs": finished, "temp_dirs": temp_dirs,
            "temp_dir_count": len(temp_dirs), "temp_dir_bytes": sum(x["bytes"] for x in temp_dirs),
            **sizes}


def clean_residue(cfg: dict | None = None, confirm: bool = False) -> dict:
    """清孤儿记录 + 断开指向已删订阅的任务 + 删 24h 没动的临时目录 + VACUUM 回收空间。"""
    if not confirm:
        raise ValueError("请先检查残留并确认后再清理")
    cfg = cfg or core.load_config()
    before = scan(cfg)
    db = core.db_connect()
    removed = {"files": 0, "resources": 0, "shares": 0, "job_links": 0, "temp_dirs": 0, "temp_bytes": 0}
    with core.transaction(db):
        for key, sql in (
            ("files", "DELETE FROM subscription_files WHERE subscription_id NOT IN (SELECT id FROM subscriptions)"),
            ("resources", "DELETE FROM resources WHERE subscription_id NOT IN (SELECT id FROM subscriptions)"),
            ("shares", "DELETE FROM own_shares WHERE resource_id NOT IN (SELECT id FROM resources)"),
        ):
            removed[key] = int(db.execute(sql).rowcount or 0)
        removed["job_links"] = int(db.execute(
            "UPDATE transfer_jobs SET subscription_id=NULL WHERE subscription_id IS NOT NULL "
            "AND subscription_id NOT IN (SELECT id FROM subscriptions)").rowcount or 0)
    for item in before["temp_dirs"]:
        path = Path(item["path"])
        # 删除时重新核对，避免预览后开始写入/恢复执行的目录被删除。
        if str(path) not in {x["path"] for x in _temp_dirs(cfg)}:
            continue
        try:
            shutil.rmtree(path)
        except OSError:
            continue
        removed["temp_dirs"] += 1
        removed["temp_bytes"] += int(item.get("bytes") or 0)
    try:
        db.execute("VACUUM")
    except Exception:
        pass
    db.close()
    removed["freed_bytes"] = max(0, before["db_bytes"] + before["wal_bytes"] - _db_total())
    return removed


def _db_total() -> int:
    total = 0
    for suffix in ("", "-wal"):
        try:
            total += Path(str(core.DB_FILE) + suffix).stat().st_size
        except OSError:
            continue
    return total


def clear_cloud_save_roots(cfg: dict | None = None) -> dict:
    """清空已授权网盘里快影专属目录（如 /快影自动追剧）内的全部文件与子文件夹，保留目录壳本身，绝不触碰根目录。"""
    cfg = cfg or core.load_config()
    save_root = "/" + str(cfg.get("save_root") or "/快影自动追剧").strip().strip("/")
    roots: list[str] = []
    for candidate in (save_root, "/快影自动追剧/临时下载"):
        norm = "/" + str(candidate or "").replace("\\", "/").strip("/")
        parts = [p for p in norm.split("/") if p]
        if not parts or ".." in parts:
            continue
        if any(norm == existing or norm.startswith(existing + "/") for existing in roots):
            continue
        roots.append(norm)

    import auth
    import library
    total_deleted = 0
    by_drive: dict[str, int] = {}
    notes: list[str] = []

    if auth.configured("quark"):
        cookie = str((core.load_auth().get("quark") or {}).get("cookie") or "").strip()
        if cookie:
            qclient = None
            try:
                from drives.quark_cli import QuarkClient
                qclient = QuarkClient(cookie=cookie, timeout=12.0)
                q_removed = 0
                for folder in roots:
                    fid = library._find_folder(qclient, folder)
                    if not fid or fid == "0":
                        continue
                    children = library._children(qclient, fid)
                    child_fids = [str(x["fid"]) for x in children if x.get("fid") and str(x["fid"]) != "0"]
                    if child_fids:
                        q_removed += library._delete_cloud(qclient, child_fids)[0]
                by_drive["quark"] = q_removed
                total_deleted += q_removed
            except Exception as exc:
                notes.append(f"夸克网盘目录清空未完成：{core.humanize_drive_error(str(exc))}")
            finally:
                if qclient is not None:
                    try:
                        qclient.client.close()
                    except Exception:
                        pass

    if auth.configured("baidu"):
        cookie = str((core.load_auth().get("baidu") or {}).get("cookie") or "").strip()
        if cookie:
            try:
                from baidu_share import Baidu
                bclient = Baidu(cookie)
                b_removed = 0
                for folder in roots:
                    try:
                        entries = bclient.list_own(folder)
                    except FileNotFoundError:
                        continue
                    child_paths = []
                    for item in entries or []:
                        name = str(item.get("server_filename") or "").strip()
                        full = str(item.get("path") or (folder.rstrip("/") + "/" + name)).strip()
                        if full.startswith(folder.rstrip("/") + "/") and full != folder.rstrip("/"):
                            child_paths.append(full)
                    if child_paths:
                        b_removed += library._baidu_delete(bclient, child_paths, folder)
                by_drive["baidu"] = b_removed
                total_deleted += b_removed
            except Exception as exc:
                notes.append(f"百度网盘目录清空未完成：{core.humanize_drive_error(str(exc))}")

    if auth.configured("guangya"):
        notes.append("光鸭网盘官方接口暂不支持删除文件，请到光鸭客户端手动清空快影目录")

    return {
        "cloud_deleted": total_deleted,
        "cloud_roots": roots,
        "cloud_by_drive": by_drive,
        "cloud_notes": notes,
    }


def reset_records(phrase: str = "", confirm: bool = False, clear_cloud: bool = False) -> dict:
    """清空全部追剧、片源、任务、活动记录；clear_cloud=True 时同时清空已授权网盘里快影保存目录内的内容。

    网盘账号授权与设置保留；NAS 本地的完整下载视频默认保留（可在下载目录清理里单独处理）。
    云端删除属于破坏性动作，必须由调用方显式传入 clear_cloud=True（网页端在用户输入「清空」并确认后传 true）。
    """
    if not confirm or str(phrase or "").strip() != "清空":
        raise ValueError("这是不可撤销的清空操作：请在输入框里打「清空」再点确认")
    cfg = core.load_config()
    # 提交与重置共用跨进程锁；先请求停止并等待活动执行器释放锁，
    # 等待成功后才删除任务和业务记录，避免留下仍在运行的孤儿执行器。
    with core.JOB_SUBMIT_LOCK:
        with closing(core.db_connect()) as db:
            counts = {
                "subscriptions": _count(db, "SELECT COUNT(*) FROM subscriptions"),
                "files": _count(db, "SELECT COUNT(*) FROM subscription_files"),
                "resources": _count(db, "SELECT COUNT(*) FROM resources"),
                "jobs": _count(db, "SELECT COUNT(*) FROM transfer_jobs"),
                "activity": _count(db, "SELECT COUNT(*) FROM activity"),
            }
            active_rows = db.execute("""SELECT id,job_uuid,local_path,download_root FROM transfer_jobs
                WHERE status IN ('queued','transferring','downloading','cleaning')""").fetchall()
            db.execute("""UPDATE transfer_jobs SET cancel_requested=1 WHERE status IN
                ('queued','transferring','downloading','cleaning')""")
            db.commit()
        if active_rows:
            core.settle_job_rows(active_rows)
        # 等待执行器期间部分任务可能已正常完成/失败；只收敛仍为活动态的任务。
        with closing(core.db_connect()) as db:
            remaining = db.execute("""SELECT id,job_uuid,local_path,download_root FROM transfer_jobs
                WHERE status IN ('queued','transferring','downloading','cleaning')""").fetchall()
        if remaining:
            core.settle_job_rows(remaining)
        with closing(core.db_connect()) as db, core.transaction(db):
            for table in ("transfer_jobs", "own_shares", "resources", "subscription_files", "subscriptions", "activity", "runtime_flags"):
                db.execute(f"DELETE FROM {table}")
        partials = clean_owned_partials(cfg)
    cloud_info = clear_cloud_save_roots(cfg) if clear_cloud else {
        "cloud_deleted": 0, "cloud_roots": [], "cloud_by_drive": {}, "cloud_notes": []
    }
    counts["partials_removed"] = int(partials["removed"])
    counts["partials_bytes"] = int(partials["bytes"])
    counts.update(cloud_info)
    return counts
