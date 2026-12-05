#!/usr/bin/env python3
"""百度网盘：转存公开分享 -> 生成自有分享链接（纯标准库，Cookie 直连）。

Cookie 需要 BDUSS 与 STOKEN 两项，放在环境变量 BAIDU_COOKIE 里，形如：
    BDUSS=xxxx; STOKEN=yyyy; ...

用法：
    python3 baidu_share.py --probe
    python3 baidu_share.py --url "https://pan.baidu.com/s/1abc?pwd=1234" --title "剧名 1080p" [--dir "/快影/剧名"]
输出单行 JSON。百度接口随网页改版可能变化，报错会原样带出 code/errno。
"""
import argparse, json, os, re, sys, time, urllib.parse, urllib.request, http.cookiejar

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
PAN = "https://pan.baidu.com"


def cookie_str():
    c = os.environ.get("BAIDU_COOKIE", "").strip()
    if not c:
        sys.exit(json.dumps({"ok": False, "error": "missing BAIDU_COOKIE"}, ensure_ascii=False))
    return c


class Baidu:
    def __init__(self, cookie):
        self.cookie = cookie
        self.jar = http.cookiejar.CookieJar()
        for part in cookie.split(";"):
            if "=" not in part:
                continue
            k, v = part.split("=", 1)
            self.jar.set_cookie(http.cookiejar.Cookie(
                0, k.strip(), v.strip(), None, False, ".baidu.com", False, False,
                "/", True, False, None, False, None, None, {}))
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        self.opener.addheaders = [("User-Agent", UA), ("Referer", PAN + "/")]
        self.bdstoken = ""

    def req(self, path, params=None, data=None):
        url = PAN + path + ("?" + urllib.parse.urlencode(params) if params else "")
        body = urllib.parse.urlencode(data).encode() if data else None
        r = self.opener.open(urllib.request.Request(url, data=body), timeout=40)
        return json.loads(r.read().decode("utf-8", "ignore"))

    def token(self):
        if not self.bdstoken:
            d = self.req("/api/gettemplatevariable", {"fields": '["bdstoken"]'})
            self.bdstoken = (d.get("result") or {}).get("bdstoken") or ""
        return self.bdstoken

    def quota(self):
        d = self.req("/api/quota", {"checkexpire": 1, "checkfree": 1})
        return {"total": d.get("total"), "used": d.get("used"), "free": d.get("free")}


def parse_share(url):
    """返回 (surl, pwd)。"""
    pwd = None
    m = re.search(r"(?:pwd=|提取码:?)([0-9a-zA-Z]{4})", url)
    if m:
        pwd = m.group(1)
    m = re.search(r"/s/([0-9a-zA-Z_-]+)", url) or re.search(r"surl=([0-9a-zA-Z_-]+)", url)
    if not m:
        raise SystemExit(json.dumps({"ok": False, "error": "无法解析分享链接"}, ensure_ascii=False))
    surl = m.group(1)
    return surl, pwd


def resolve(b, surl, pwd):
    """取 shareid / share_uk / sekey，必要时先验证提取码。"""
    html = b.opener.open(PAN + "/s/" + surl + ("?pwd=" + pwd if pwd else ""), timeout=40)\
                 .read().decode("utf-8", "ignore")
    sid = re.search(r'"shareid":(\d+)', html) or re.search(r'shareid=(\d+)', html)
    uk = re.search(r'"share_uk":"?(\d+)', html)
    if not sid or not uk:
        raise SystemExit(json.dumps({"ok": False, "error": "解析 shareid 失败，可能需要提取码或链接已失效"},
                                    ensure_ascii=False))
    shareid, share_uk = sid.group(1), uk.group(1)
    sekey = ""
    if pwd:
        d = b.req("/share/verify", {"surl": surl, "t": int(time.time() * 1000), "channel": "chunlei",
                                    "web": "1", "app_id": "250528", "clienttype": "0"},
                  {"pwd": pwd, "vcode": "", "vcode_str": ""})
        if d.get("errno") != 0:
            raise SystemExit(json.dumps({"ok": False, "stage": "verify", "resp": d}, ensure_ascii=False))
        sekey = urllib.parse.unquote((d.get("randsk") or ""))
        if sekey:
            b.jar.set_cookie(http.cookiejar.Cookie(
                0, "BDCLND", sekey, None, False, ".baidu.com", False, False, "/", True,
                False, None, False, None, None, {}))
    return shareid, share_uk, sekey


def list_files(b, shareid, share_uk, dir_path="/"):
    d = b.req("/share/list", {"uk": share_uk, "shareid": shareid, "order": "other", "desc": 1,
                              "showempty": 0, "web": 1, "page": 1, "num": 100,
                              "dir": dir_path, "t": int(time.time() * 1000),
                              "channel": "chunlei", "app_id": "250528", "clienttype": "0"})
    return d.get("list") or []


def transfer(b, shareid, share_uk, sekey, fsids, to_dir):
    return b.req("/share/transfer", {"shareid": shareid, "from": share_uk, "sekey": sekey,
                                     "channel": "chunlei", "web": 1, "app_id": 250528,
                                     "bdstoken": b.token(), "clienttype": 0},
                 {"fsidlist": json.dumps(fsids), "path": to_dir})


def create_share(b, fsids, pwd="", period=0):
    return b.req("/share/set", {"channel": "chunlei", "web": 1, "app_id": 250528,
                                "bdstoken": b.token(), "clienttype": 0},
                 {"fid_list": json.dumps(fsids), "pwd": pwd, "period": period,
                  "schannel": 4, "channel": "chunlei", "web": 1})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--probe", action="store_true")
    ap.add_argument("--url")
    ap.add_argument("--title", default="")
    ap.add_argument("--dir", default="")
    a = ap.parse_args()

    b = Baidu(cookie_str())
    if a.probe:
        q = b.quota()
        print(json.dumps({"ok": bool(q.get("total")), "space": q}, ensure_ascii=False))
        return
    if not a.url:
        print(json.dumps({"ok": False, "error": "need --url"}))
        return

    surl, pwd = parse_share(a.url)
    shareid, share_uk, sekey = resolve(b, surl, pwd)
    files = list_files(b, shareid, share_uk)
    fsids = [f.get("fs_id") for f in files if f.get("fs_id")]
    if not fsids:
        print(json.dumps({"ok": False, "stage": "list", "error": "分享内没有文件"}, ensure_ascii=False))
        return

    to_dir = a.dir or ("/快影自动追剧/" + (a.title or surl))
    tr = transfer(b, shareid, share_uk, sekey, fsids, to_dir)
    if tr.get("errno") not in (0, 12):   # 12 = 目标已存在同名，视为可用
        print(json.dumps({"ok": False, "stage": "transfer", "resp": tr}, ensure_ascii=False))
        return

    sh = create_share(b, fsids, pwd="", period=0)
    if sh.get("errno") != 0:
        print(json.dumps({"ok": False, "stage": "share", "resp": sh}, ensure_ascii=False))
        return
    link = sh.get("link") or ""
    print(json.dumps({"ok": bool(link), "share_url": link,
                      "passcode": sh.get("pwd") or "", "files": len(fsids),
                      "title": a.title}, ensure_ascii=False))


if __name__ == "__main__":
    main()
