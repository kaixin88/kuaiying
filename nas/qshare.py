#!/usr/bin/env python3
"""夸克网盘：转存公开分享，等待云端任务完成，再创建自己的分享。"""
import argparse
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "drives"))
from quark_cli import QuarkClient, DRIVE_DOMAIN, API_ENDPOINTS, parse_share_url  # noqa: E402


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


def ensure_dir(client, path):
    fid = "0"
    for part in [p for p in path.strip("/").split("/") if p]:
        found = None
        listing = all_files(client, fid)
        for item in listing:
            if item.get("file_name") == part and item.get("file_type") == 0:
                found = item["fid"]
                break
        if not found:
            result = client.create_folder(part, fid)
            found = (result.get("data") or {}).get("fid")
            if not found:
                raise RuntimeError(f"建目录失败 {path}: {result}")
        fid = found
    return fid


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


def wait_save_task(client, task_id):
    for index in range(40):
        result = client._request("GET", DRIVE_DOMAIN, "/1/clouddrive/task",
                                 params={"task_id": task_id, "retry_index": index})
        data = result.get("data") or {}
        if data.get("status") == 2:
            return True
        if data.get("status") not in (0, 1, None):
            raise RuntimeError("夸克转存任务失败：" + json.dumps(result, ensure_ascii=False)[:500])
        time.sleep(2)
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
        stoken, raw_title = detail_of(client, share_id, args.passcode or parsed)
        if not stoken:
            print(json.dumps({"ok": False, "error": "分享校验失败，请检查链接和提取码"}, ensure_ascii=False))
            return
        from core import filter_share_entries, safe_filename
        name = safe_filename(args.title or raw_title or share_id)
        folder = f"{args.folder.rstrip('/')}/{name}"
        if args.filter_json and args.no_share:
            filter_spec = json.loads(args.filter_json)
            all_share_files = collect_share_files(client, share_id, stoken)
            if all_share_files:
                needed, meta = filter_share_entries(all_share_files, filter_spec)
                if meta.get("all_owned"):
                    print(json.dumps({"ok": True, "skipped_all_owned": True, "title": name,
                                      "folder": "", "files": 0,
                                      "real_coverage": meta.get("real_coverage") or []},
                                     ensure_ascii=False))
                    return
                if len(needed) < len(all_share_files):
                    fid = ensure_dir(client, folder)
                    groups = {}
                    for item in needed:
                        if item.get("fid"):
                            groups.setdefault((item["pdir_fid"], item["rel_dir"]), []).append(item)
                    saved_count = 0
                    for (share_pdir_fid, rel_dir), group in groups.items():
                        clean_rel = "/".join(safe_filename(p) for p in rel_dir.split("/") if p)
                        dest_path = f"{folder}/{clean_rel}" if clean_rel else folder
                        dest_fid = ensure_dir(client, dest_path) if clean_rel else fid
                        existing = {
                            (x.get("file_name"), int(x.get("size") or 0))
                            for x in all_files(client, dest_fid)
                            if x.get("file_type") not in (0, "0") and not x.get("dir")
                        }
                        todo = [x for x in group if (x["name"], x["size"]) not in existing]
                        for start in range(0, len(todo), 100):
                            chunk = todo[start:start + 100]
                            save = client._request(
                                "POST", DRIVE_DOMAIN, "/1/clouddrive/share/sharepage/save",
                                json_data={
                                    "fid_list": [x["fid"] for x in chunk],
                                    "fid_token_list": [x["share_fid_token"] for x in chunk],
                                    "to_pdir_fid": dest_fid,
                                    "pwd_id": share_id,
                                    "stoken": stoken,
                                    "pdir_fid": share_pdir_fid,
                                    "pdir_save_all": False,
                                    "exclude_fids": [],
                                    "scene": "link",
                                },
                            )
                            if save.get("status") != 200:
                                print(json.dumps({"ok": False, "error": "save failed", "resp": save},
                                                 ensure_ascii=False))
                                return
                            task_id = (save.get("data") or {}).get("task_id")
                            if task_id and not wait_save_task(client, task_id):
                                raise RuntimeError("夸克差量转存任务未完成，请稍后重试")
                            saved_count += len(chunk)
                    if saved_count == 0:
                        print(json.dumps({"ok": True, "skipped_all_owned": True, "title": name,
                                          "folder": folder, "files": 0,
                                          "real_coverage": meta.get("real_coverage") or []},
                                         ensure_ascii=False))
                        return
                    print(json.dumps({"ok": True, "title": name, "folder": folder,
                                      "files": saved_count, "selective": True,
                                      "real_coverage": meta.get("real_coverage") or []},
                                     ensure_ascii=False))
                    return
        fid = ensure_dir(client, folder)
        save = client._request("POST", DRIVE_DOMAIN, "/1/clouddrive/share/sharepage/save",
                               json_data={"fid_list": [], "fid_token_list": [], "to_pdir_fid": fid,
                                          "pwd_id": share_id, "stoken": stoken, "pdir_fid": "0",
                                          "pdir_save_all": True, "exclude_fids": [], "scene": "link"})
        if save.get("status") != 200:
            print(json.dumps({"ok": False, "error": "save failed", "resp": save}, ensure_ascii=False))
            return
        task_id = (save.get("data") or {}).get("task_id")
        if task_id:
            if not wait_save_task(client, task_id):
                raise RuntimeError("夸克转存任务未完成，请稍后重试")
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
            print(json.dumps({"ok": True, "title": name, "folder": folder, "files": len(items)},
                             ensure_ascii=False))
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
