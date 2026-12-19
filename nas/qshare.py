#!/usr/bin/env python3
"""夸克网盘：转存公开分享，等待云端任务完成，再创建自己的分享。"""
import argparse
import json
import os
import random
import re
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "drives"))
from quark_cli import QuarkClient, DRIVE_DOMAIN, DRIVE_H_DOMAIN, API_ENDPOINTS, parse_share_url  # noqa: E402
try:
    from drives import quark_web as _qweb  # noqa: E402
except ImportError:
    import quark_web as _qweb  # type: ignore[no-redef]  # noqa: E402

_REAL_QUARK_CLIENT = QuarkClient


def all_files(client, fid):
    rows, page = [], 1
    while True:
        result = client.list_files(fid, page=page, size=200)
        if result.get("status", 200) != 200 or not isinstance(result.get("data"), dict):
            raise RuntimeError("读取夸克目录失败")
        items = result["data"].get("list") or []
        rows.extend(items)
        if len(items) < 200:
            return rows
        page += 1


def _find_child(client, parent_fid, name):
    for item in all_files(client, parent_fid):
        if item.get("file_name") == name and item.get("file_type") == 0:
            return str(item["fid"])
    return None


def ensure_dir(client, path, cache=None, human_sim=False):
    """逐级定位（必要时创建）目录并返回 fid。

    根因（1.0.40 测试报告 BUG-140-02）：夸克在「同名目录刚建好、列表还没同步出来」时，
    对再次创建同名目录直接回 HTTP 400（body: code 23008 "file is doloading[同名冲突]"）。
    1.0.40 的差量转存先后调用两次 ensure_dir（先建任务目录，再建分享子目录），
    第二次从根目录逐级重列父目录时看不到刚建好的任务目录，于是重复创建同名目录被拒绝，
    整个转存失败，任务卡在「正在转存 2%」反复失败。

    现在：
    1) 先列父目录找同名目录，找到了绝不重复创建；
    2) cache 让同一次转存里的后续调用直接从已解析的目录往下走，不再重列、重建刚建好的目录（修根因）；
    3) 创建失败后重新列一次父目录——目录可能已经建好只是列表延迟，能找到就直接用；
    4) 仍找不到就间隔重试，最多 3 次；
    5) 全部失败才抛错，并把接口状态码和响应体带出来，日志里能看到夸克的原话。
    cache: 可选 dict，已解析过的「目录路径 -> fid」缓存，同一次转存里不反复列根目录。
    """
    cache = cache if cache is not None else {}
    parts = [p for p in str(path or "").strip("/").split("/") if p]
    fid, depth = "0", 0
    # 从最长一段已缓存的上级目录开始往下走，根目录只列一次。
    for index in range(len(parts), 0, -1):
        cached = cache.get("/" + "/".join(parts[:index]))
        if cached:
            fid, depth = str(cached), index
            break
    while depth < len(parts):
        part = parts[depth]
        prefix = "/" + "/".join(parts[:depth + 1])
        if human_sim:
            time.sleep(random.uniform(0.55, 1.35))
        found = _find_child(client, fid, part)
        if not found:
            if human_sim:
                time.sleep(random.uniform(0.7, 1.5))
            found = _create_with_retry(client, part, fid, prefix)
        cache[prefix] = found
        fid, depth = found, depth + 1
    return fid


def _create_with_retry(client, part, parent_fid, prefix):
    last_error = None
    for attempt in range(3):
        try:
            result = client.create_folder(part, parent_fid)
        except Exception as exc:  # HTTP 4xx/5xx（含 23008 同名冲突）：先重列父目录再重试
            result, last_error = None, exc
        if result is not None:
            created = (result.get("data") or {}).get("fid")
            if created:
                return str(created)
            last_error = json.dumps(result, ensure_ascii=False)[:300]
        time.sleep(0.5 * (attempt + 1))
        # 刚建好的目录可能延迟出现在列表里；重列一次父目录，能找到就不重复建。
        try:
            found = _find_child(client, parent_fid, part)
        except Exception as exc:
            found, last_error = None, (last_error or exc)
        if found:
            return found
    raise RuntimeError(f"建目录失败 {prefix}: {last_error}")


