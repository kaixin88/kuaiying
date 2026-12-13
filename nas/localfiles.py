"""Local ownership and verified remote-to-local file inventories."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import core

OWNER = ".kuaiying-owner.json"
MANIFEST = ".kuaiying-files.json"


def is_link(path: Path) -> bool:
    return path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)())


def safe_path(path: Path, root: Path) -> bool:
    """Reject roots themselves and links/junctions anywhere along the path."""
    path, root = path.absolute(), root.absolute()
    try:
        relative = path.relative_to(root)
        if not relative.parts or path.resolve() == root.resolve():
            return False
        current = root
        for part in ("", *relative.parts):
            current = current / part
            if is_link(current):
                return False
        return path.resolve().is_relative_to(root.resolve())
    except (OSError, ValueError):
        return False


def read_json(path: Path) -> dict:
    try:
        if is_link(path):
            return {}
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def mark(path: Path, job: dict, kind="download") -> None:
    existing = read_json(path / OWNER)
    uuids = list(existing.get("job_uuids") or []) if existing.get("app") == "kuaiying" else []
    old_uuid = str(existing.get("job_uuid") or "").strip()
    if old_uuid and old_uuid not in uuids:
        uuids.append(old_uuid)
    new_uuid = str(job.get("job_uuid") or "").strip()
    if new_uuid and new_uuid not in uuids:
        uuids.append(new_uuid)
    core.atomic_json(path / OWNER, {"app": "kuaiying", "kind": kind,
        "job_id": job.get("id"), "job_uuid": new_uuid,
        "job_uuids": uuids[-100:],
        "subscription_id": job.get("subscription_id"), "title": job.get("title") or ""})


def owns_job(owner: dict, job_uuid: str | None) -> bool:
    target = str(job_uuid or "").strip()
    if not target or not isinstance(owner, dict):
        return False
    return owner.get("job_uuid") == target or target in (owner.get("job_uuids") or [])


def find_manifest_root(path: Path, allowed_root: Path) -> Path | None:
    cur = path.parent if path.is_file() else path
    while safe_path(cur, allowed_root):
        if (cur / MANIFEST).is_file() or (cur / OWNER).is_file():
            return cur
        cur = cur.parent
    return None


def legacy_name(name: str, title: str) -> bool:
    base = re.escape(core.safe_filename(title))
    return bool(re.fullmatch(base + r"(?: (?:2160p|1080p|720p|remux))?(?: \([2-9]\d*\))?", name, re.I))


def allocate_names(entries: list[dict], name_key: str, id_key: str) -> list[tuple[dict, str]]:
    """Preserve extensions; all colliding siblings get stable ID-based suffixes."""
    groups = {}
    for item in entries:
        raw = str(item.get(name_key) or "未命名")
        name = core.safe_filename(raw)
        groups.setdefault(name.casefold(), []).append((item, name, raw))
    result, used = [], {OWNER.casefold(), MANIFEST.casefold()}
    for group in sorted(groups.values(), key=lambda g: g[0][1].casefold()):
        for item, name, raw in sorted(group, key=lambda v: (str(v[0].get(id_key)), v[2])):
            identity = str(item.get(id_key) or raw)
            if len(group) > 1 or name.casefold() in used:
                ext = Path(name).suffix
                stem = name[:-len(ext)] if ext else name
                digest = hashlib.sha256(identity.encode()).hexdigest()[:12]
                stem = stem.encode("utf-8")[:220 - len(ext.encode("utf-8"))].decode("utf-8", "ignore")
                name = f"{stem[:max(1, 120 - len(ext) - 13)]}~{digest}{ext}"
            if name.casefold() in used:
                raise RuntimeError("远端文件标识重复，拒绝覆盖本地文件")
            used.add(name.casefold())
            result.append((item, name))
    return result


FAST_HASH_THRESHOLD = 64 * 1024 * 1024
FAST_HASH_SAMPLE = 4 * 1024 * 1024


def digest(path: Path, algorithm="sha256") -> str:
    value = hashlib.new(algorithm)
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def fingerprint(path: Path) -> str:
    """小文件算完整 SHA-256；大视频抽样首/中/尾各 4MB + 大小，避免几十 GB 文件下完后卡在 99% 全盘重读。"""
    size = path.stat().st_size
    if size < FAST_HASH_THRESHOLD:
        return digest(path)
    value = hashlib.sha256(f"size:{size}:".encode())
    with path.open("rb") as source:
        for offset in (0, max(0, (size - FAST_HASH_SAMPLE) // 2), max(0, size - FAST_HASH_SAMPLE)):
            source.seek(offset)
            value.update(source.read(FAST_HASH_SAMPLE))
    return "sample256:" + value.hexdigest()


def save_manifest(destination: Path, files: list[dict], job_uuid: str = "", merge: bool = False) -> dict:
    rows, total, used, identities = [], 0, set(), set()
    tag_uuid = str(job_uuid or "").strip()
    for item in files:
        relative = str(item["relative"])
        target = destination.joinpath(*relative.split("/"))
        key = relative.casefold()
        identity = str(item.get("id") or relative)
        if key in used or identity in identities or not safe_path(target, destination) or not target.is_file():
            raise RuntimeError("下载文件清单不完整或存在路径碰撞，已保留网盘文件")
        used.add(key)
        identities.add(identity)
        stat = target.stat()
        size = stat.st_size
        expected = item.get("size")
        if expected is not None and int(expected) != size:
            raise RuntimeError("下载文件大小与远端清单不一致：" + relative)
        entry = {"id": identity, "relative": relative, "size": size,
                 "mtime_ns": stat.st_mtime_ns, "sha256": fingerprint(target)}
        if tag_uuid:
            entry["job_uuid"] = tag_uuid
        rows.append(entry)
        total += size
    if not rows:
        raise RuntimeError("下载结果为空，已保留网盘文件")
    persisted = list(rows)
    if merge:
        old_data = read_json(destination / MANIFEST)
        kept = []
        for old in (old_data.get("files") or []):
            try:
                rel = str(old["relative"])
                ident = str(old["id"])
                old_target = destination.joinpath(*rel.split("/"))
                if (rel.casefold() in used or ident in identities
                        or not safe_path(old_target, destination) or not old_target.is_file()):
                    continue
                used.add(rel.casefold())
                identities.add(ident)
                kept.append(old)
            except (KeyError, TypeError, OSError):
                continue
        persisted = kept + rows
    core.atomic_json(destination / MANIFEST, {"version": 1, "verified": True, "files": persisted})
    return {"path": str(destination), "files": len(rows), "bytes": total, "verified": True}


def verify_manifest(destination: Path, job_uuid: str = "") -> bool:
    data = read_json(destination / MANIFEST)
    files = data.get("files") or []
    if not data.get("verified") or not files:
        return False
    target_uuid = str(job_uuid or "").strip()
    if target_uuid and any(x.get("job_uuid") for x in files if isinstance(x, dict)):
        scoped = [x for x in files if isinstance(x, dict) and x.get("job_uuid") == target_uuid]
        if scoped:
            files = scoped
    used, identities = set(), set()
    try:
        for item in files:
            relative = str(item["relative"])
            identity = str(item["id"])
            target = destination.joinpath(*relative.split("/"))
            if (relative.casefold() in used or identity in identities
                    or not safe_path(target, destination) or not target.is_file()):
                return False
            used.add(relative.casefold())
            identities.add(identity)
            stat = target.stat()
            if stat.st_size != item["size"]:
                return False
            expected_hash = str(item["sha256"])
            actual_hash = fingerprint(target) if expected_hash.startswith("sample256:") else digest(target)
            if actual_hash != expected_hash:
                return False
    except (OSError, KeyError, TypeError):
        return False
    return True
