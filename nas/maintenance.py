#!/usr/bin/env python3
"""NAS 下载目录的保守清理：残留分片自动扫，重复集只在预览后手动删。

借鉴 smartdl 的安全边界：
- 只删「未完成分片」和「同剧同集里明显更小的重复文件」；
- 24 小时新鲜度保护，正在写的文件不碰；
- 删除前逐条复验路径、大小、时间，删后复查确认消失；
- 去重永远保留体积最大的那份，体积接近 20% 内不删，避免误删不同版本。
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

PARTIAL_MARKS = (".part", ".qkpart", ".tmp", ".!qb", ".aria2", ".downloading", ".crdownload")
MEDIA_EXTS = {".mkv", ".mp4", ".avi", ".mov", ".ts", ".m2ts", ".wmv", ".flv", ".webm", ".rmvb", ".rm"}
MIN_MEDIA_BYTES = 5 * 1024 * 1024
DEDUPE_RATIO = 0.8
MAX_PREVIEW = 200


def is_partial(name: str) -> bool:
    low = (name or "").lower()
    return any(low.endswith(mark) or (mark + ".") in low for mark in PARTIAL_MARKS)


def _normalize(text: str) -> str:
    value = str(text or "").lower()
    value = re.sub(r"https?://\S+", " ", value)
    value = re.sub(r"[\[\]【】()（）{}<>《》]", " ", value)
    return re.sub(r"[\s._·・:：\-]+", "", value)


_RESOLUTION_NUMBERS = {360, 480, 540, 576, 720, 1080, 1440, 2160, 4320}


def _is_noise_number(value: str, match: re.Match) -> bool:
    """分辨率、年份、编码、评分、声道这类数字不能当成集数：2160p / 1080 / 2026 / H265 / 9.0分 / 5.1。"""
    raw = match.group(0)
    number = int(raw)
    after = value[match.end():]
    tail = after[:6].lower()
    if tail.startswith(("p", "i", "bit", "k", "fps", "hz", "ch", "分", "豆瓣", "声道")):
        return True
    if re.match(r"^(?:\.\d+)?\s*(?:分|豆瓣|gb|mb|tb|kb)\b", after, re.I):
        return True
    if re.match(r"^\.\d+\s*(?:分|豆瓣)", after):
        return True
    if number in _RESOLUTION_NUMBERS:
        return True
    if len(raw) == 4 and 1900 <= number <= 2099:
        return True
    # H.264 / H.265 / x.264 / x.265 等带点号的编码名
    if number in (264, 265) and match.start() >= 2 and value[match.start() - 1] == "." and value[match.start() - 2].lower() in ("h", "x"):
        return True
    # 5.1 / 7.1 / 2.0 声道数字（排除 .01 这类两位集号）
    if len(raw) == 1 and number in (2, 5, 7) and re.match(r"^\.[01](?!\d)", after):
        return True
    if match.start() >= 2 and value[match.start() - 1] == "." and value[match.start() - 2].isdigit():
        # 小数点后的数字：如 9.2分、5.1声道、4.5GB
        if tail.startswith(("分", "豆瓣", "声道", "ch")) or re.match(r"^\s*(?:gb|mb|tb|kb)\b", after, re.I):
            return True
        if len(raw) == 1 and raw in ("0", "1") and value[match.start() - 2] in "257" and (
                match.start() == 2 or not value[match.start() - 3].isdigit()):
            return True
    if match.start() > 0:
        prev = value[match.start() - 1]
        if prev.isascii() and prev.isalpha():
            return True
    return False


def _episode(name: str) -> tuple[int, int, bool] | None:
    """返回 (季, 集, 是否文件名里明确写了季)。"""
    value = str(name or "")
    match = re.search(r"(?i)s(\d{1,2})[\s._\-\[\]]*e(?:p)?[\s._\-\[\]]*(\d{1,4})", value)
    if match:
        return int(match.group(1)), int(match.group(2)), True
    match = re.search(r"(?:第\s*)?(\d{1,4})\s*(?:集|话|期)", value)
    if match and 0 < int(match.group(1)) < 1000:
        return 1, int(match.group(1)), False
    match = re.search(r"(?i)(?:^|[\s._\-\[\(])(?:e|ep|episode)[\s._-]*(\d{1,4})", value)
    if match and 0 < int(match.group(1)) < 1000:
        return 1, int(match.group(1)), False
    match = re.search(r"\[(\d{1,4})\]", value)
    if match and 0 < int(match.group(1)) < 1000:
        return 1, int(match.group(1)), False
    # 纯序号文件名：01.mkv / 12 - 标题.mp4 / E01...
    match = re.match(r"^\s*(\d{1,4})(?:[\s._-]|$)", value)
    if match and 0 < int(match.group(1)) < 1000:
        return 1, int(match.group(1)), False
    # 剧名后面紧跟集数（中文剧名最常见）：后会有期.01.2160p.mkv / 后会有期 12.mp4 / 后会有期01.mkv
    # 只取第一个不是分辨率、年份、编码的数字，避免把 2160p、2026 当成集数。
    for item in re.finditer(r"(?<!\d)\d{1,4}(?!\d)", value):
        if _is_noise_number(value, item):
            continue
        number = int(item.group(0))
        if 0 < number < 1000:
            return 1, number, False
    return None


def _part(name: str) -> str:
    """综艺、访谈常把一期拆成上下两段，返回 "上"/"下"/""，用来避免上下期被当成重复删掉。"""
    stem = Path(str(name or "")).stem
    match = re.search(r"(?:^|[\s._\-\(（\[【]|第?\d{1,4}[期集话])(上|下)"
                      r"(?=[\s._\-\)）\]】]|$|半|集|期|部)", stem)
    return match.group(1) if match else ""


def _season_hint(relative: str) -> int | None:
    """从文件名/目录里提取季号，防止 S1 与 S2 的同一集被误判为重复。"""
    for part in reversed(Path(relative).parts):
        match = re.search(r"(?i)(?:^|[\s._\-\[\(])(?:s|season)[\s._-]*(\d{1,2})(?=$|[\s._\-\]\)])", part)
        if match:
            return int(match.group(1))
        match = re.search(r"第\s*(\d{1,2})\s*季", part)
        if match:
            return int(match.group(1))
    return None


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _files(root: Path):
    root = root.expanduser().resolve()
    if not root.is_dir():
        return root, []
    files = []
    for current, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if not d.startswith(".") and not Path(current, d).is_symlink()]
        for name in names:
            path = Path(current, name)
            if path.is_symlink():
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            if not path.is_file():
                continue
            files.append({"path": path, "name": name, "size": stat.st_size, "mtime": stat.st_mtime,
                          "relative": str(path.relative_to(root))})
    return root, files


def _scan(root: Path, min_age_hours: int) -> dict:
    root, files = _files(root)
    now = time.time()
    partials = []
    media = []
    for item in files:
        if is_partial(item["name"]):
            age_hours = (now - item["mtime"]) / 3600
            if age_hours >= max(1, int(min_age_hours)):
                partials.append(item)
        elif Path(item["name"]).suffix.lower() in MEDIA_EXTS and item["size"] >= MIN_MEDIA_BYTES:
            media.append(item)
    groups: dict[tuple, list[dict]] = {}
    for item in media:
        parts = Path(item["relative"]).parts
        show = parts[0] if len(parts) > 1 else ""
        show = re.sub(r"\s*\(\d+\)\s*$", "", show)
        episode = _episode(item["name"])
        if not show or not episode:
            continue
        season, number, explicit = episode
        if not explicit:
            season = _season_hint(item["relative"]) or season
        groups.setdefault((_normalize(show), season, number, _part(item["name"])), []).append(item)
    duplicates = []
    for (show_key, season, episode, part), items in groups.items():
        if len(items) < 2:
            continue
        keep = max(items, key=lambda x: x["size"])
        removals = [x for x in items if x is not keep and x["size"] < keep["size"] * DEDUPE_RATIO]
        if not removals:
            continue
        duplicates.append({"show": keep["relative"].split(os.sep)[0],
                           "season": season, "episode": episode, "part": part,
                           "keep": keep, "remove": removals})
    return {"root": root, "partials": partials, "duplicate_groups": duplicates,
            "files": files}


def scan(root: Path, min_age_hours: int = 24) -> dict:
    raw = _scan(root, min_age_hours)
    partial_bytes = sum(x["size"] for x in raw["partials"])
    groups = raw["duplicate_groups"]
    reclaim = sum(x["size"] for group in groups for x in group["remove"])
    return {
        "root": str(raw["root"]),
        "partial_count": len(raw["partials"]),
        "partial_bytes": partial_bytes,
        "duplicate_count": sum(len(g["remove"]) for g in groups),
        "duplicate_groups": len(groups),
        "reclaim_bytes": reclaim,
        "partials": [{"path": x["relative"], "size": x["size"],
                      "age_hours": round((time.time() - x["mtime"]) / 3600, 1)}
                     for x in raw["partials"][:MAX_PREVIEW]],
        "duplicates": [{"show": g["show"], "season": g["season"], "episode": g["episode"],
                        "keep": g["keep"]["relative"], "keep_size": g["keep"]["size"],
                        "remove": [{"path": x["relative"], "size": x["size"]} for x in g["remove"]]}
                       for g in groups[:MAX_PREVIEW]],
    }


def clean(root: Path, mode: str, confirm: bool = False, min_age_hours: int = 24) -> dict:
    """mode=partials 清残留分片；mode=duplicates 同剧同集保大弃小。"""
    if not confirm:
        raise ValueError("清理需要先确认")
    if mode not in ("partials", "duplicates"):
        raise ValueError("清理类型只支持 partials（残留分片）或 duplicates（同集重复文件）")
    raw = _scan(root, min_age_hours)
    root = raw["root"]
    if mode == "partials":
        targets = raw["partials"]
        plans = [{"path": x["path"], "size": x["size"], "mtime": x["mtime"], "kind": "partial"} for x in targets]
    else:
        plans = []
        for group in raw["duplicate_groups"]:
            keep = group["keep"]
            for item in group["remove"]:
                plans.append({"path": item["path"], "size": item["size"], "mtime": item["mtime"],
                              "kind": "duplicate", "keep_size": keep["size"]})
    removed = skipped = 0
    removed_bytes = 0
    errors = []
    for plan in plans:
        raw = plan["path"]
        try:
            if raw.is_symlink():
                skipped += 1
                continue
            path = raw.resolve()
            if not _inside(path, root) or not path.is_file():
                skipped += 1
                continue
            stat = path.stat()
            if stat.st_size != plan["size"] or abs(stat.st_mtime - plan["mtime"]) > 1:
                skipped += 1
                continue
            if plan["kind"] == "partial" and not is_partial(path.name):
                skipped += 1
                continue
            if plan["kind"] == "partial" and (time.time() - stat.st_mtime) / 3600 < max(1, int(min_age_hours)):
                skipped += 1
                continue
            if plan["kind"] == "duplicate" and stat.st_size >= plan["keep_size"] * DEDUPE_RATIO:
                skipped += 1
                continue
            path.unlink()
            if path.exists():
                raise OSError("删除后文件仍存在")
            removed += 1
            removed_bytes += plan["size"]
        except OSError as exc:
            errors.append(f"{raw.name}: {exc}")
    return {"ok": not errors, "mode": mode, "removed": removed, "removed_bytes": removed_bytes,
            "skipped": skipped, "errors": errors[:20]}


def maybe_daily_sweep(root: Path, state_file: Path, min_age_hours: int = 24,
                      enabled: bool = True) -> dict | None:
    """后台每天最多清一次残留分片；不碰完整视频，不做重复集删除。"""
    if not enabled:
        return None
    now = time.time()
    try:
        state = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {}
    except (OSError, json.JSONDecodeError):
        state = {}
    if now - float(state.get("last_sweep") or 0) < 20 * 3600:
        return None
    result = clean(root, "partials", confirm=True, min_age_hours=min_age_hours)
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps({"last_sweep": now, "result": result}, ensure_ascii=False) + "\n",
                          encoding="utf-8")
    return result
