#!/usr/bin/env python3
"""百度网盘：公开分享转存、差量选集与异步任务状态查询。"""
from __future__ import annotations

import argparse
import http.cookiejar
import json
import os
import random
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

import httpx

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE / "drives"))
try:
    from drives import baidu_web as _bweb  # noqa: E402
except ImportError:  # pragma: no cover
    import baidu_web as _bweb  # type: ignore[no-redef]  # noqa: E402

UA = _bweb.EDGE_UA
PAN = _bweb.PAN_DOMAIN


def cookie_str() -> str:
    value = os.environ.get("BAIDU_COOKIE", "").strip()
    if not value:
        raise RuntimeError("尚未授权百度网盘，请先运行 login baidu")
    return value


class Baidu:
    """百度网盘客户端：日常目录/账号接口走真实桌面 Edge 159 会话，仅保留 opener 供 downloads.py 拉取 dlink 流。"""

    def __init__(self, cookie: str, timeout: float = 45.0):
        self.device = _bweb.load_or_create_baidu_device()
        self.dp = _bweb.DpLogIdTracker()
        self.http = httpx.Client(timeout=timeout, follow_redirects=True)
        pairs = _bweb.apply_cookies_to_httpx(self.http, cookie, self.device)
        self._initial_bduss = pairs.get("BDUSS", "")

        # 保留标准库 CookieJar + opener 供 downloads.py 的 netdisk P2SP dlink 下载流复用
        self.jar = http.cookiejar.CookieJar()
        _bweb.apply_cookies_to_cookiejar(self.jar, pairs)
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        self.opener.addheaders = [
            ("User-Agent", UA),
            ("Accept-Language", "zh-CN,zh;q=0.9,en;q=0.8"),
            ("Referer", PAN + "/"),
        ]
        self.bdstoken = ""
        self.uk = ""

    def _baiduid(self) -> str:
        for c in self.http.cookies.jar:
            if c.name == "BAIDUID" and c.value:
                return c.value
        return str(self.device.get("baiduid") or "")

    def _sync_cookies(self) -> None:
        _bweb.persist_rotated_baidu_cookies(self.http.cookies.jar, self._initial_bduss)
        latest = {}
        for c in self.http.cookies.jar:
            dom = str(c.domain or "").lower()
            if "passport.baidu.com" in dom:
                continue
            if c.name and c.value:
                latest[c.name] = c.value
        if latest:
            _bweb.apply_cookies_to_cookiejar(self.jar, latest)

    def req(self, path: str, params: dict | None = None, data: dict | None = None,
            timeout: float = 45, referer: str | None = None) -> dict:
        url = path if path.startswith("http") else (PAN + path)
        raw_params = dict(params or {})
        tok = self.bdstoken if "bdstoken" not in raw_params else raw_params["bdstoken"]
        full_params = _bweb.build_web_params(
            raw_params, bdstoken=str(tok or ""), baiduid=self._baiduid(),
            dp_tracker=self.dp, uk=self.uk,
        )
        hdrs = _bweb.xhr_headers(referer or (PAN + "/disk/main"), json_body=False)
        if data is not None:
            resp = self.http.post(url, params=full_params, data=data, headers=hdrs, timeout=timeout)
        else:
            resp = self.http.get(url, params=full_params, headers=hdrs, timeout=timeout)
        if resp.status_code == 429:
            msg = "百度网盘接口提示请求过于频繁（HTTP 429），已自动进入退避等待"
            _bweb.record_risk_cooldown(429, msg)
            raise _bweb.BaiduRiskControlError(msg, code=429)
        self._sync_cookies()
        payload = json.loads(resp.text or "{}")
        _bweb.inspect_baidu_error(payload)
        return payload

    def token(self) -> str:
        if not self.bdstoken:
            data = self.req("/api/gettemplatevariable", {"fields": '["bdstoken","uk"]'})
            res = data.get("result") or {}
            if isinstance(res, dict):
                self.bdstoken = str(res.get("bdstoken") or "")
                if res.get("uk"):
                    self.uk = str(res["uk"])
                    self.dp.set_uk(self.uk)
            if not self.bdstoken:
                # 若尚未完成 pan.baidu.com SSO 换票，先导航一次 /disk/main 再取 bdstoken
                try:
                    r_home = self.http.get(f"{PAN}/disk/main", headers=_bweb.nav_headers(), timeout=25)
                    self._sync_cookies()
                    meta = _bweb.parse_share_html(r_home.text)
                    if meta.get("bdstoken"):
                        self.bdstoken = meta["bdstoken"]
                    if meta.get("uk"):
                        self.uk = meta["uk"]
                        self.dp.set_uk(self.uk)
                except Exception:
                    pass
        return self.bdstoken

    def quota(self) -> dict:
        data = self.req("/api/quota", {"checkexpire": 1, "checkfree": 1, "bdstoken": self.token()})
        return {"total": data.get("total"), "used": data.get("used"), "free": data.get("free")}

    def mkdir(self, path: str, referer: str | None = None) -> dict:
        return self.req(
            "/api/create",
            {"a": "commit", "channel": "chunlei", "web": 1, "app_id": 250528,
             "bdstoken": self.token(), "clienttype": 0},
            {"path": path, "isdir": 1, "size": "", "block_list": "[]", "method": "post", "dataType": "json"},
            referer=referer,
        )

    def list_own(self, path: str, with_dlink: bool = False) -> list[dict]:
        params = {
            "dir": path, "order": "name", "desc": 0, "showempty": 0,
            "web": 1, "page": 1, "num": 1000, "channel": "chunlei",
            "app_id": 250528, "bdstoken": self.token(), "clienttype": 0,
        }
        if with_dlink:
            params["dlink"] = 1
        rows: list[dict] = []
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


