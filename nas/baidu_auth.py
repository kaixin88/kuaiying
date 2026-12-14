#!/usr/bin/env python3
"""百度网盘授权：官方 passport 扫码；也支持手动粘贴 Cookie。"""
from __future__ import annotations

import base64
import http.cookiejar
import io
import json
import re
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"


def qr_data_uri(payload: str) -> str:
    import qrcode
    import qrcode.image.svg
    image = qrcode.make(payload, image_factory=qrcode.image.svg.SvgPathImage)
    buf = io.BytesIO()
    image.save(buf)
    return "data:image/svg+xml;base64," + base64.b64encode(buf.getvalue()).decode()


def _loose_json(text: str) -> dict:
    """百度接口会返回单引号包裹的类 JSON，且嵌套字段带转义；按最外层花括号宽容解析。"""
    body = str(text or "")
    start = body.find("{")
    if start < 0:
        raise RuntimeError("百度登录接口返回无法识别")
    depth, end = 0, -1
    for index in range(start, len(body)):
        char = body[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                end = index + 1
                break
    if end < 0:
        raise RuntimeError("百度登录接口返回无法识别")
    body = body[start:end]
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        pass
    # 单引号 JSON：先还原字面 \n，再整体转成合法 JSON；解析失败保留原始换行。
    fixed = re.sub(r"'([^']*)'", lambda m: json.dumps(m.group(1).replace("\\n", "\n")), body)
    return json.loads(fixed)


def jsonp(text: str) -> dict:
    """剥离 callback 包裹后解析；不能预先替换转义符，否则嵌套 JSON 会被破坏。"""
    return _loose_json(text)



def start_qr(session: dict) -> None:
    """在线程中运行，session 由调用方持有；成功时写入 cookie。"""
    from core import save_drive_cookie
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    opener.addheaders = [("User-Agent", UA), ("Referer", "https://pan.baidu.com/")]

    def get(url: str, params: dict | None = None):
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        return opener.open(url, timeout=35).read().decode("utf-8", "replace")

    try:
        session.update(state="running", message="正在申请百度二维码")
        gid = str(uuid.uuid4()).upper()
        stamp = int(time.time() * 1000)
        data = _loose_json(get("https://passport.baidu.com/v2/api/getqrcode", {
            "lp": "pc", "tpl": "netdisk", "apiver": "v3", "tt": stamp, "gid": gid, "_": stamp}))
        if str(data.get("errno")) != "0" or not data.get("sign"):
            raise RuntimeError("申请二维码失败：" + str(data)[:500])
        sign = data["sign"]
        payload = ("https://wappass.baidu.com/wp/?qrlogin&error=0&sign=" + sign +
                   "&cmd=login&lp=pc&tpl=netdisk&adapter=3&qrloginfrom=pc")
        session.update(qr=qr_data_uri(payload), payload=payload, message="请用百度网盘 App 扫码并确认")
        deadline = time.time() + 240
        channel = None
        while time.time() < deadline and not session.get("cancel"):
            stamp = int(time.time() * 1000)
            data = jsonp(get("https://passport.baidu.com/channel/unicast", {
                "channel_id": sign, "gid": gid, "tpl": "netdisk", "apiver": "v3", "tt": stamp, "_": stamp}))
            if str(data.get("errno")) == "0":
                channel = _loose_json(str(data.get("channel_v") or "{}"))
                status = int(channel.get("status", 1))
                if status == 0:
                    break
                if status == 1:
                    session["message"] = "已扫码，请在手机上确认"
                if status == 2:
                    raise RuntimeError("已取消扫码授权")
            time.sleep(2)
        if not channel or int(channel.get("status", 1)) != 0:
            raise RuntimeError("二维码已过期，请重新获取")
        bduss = channel.get("v") or ""
        if not bduss:
            raise RuntimeError("扫码成功但未取得登录票据")
        get("https://passport.baidu.com/v3/login/main/qrbdusslogin", {
            "bduss": bduss, "loginVersion": "v4", "qrcode": 1, "tpl": "netdisk", "apiver": "v3",
            "tt": int(time.time() * 1000), "v": int(time.time() * 1000)})
        opener.open("https://pan.baidu.com/disk/main", timeout=35).read(1000)
        cookies = [c for c in jar if "baidu.com" in (c.domain or "")]
        cookie = "; ".join(f"{c.name}={c.value}" for c in cookies)
        if "BDUSS=" not in cookie:
            cookie = "BDUSS=" + bduss + ("; " + cookie if cookie else "")
        save_drive_cookie("baidu", cookie)
        try:
            import account
            import auth
            from core import mark_auth_verified
            mark_auth_verified("baidu", True)
            account.forget("baidu")
            auth.trigger_auth_test_save("baidu")
        except Exception:
            pass
        session.update(state="success", message="百度网盘授权成功", qr=None, payload=None)
    except Exception as exc:
        session.update(state="error", message=str(exc))


