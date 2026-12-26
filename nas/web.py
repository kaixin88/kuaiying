#!/usr/bin/env python3
"""快影 NAS 用户网页：搜索、转存、本地下载、追剧与授权。"""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
import re
import secrets
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FutureTimeout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import account
import ai
import auth
import core
import housekeeping
import jobs
import library
import maintenance

BASE_DIR = Path(__file__).resolve().parent
STATIC = BASE_DIR / "static"
TOKEN_FILE = core.DATA_DIR / "ui-token.txt"
SEARCH_CACHE = {}
SEARCH_LOCK = threading.Lock()
# 每次搜索的完整候选池，供「加载更多」翻页；不落盘，重启即清空。
SEARCH_POOLS = {}
POOL_LOCK = threading.Lock()
PAGE_SIZE = 20
POOL_MAX_ROWS = 300
VERIFY_CACHE = {}
VERIFY_LOCK = threading.Lock()
VERIFY_PROGRESS = {}   # 片名 -> [已校验, 总数, 是否结束, 时间戳]
PROGRESS_LOCK = threading.Lock()


def clear_search_state() -> None:
    """网盘授权变化（退出登录/切换账号）后清空短期搜索缓存与候选池。"""
    with SEARCH_LOCK:
        SEARCH_CACHE.clear()
    with POOL_LOCK:
        SEARCH_POOLS.clear()
    with SEARCH_TASK_LOCK:
        SEARCH_TASKS.clear()


def _job_id(route: str) -> int:
    """/api/jobs/<id>/xxx 里的 id 必须是数字；否则给一句人话，不把 Python 报错抛给用户。"""
    try:
        value = int(route.split("/")[3])
    except (IndexError, ValueError):
        raise ValueError("任务编号不正确")
    if value <= 0:
        raise ValueError("任务编号不正确")
    return value


def ui_token() -> str:
    env_token = os.environ.get("KUAIYING_UI_TOKEN", "").strip()
    if len(env_token) >= 32:
        return env_token
    from filelock import FileLock
    with FileLock(TOKEN_FILE.with_suffix(".lock")):
        if TOKEN_FILE.exists():
            value = TOKEN_FILE.read_text(encoding="utf-8").strip()
            if len(value) >= 32:
                os.chmod(TOKEN_FILE, 0o600)
                return value
        value = secrets.token_urlsafe(32)
        TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as target:
            target.write(value)
        return value


def authorized_drives() -> list[str]:
    """资源搜索只查用户已授权的网盘，没授权的不发请求。"""
    drives = []
    for drive in core.DRIVES:
        try:
            if auth.configured(drive):
                drives.append(drive)
        except Exception:
            continue
    return drives


def public_config(cfg: dict) -> dict:
    value = dict(cfg)
    key = str(value.get("ai_api_key") or "")
    value["ai_api_key"] = ""
    value["ai_api_key_set"] = bool(key)
    value["ai_ready"] = ai.configured(cfg)
    value["search_ready"] = bool(cfg.get("search_services") or cfg.get("internal_search_services")
                                  or cfg.get("kuaisou_enabled"))
    value.pop("internal_search_services", None)
    value.pop("search_services", None)
    value.pop("search_services_configured", None)
    for name in list(value):
        if name.startswith("kuaisou_") or name in (
            "quark_human_sim", "quark_dwell_min", "quark_dwell_max",
            "baidu_human_sim", "baidu_dwell_min", "baidu_dwell_max",
        ):
            value.pop(name, None)
    return value


GITHUB_REPO_URL = "https://github.com/kaixin88/kuaiying"
GITHUB_ISSUES_URL = "https://github.com/kaixin88/kuaiying/issues"


def _ver_tuple(text: str) -> tuple[int, ...]:
    nums = [int(x) for x in re.findall(r"\d+", str(text or ""))[:4]]
    return tuple(nums or [0])