_REAL_BAIDU_CLIENT = Baidu
BAIDU_SAVE_BATCH = 20


def _clean_baidu_path(path: str) -> str:
    parts = [re.sub(r'[\\/:*?"<>|]+', " ", p).strip(" .") for p in str(path or "").split("/") if p.strip()]
    return "/" + "/".join(p for p in parts if p)


def _ensure_baidu_dir(client, path: str, created: set | None = None, session=None) -> str:
    clean = _clean_baidu_path(path)
    created = created if created is not None else set()
    if session is not None:
        return session.ensure_target_dir(clean, known_dirs=created)
    segs = [p for p in clean.split("/") if p]
    for idx in range(1, len(segs) + 1):
        sub = "/" + "/".join(segs[:idx])
        if sub not in created:
            client.mkdir(sub)
            created.add(sub)
    return clean


def parse_share(url: str, passcode: str = "") -> tuple[str, str]:
    return _bweb.parse_share_url(url, passcode)


def _split_surl(surl: str) -> tuple[str, str]:
    """百度短链 `/s/1xxxx` 比 `/share/verify?surl=xxxx` 多一位前导 '1'；两侧都要对齐。"""
    return _bweb.split_surl(surl)


def resolve(client, surl: str, pwd: str) -> tuple[str, str, str]:
    """兼容回退解析接口（供单测 Mock 与非会话调用方使用）。"""
    if isinstance(client, _REAL_BAIDU_CLIENT):
        sess = _bweb.BaiduSharePageSession(client, f"{PAN}/s/{_split_surl(surl)[0]}", pwd,
                                           human_sim=False, dwell_min=0.0, dwell_max=0.0)
        return sess.open_and_verify()
    page_surl, verify_surl = _split_surl(surl)
    share_referer = f"{PAN}/s/{page_surl}"
    if hasattr(client, "opener"):
        client.opener.addheaders = [("User-Agent", UA), ("Referer", share_referer)]
    sekey = ""
    if pwd:
        data = None
        for candidate in dict.fromkeys([verify_surl, surl]):
            data = client.req(
                "/share/verify",
                {"surl": candidate, "t": int(time.time() * 1000), "bioc": 1,
                 "channel": "chunlei", "web": 1, "app_id": 250528, "clienttype": 0},
                {"pwd": pwd, "vcode": "", "vcode_str": ""},
            )
            if data.get("errno") == 0:
                break
        if not data or data.get("errno") != 0:
            raise RuntimeError("百度提取码校验失败：" + json.dumps(data or {}, ensure_ascii=False))
        randsk = str(data.get("randsk") or "")
        sekey = urllib.parse.unquote(randsk)
        if randsk and hasattr(client, "jar"):
            client.jar.set_cookie(http.cookiejar.Cookie(
                0, "BDCLND", randsk, None, False, ".pan.baidu.com",
                True, True, "/", True, False, None, False, None, None, {},
            ))
    html = client.opener.open(PAN + "/s/" + page_surl + ("?pwd=" + pwd if pwd and not sekey else ""), timeout=45)\
        .read().decode("utf-8", "ignore")
    if not sekey and hasattr(client, "jar"):
        for ck in client.jar:
            if ck.name == "BDCLND" and ck.value:
                sekey = urllib.parse.unquote(ck.value)
                break
    meta = _bweb.parse_share_html(html)
    if not meta["shareid"] or not meta["share_uk"]:
        raise RuntimeError("解析百度分享失败，链接可能失效或需要登录后访问")
    return meta["shareid"], meta["share_uk"], sekey


