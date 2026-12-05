#!/usr/bin/env python3
"""转存公开夸克分享到本人网盘，并生成自己的永久分享链接。

复用 Octop 已登录的夸克 Cookie。可在宿主机直接运行（HOME 指向 octop-data），
也可在 octop 容器内运行。输出单行 JSON。
"""
import argparse
import json
import os
import re
import sys
import time

for cand in ("/data/.octop/workspaces/xrr/.octop/skills/quark-drive/scripts",
             "/vol2/1000/octop-data/workspaces/xrr/.octop/skills/quark-drive/scripts"):
    if os.path.isdir(cand):
        sys.path.insert(0, cand)
        break

from quark_cli import QuarkClient, DRIVE_DOMAIN, API_ENDPOINTS, parse_share_url  # noqa: E402


def ensure_dir(client, path):
    fid = "0"
    for part in [p for p in path.strip("/").split("/") if p]:
        found = None
        listing = client.list_files(fid, size=200).get("data", {}).get("list", [])
        for item in listing:
            if item.get("file_name") == part and item.get("file_type") == 0:
                found = item["fid"]
                break
        if not found:
            res = client.create_folder(part, fid)
            found = (res.get("data") or {}).get("fid")
            if not found:
                raise RuntimeError(f"建目录失败 {path}: {res}")
        fid = found
    return fid


def detail_of(client, share_id, passcode):
    token = client._request(
        "POST", DRIVE_DOMAIN, "/1/clouddrive/share/sharepage/token",
        json_data={"pwd_id": share_id, "passcode": passcode or "",
                   "support_visit_limit_private_share": True})
    stoken = (token.get("data") or {}).get("stoken")
    if not stoken:
        return None, None
    detail = client._request(
        "GET", DRIVE_DOMAIN, "/1/clouddrive/share/sharepage/detail",
        params={"pwd_id": share_id, "stoken": stoken, "pdir_fid": "0",
                "force": "0", "_page": "1", "_size": "200", "_fetch_share": "1"})
    title = ((detail.get("data") or {}).get("share") or {}).get("title") or share_id
    return stoken, title


def wait_share(client, task_id):
    for idx in range(10):
        r = client._request("GET", DRIVE_DOMAIN, "/1/clouddrive/task",
                            params={"task_id": task_id, "retry_index": idx})
        data = r.get("data") or {}
        if data.get("status") == 2:
            return data.get("share_id")
        time.sleep(0.6)
    return None


def create_share(client, fids, title):
    res = client._request("POST", DRIVE_DOMAIN, API_ENDPOINTS["share"],
                          json_data={"fid_list": fids, "title": title, "url_type": 1,
                                     "expired_type": 4})
    data = res.get("data") or {}
    share_id = data.get("share_id")
    if not share_id and data.get("task_id"):
        share_id = wait_share(client, data["task_id"])
    if not share_id:
        return None, {"error": "share create failed", "resp": res}
    pwd = client._request("POST", DRIVE_DOMAIN, API_ENDPOINTS["share_password"],
                          json_data={"share_id": share_id})
    d = pwd.get("data") or {}
    return {"share_url": d.get("share_url"), "pwd_id": d.get("pwd_id"),
            "passcode": d.get("passcode") or ""}, None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="")
    ap.add_argument("--passcode", default="")
    ap.add_argument("--title", default="")
    ap.add_argument("--folder", default="/自动转存/影视好搜")
    ap.add_argument("--probe", action="store_true")
    ap.add_argument("--space", action="store_true")
    args = ap.parse_args()

    client = QuarkClient()
    if args.probe:
        info = client.get_user_info() if hasattr(client, "get_user_info") else {}
        print(json.dumps({"ok": True, "probe": True,
                          "user": (info.get("data") or {}).get("nickname") if info else None},
                         ensure_ascii=False))
        return
    if args.space:
        m = client.get_member_info() or {}
        d = m.get("data") or {}
        total = int(d.get("total_capacity") or 0)
        used = int(d.get("use_capacity") or 0)
        print(json.dumps({"ok": bool(total), "space": {"total_capacity": total,
                          "use_capacity": used, "free_capacity": max(0, total - used)}},
                         ensure_ascii=False))
        return
    if not args.url:
        print(json.dumps({"ok": False, "error": "missing url"}, ensure_ascii=False))
        return

    share_id, parsed = parse_share_url(args.url)
    passcode = args.passcode or parsed
    stoken, raw_title = detail_of(client, share_id, passcode)
    if not stoken:
        print(json.dumps({"ok": False, "error": "token failed"}, ensure_ascii=False))
        return

    name = re.sub(r'[\\/:*?"<>|]+', " ", (args.title or raw_title or share_id)).strip()[:80]
    folder = f"{args.folder}/{name}"
    fid = ensure_dir(client, folder)
    save = client._request(
        "POST", DRIVE_DOMAIN, "/1/clouddrive/share/sharepage/save",
        json_data={"fid_list": [], "fid_token_list": [], "to_pdir_fid": fid,
                   "pwd_id": share_id, "stoken": stoken, "pdir_fid": "0",
                   "pdir_save_all": True, "exclude_fids": [], "scene": "link"})
    if save.get("status") != 200:
        print(json.dumps({"ok": False, "error": "save failed", "resp": save}, ensure_ascii=False))
        return

    items = []
    for _ in range(8):
        items = client.list_files(fid, size=200).get("data", {}).get("list", [])
        if items:
            break
        time.sleep(4)
    if not items:
        print(json.dumps({"ok": False, "error": "saved but empty", "folder": folder}, ensure_ascii=False))
        return

    share, err = create_share(client, [i["fid"] for i in items], name)
    if err:
        print(json.dumps({"ok": False, **err}, ensure_ascii=False))
        return
    print(json.dumps({"ok": True, "title": name, "folder": folder,
                      "files": len(items), **share}, ensure_ascii=False))


if __name__ == "__main__":
    main()