def check_app_update() -> dict:
    """按需检查 GitHub 最新版本（仅在用户主动点『检查更新』时请求，后台绝不静默联网轮询）。"""
    import urllib.request
    current = core.VERSION
    latest = ""
    changelog = ""
    release_url = f"{GITHUB_REPO_URL}/releases"
    headers = {"User-Agent": f"kuaiying-nas/{current}", "Accept": "application/vnd.github+json"}
    try:
        req = urllib.request.Request("https://api.github.com/repos/kaixin88/kuaiying/releases/latest", headers=headers)
        with urllib.request.urlopen(req, timeout=8) as resp:
            rel = json.loads(resp.read().decode("utf-8", "replace") or "{}")
        latest = str(rel.get("tag_name") or rel.get("name") or "").lstrip("vV").strip()
        changelog = str(rel.get("body") or "").strip()[:800]
        if rel.get("html_url"):
            release_url = str(rel["html_url"])
    except Exception:
        pass
    if not latest:
        try:
            req = urllib.request.Request(
                "https://raw.githubusercontent.com/kaixin88/kuaiying/main/fnos/package/manifest",
                headers={"User-Agent": f"kuaiying-nas/{current}"},
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                raw_manifest = resp.read().decode("utf-8", "replace")
            for line in raw_manifest.splitlines():
                if line.strip().startswith("version"):
                    latest = line.split("=", 1)[1].strip()
                elif line.strip().startswith("changelog"):
                    changelog = line.split("=", 1)[1].strip()[:800]
        except Exception as exc:
            raise RuntimeError(f"暂时连不上 GitHub 检查更新（可稍后再试或直接访问 {GITHUB_REPO_URL}）：{exc}") from exc
    if not latest:
        raise RuntimeError(f"暂未获取到远端版本号，请直接访问 {GITHUB_REPO_URL} 查看最新更新")
    has_update = _ver_tuple(latest) > _ver_tuple(current)
    if os.environ.get("TRIM_APPDEST"):
        runtime = "fnos"
        hint = "飞牛 fnOS：请前往 GitHub Releases 下载最新 KuaiyingAuto.fpk，在「应用中心 → 手动安装」上传覆盖升级（配置与追剧数据自动保留）。"
    elif Path("/.dockerenv").exists():
        runtime = "docker"
        hint = "Docker 部署：在宿主机项目目录执行 git pull && docker compose up -d --build 即可平滑升级（data 与 downloads 数据保留）。"
    else:
        runtime = "native"
        hint = "原生部署：在项目目录执行 ./install.sh native 即可自动拉取最新代码并重启服务。"
    return {
        "ok": True,
        "current_version": current,
        "latest_version": latest,
        "has_update": has_update,
        "changelog": changelog,
        "release_url": release_url,
        "issues_url": GITHUB_ISSUES_URL,
        "runtime": runtime,
        "upgrade_hint": hint,
    }


def state_payload() -> dict:
    cfg = core.load_config()
    download_error = ""
    try:
        download_root = str(core.download_root_path(cfg))
    except (OSError, ValueError) as exc:
        download_root = cfg.get("download_root") or "downloads"
        download_error = str(exc)
    auth_map = {}
    for drive in core.DRIVES:
        try:
            auth_map[drive] = auth.configured(drive)
        except Exception:
            auth_map[drive] = False
    profiles = account.profiles(auth_map)
    verified = core.auth_verified_map()
    auth_state = {}
    for drive, ok in auth_map.items():
        entry = {"ok": ok, "profile": profiles.get(drive) or {"name": "", "avatar": ""}}
        if drive in verified:
            entry["verified"] = verified[drive]
        auth_state[drive] = entry
    root_probe = core.probe_writable(Path(download_root)) if not download_error else {
        "exists": False, "is_dir": False, "readable": False, "writable": False, "error": download_error}
    return {"version": core.VERSION, "github_url": GITHUB_REPO_URL, "issues_url": GITHUB_ISSUES_URL,
            "config": public_config(cfg), "resolved_download_root": download_root,
            "download_root_error": download_error,
            "download_root_probe": root_probe,
            "download_root_uid": getattr(os, "getuid", lambda: 1000)(),
            "download_root_gid": getattr(os, "getgid", lambda: 1000)(),
            "patrol_running": core.is_patrol_active(),
            # 1.0.50：告诉前端下一次自动巡检的时刻与排期说明，用户不用猜「什么时候会跑」。
            "next_patrol_at": core.get_runtime_flag("next_patrol", ""),
            "patrol_schedule": core.describe_patrol(cfg),
            "auth": auth_state,
            "subscriptions": core.list_subscriptions(), "resources": core.list_resources(),
            "jobs": core.list_display_jobs(),
            "activity": core.list_activity()}


def verify_candidates(items: list[dict], limit: int = 100, workers: int = 3,
                      progress_key: str = "", timeout: float | None = None,
                      preferred_qualities: list[str] | None = None,
                      preferred_drive: str = "") -> list[dict]:
    """并发验活；失效或无法确认的片源直接不展示。结果短期缓存，避免重复请求网盘。

    timeout 到了不再等剩下的检测，先把已确认的返回；未完成的按「待确认」一并展示，
    避免慢网盘把整个搜索响应拖过 30 秒。
    """
    now = time.time()
    items = items[:limit]
    if progress_key:
        with PROGRESS_LOCK:
            stale = [k for k, v in VERIFY_PROGRESS.items() if len(v) >= 4 and now - v[3] > 1800]
            for old in stale:
                VERIFY_PROGRESS.pop(old, None)
            VERIFY_PROGRESS[progress_key] = [0, len(items), False, now]

    def done_one() -> None:
        if not progress_key:
            return
        with PROGRESS_LOCK:
            entry = VERIFY_PROGRESS.get(progress_key)
            if entry:
                entry[0] += 1

    def check(candidate: dict) -> bool:
        if candidate.get("source") == core.SOURCE_KUAISOU and candidate.get("trusted"):
            done_one()
            return True
        signature = core.signature(candidate["pan_type"], candidate["share_url"])
        with VERIFY_LOCK:
            hit = VERIFY_CACHE.get(signature)
        if hit and now - hit[0] < 900:
            done_one()
            return hit[1]
        try:
            ok = core.verify_link(candidate["pan_type"], candidate["share_url"],
                                  candidate.get("passcode") or "")
        except Exception:
            ok = False
        with VERIFY_LOCK:
            VERIFY_CACHE[signature] = (now, ok)
            if len(VERIFY_CACHE) > 5000:
                stale = [k for k, v in VERIFY_CACHE.items() if now - v[0] > 3600]
                for key in stale:
                    VERIFY_CACHE.pop(key, None)
        done_one()
        return ok

    kept = []
    pending = []
    pool = ThreadPoolExecutor(max_workers=workers)
    try:
        futures = {pool.submit(check, item): item for item in items}
        try:
            for future in as_completed(futures, timeout=timeout):
                try:
                    if future.result():
                        kept.append(futures[future])
                except Exception:
                    continue
        except FutureTimeout:
            pending = [item for future, item in futures.items() if not future.done()]
            for future in futures:
                future.cancel()
    finally:
        pool.shutdown(wait=False)
        if progress_key:
            with PROGRESS_LOCK:
                VERIFY_PROGRESS[progress_key] = [(VERIFY_PROGRESS.get(progress_key) or [0, 0])[0],
                                                 len(items), True, time.time()]
    for item in pending:
        item["unverified"] = True
        kept.append(item)
    kept.sort(key=lambda x: core.candidate_sort_key(
        x, preferred_qualities=preferred_qualities, preferred_drive=preferred_drive))
    return kept


def build_search_results(items: list[dict], cfg: dict, progress_key: str = "",
                         verify: bool = True, filter_quality: bool = True,
                         limit: int = 80) -> list[dict]:
    """验活并把可操作片源放进短期缓存（1.0.52：勾选清晰度只作排序偏好，不再过滤掉其他清晰度）。"""
    wanted = list(cfg.get("qualities") or ["1080p"])
    preferred_drive = str(cfg.get("target_drive") or "")
    if verify and cfg.get("verify_links", True):
        items = verify_candidates(items, progress_key=progress_key, timeout=6,
                                  preferred_qualities=wanted if filter_quality else None,
                                  preferred_drive=preferred_drive if filter_quality else "")
    else:
        items = items[:limit]
    result = []
    now = time.time()
    with SEARCH_LOCK:
        expired = [k for k, v in SEARCH_CACHE.items() if now - v[0] > 3600]
        for key in expired:
            SEARCH_CACHE.pop(key, None)
        for candidate in items[:limit]:
            search_id = secrets.token_urlsafe(12)
            SEARCH_CACHE[search_id] = (now, candidate)
            result.append({"id": search_id, "title": candidate.get("title"),
                "raw_title": candidate.get("raw_title"), "quality": candidate.get("quality"),
                "pan": candidate.get("pan_type"), "share_url": candidate.get("share_url"),
                "passcode": candidate.get("passcode") or "", "provider": candidate.get("provider"),
                "coverage_label": core.coverage_label(candidate.get("coverage"),
                                                      candidate.get("raw_title") or ""),
                "size_bytes": candidate.get("size_bytes") or 0,
                "source": candidate.get("source") or "",
                "source_label": core.public_source_label(candidate.get("source"), candidate.get("source_label")),
                "file_count": int(candidate.get("file_count") or 0),
                "checked_at": candidate.get("checked_at") or "",
                **({"unverified": True} if candidate.get("unverified") else {})})
    return result


def _pool_key(title: str, cfg: dict | None = None, mode="full") -> tuple:
    cfg = cfg or core.load_config()
    return (str(core.DB_FILE), re.sub(r"\s+", "", str(title or "")).lower(), mode,
            tuple(sorted(cfg.get("source_drives") or [])), tuple(cfg.get("qualities") or []),
            json.dumps([cfg.get("search_services"), cfg.get("internal_search_services"),
                        cfg.get("kuaisou_enabled", True)], sort_keys=True))


# 搜索在后台线程里跑，HTTP 最多等 SEARCH_WAIT 秒；超时就先回「后台查询中」，
# 用户/前端稍后再查同一个接口即可拿到结果，搜索本身不被响应时限截断。
SEARCH_TASKS: dict[tuple, dict] = {}
SEARCH_TASK_LOCK = threading.Lock()
SEARCH_WAIT = 18
SEARCH_TASK_TTL = 600


def full_search_task(title: str, cfg: dict) -> dict:
    key = _pool_key(title, cfg)
    now = time.time()
    with SEARCH_TASK_LOCK:
        for old in [k for k, v in SEARCH_TASKS.items() if now - v["started"] > SEARCH_TASK_TTL]:
            SEARCH_TASKS.pop(old, None)
        task = SEARCH_TASKS.get(key)
        # 失败/超时的空池不能复用，否则源恢复后同片名会秒回旧空结果。
        if task and not task["done"]:
            return task
        if task and task["done"] and not task.get("error") and not task.get("failed"):
            return task
        task = {"started": now, "done": False, "event": threading.Event(),
                "error": "", "failed": False, "empty": False, "meta": {}}
        SEARCH_TASKS[key] = task

    def work():
        try:
            items, meta = core.aggregate_search(title, cfg, True, include_fast=True)
            meta = dict(meta or {})
            kept_count = pool_store(title, items, verify=True, cfg=cfg)
            task["meta"] = meta
            task["empty"] = kept_count == 0
            task["failed"] = bool(meta.get("warning") or meta.get("errors"))
        except Exception as exc:
            task["error"] = str(exc)
            task["failed"] = True
        finally:
            task["done"] = True
            task["event"].set()

    threading.Thread(target=work, name="search-full", daemon=True).start()
    return task


def pool_store(title: str, rows: list[dict], verify: bool, cfg: dict | None = None) -> int:
    """把一次搜索的全部候选存进池子，返回可用总条数（超过上限只留前 300 条）。"""
    eff_cfg = cfg or core.load_config()
    rows = [x for x in rows if x.get("pan_type") in core.DRIVES
            and core.detect_pan(x.get("share_url") or "") == x.get("pan_type")]
    if verify:
        # 1.0.52：不再按清晰度丢行，只按「勾选清晰度优先、其他清晰度靠后」排序。
        wanted = list(eff_cfg.get("qualities") or ["1080p"])
        preferred_drive = str(eff_cfg.get("target_drive") or "")
        rows.sort(key=lambda r: core.candidate_sort_key(
            r, preferred_qualities=wanted, preferred_drive=preferred_drive))
    rows = rows[:POOL_MAX_ROWS]
    now = time.time()
    with POOL_LOCK:
        for key in [k for k, v in SEARCH_POOLS.items() if now - v["ts"] > 3600]:
            SEARCH_POOLS.pop(key, None)
        SEARCH_POOLS[_pool_key(title, eff_cfg, "full" if verify else "all")] = {
            "rows": rows, "verify": verify, "ts": now, "total": len(rows),
        }
    return len(rows)


def pool_page(title: str, page: int, cfg: dict | None = None, mode="full") -> tuple[list[dict], dict]:
    """按页取候选；验活模式下空页自动往后翻，最多连翻 3 页，避免一整页全失效。"""
    eff_cfg = cfg or core.load_config()
    with POOL_LOCK:
        pool = SEARCH_POOLS.get(_pool_key(title, eff_cfg, mode))
        if pool:
            pool["ts"] = time.time()
    if not pool:
        raise ValueError("搜索结果已过期，请重新搜索后再加载更多")
    page = max(1, int(page))
    total = pool["total"]
    result: list[dict] = []
    for _ in range(3):
        start = (page - 1) * PAGE_SIZE
        rows = pool["rows"][start:start + PAGE_SIZE]
        if not rows:
            break
        result = build_search_results(rows, eff_cfg, verify=pool["verify"], filter_quality=pool["verify"],
                                      limit=PAGE_SIZE, progress_key=title if pool["verify"] else "")
        if not pool["verify"]:
            for row in result:
                row["unverified"] = True
        has_more = start + PAGE_SIZE < total
        if result or not has_more:
            break
        page += 1
    has_more = (page - 1) * PAGE_SIZE + PAGE_SIZE < total
    return result, {"page": page, "total": total, "page_size": PAGE_SIZE, "has_more": has_more}

def storage_overview() -> dict:
    """列出当前进程允许且可用于下载的目录（仅应用自有目录与用户明确授权目录，不含系统临时目录）。"""
    docker = Path("/.dockerenv").exists()
    hint = core.fnos_authorization_hint()
    roots, unauthorized_mounts, seen = [], [], set()
    allowed_bases = core.allowed_download_bases()

    def add(path: str | Path, allow_unlisted: bool = False) -> None:
        try:
            raw_p = Path(path)
            if core._is_link_or_junction(raw_p):
                return
            p = core._safe_resolve(raw_p)
            key = str(p)
            if key in seen or not p.is_dir() or core._is_forbidden_download_base(p, fnos=hint["fnos"]):
                return
            seen.add(key)
            writable = os.access(key, os.W_OK)
            if core.is_path_allowed(raw_p, bases=allowed_bases):
                roots.append({"path": key, "writable": writable})
            elif allow_unlisted:
                unauthorized_mounts.append(key)
        except OSError:
            return

    try:
        add(core.download_root_path())
    except (OSError, ValueError, PermissionError):
        # 旧版本可能存了失效下载目录；存储列表仍要能正常展示可用白名单目录供用户改回。
        pass
    for base in allowed_bases:
        add(base)
    add(core.DATA_DIR)
    if os.name == "nt":
        for letter in "DEFGHIJKLMNOPQRSTUVWXYZ":
            add(f"{letter}:\\", allow_unlisted=True)
    else:
        try:
            for line in Path("/proc/mounts").read_text(encoding="utf-8").splitlines():
                fields = line.split()
                if len(fields) < 3:
                    continue
                mount, fstype = fields[1], fields[2]
                if fstype in {"proc", "sysfs", "devtmpfs", "devpts", "cgroup", "cgroup2",
                              "overlay", "squashfs", "tmpfs", "ramfs", "autofs", "securityfs",
                              "debugfs", "tracefs", "pstore", "bpf", "configfs", "fusectl",
                              "mqueue", "hugetlbfs"}:
                    continue
                if hint["fnos"]:
                    # 飞牛环境下只识别真实的 /vol<数字> 存储卷，绝不扫描宿主机系统或临时目录
                    if not re.fullmatch(r"/vol[1-9]\d*", mount):
                        continue
                else:
                    if mount == "/" or mount.startswith((
                        "/proc", "/sys", "/dev", "/run", "/snap", "/boot",
                        "/usr", "/var", "/etc", "/tmp", "/private", "/root", "/lib", "/bin", "/sbin",
                    )):
                        continue
                    if mount.count("/") > 3:
                        continue
                add(mount, allow_unlisted=True)
        except OSError:
            pass
    roots = sorted(roots, key=lambda x: (not x["writable"], x["path"].count("/"), x["path"]))
    uid = getattr(os, "getuid", lambda: 1000)()
    gid = getattr(os, "getgid", lambda: 1000)()
    sample = ""
    for candidate in list(hint.get("accessible_paths") or []) + sorted(unauthorized_mounts):
        if candidate and candidate not in ("/", "/tmp", "/var/tmp", "/root", "/etc"):
            sample = candidate.rstrip("/") + ("/快影下载" if re.fullmatch(r"/vol[1-9]\d*", candidate) else "")
            break
    current = ""
    try:
        current = str(core.download_root_path())
    except (OSError, ValueError, PermissionError):
        pass
    return {"docker": docker, "uid": uid, "gid": gid, "roots": roots[:30],
            "unauthorized_mounts": sorted(unauthorized_mounts)[:20],
            "fnos": hint["fnos"], "accessible_paths": hint.get("accessible_paths") or [],
            "share_paths": hint.get("share_paths") or [],
            "current_root": current,
            "allow_file": str(core.user_allowed_bases_file()),
            "permission_command": core.suggested_permission_command(current or sample or None, uid, gid),
            "permission_command_sample": core.suggested_permission_command(sample or "/vol1/你的目录/快影下载", uid, gid)}


def mcp_config(base_url: str, token: str) -> dict:
    """给网页生成可直接粘给本地 AI 的 stdio MCP 配置，不新增网络端口。"""
    docker = Path("/.dockerenv").exists()
    script = str(BASE_DIR / "kuaiying.py")
    if docker:
        command, args = "docker", ["exec", "-i", "-e", "KUAIYING_DATA_DIR=/data", "kuaiying",
                                   sys.executable, script, "mcp"]
        install = "快影已内置 MCP，无需单独安装；Docker 容器名按 compose.yaml 默认是 kuaiying。"
    else:
        command, args = sys.executable, [script, "mcp"]
        install = "快影已内置 MCP，无需单独 pip/npm 安装；直接在本机 AI 里添加下面的 MCP 配置。"
    config = {"mcpServers": {"kuaiying": {
        "command": command, "args": args,
        "env": {"KUAIYING_BASE_URL": base_url, "KUAIYING_KEY": token},
    }}}
    config_text = json.dumps(config, ensure_ascii=False, indent=2)
    prompt = f"""你是快影的本地操作助手。快影是一个装在 NAS 上的影视搜索、网盘转存和追剧工具。

请使用名为 kuaiying 的本地 MCP 服务操作它，不要直接改它的数据库或下载目录。{install}

MCP 配置：
```json
{config_text}
```

可用工具：
- get_settings：先看当前设置
- list_storage：查看当前可写的磁盘/目录
- update_settings：修改设置，例如 download_root、save_root、target_drive、subscription_save_mode
- search / add_subscription / list_subscriptions / list_jobs / download_resource / cancel_job

规则：改设置前先 get_settings；改目录前先 list_storage；修改后把变更和当前值告诉用户。不要擅自删除文件或把网页密钥发到公开群。"""
    return {"docker": docker, "install": install, "base_url": base_url, "key": token,
            "config": config_text, "prompt": prompt}


class Handler(BaseHTTPRequestHandler):
    server_version = "Kuaiying/2.0"

    def setup(self):
        super().setup()
        self.connection.settimeout(30)

    def _send(self, status: int, body: bytes, content_type: str = "application/json; charset=utf-8"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def json(self, data, status=200):
        self._send(status, json.dumps(data, ensure_ascii=False).encode())

    def error(self, message, status=400):
        self.json({"error": str(message)}, status)

    def body(self) -> dict:
        try:
            size = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ValueError("Content-Length 必须是非负整数")
        if size < 0 or size > 2_000_000:
            self.close_connection = True
            raise ValueError("请求体大小必须在 0 到 2000000 字节之间")
        if self.headers.get("Transfer-Encoding"):
            raise ValueError("不支持此请求传输格式")
        raw = self.rfile.read(size)
        if len(raw) != size:
            raise ValueError("请求体不完整")
        try:
            value = json.loads(raw or b"{}")
        except (ValueError, UnicodeError):
            raise ValueError("请求体必须是有效 JSON")
        if not isinstance(value, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return value

    def allowed(self) -> bool:
        parsed = urlparse(self.path)
        supplied = parse_qs(parsed.query).get("key", [""])[0]
        header = self.headers.get("Authorization") or ""
        if header.startswith("Bearer "):
            supplied = header[7:]
        if not secrets.compare_digest(str(supplied), ui_token()):
            self.error("访问密钥无效，请输入部署时生成的网页密钥", 401)
            return False
        return True

    def do_GET(self):
        parsed = urlparse(self.path)
        route = parsed.path
        if route in ("/", "/index.html"):
            self._send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
            return
        if route.startswith("/static/"):
            target = (STATIC / route.removeprefix("/static/")).resolve()
            if STATIC.resolve() not in target.parents or not target.is_file():
                self.error("页面资源不存在", 404)
                return
            self._send(200, target.read_bytes(), mimetypes.guess_type(str(target))[0] or "application/octet-stream")
            return
        if route == "/api/health":
            self.json({"ok": True})
            return
        if not self.allowed():
            return
        try:
            if route == "/api/state":
                self.json(state_payload())
            elif route == "/api/auth/preflight":
                qs = parse_qs(parsed.query)
                pan = (qs.get("pan") or qs.get("drive") or [""])[0]
                self.json(auth.preflight(pan))
            elif route == "/api/subscription":
                sub_id = int(parse_qs(parsed.query).get("id", ["0"])[0])
                if not sub_id:
                    raise ValueError("缺少追剧编号")
                data = library.detail(sub_id, refresh=True)
                summary = next((x for x in core.list_subscriptions() if int(x["id"]) == sub_id), {})
                self.json({"ok": True, "subscription": summary or data["subscription"],
                           "files": data["files"], "summary": data["summary"]})
            elif route == "/api/search/progress":
                title = str(parse_qs(parsed.query).get("title", [""])[0])
                with PROGRESS_LOCK:
                    entry = VERIFY_PROGRESS.get(title)
                    progress = {"checked": entry[0], "total": entry[1], "done": entry[2]} if entry else None
                self.json({"progress": progress})
            elif route == "/api/jobs":
                self.json({"jobs": core.list_display_jobs()})
            elif route == "/api/storage":
                self.json(storage_overview())
            elif route == "/api/mcp/config":
                port = int(self.server.server_address[1])
                self.json(mcp_config(f"http://127.0.0.1:{port}", ui_token()))
            elif route == "/api/fs":
                if re.search(r"%25(?:2e|2f|5c|00)", parsed.query or "", re.I):
                    raise PermissionError("路径参数包含不支持的编码序列")
                requested = parse_qs(parsed.query).get("path", [""])[0].strip()
                allowed_bases = core.allowed_download_bases()
                path = core.assert_path_allowed(requested, bases=allowed_bases) if requested else core.download_root_path()
                if not path.is_dir() or core._is_link_or_junction(path):
                    raise ValueError("目录不存在")
                if not os.access(path, os.R_OK):
                    raise PermissionError("这个目录没有读取权限")
                try:
                    children = list(path.iterdir())
                except PermissionError:
                    raise PermissionError("这个目录没有读取权限")
                entries = [
                    {"name": x.name, "path": str(x)}
                    for x in children
                    if not core._is_link_or_junction(x) and x.is_dir() and core.is_path_allowed(x, bases=allowed_bases)
                ]
                entries.sort(key=lambda x: x["name"].lower())
                parent_str = (
                    str(path.parent)
                    if (path.parent != path and core.is_path_allowed(path.parent, bases=allowed_bases))
                    else ""
                )
                self.json({"path": str(path), "parent": parent_str,
                           "directories": entries[:300]})
            else:
                self.error("接口不存在", 404)
        except PermissionError as exc:
            self.error(exc, 403)
        except Exception as exc:
            self.error(exc, 500)

    def do_HEAD(self):
        self.do_GET()

    def do_POST(self):
        if not self.allowed():
            self.close_connection = True
            return
        route = urlparse(self.path).path
        try:
            data = self.body()
            if route == "/api/search":
                title = core.validate_title(data.get("title"))
                cfg = core.load_config()
                drives = authorized_drives()
                douban, douban_error = [], ""
                try:
                    douban = core.douban_search(title)
                    # 「逆徒 漫剧」这种「片名 + 类型」的写法豆瓣搜不到，退到空格前的片名再搜。
                    for variant in core.title_variants(title)[1:]:
                        if douban:
                            break
                        douban = core.douban_search(variant)
                except Exception as exc:
                    douban_error = f"豆瓣搜索暂时不可用：{exc}"
                core.log_activity(f"网页搜索豆瓣：{title}，{len(douban)} 条")
                self.json({"title": title, "douban": douban[:20], "results": [],
                           "douban_error": douban_error, "drives": drives,
                           "resource_error": "" if drives else "还没有授权任何网盘，资源搜索已暂停；先到设置完成授权"})
            elif route == "/api/search/resources/fast":
                title = core.validate_title(data.get("title"))
                cfg = core.load_config()
                drives = authorized_drives()
                if not drives:
                    self.json({"ok": True, "title": title, "results": [], "drives": [],
                               "search_state": "no_auth",
                               "resource_error": "还没有授权任何网盘，资源搜索已暂停；先到设置完成授权"})
                    return
                search_cfg = dict(cfg)
                search_cfg["source_drives"] = drives
                search_cfg["request_timeout"] = min(int(search_cfg.get("request_timeout") or 25), core.MAX_SEARCH_TIMEOUT)
                try:
                    items = [x for x in core.fast_search(title, search_cfg) if x.get("trusted")]
                    result = build_search_results(items, cfg)
                    resource_error = ""
                except Exception as exc:
                    result, resource_error = [], str(exc)
                self.json({"ok": True, "title": title, "results": result, "drives": drives,
                           "search_state": "fast", "resource_error": resource_error})
            elif route == "/api/search/resources":
                title = core.validate_title(data.get("title"))
                cfg = core.load_config()
                drives = authorized_drives()
                search_cfg = dict(cfg)
                search_cfg["source_drives"] = drives
                search_cfg["request_timeout"] = min(int(search_cfg.get("request_timeout") or 25), core.MAX_SEARCH_TIMEOUT)
                if not drives:
                    self.json({"ok": True, "title": title, "results": [], "drives": [],
                               "search_state": "no_auth",
                               "resource_error": "还没有授权任何网盘，资源搜索已暂停；先到设置完成授权"})
                    return
                clean_meta = {}
                page_meta = {"page": 1, "total": 0, "page_size": PAGE_SIZE, "has_more": False}
                search_state = "done"
                try:
                    task = full_search_task(title, search_cfg)
                    task["event"].wait(SEARCH_WAIT)
                    clean_meta = task.get("meta") or {}
                    if not task["done"]:
                        self.json({"ok": True, "title": title, "results": [], "drives": drives,
                                   "searching": True, "search_state": "searching",
                                   "retry_after": 3, "page": 1, "total": 0,
                                   "page_size": PAGE_SIZE, "has_more": False,
                                   "resource_error": "正在后台查询片源，通常 10–30 秒出结果；"
                                                     "稍后会自动刷新，不用重新搜索"})
                        return
                    if task.get("error"):
                        raise RuntimeError(task["error"])
                    result, page_meta = pool_page(title, 1, search_cfg)
                    resource_error = ""
                    if not result:
                        resource_error = str(clean_meta.get("warning") or "")
                        if not resource_error and clean_meta.get("errors"):
                            resource_error = "部分搜索源暂时不可用：" + "；".join(clean_meta["errors"])[:500]
                        if resource_error:
                            search_state = "service_error"
                except Exception as exc:
                    result, resource_error = [], str(exc)
                    search_state = "service_error"
                core.log_activity(f"网页搜索资源：{title}，本轮 {len(result)} 条 / 共 {page_meta['total']} 条")
                self.json({"ok": True, "title": title, "results": result, "drives": drives,
                           "search_state": search_state, "resource_error": resource_error,
                           "clean_meta": clean_meta, **page_meta})
            elif route == "/api/search/resources/status":
                title = core.validate_title(data.get("title"))
                drives = authorized_drives()
                if not drives:
                    self.json({"ok": True, "title": title, "searching": False, "search_state": "no_auth",
                               "results": [], "drives": [], "total": 0, "page": 1, "page_size": PAGE_SIZE,
                               "has_more": False, "resource_error": "还没有授权任何网盘，资源搜索已暂停；先到设置完成授权"})
                    return
                search_cfg = dict(core.load_config(), source_drives=drives)
                key = _pool_key(title, search_cfg)
                with SEARCH_TASK_LOCK:
                    task = SEARCH_TASKS.get(key)
                if not task:
                    with POOL_LOCK:
                        has_pool = key in SEARCH_POOLS
                    if not has_pool:
                        task = full_search_task(title, search_cfg)
                if task and not task["done"]:
                    self.json({"ok": True, "title": title, "searching": True, "search_state": "searching",
                               "results": [], "drives": drives, "total": 0, "page": 1, "page_size": PAGE_SIZE,
                               "has_more": False, "resource_error": "正在后台查询片源，稍后自动显示"})
                    return
                if task and task.get("error"):
                    self.json({"ok": True, "title": title, "searching": False, "search_state": "service_error",
                               "results": [], "drives": drives, "total": 0, "page": 1, "page_size": PAGE_SIZE,
                               "has_more": False, "resource_error": task["error"]})
                    return
                result, page_meta = pool_page(title, 1, search_cfg)
                resource_error = ""
                search_state = "done"
                clean_meta = (task.get("meta") if task else None) or {}
                if not result:
                    resource_error = str(clean_meta.get("warning") or "")
                    if not resource_error and clean_meta.get("errors"):
                        resource_error = "部分搜索源暂时不可用：" + "；".join(clean_meta["errors"])[:500]
                    if resource_error:
                        search_state = "service_error"
                self.json({"ok": True, "title": title, "searching": False, "search_state": search_state,
                           "results": result, "drives": drives, "resource_error": resource_error,
                           "clean_meta": clean_meta, **page_meta})
            elif route == "/api/search/resources/more":
                title = core.validate_title(data.get("title"))
                page = int(data.get("page") or 2)
                search_cfg = dict(core.load_config(), source_drives=authorized_drives())
                result, page_meta = pool_page(title, page, search_cfg, "all" if data.get("mode") == "all" else "full")
                core.log_activity(f"网页加载更多：{title} 第 {page_meta['page']} 页，{len(result)} 条")
                self.json({"ok": True, "title": title, "results": result, **page_meta})
            elif route == "/api/search/resources/all":
                # 「搜不到」时的兜底：不按片名、清晰度过滤，也不验活，把原始命中全倒出来。
                title = core.validate_title(data.get("title"))
                cfg = core.load_config()
                drives = authorized_drives()
                search_cfg = dict(cfg)
                search_cfg["source_drives"] = drives
                search_cfg["request_timeout"] = min(int(search_cfg.get("request_timeout") or 25), core.MAX_SEARCH_TIMEOUT)
                resource_error = ""
                page_meta = {"page": 1, "total": 0, "page_size": PAGE_SIZE, "has_more": False}
                try:
                    rows, resource_error = core.all_results(title, search_cfg)
                    pool_store(title, rows, verify=False, cfg=search_cfg)
                    result, page_meta = pool_page(title, 1, search_cfg, "all")
                except Exception as exc:
                    result, resource_error = [], str(exc)
                core.log_activity(f"网页放出全部结果：{title}，共 {page_meta['total']} 条")
                self.json({"ok": True, "title": title, "results": result, "drives": drives,
                           "resource_error": resource_error, **page_meta})
            elif route == "/api/jobs":
                search_id = str(data.get("id") or "")
                with SEARCH_LOCK:
                    cached = SEARCH_CACHE.get(search_id)
                if not cached:
                    raise ValueError("片源编号不存在或已过期，请重新 search 获取最新 id")
                candidate = cached[1]
                cfg = core.load_config()
                action = str(data.get("action") or "transfer")
                # 分享链接属于哪个网盘，就只能存进同一个网盘；不能套用设置里的默认接收盘。
                drive = str(candidate.get("pan_type") or data.get("drive") or cfg.get("target_drive") or "quark")
                cleanup = bool(data["cleanup"]) if "cleanup" in data else (
                    bool(cfg.get("cleanup_after_download")) and drive != "guangya")
                job = jobs.start_job(candidate, str(data.get("title") or candidate["title"]), action,
                    drive, cleanup, str(data.get("download_root") or ""))
                self.json({"ok": True, "job": job, "duplicate": bool(job.get("duplicate"))})
            elif route == "/api/files/download":
                drive = str(data.get("drive") or "").strip()
                path = str(data.get("path") or "").strip()
                title = str(data.get("title") or "").strip() or Path(path).stem
                mode = "folder" if str(data.get("mode") or "") == "folder" else "file"
                if not path:
                    raise ValueError("缺少网盘文件路径")
                sub_id = int(data.get("subscription_id") or 0) or None
                job = jobs.start_fetch(drive, path, mode, title, str(data.get("download_root") or ""), sub_id)
                self.json({"ok": True, "job": job, "duplicate": bool(job.get("duplicate"))})
            elif route.startswith("/api/jobs/") and route.endswith("/download"):
                job_id = _job_id(route)
                job = core.get_transfer_job(job_id)
                if not job:
                    raise ValueError("任务不存在")
                if not job.get("remote_folder"):
                    raise ValueError("这个任务还没有网盘目录，无法再从网盘下载")
                self.json({"ok": True, "job": jobs.start_fetch(
                    str(job["target_drive"]), str(job["remote_folder"]), "folder", str(job["title"]),
                    str(job.get("download_root") or ""), job.get("subscription_id"))})
            elif route.startswith("/api/jobs/") and route.endswith("/cleanup"):
                job_id = _job_id(route)
                self.json({"ok": True, "job": jobs.retry_cleanup(job_id)})
            elif route.startswith("/api/jobs/") and route.endswith("/cancel"):
                jid = _job_id(route)
                job_res = jobs.cancel_subscription_group(jid) if data.get("merged") else jobs.cancel_job(jid)
                self.json({"ok": True, "job": job_res})
            elif route.startswith("/api/jobs/") and route.endswith("/retry"):
                jid = _job_id(route)
                job_res = jobs.retry_subscription_group(jid) if data.get("merged") else jobs.retry_job(jid)
                self.json({"ok": True, "job": job_res})
            elif route.startswith("/api/jobs/") and route.endswith("/delete"):
                job_id = _job_id(route)
                if not data.get("confirm"):
                    raise ValueError("请选择删除范围后再确认")
                scope = str(data.get("scope") or "all")
                del_res = (library.delete_subscription_job_group(job_id, scope)
                           if data.get("merged") else library.delete_job_files(job_id, scope))
                self.json({"ok": True, "result": del_res})
            elif route == "/api/cleanup/scan":
                cfg = core.load_config()
                root = core.download_root_path(cfg)
                result = maintenance.scan(root, int(cfg.get("partial_min_age_hours") or 24))
                self.json({"ok": True, "scan": result})
            elif route == "/api/cleanup/clean":
                cfg = core.load_config()
                mode = str(data.get("mode") or "")
                if not data.get("confirm"):
                    raise ValueError("请先预览并确认后再清理")
                result = maintenance.clean(core.download_root_path(cfg), mode, True,
                                           int(cfg.get("partial_min_age_hours") or 24))
                core.log_activity(f"本地清理：{mode}，删除 {result['removed']} 个文件，"
                                  f"释放 {result['removed_bytes'] / 1048576:.1f} MB")
                core.checkpoint_db()
                self.json({"ok": True, "result": result})
            elif route == "/api/cleanup/tasks":
                if not data.get("confirm"):
                    raise ValueError("请先确认再清理任务记录")
                result = housekeeping.clean_jobs(int(data.get("keep_days") or 0))
                core.log_activity(f"任务清理：删除 {result['deleted']} 条已结束任务")
                self.json({"ok": True, "result": result})
            elif route == "/api/cleanup/residue/scan":
                self.json({"ok": True, "scan": housekeeping.scan(core.load_config())})
            elif route == "/api/cleanup/residue":
                result = housekeeping.clean_residue(core.load_config(), bool(data.get("confirm")))
                core.log_activity(
                    f"残留清理：孤儿记录 {result['files'] + result['resources'] + result['shares']} 条、"
                    f"临时目录 {result['temp_dirs']} 个，回收 {result['freed_bytes'] / 1048576:.1f} MB")
                self.json({"ok": True, "result": result})
            elif route == "/api/patrol/run":
                # 1.0.50：用户手动触发一轮巡检（不必等下次排期）；已在跑就登记补跑，不并发两份。
                busy = core.is_patrol_active()
                core.trigger_run_now()
                self.json({"ok": True, "started": True, "already_running": bool(busy)})
            elif route == "/api/cleanup/reset":
                clear_cloud = bool(data.get("clear_cloud"))
                result = housekeeping.reset_records(str(data.get("phrase") or ""),
                                                    bool(data.get("confirm")),
                                                    clear_cloud=clear_cloud)
                # 1.0.43：文案必须跟实际动作一致，没勾云端清空时不能写「并清空快影网盘目录」。
                if clear_cloud:
                    core.log_activity(
                        f"已重置业务数据并清空快影网盘目录（云端清理 {result.get('cloud_deleted', 0)} 项，网盘授权保留）")
                else:
                    core.log_activity("已重置本机业务数据（未改动网盘内容，网盘授权与设置保留）")
                core.checkpoint_db()
                self.json({"ok": True, "result": result})
            elif route == "/api/update/check":
                self.json(check_app_update())
            elif route == "/api/ai/test":
                cfg = core.load_config()
                if not ai.configured(cfg):
                    raise ValueError("请先启用 AI 清洗并填写接口地址、模型和 Key")
                started = time.time()
                reply = ai.chat(cfg, [{"role": "user", "content": "只回复两个字：可用"}],
                                timeout=min(45, int(cfg.get("ai_timeout") or 30)))
                self.json({"ok": True, "reply": reply[:200], "model": cfg.get("ai_model") or "",
                           "elapsed_ms": int((time.time() - started) * 1000)})
            elif route == "/api/settings":
                # 锁覆盖读取、校验和写回，避免与其它设置请求/首次授权互相覆盖。
                with core.CONFIG_LOCK:
                    self.save_settings(data)
            elif route == "/api/fs/mkdir":
                raw_parent = str(data.get("parent") or "").strip()
                if not raw_parent:
                    raise ValueError("缺少父目录路径")
                allowed_bases = core.allowed_download_bases()
                parent = core.assert_path_allowed(raw_parent, bases=allowed_bases)
                raw_name = str(data.get("name") or "").strip()
                if (not raw_name or raw_name in (".", "..")
                        or any(ch in raw_name for ch in ("/", "\\", "\x00"))
                        or ".." in raw_name
                        or re.search(r"%(?:2e|2f|5c|00)", raw_name, re.I)):
                    raise ValueError("文件夹名称不合法")
                name = core.safe_filename(raw_name, "")
                if not parent.is_dir() or core._is_link_or_junction(parent) or not name:
                    raise ValueError("父目录或文件夹名称不正确")
                if not os.access(parent, os.W_OK):
                    raise PermissionError("当前目录没有写入权限")
                target = parent / name
                if core._is_link_or_junction(target):
                    raise PermissionError("不允许操作符号链接")
                core.assert_path_allowed(target, bases=allowed_bases)
                target.mkdir(exist_ok=False)
                resolved_target = core.assert_path_allowed(target, bases=allowed_bases)
                self.json({"ok": True, "path": str(resolved_target)})
            elif route == "/api/subscriptions":
                if data.get("action") == "remove":
                    core.remove_subscription(int(data["id"]))
                    self.json({"ok": True, "run_now": False})
                else:
                    title = core.validate_title(data.get("title"))
                    sub_id = core.add_subscription(title, douban_id=str(data.get("douban_id") or ""),
                                                   cover=str(data.get("cover") or ""), meta=str(data.get("meta") or ""),
                                                   episode_total=0,
                                                   media_type=str(data.get("media_type") or data.get("kind") or ""))
                    core.trigger_run_now()
                    self.json({"ok": True, "id": sub_id, "run_now": "queued"})
            elif route == "/api/subscription/clean":
                sub_id = int(data.get("id") or 0)
                if not sub_id:
                    raise ValueError("缺少追剧编号")
                if not data.get("confirm"):
                    raise ValueError("请确认后再清理重复集")
                self.json({"ok": True, "result": library.clean(sub_id)})
            elif route == "/api/auth/logout":
                pan = str(data.get("pan") or data.get("drive") or "").strip()
                if not data.get("confirm"):
                    raise ValueError("请确认后再解除本机授权")
                auth.logout(pan)
                clear_search_state()
                core.log_activity(f"设置页解除{core.DRIVE_NAMES.get(pan, pan)}本机授权")
                self.json({"ok": True})
            elif route == "/api/auth/cookie":
                pan = str(data.get("pan") or data.get("drive") or "").strip()
                cookie = str(data.get("cookie") or "").strip()
                if pan not in ("quark", "baidu"):
                    raise ValueError("该网盘不使用 Cookie 授权")
                verified = bool(account.validate_cookie(pan, cookie).get("name"))
                if not verified:
                    raise ValueError("Cookie 验证失败，现有授权已保留，请重新获取")
                core.save_drive_cookie(pan, cookie)
                core.mark_auth_verified(pan, True)
                account.forget(pan)
                auth.trigger_auth_test_save(pan)
                clear_search_state()
                self.json({"ok": True, "verified": True})
            elif route == "/api/auth/qr/start":
                pan = str(data.get("pan") or data.get("drive") or "").strip()
                session_id = auth.start_qr(pan)
                self.json({"ok": True, "session_id": session_id})
            elif route == "/api/auth/qr/check":
                session = auth.get_session(str(data.get("session_id") or ""))
                session["ok"] = session.get("state") == "success"
                if session["ok"]:
                    clear_search_state()
                self.json(session)
            else:
                self.error("接口不存在", 404)
        except PermissionError as exc:
            self.error(exc, 403)
        except Exception as exc:
            self.error(exc, 400)

    def save_settings(self, data):
        cfg = core.load_config()
        previous_target = cfg["target_drive"]
        allowed = {"source_drives", "target_drive", "qualities", "search_services", "save_root",
                   "download_root", "download_threads", "cleanup_after_download", "subscription_save_mode",
                   "interval_minutes", "verify_sample", "auto_clean_partials", "partial_min_age_hours",
                   "quiet_hours_enabled", "quiet_hours_start", "quiet_hours_end",
                   "random_minute_enabled", "random_minute",
                   "same_name_sync",
                   "ai_base_url", "ai_model", "ai_clean_enabled", "ai_api_key", "ai_min_candidates", "ai_timeout"}
        for key in allowed:
            if key not in data:
                continue
            value = data[key]
            if key in ("source_drives", "qualities"):
                value = value if isinstance(value, list) else []
            elif key == "search_services":
                value = [str(x).strip() for x in (value if isinstance(value, list) else str(value).splitlines()) if str(x).strip()]
                value = core.dedupe_search_services([x for x in value if not core.is_local_search_service(x)])
            elif key in ("cleanup_after_download", "auto_clean_partials", "ai_clean_enabled",
                         "quiet_hours_enabled", "random_minute_enabled", "same_name_sync"):
                value = bool(value)
            elif key in ("quiet_hours_start", "quiet_hours_end"):
                try:
                    value = int(value)
                except (TypeError, ValueError):
                    raise ValueError("免打扰起止时间必须是 0–23 的整数小时")
                if not 0 <= value <= 23:
                    raise ValueError("免打扰起止时间必须在 0–23 点之间")
            elif key == "random_minute":
                # 空 / -1 / "auto" = 交给程序随机抽一个并固定下来
                if value in (None, "", "auto", -1, "-1"):
                    value = -1
                else:
                    try:
                        value = int(value)
                    except (TypeError, ValueError):
                        raise ValueError("随机巡检分钟必须是 0–59 的整数（留空则自动抽取）")
                    if not 0 <= value <= 59:
                        raise ValueError("随机巡检分钟必须在 0–59 之间（留空则自动抽取）")
            elif key == "download_threads":
                try:
                    value = int(value)
                except (TypeError, ValueError):
                    raise ValueError("每文件分片数必须是整数 4、5 或 6")
                if value not in (4, 5, 6):
                    raise ValueError("每文件分片数只能是 4、5 或 6 段")
            elif key == "interval_minutes":
                try:
                    value = int(value)
                except (TypeError, ValueError):
                    raise ValueError("追剧间隔必须是整数分钟")
                if value < core.MIN_INTERVAL_MINUTES:
                    raise ValueError(f"追剧间隔最小 {core.MIN_INTERVAL_MINUTES} 分钟")
            elif key in ("verify_sample", "partial_min_age_hours", "ai_min_candidates", "ai_timeout"):
                try:
                    value = max(1, int(value))
                except (TypeError, ValueError):
                    raise ValueError(f"{key} 必须是正整数")
            elif key == "download_root":
                value = str(value).strip()
                if not value:
                    raise ValueError("下载目录不能为空；先调用 list_storage 选一个可写目录")
            else:
                value = str(value).strip()
            if key == "ai_api_key" and not value:
                continue
            cfg[key] = value
        if str(data.get("target_drive") or "") and cfg["target_drive"] != previous_target:
            cfg["source_drives"] = [cfg["target_drive"]]
            cfg["first_drive"] = cfg["target_drive"]
        if not cfg["source_drives"] or any(p not in core.DRIVES for p in cfg["source_drives"]):
            raise ValueError("至少选择一个有效来源网盘")
        if cfg["target_drive"] not in core.DRIVES:
            raise ValueError("接收转存的网盘不正确")
        if not cfg["qualities"] or any(q not in core.QUALITY_RANK for q in cfg["qualities"]):
            raise ValueError("至少选择一个有效清晰度")
        if cfg.get("subscription_save_mode") not in ("cloud", "local"):
            raise ValueError("追剧默认保存位置不正确")
        base = str(cfg.get("ai_base_url") or "").strip().rstrip("/")
        if base and not base.startswith(("http://", "https://")):
            raise ValueError("AI 接口地址必须以 http:// 或 https:// 开头")
        cfg["ai_base_url"] = base
        cfg["ai_model"] = str(cfg.get("ai_model") or "").strip()
        if cfg.get("ai_clean_enabled"):
            if not (cfg.get("ai_base_url") and cfg.get("ai_model") and cfg.get("ai_api_key")):
                raise ValueError("启用 AI 清洗需要填写接口地址、模型和 API Key")
        save_root = str(cfg.get("save_root") or "").strip()
        if not save_root.startswith("/") or ".." in save_root.split("/"):
            raise ValueError("网盘保存目录必须是以 / 开头的绝对路径")
        cfg["save_root"] = save_root.rstrip("/") or "/快影自动追剧"
        if cfg.get("download_root"):
            cfg["download_root"] = core.validate_download_root(cfg["download_root"])
            try:
                core.resolve_download_root_dir(cfg["download_root"], cfg=cfg, create=True)
            except OSError as exc:
                raise ValueError(f"下载目录无法使用：{cfg['download_root']}。请确认这个目录存在，且允许本应用写入（{exc.strerror or exc}）")
        # 刚开启随机分钟但还没抽过号：保存时就抽好并写进配置，页面马上能显示具体分钟。
        if cfg.get("random_minute_enabled", True) and core._minute_or_auto(cfg.get("random_minute")) < 0:
            cfg["random_minute"] = core.patrol_minute(dict(cfg), persist=False)
        core.save_config(cfg)
        clear_search_state()
        self.json({"ok": True, "resolved_download_root": str(core.download_root_path(cfg))})

    def log_message(self, fmt, *args):
        message = re.sub(r"([?&]key=)[^&\s\"]+", r"\1[redacted]", fmt % args)
        print(f"[{self.log_date_time_string()}] {self.address_string()} {message}", flush=True)
        core.maybe_rotate_log()


def adopt_first_drive() -> None:
    """老用户升级：只授权了一个网盘时，把它当作默认接收盘与唯一来源。"""
    try:
        cfg = core.load_config()
        if cfg.get("first_drive"):
            return
        drives = [d for d in core.DRIVES if auth.configured(d)]
        if len(drives) == 1:
            core.remember_first_drive(drives[0])
    except Exception:
        pass


def serve(host: str = "127.0.0.1", port: int = 8765):
    token = ui_token()
    adopt_first_drive()
    jobs.recover_interrupted(grace_seconds=10)
    jobs.start_recovery_service()
    core.log_activity("NAS 用户网页已启动")
    print(f"快影用户网页：http://127.0.0.1:{port}/ （访问密钥见 {TOKEN_FILE}）", flush=True)
    ThreadingHTTPServer((host, port), Handler).serve_forever()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    serve(args.host, args.port)


if __name__ == "__main__":
    main()