def list_files(client, shareid: str, share_uk: str, dir_path: str = "/", sekey: str = "") -> list[dict]:
    rows, page = [], 1
    is_root = not dir_path or dir_path == "/"
    while True:
        params = {
            "uk": share_uk, "shareid": shareid, "order": "time" if is_root else "name",
            "desc": 1 if is_root else 0, "showempty": 0, "view_mode": 1, "web": 1,
            "page": page, "num": 100, "t": int(time.time() * 1000),
            "channel": "chunlei", "app_id": 250528, "clienttype": 0,
        }
        if is_root:
            params["root"] = 1
        else:
            params["dir"] = dir_path
        if sekey:
            params["sekey"] = sekey
            params["is_from_web"] = "true"
        data = client.req("/share/list", params)
        if data.get("errno") != 0:
            raise RuntimeError("读取百度分享文件失败：" + json.dumps(data, ensure_ascii=False))
        items = data.get("list") or []
        rows.extend(items)
        if len(items) < 100:
            return rows
        page += 1


def collect_share_files(client, shareid: str, share_uk: str, dir_path: str = "/",
                        prefix: str = "", depth: int = 0, max_depth: int = 4, sekey: str = "") -> list[dict]:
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


def transfer(client, shareid: str, share_uk: str, sekey: str, fsids: list, to_dir: str, session=None) -> dict:
    if session is not None:
        return session.transfer_files(fsids, to_dir)
    return client.req(
        "/share/transfer",
        {"shareid": shareid, "from": share_uk, "sekey": sekey, "ondup": "newcopy", "async": 1,
         "channel": "chunlei", "web": 1, "app_id": 250528, "bdstoken": client.token(), "clienttype": 0},
        {"fsidlist": json.dumps(fsids), "path": to_dir},
    )


def _format_baidu_error(prefix: str, resp: dict) -> str:
    errno = resp.get("errno")
    msg = str(resp.get("show_msg") or resp.get("errmsg") or resp.get("err_msg") or "").strip()
    detail = f"errno={errno}" + (f"，{msg}" if msg else "")
    return f"{prefix}（{detail}）"


def _is_already_saved_resp(resp: dict) -> bool:
    errno = resp.get("errno")
    msg = str(resp.get("show_msg") or resp.get("errmsg") or "").strip()
    if errno in (-8, -30, 31061):
        return True
    if errno == 2 and "文件已存在" in msg:
        return True
    return False


def _transfer_entries_chunked(client, shareid: str, share_uk: str, sekey: str,
                              to_dir: str, entries: list[dict], session=None) -> tuple[int, dict | None]:
    human_sim = bool(session and session.human_sim)
    created_dirs: set = set()
    _ensure_baidu_dir(client, to_dir, created_dirs, session=session)
    groups: dict[str, list[dict]] = {}
    for item in entries:
        groups.setdefault(item.get("rel_dir") or "", []).append(item)
    saved_count = 0
    batch_idx = 0
    for rel_dir, group in groups.items():
        clean_rel = "/".join(re.sub(r'[\\/:*?"<>|]+', " ", p).strip(" .")
                             for p in rel_dir.split("/") if p.strip())
        dest = f"{to_dir}/{clean_rel}" if clean_rel else to_dir
        if clean_rel:
            dest = _ensure_baidu_dir(client, dest, created_dirs, session=session)
        try:
            existing_names = {str(x.get("server_filename") or "") for x in client.list_own(dest)}
        except FileNotFoundError:
            existing_names = set()
        todo_ids = [x["fs_id"] for x in group if x["name"] not in existing_names]
        for start in range(0, len(todo_ids), BAIDU_SAVE_BATCH):
            if batch_idx > 0 and human_sim:
                time.sleep(random.uniform(2.8, 5.8))
            batch_idx += 1
            batch = todo_ids[start:start + BAIDU_SAVE_BATCH]
            res = (
                transfer(client, shareid, share_uk, sekey, batch, dest, session=session)
                if session is not None
                else transfer(client, shareid, share_uk, sekey, batch, dest)
            )
            if res.get("errno") not in (0, 12) and not _is_already_saved_resp(res):
                return -1, res
            saved_count += len(batch)
    return saved_count, None


