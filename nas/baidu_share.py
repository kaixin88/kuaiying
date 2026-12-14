#!/usr/bin/env python3
"""百度网盘：Cookie 直连，转存公开分享并对自己的文件创建分享。"""
import argparse
import http.cookiejar
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"
PAN = "https://pan.baidu.com"


def cookie_str():
    value = os.environ.get("BAIDU_COOKIE", "").strip()
    if not value:
        raise RuntimeError("尚未授权百度网盘，请先运行 login baidu")
    return value


class Baidu:
    def __init__(self, cookie):
        self.jar = http.cookiejar.CookieJar()
        for part in cookie.split(";"):
            if "=" not in part:
                continue
            key, value = part.split("=", 1)
            self.jar.set_cookie(http.cookiejar.Cookie(0, key.strip(), value.strip(), None, False,
                ".baidu.com", False, False, "/", True, False, None, False, None, None, {}))
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        self.opener.addheaders = [("User-Agent", UA), ("Referer", PAN + "/")]
        self.bdstoken = ""

    def req(self, path, params=None, data=None, timeout=45):
        url = PAN + path + ("?" + urllib.parse.urlencode(params) if params else "")
        body = urllib.parse.urlencode(data).encode() if data else None
        with self.opener.open(urllib.request.Request(url, data=body), timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8", "ignore"))

    def token(self):
        if not self.bdstoken:
            data = self.req("/api/gettemplatevariable", {"fields": '["bdstoken"]'})
            self.bdstoken = (data.get("result") or {}).get("bdstoken") or ""
        return self.bdstoken

    def quota(self):
        data = self.req("/api/quota", {"checkexpire": 1, "checkfree": 1})
        return {"total": data.get("total"), "used": data.get("used"), "free": data.get("free")}

    def mkdir(self, path):
        return self.req("/api/create", {"a": "commit", "channel": "chunlei", "web": 1,
                                       "app_id": 250528, "bdstoken": self.token(), "clienttype": 0},
                        {"path": path, "isdir": 1, "block_list": "[]"})

    def list_own(self, path, with_dlink=False):
        params = {"dir": path, "order": "name", "desc": 0, "showempty": 0,
                  "web": 1, "page": 1, "num": 1000, "channel": "chunlei",
                  "app_id": 250528, "bdstoken": self.token(), "clienttype": 0}
        if with_dlink:
            params["dlink"] = 1
        rows = []
        while True:
            data = self.req("/api/list", params)
            error = data.get("errno")
            if error in (-9, 2):
                raise FileNotFoundError("百度目录不存在：" + path)
            if error != 0:
                raise RuntimeError("读取百度目录失败：" + str(data))
            items = data.get("list") or []
            rows.extend(items)
            if len(items) < params["num"]:
                return rows
            params["page"] += 1


BAIDU_SAVE_BATCH = 20


def _clean_baidu_path(path: str) -> str:
    parts = [re.sub(r'[\\/:*?"<>|]+', " ", p).strip(" .") for p in str(path or "").split("/") if p.strip()]
    return "/" + "/".join(p for p in parts if p)


def _ensure_baidu_dir(client, path: str, created: set | None = None) -> str:
    clean = _clean_baidu_path(path)
    created = created if created is not None else set()
    segs = [p for p in clean.split("/") if p]
    for idx in range(1, len(segs) + 1):
        sub = "/" + "/".join(segs[:idx])
        if sub not in created:
            client.mkdir(sub)
            created.add(sub)
    return clean


def parse_share(url, passcode=""):
    match = re.search(r"(?:pwd=|提取码\s*[:：]?\s*)([0-9a-zA-Z]{4})", url)
    pwd = passcode or (match.group(1) if match else "")
    match = re.search(r"/s/([0-9a-zA-Z_-]+)", url) or re.search(r"surl=([0-9a-zA-Z_-]+)", url)
    if not match:
        raise RuntimeError("无法解析百度分享链接")
    return match.group(1), pwd


def _split_surl(surl: str) -> tuple[str, str]:
    """百度短链 `/s/1xxxx` 比 `/share/verify?surl=xxxx` 多一位前导 '1'；两侧都要对齐。"""
    raw = str(surl or "").strip()
    if raw.startswith("1") and len(raw) >= 16:
        return raw, raw[1:]
    return "1" + raw, raw


def resolve(client, surl, pwd):
    page_surl, verify_surl = _split_surl(surl)
    share_referer = f"{PAN}/s/{page_surl}"
    if hasattr(client, "opener"):
        client.opener.addheaders = [("User-Agent", UA), ("Referer", share_referer)]
    sekey = ""
    if pwd:
        data = None
        for candidate in dict.fromkeys([verify_surl, surl]):
            data = client.req("/share/verify", {"surl": candidate, "t": int(time.time() * 1000),
                              "channel": "chunlei", "web": 1, "app_id": 250528, "clienttype": 0},
                              {"pwd": pwd, "vcode": "", "vcode_str": ""})
            if data.get("errno") == 0:
                break
        if not data or data.get("errno") != 0:
            raise RuntimeError("百度提取码校验失败：" + json.dumps(data or {}, ensure_ascii=False))
        randsk = str(data.get("randsk") or "")
        sekey = urllib.parse.unquote(randsk)
        if randsk:
            client.jar.set_cookie(http.cookiejar.Cookie(0, "BDCLND", randsk, None, False, ".baidu.com",
                False, False, "/", True, False, None, False, None, None, {}))
    html = client.opener.open(PAN + "/s/" + page_surl + ("?pwd=" + pwd if pwd and not sekey else ""), timeout=45)\
        .read().decode("utf-8", "ignore")
    if not sekey and hasattr(client, "jar"):
        for ck in client.jar:
            if ck.name == "BDCLND" and ck.value:
                sekey = urllib.parse.unquote(ck.value)
                break
    shareid = re.search(r'"shareid":(\d+)', html) or re.search(r'shareid=(\d+)', html)
    share_uk = re.search(r'"share_uk":"?(\d+)', html) or re.search(r'"uk":(\d+)', html)
    if not shareid or not share_uk:
        raise RuntimeError("解析百度分享失败，链接可能失效或需要登录后访问")
    return shareid.group(1), share_uk.group(1), sekey


def list_files(client, shareid, share_uk, dir_path="/", sekey=""):
    rows, page = [], 1
    is_root = not dir_path or dir_path == "/"
    while True:
        params = {
            "uk": share_uk, "shareid": shareid, "order": "other", "desc": 1,
            "showempty": 0, "web": 1, "page": page, "num": 100,
            "t": int(time.time() * 1000), "channel": "chunlei", "app_id": 250528, "clienttype": 0,
        }
        if is_root:
            params["root"] = 1
        else:
            params["dir"] = dir_path
        if sekey:
            params["sekey"] = sekey
        data = client.req("/share/list", params)
        if data.get("errno") != 0:
            raise RuntimeError("读取百度分享文件失败：" + json.dumps(data, ensure_ascii=False))
        items = data.get("list") or []
        rows.extend(items)
        if len(items) < 100:
            return rows
        page += 1


def collect_share_files(client, shareid, share_uk, dir_path="/", prefix="", depth=0, max_depth=4, sekey=""):
    """递归列出百度分享内的全部文件，用于转存前差量过滤（只转存缺失的新集）。"""
    if depth > max_depth:
        return []
    out = []
    entries = list_files(client, shareid, share_uk, dir_path, sekey) if sekey else list_files(client, shareid, share_uk, dir_path)
    for item in entries:
        name = str(item.get("server_filename") or "").strip()
        if not name:
            continue
        rel = f"{prefix}/{name}" if prefix else name
        if int(item.get("isdir") or 0) == 1:
            sub_path = str(item.get("path") or (dir_path.rstrip("/") + "/" + name))
            out.extend(collect_share_files(client, shareid, share_uk, sub_path, rel, depth + 1, max_depth, sekey=sekey))
        elif item.get("fs_id"):
            out.append({
                "fs_id": item["fs_id"],
                "name": name,
                "relative": rel,
                "rel_dir": prefix,
                "size": int(item.get("size") or 0),
            })
    return out


def transfer(client, shareid, share_uk, sekey, fsids, to_dir):
    return client.req("/share/transfer", {"shareid": shareid, "from": share_uk, "sekey": sekey,
        "channel": "chunlei", "web": 1, "app_id": 250528, "bdstoken": client.token(), "clienttype": 0},
        {"fsidlist": json.dumps(fsids), "path": to_dir})


def _format_baidu_error(prefix: str, resp: dict) -> str:
    errno = resp.get("errno")
    msg = str(resp.get("show_msg") or resp.get("errmsg") or "").strip()
    detail = f"errno={errno}" + (f"，{msg}" if msg else "")
    return f"{prefix}（{detail}）"


def _transfer_entries_chunked(client, shareid, share_uk, sekey, to_dir, entries):
    created_dirs = set()
    _ensure_baidu_dir(client, to_dir, created_dirs)
    groups = {}
    for item in entries:
        groups.setdefault(item.get("rel_dir") or "", []).append(item)
    saved_count = 0
    for rel_dir, group in groups.items():
        clean_rel = "/".join(re.sub(r'[\\/:*?"<>|]+', " ", p).strip(" .")
                             for p in rel_dir.split("/") if p.strip())
        dest = f"{to_dir}/{clean_rel}" if clean_rel else to_dir
        if clean_rel:
            dest = _ensure_baidu_dir(client, dest, created_dirs)
        try:
            existing_names = {str(x.get("server_filename") or "") for x in client.list_own(dest)}
        except FileNotFoundError:
            existing_names = set()
        todo_ids = [x["fs_id"] for x in group if x["name"] not in existing_names]
        for start in range(0, len(todo_ids), BAIDU_SAVE_BATCH):
            batch = todo_ids[start:start + BAIDU_SAVE_BATCH]
            res = transfer(client, shareid, share_uk, sekey, batch, dest)
            if res.get("errno") not in (0, 12):
                return -1, res
            saved_count += len(batch)
    return saved_count, None


def create_share(client, fsids, pwd="", period=0):
    return client.req("/share/set", {"channel": "chunlei", "web": 1, "app_id": 250528,
        "bdstoken": client.token(), "clienttype": 0}, {"fid_list": json.dumps(fsids), "pwd": pwd,
        "period": period, "schannel": 4, "channel": "chunlei", "web": 1})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--probe", action="store_true")
    parser.add_argument("--url")
    parser.add_argument("--passcode", "--code", default="")
    parser.add_argument("--title", default="")
    parser.add_argument("--dir", default="")
    parser.add_argument("--folder", default="/快影自动追剧")
    parser.add_argument("--no-share", action="store_true")
    parser.add_argument("--filter-json", default="")
    args = parser.parse_args()
    try:
        client = Baidu(cookie_str())
        if args.probe:
            quota = client.quota()
            print(json.dumps({"ok": bool(quota.get("total")), "space": quota}, ensure_ascii=False))
            return
        if not args.url:
            print(json.dumps({"ok": False, "error": "need --url"}, ensure_ascii=False))
            return
        surl, pwd = parse_share(args.url, args.passcode)
        shareid, share_uk, sekey = resolve(client, surl, pwd)
        to_dir = _clean_baidu_path(args.dir or (args.folder.rstrip("/") + "/" + re.sub(r'[\\/:*?"<>|]+', " ", args.title or surl)))
        real_coverage = []
        all_share_files = None
        if args.filter_json and args.no_share:
            from core import filter_share_entries
            filter_spec = json.loads(args.filter_json)
            all_share_files = collect_share_files(client, shareid, share_uk, sekey=sekey)
            if all_share_files:
                needed, meta = filter_share_entries(all_share_files, filter_spec)
                real_coverage = meta.get("real_coverage") or []
                if meta.get("no_valid_episodes"):
                    print(json.dumps({"ok": True, "skipped_all_owned": True, "no_valid_episodes": True,
                                      "files": 0, "title": args.title, "folder": "",
                                      "real_coverage": []},
                                     ensure_ascii=False))
                    return
                if meta.get("all_owned"):
                    print(json.dumps({"ok": True, "skipped_all_owned": True, "files": 0,
                                      "title": args.title, "folder": "",
                                      "real_coverage": real_coverage},
                                     ensure_ascii=False))
                    return
                if len(needed) < len(all_share_files) or len(all_share_files) > BAIDU_SAVE_BATCH:
                    saved_count, err_resp = _transfer_entries_chunked(
                        client, shareid, share_uk, sekey, to_dir, needed)
                    if err_resp is not None:
                        print(json.dumps({"ok": False, "stage": "transfer",
                                          "error": _format_baidu_error("百度差量转存失败", err_resp),
                                          "resp": err_resp}, ensure_ascii=False))
                        return
                    if saved_count == 0:
                        print(json.dumps({"ok": True, "skipped_all_owned": True, "files": 0,
                                          "title": args.title, "folder": to_dir,
                                          "real_coverage": real_coverage},
                                         ensure_ascii=False))
                        return
                    print(json.dumps({"ok": True, "files": saved_count, "title": args.title,
                                      "folder": to_dir, "selective": len(needed) < len(all_share_files),
                                      "real_coverage": real_coverage},
                                     ensure_ascii=False))
                    return
        files = list_files(client, shareid, share_uk, "/", sekey) if sekey else list_files(client, shareid, share_uk)
        source_ids = [f.get("fs_id") for f in files if f.get("fs_id")]
        if not source_ids:
            raise RuntimeError("分享内没有文件")
        _ensure_baidu_dir(client, to_dir)
        result = transfer(client, shareid, share_uk, sekey, source_ids, to_dir)
        if result.get("errno") not in (0, 12):
            # 非会员整目录转存遇到 120（文件数超限）时自动拆成小批递归转存
            if args.no_share and result.get("errno") == 120:
                if all_share_files is None:
                    all_share_files = collect_share_files(client, shareid, share_uk, sekey=sekey)
                if all_share_files:
                    saved_count, err_resp = _transfer_entries_chunked(
                        client, shareid, share_uk, sekey, to_dir, all_share_files)
                    if err_resp is None and saved_count > 0:
                        out = {"ok": True, "files": saved_count, "title": args.title, "folder": to_dir}
                        if real_coverage:
                            out["real_coverage"] = real_coverage
                        print(json.dumps(out, ensure_ascii=False))
                        return
            print(json.dumps({"ok": False, "stage": "transfer",
                              "error": _format_baidu_error("百度转存失败", result), "resp": result},
                             ensure_ascii=False))
            return
        own = []
        for _ in range(18):
            own = client.list_own(to_dir)
            if own:
                break
            time.sleep(5)
        own_ids = [f.get("fs_id") for f in own if f.get("fs_id")]
        if not own_ids:
            raise RuntimeError("转存后未在目标目录读到文件")
        if args.no_share:
            out = {"ok": True, "files": len(own_ids), "title": args.title, "folder": to_dir}
            if real_coverage:
                out["real_coverage"] = real_coverage
            print(json.dumps(out, ensure_ascii=False))
            return
        share = create_share(client, own_ids, period=0)
        if share.get("errno") != 0 or not share.get("link"):
            print(json.dumps({"ok": False, "stage": "share", "error": "百度建分享失败", "resp": share},
                             ensure_ascii=False))
            return
        print(json.dumps({"ok": True, "share_url": share["link"], "passcode": share.get("pwd") or "",
                          "files": len(own_ids), "title": args.title, "folder": to_dir}, ensure_ascii=False))
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
