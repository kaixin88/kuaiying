#!/usr/bin/env python3
"""光鸭网盘：转存分享 -> 建自有分享（通过 octop 容器内的 guangyapan CLI 执行）。

用法：
  python3 gy_share.py --probe
  python3 gy_share.py --url https://www.guangyapan.com/s/xxxx [--code abcd] --title "剧名 1080p"
输出单行 JSON。
"""
import argparse, json, subprocess, sys, time, uuid

CLI = "/data/.octop/workspaces/xrr/.octop/skills/guangyapan-drive/bin/guangyapan.mjs"
SV = "1.0.3+28"
INST = "a932f477-676b-4791-958b-dc7720a2b34a"
ROOT_NAME = "影视好搜"
TERMINAL = ("SUCCEEDED", "PARTIAL", "FAILED", "STOPPED")


def base(cmd):
    return ["docker", "exec", "-i", "octop", "node", CLI, cmd,
            "--skill-version", SV, "--agent-name", "Octop", "--agent-instance-id", INST]


def _json_out(r):
    try:
        return json.loads((r.stdout or "").strip())
    except Exception:
        return {"code": "BAD_OUTPUT", "stdout": (r.stdout or "")[:1500],
                "stderr": (r.stderr or "")[:600]}


def run_ops(ops, scene="organize", wait=60):
    payload = {"version": 1, "request_id": str(uuid.uuid4()), "scene": scene,
               "user_task_id": str(uuid.uuid4()), "operations": ops}
    r = subprocess.run(base("run"), input=json.dumps(payload), capture_output=True,
                       text=True, timeout=240)
    j = _json_out(r)
    d = j.get("data") or {}
    bid = j.get("batch_id") or d.get("batch_id")
    if not bid:
        return j, (d.get("items") or [])
    for _ in range(max(1, int(wait))):
        s = _json_out(subprocess.run(base("status") + ["--batch-id", bid],
                                     capture_output=True, text=True, timeout=120))
        if s.get("batch_state") in TERMINAL:
            return s, ((s.get("data") or {}).get("items") or [])
        time.sleep(1.5)
    return s, ((s.get("data") or {}).get("items") or [])


def _files(items):
    for it in items:
        for f in ((it.get("result") or {}).get("items") or []):
            yield f


def find_folder(name, parent=""):
    j, items = run_ops([{"id": "ls", "type": "list", "remote_parent_id": parent,
                         "page_size": 100}], scene="browse", wait=8)
    for f in _files(items):
        if f.get("type") == "directory" and (f.get("name") or "").strip() == name:
            return f.get("id")
    return None


def ensure_folder(name, parent=""):
    fid = find_folder(name, parent)
    if fid:
        return fid
    j, items = run_ops([{"id": "mk", "type": "create_folder",
                         "remote_parent_id": parent, "name": name}], scene="organize", wait=30)
    for it in items:
        res = it.get("result") or {}
        if res.get("fileId"):
            return res["fileId"]
    raise SystemExit(json.dumps({"ok": False, "stage": "create_folder", "resp": j}, ensure_ascii=False))


def list_ids(folder):
    j, items = run_ops([{"id": "ls", "type": "list", "remote_parent_id": folder,
                         "page_size": 100}], scene="browse", wait=8)
    return [f.get("id") for f in _files(items) if f.get("type") == "file"], j


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--probe", action="store_true")
    ap.add_argument("--url")
    ap.add_argument("--title", default="")
    ap.add_argument("--code", default=None)
    a = ap.parse_args()

    if a.probe:
        j, items = run_ops([{"id": "r", "type": "account_rights"}], scene="account_rights", wait=5)
        rights = (items[0].get("result") if items else {}) or {}
        space = rights.get("space") or {}
        print(json.dumps({"ok": bool(space), "probe": True,
                          "remaining_bytes": space.get("remaining_bytes"),
                          "used_bytes": space.get("used_bytes"),
                          "total_bytes": space.get("total_bytes")}, ensure_ascii=False))
        return

    if not a.url:
        print(json.dumps({"ok": False, "err": "need --url"}))
        return

    root = ensure_folder(ROOT_NAME, "")
    folder = ensure_folder(a.title or "未命名", root)

    op = {"id": "save", "type": "save_share", "share_url": a.url, "target_parent_id": folder}
    if a.code:
        op["code"] = a.code
    j, items = run_ops([op], scene="restore", wait=240)
    ok = [i for i in items if i.get("state") == "SUCCEEDED"]
    if not ok:
        print(json.dumps({"ok": False, "stage": "save_share", "resp": j}, ensure_ascii=False))
        return

    files = [i for i in items if i.get("state") == "SUCCEEDED"]
    if not files:
        files = ok
    # collect all files in the target dir (transfer may be async)
    deadline = time.time() + 180
    ids = []
    while time.time() < deadline:
        ids, lj = list_ids(folder)
        if ids:
            break
        time.sleep(5)
    if not ids:
        print(json.dumps({"ok": False, "stage": "list_empty"}, ensure_ascii=False))
        return

    j2, items2 = run_ops([{"id": "share", "type": "create_share", "remote_ids": ids[:100],
                           "title": a.title or None, "validity_seconds": 0}],
                         scene="share", wait=240)
    share = None
    for it in items2:
        res = it.get("result") or {}
        if res.get("shareUrl"):
            share = {"url": res.get("shareUrl"), "title": res.get("title"),
                     "code": res.get("code")}
    print(json.dumps({"ok": bool(share), "share": share, "files": len(ids),
                      "resp": None if share else j2}, ensure_ascii=False))


if __name__ == "__main__":
    main()