def create_share(client, fsids: list, pwd: str = "", period: int = 0) -> dict:
    return client.req(
        "/share/set",
        {"channel": "chunlei", "web": 1, "app_id": 250528, "bdstoken": client.token(), "clienttype": 0},
        {"fid_list": json.dumps(fsids), "pwd": pwd, "period": period, "schannel": 4, "channel": "chunlei", "web": 1},
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--probe", action="store_true")
    parser.add_argument("--url")
    parser.add_argument("--passcode", "--code", default="")
    parser.add_argument("--title", default="")
    parser.add_argument("--dir", default="")
    parser.add_argument("--folder", default="/快影自动追剧")
    parser.add_argument("--no-share", action="store_true")
    parser.add_argument("--filter-json", default="")
    parser.add_argument("--dwell-min", type=float, default=-1.0)
    parser.add_argument("--dwell-max", type=float, default=-1.0)
    parser.add_argument("--no-human-sim", action="store_true")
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
        is_real_client = isinstance(client, _REAL_BAIDU_CLIENT)
        session = None
        dwell_seconds = 0.0

        if is_real_client:
            sim_enabled, cfg_min, cfg_max = _bweb.human_sim_settings()
            if args.no_human_sim:
                sim_enabled = False
            d_min = args.dwell_min if args.dwell_min >= 0 else cfg_min
            d_max = args.dwell_max if args.dwell_max >= 0 else max(d_min, cfg_max)
            if sim_enabled:
                _bweb.enforce_inter_transfer_gap(20.0, 40.0)
            session = _bweb.BaiduSharePageSession(
                client, args.url, pwd,
                human_sim=sim_enabled, dwell_min=d_min, dwell_max=d_max,
            )
            shareid, share_uk, sekey = session.open_and_verify()
        else:
            shareid, share_uk, sekey = resolve(client, surl, pwd)

        fallback_title = args.title or (session.raw_title if session is not None else "") or surl
        to_dir = _clean_baidu_path(
            args.dir or (args.folder.rstrip("/") + "/" + re.sub(r'[\\/:*?"<>|]+', " ", fallback_title))
        )
        real_coverage = []
        all_share_files = None

        if args.filter_json and args.no_share:
            from core import filter_share_entries
            filter_spec = json.loads(args.filter_json)
            all_share_files = (
                session.collect_files()
                if session is not None
                else collect_share_files(client, shareid, share_uk, sekey=sekey)
            )
            if all_share_files:
                needed, meta = filter_share_entries(all_share_files, filter_spec)
                real_coverage = meta.get("real_coverage") or []
                if meta.get("no_valid_episodes"):
                    if session is not None:
                        session.finish_without_save()
                    print(json.dumps({"ok": True, "skipped_all_owned": True, "no_valid_episodes": True,
                                      "files": 0, "title": args.title, "folder": "",
                                      "real_coverage": []},
                                     ensure_ascii=False))
                    return
                if meta.get("all_owned"):
                    if session is not None:
                        session.finish_without_save()
                    print(json.dumps({"ok": True, "skipped_all_owned": True, "files": 0,
                                      "title": args.title, "folder": "",
                                      "real_coverage": real_coverage},
                                     ensure_ascii=False))
                    return
                if len(needed) < len(all_share_files) or len(all_share_files) > BAIDU_SAVE_BATCH:
                    if session is not None:
                        dwell_seconds = session.wait_human_browsing_before_save()
                    saved_count, err_resp = _transfer_entries_chunked(
                        client, shareid, share_uk, sekey, to_dir, needed, session=session)
                    if err_resp is not None:
                        print(json.dumps({"ok": False, "stage": "transfer",
                                          "error": _format_baidu_error("百度差量转存失败", err_resp),
                                          "resp": err_resp}, ensure_ascii=False))
                        return
                    if saved_count == 0:
                        if session is not None:
                            session.finish_without_save()
                        print(json.dumps({"ok": True, "skipped_all_owned": True, "files": 0,
                                          "title": args.title, "folder": to_dir,
                                          "real_coverage": real_coverage},
                                         ensure_ascii=False))
                        return
                    if session is not None and session.human_sim:
                        _bweb.mark_transfer_completed()
                        _bweb.clear_risk_cooldown()
                    print(json.dumps({"ok": True, "files": saved_count, "title": args.title,
                                      "folder": to_dir, "selective": len(needed) < len(all_share_files),
                                      "dwell_seconds": dwell_seconds,
                                      "real_coverage": real_coverage},
                                     ensure_ascii=False))
                    return

        if session is not None and session.root_rows:
            files = list(session.root_rows)
            if len(files) >= 100:
                files = list_files(client, shareid, share_uk, "/", sekey) if sekey else list_files(client, shareid, share_uk)
        else:
            files = list_files(client, shareid, share_uk, "/", sekey) if sekey else list_files(client, shareid, share_uk)
        source_ids = [f.get("fs_id") for f in files if f.get("fs_id")]
        if not source_ids:
            raise RuntimeError("分享内没有文件")

        if session is not None:
            dwell_seconds = session.wait_human_browsing_before_save()

        # 若该分享正好属于当前已登录账号本人（如开发者自测连通性外链），建好目标目录即可返回成功
        if args.no_share and session is not None and session.uk and session.uk == str(share_uk):
            _ensure_baidu_dir(client, to_dir, session=session)
            session.sync_cookies()
            out = {"ok": True, "files": len(source_ids), "title": args.title, "folder": to_dir,
                   "self_share": True, "dwell_seconds": dwell_seconds}
            if real_coverage:
                out["real_coverage"] = real_coverage
            print(json.dumps(out, ensure_ascii=False))
            return

        created_dirs: set = set()
        _ensure_baidu_dir(client, to_dir, created_dirs, session=session)
        result = (
            transfer(client, shareid, share_uk, sekey, source_ids, to_dir, session=session)
            if session is not None
            else transfer(client, shareid, share_uk, sekey, source_ids, to_dir)
        )
        errno = result.get("errno")
        if errno not in (0, 12) and not _is_already_saved_resp(result):
            # 非会员/普通会员整目录转存遇到文件数超限（120/130/-33/31075/31174/31175）时自动拆成小批递归转存；
            # 命中限制状态码时已在 inspect_baidu_error 抛出异常退避暂停，绝不降级连刷。
            if args.no_share and errno in _bweb.BATCH_LIMIT_CODES:
                if all_share_files is None:
                    all_share_files = (
                        session.collect_files()
                        if session is not None
                        else collect_share_files(client, shareid, share_uk, sekey=sekey)
                    )
                if all_share_files:
                    saved_count, err_resp = _transfer_entries_chunked(
                        client, shareid, share_uk, sekey, to_dir, all_share_files, session=session)
                    if err_resp is None and saved_count > 0:
                        if session is not None and session.human_sim:
                            _bweb.mark_transfer_completed()
                            _bweb.clear_risk_cooldown()
                        out = {"ok": True, "files": saved_count, "title": args.title, "folder": to_dir,
                               "dwell_seconds": dwell_seconds}
                        if real_coverage:
                            out["real_coverage"] = real_coverage
                        print(json.dumps(out, ensure_ascii=False))
                        return
            print(json.dumps({"ok": False, "stage": "transfer",
                              "error": _format_baidu_error("百度转存失败", result), "resp": result},
                             ensure_ascii=False))
            return

        if session is not None and session.human_sim:
            _bweb.mark_transfer_completed()
            _bweb.clear_risk_cooldown()

        own = []
        for _ in range(18):
            try:
                own = client.list_own(to_dir)
            except FileNotFoundError:
                own = []
            if own:
                break
            time.sleep(5)
        own_ids = [f.get("fs_id") for f in own if f.get("fs_id")]
        if not own_ids and _is_already_saved_resp(result) and args.no_share:
            out = {"ok": True, "files": len(source_ids), "title": args.title, "folder": to_dir,
                   "dwell_seconds": dwell_seconds}
            if real_coverage:
                out["real_coverage"] = real_coverage
            print(json.dumps(out, ensure_ascii=False))
            return
        if not own_ids:
            raise RuntimeError("转存后未在目标目录读到文件")
        if args.no_share:
            out = {"ok": True, "files": len(own_ids), "title": args.title, "folder": to_dir,
                   "dwell_seconds": dwell_seconds}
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