def _subdir_name(name: str) -> str:
    """分享子目录名的保守版本：只保留中文、字母数字和常见括号，其余字符换成下划线。"""
    cleaned = re.sub(r"[^\w\s\u4e00-\u9fff（）()【】\[\]\-_.·]", "_", str(name or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return cleaned or "子目录"


def ensure_share_subdir(client, folder, fid, rel_parts, cache=None):
    """在转存目标目录下按分享里的相对路径建子目录。

    返回 (目标 fid, 实际使用的相对路径, 被平铺的目录名列表)。分享子目录名可能被夸克拒绝（特殊字符），
    这时先用保守命名的目录；保守命名也建不出来就退回上一级目录平铺存放，
    并把被平铺的目录名返回给调用方写进结果，任务日志里能看出来。
    """
    cache = cache if cache is not None else {}
    from core import safe_filename
    parts = [safe_filename(p) for p in rel_parts if p]
    current, used = fid, []
    for index, part in enumerate(parts):
        try:
            current = ensure_dir(client, folder + "/" + "/".join(used + [part]), cache)
            used.append(part)
            continue
        except Exception:
            pass
        fallback = _subdir_name(part)
        if fallback != part:
            try:
                current = ensure_dir(client, folder + "/" + "/".join(used + [fallback]), cache)
                used.append(fallback)
                continue
            except Exception:
                pass
        return current, used, parts[index:]
    return current, used, []


def detail_of(client, share_id, passcode):
    token = client._request("POST", DRIVE_DOMAIN, "/1/clouddrive/share/sharepage/token",
                            json_data={"pwd_id": share_id, "passcode": passcode or "",
                                       "support_visit_limit_private_share": True})
    stoken = (token.get("data") or {}).get("stoken")
    if not stoken:
        return None, None
    detail = client._request("GET", DRIVE_DOMAIN, "/1/clouddrive/share/sharepage/detail",
                             params={"pwd_id": share_id, "stoken": stoken, "pdir_fid": "0",
                                     "force": "0", "_page": "1", "_size": "200", "_fetch_share": "1"})
    title = ((detail.get("data") or {}).get("share") or {}).get("title") or share_id
    return stoken, title


def collect_share_files(client, share_id, stoken, max_depth=5):
    """递归列出夸克分享内的全部文件，用于转存前差量过滤（只转存缺失的新集）。"""
    files = []
    visited = set()

    def walk(pdir_fid, rel_dir, depth):
        if depth > max_depth or pdir_fid in visited:
            return
        visited.add(pdir_fid)
        page = 1
        while True:
            resp = client._request("GET", DRIVE_DOMAIN, "/1/clouddrive/share/sharepage/detail",
                                   params={"pwd_id": share_id, "stoken": stoken, "pdir_fid": pdir_fid,
                                           "force": "0", "_page": str(page), "_size": "200", "_fetch_share": "1"})
            rows = (resp.get("data") or {}).get("list") or []
            for row in rows:
                fname = str(row.get("file_name") or "").strip()
                if not fname:
                    continue
                is_dir = row.get("dir") is True or row.get("dir") == 1 or row.get("file_type") in (0, "0")
                rel = f"{rel_dir}/{fname}" if rel_dir else fname
                if is_dir:
                    walk(str(row.get("fid") or ""), rel, depth + 1)
                else:
                    files.append({
                        "fid": str(row.get("fid") or ""),
                        "share_fid_token": str(row.get("share_fid_token") or ""),
                        "pdir_fid": str(pdir_fid),
                        "rel_dir": rel_dir,
                        "relative": rel,
                        "name": fname,
                        "size": int(row.get("size") or 0),
                    })
            if len(rows) < 200:
                break
            page += 1

    walk("0", "", 0)
    return files


def wait_save_task(client, task_id, tq_gap_ms=0, human_sim=False):
    base_sleep = max(0.45, min(5.0, float(tq_gap_ms) / 1000.0)) if tq_gap_ms else 1.2
    for index in range(50):
        result = client._request("GET", DRIVE_DOMAIN, "/1/clouddrive/task",
                                 params={"task_id": task_id, "retry_index": index})
        data = result.get("data") or {}
        if data.get("status") == 2:
            return True
        if data.get("status") not in (0, 1, None):
            raise RuntimeError("夸克转存任务失败：" + json.dumps(result, ensure_ascii=False)[:500])
        meta_gap = (result.get("metadata") or {}).get("tq_gap")
        if meta_gap:
            try:
                base_sleep = max(0.45, min(5.0, float(meta_gap) / 1000.0))
            except (TypeError, ValueError):
                pass
        sleep_s = base_sleep + (random.uniform(0.08, 0.35) if human_sim else 0.0)
        time.sleep(sleep_s)
    return False


def wait_share(client, task_id):
    for index in range(20):
        result = client._request("GET", DRIVE_DOMAIN, "/1/clouddrive/task",
                                 params={"task_id": task_id, "retry_index": index})
        data = result.get("data") or {}
        if data.get("status") == 2:
            return data.get("share_id")
        time.sleep(1)
    return None


def create_share(client, fids, title):
    result = client._request("POST", DRIVE_DOMAIN, API_ENDPOINTS["share"],
                             json_data={"fid_list": fids, "title": title, "url_type": 1, "expired_type": 4})
    data = result.get("data") or {}
    share_id = data.get("share_id")
    if not share_id and data.get("task_id"):
        share_id = wait_share(client, data["task_id"])
    if not share_id:
        return None, {"error": "share create failed", "resp": result}
    password = client._request("POST", DRIVE_DOMAIN, API_ENDPOINTS["share_password"],
                               json_data={"share_id": share_id})
    value = password.get("data") or {}
    return {"share_url": value.get("share_url"), "pwd_id": value.get("pwd_id"),
            "passcode": value.get("passcode") or ""}, None


QUARK_SAVE_BATCH = 10


def _is_real_capacity_error(text: str) -> bool:
    raw = str(text or "")
    low = raw.lower()
    return ("空间不足" in raw or "容量不足" in raw
            or "capacity limit" in low or "capacity exceed" in low
            or "insufficient storage" in low or "not enough space" in low)


def _save_entries_chunked(client, share_id, stoken, folder, needed, dir_cache=None, session=None):
    dir_cache = dir_cache if dir_cache is not None else {}
    human_sim = bool(session and session.human_sim)
    fid = ensure_dir(client, folder, dir_cache, human_sim=human_sim)
    groups = {}
    for item in needed:
        if item.get("fid"):
            groups.setdefault((item["pdir_fid"], item["rel_dir"]), []).append(item)
    saved_count = 0
    flattened = []
    batch_idx = 0
    for (share_pdir_fid, rel_dir), group in groups.items():
        rel_parts = [p for p in rel_dir.split("/") if p]
        dest_fid, used_parts, flat_parts = ensure_share_subdir(
            client, folder, fid, rel_parts, dir_cache)
        if flat_parts:
            # 子目录建不出来：文件直接放到上一级目录，集数照常识别，不让整次转存失败。
            flattened.extend(flat_parts)
        existing = {
            (x.get("file_name"), int(x.get("size") or 0))
            for x in all_files(client, dest_fid)
            if x.get("file_type") not in (0, "0") and not x.get("dir")
        }
        todo = [x for x in group if (x["name"], x["size"]) not in existing]
        for start in range(0, len(todo), QUARK_SAVE_BATCH):
            if batch_idx > 0 and human_sim:
                time.sleep(random.uniform(2.8, 5.8))
            batch_idx += 1
            chunk = todo[start:start + QUARK_SAVE_BATCH]
            payload = {
                "fid_list": [x["fid"] for x in chunk],
                "fid_token_list": [x["share_fid_token"] for x in chunk],
                "to_pdir_fid": dest_fid,
                "pwd_id": share_id,
                "stoken": stoken,
                "pdir_fid": share_pdir_fid,
                "pdir_save_all": False,
                "exclude_fids": [],
                "scene": "link",
            }
            if session is not None:
                save = session.save_share(payload)
            else:
                save = client._request(
                    "POST", DRIVE_DOMAIN, "/1/clouddrive/share/sharepage/save",
                    json_data=payload,
                )
            if save.get("status") != 200:
                raise RuntimeError(f"夸克分批转存失败：{json.dumps(save, ensure_ascii=False)[:300]}")
            task_id = (save.get("data") or {}).get("task_id")
            tq_gap = (save.get("metadata") or {}).get("tq_gap") or 0
            if task_id and not wait_save_task(client, task_id, tq_gap_ms=tq_gap, human_sim=human_sim):
                raise RuntimeError("夸克差量转存任务未完成，请稍后重试")
            saved_count += len(chunk)
    return saved_count, flattened, fid


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="")
    parser.add_argument("--passcode", default="")
    parser.add_argument("--title", default="")
    parser.add_argument("--folder", default="/快影自动追剧")
    parser.add_argument("--no-share", action="store_true")
    parser.add_argument("--filter-json", default="")
    parser.add_argument("--probe", action="store_true")
    parser.add_argument("--space", action="store_true")
    parser.add_argument("--dwell-min", type=float, default=-1.0)
    parser.add_argument("--dwell-max", type=float, default=-1.0)
    parser.add_argument("--no-human-sim", action="store_true")
    args = parser.parse_args()
    try:
        client = QuarkClient()
        if args.probe:
            info = client.get_user_info()
            print(json.dumps({"ok": True, "probe": True, "user": (info.get("data") or {}).get("nickname")},
                             ensure_ascii=False))
            return
        if args.space:
            data = (client.get_member_info() or {}).get("data") or {}
            total, used = int(data.get("total_capacity") or 0), int(data.get("use_capacity") or 0)
            print(json.dumps({"ok": bool(total), "space": {"total_capacity": total, "use_capacity": used,
                              "free_capacity": max(0, total - used)}}, ensure_ascii=False))
            return
        if not args.url:
            print(json.dumps({"ok": False, "error": "missing url"}, ensure_ascii=False))
            return

        share_id, parsed = parse_share_url(args.url)
        eff_passcode = args.passcode or parsed or ""
        is_real_client = isinstance(client, _REAL_QUARK_CLIENT) or type(client).__name__ == "QuarkClient"
        session = None
        dwell_seconds = 0.0

        if is_real_client:
            sim_enabled, cfg_min, cfg_max = _qweb.human_sim_settings()
            if args.no_human_sim:
                sim_enabled = False
            d_min = args.dwell_min if args.dwell_min >= 0 else cfg_min
            d_max = args.dwell_max if args.dwell_max >= 0 else max(d_min, cfg_max)
            if sim_enabled:
                _qweb.enforce_inter_transfer_gap(20.0, 40.0)
            session = _qweb.QuarkSharePageSession(
                client, share_id, eff_passcode,
                human_sim=sim_enabled, dwell_min=d_min, dwell_max=d_max,
            )
            stoken, raw_title = session.open_and_verify()
        else:
            stoken, raw_title = detail_of(client, share_id, eff_passcode)

        if not stoken:
            print(json.dumps({"ok": False, "error": "分享校验失败，请检查链接和提取码"}, ensure_ascii=False))
            return
        from core import filter_share_entries, safe_filename
        name = safe_filename(args.title or raw_title or share_id)
        folder = f"{args.folder.rstrip('/')}/{name}"
        real_coverage = []
        all_share_files = None
        if args.filter_json and args.no_share:
            filter_spec = json.loads(args.filter_json)
            all_share_files = session.collect_files() if session is not None else collect_share_files(client, share_id, stoken)
            if all_share_files:
                needed, meta = filter_share_entries(all_share_files, filter_spec)
                real_coverage = meta.get("real_coverage") or []
                if meta.get("no_valid_episodes"):
                    if session is not None:
                        session.finish_without_save()
                    print(json.dumps({"ok": True, "skipped_all_owned": True, "no_valid_episodes": True,
                                      "title": name, "folder": "", "files": 0,
                                      "real_coverage": []},
                                     ensure_ascii=False))
                    return
                if meta.get("all_owned"):
                    if session is not None:
                        session.finish_without_save()
                    print(json.dumps({"ok": True, "skipped_all_owned": True, "title": name,
                                      "folder": "", "files": 0,
                                      "real_coverage": real_coverage},
                                     ensure_ascii=False))
                    return
                if len(needed) < len(all_share_files) or len(all_share_files) > QUARK_SAVE_BATCH:
                    if session is not None:
                        dwell_seconds = session.wait_human_browsing_before_save()
                    dir_cache = {}
                    saved_count, flattened, _ = _save_entries_chunked(
                        client, share_id, stoken, folder, needed, dir_cache, session=session)
                    if saved_count == 0:
                        if session is not None:
                            session.finish_without_save()
                        print(json.dumps({"ok": True, "skipped_all_owned": True, "title": name,
                                          "folder": folder, "files": 0,
                                          "real_coverage": real_coverage},
                                         ensure_ascii=False))
                        return
                    if session is not None and session.human_sim:
                        _qweb.mark_transfer_completed()
                        _qweb.clear_risk_cooldown()
                    print(json.dumps({"ok": True, "title": name, "folder": folder,
                                      "files": saved_count, "selective": len(needed) < len(all_share_files),
                                      "flattened": flattened,
                                      "dwell_seconds": dwell_seconds,
                                      "real_coverage": real_coverage},
                                     ensure_ascii=False))
                    return

        if session is not None:
            dwell_seconds = session.wait_human_browsing_before_save()
        dir_cache = {}
        fid = ensure_dir(client, folder, dir_cache, human_sim=bool(session and session.human_sim))
        try:
            whole_payload = {"pwd_id": share_id, "stoken": stoken, "pdir_fid": "0",
                             "to_pdir_fid": fid, "pdir_save_all": True, "scene": "link"}
            if session is not None:
                save = session.save_share(whole_payload)
            else:
                save = client._request("POST", DRIVE_DOMAIN, "/1/clouddrive/share/sharepage/save",
                                       json_data=whole_payload)
            if save.get("status") != 200:
                raise RuntimeError("save failed: " + json.dumps(save, ensure_ascii=False)[:300])
            task_id = (save.get("data") or {}).get("task_id")
            tq_gap = (save.get("metadata") or {}).get("tq_gap") or 0
            if task_id and not wait_save_task(client, task_id, tq_gap_ms=tq_gap,
                                              human_sim=bool(session and session.human_sim)):
                raise RuntimeError("夸克转存任务未完成，请稍后重试")
        except Exception as whole_exc:
            # 非会员账号整包转存多集目录常因单次文件数限制报错：自动降级为 10 个一批分片转存；
            # 但风控拦截与真实满盘严禁继续降级连刷。
            if (isinstance(whole_exc, _qweb.QuarkRiskControlError)
                    or getattr(whole_exc, "code", 0) in _qweb.RISK_CONTROL_CODES
                    or not args.no_share
                    or _is_real_capacity_error(whole_exc)):
                raise
            if all_share_files is None:
                all_share_files = session.collect_files() if session is not None else collect_share_files(client, share_id, stoken)
            if not all_share_files:
                raise whole_exc
            saved_count, flattened, _ = _save_entries_chunked(
                client, share_id, stoken, folder, all_share_files, dir_cache, session=session)
            if saved_count <= 0:
                raise whole_exc
            if session is not None and session.human_sim:
                _qweb.mark_transfer_completed()
                _qweb.clear_risk_cooldown()
            print(json.dumps({"ok": True, "title": name, "folder": folder,
                              "files": saved_count, "flattened": flattened,
                              "dwell_seconds": dwell_seconds,
                              "real_coverage": real_coverage},
                             ensure_ascii=False))
            return
        if session is not None and session.human_sim:
            _qweb.mark_transfer_completed()
            _qweb.clear_risk_cooldown()
        items = []
        for _ in range(24):
            items = all_files(client, fid)
            if items:
                break
            time.sleep(5)
        if not items:
            print(json.dumps({"ok": False, "error": "saved but empty", "folder": folder}, ensure_ascii=False))
            return
        if args.no_share:
            out = {"ok": True, "title": name, "folder": folder, "files": len(items),
                   "dwell_seconds": dwell_seconds}
            if real_coverage:
                out["real_coverage"] = real_coverage
            print(json.dumps(out, ensure_ascii=False))
            return
        # 分享整个目标文件夹，保留分享根目录下的子目录，避免只传第一层文件。
        share, error = create_share(client, [fid], name)
        if error or not share.get("share_url"):
            print(json.dumps({"ok": False, **(error or {"error": "empty share url"})}, ensure_ascii=False))
            return
        print(json.dumps({"ok": True, "title": name, "folder": folder, "files": len(items), **share},
                         ensure_ascii=False))
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
