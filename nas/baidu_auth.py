#!/usr/bin/env python3
"""百度账号授权：官方 passport 扫码；密码登录遇验证码时转交互处理。"""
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


def jsonp(text: str) -> dict:
    text = text.strip().replace('\\"', '"')
    match = re.search(r"\{.*\}", text, re.S)
    if not match:
        raise RuntimeError("百度登录接口返回无法识别")
    return json.loads(match.group(0))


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
        data = json.loads(get("https://passport.baidu.com/v2/api/getqrcode", {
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
                channel = json.loads(data["channel_v"])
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
        session.update(state="success", message="百度网盘授权成功", qr=None, payload=None)
    except Exception as exc:
        session.update(state="error", message=str(exc))


def password_login(username: str, password: str, captcha_input=None) -> str:
    """百度账号密码登录。密码只用于本次官方接口请求，返回 Cookie，不保存密码。"""
    try:
        import requests
        import rsa
    except ImportError as exc:
        raise RuntimeError("密码登录需要依赖：pip install requests rsa") from exc
    session = requests.Session()
    session.headers.update({"User-Agent": UA, "Referer": "https://www.baidu.com/"})
    session.get("https://www.baidu.com/", timeout=30)
    servertime = session.get("https://wappass.baidu.com/wp/api/security/antireplaytoken", timeout=30).json().get("time")
    key_text = session.get("https://wappass.baidu.com/static/touch/js/login_d9bffc9.js", timeout=30).text
    match = re.findall(r',rsa:\"(.*?)\",error:', key_text)
    modulus = match[0] if match else None
    if not modulus:
        raise RuntimeError("百度登录公钥接口已变化，请改用扫码或 Cookie")
    timestamp = str(int(time.time() / 1000)) + "773_357"
    traceid = session.get("https://wappass.baidu.com/", timeout=30).headers.get("Trace-Id") or ""

    def encrypt(value: str) -> str:
        # 百度此接口使用反向明文与 RSA 公钥加密，不在本地保存密码。
        message = (value + str(servertime))[::-1].encode()
        key = rsa.PublicKey(int(modulus, 16), int("10001", 16))
        size = rsa.common.byte_size(key.n)
        padded = b"\x00\x00" + b"\x00" * (size - len(message) - 3) + b"\x00" + message
        encrypted = rsa.core.encrypt_int(rsa.transform.bytes2int(padded), key.e, key.n)
        return rsa.transform.int2bytes(encrypted, size).hex()

    encrypted = encrypt(password)
    captcha, codestring = "", ""
    for _ in range(4):
        data = {
            "username": username, "password": encrypted, "verifycode": captcha, "vcodestr": codestring,
            "isphone": "0", "loginmerge": "1", "action": "login", "uid": timestamp,
            "skin": "default_v2", "servertime": servertime, "gid": str(uuid.uuid4()).upper(),
            "logLoginType": "wap_loginTouch", "traceid": traceid,
        }
        response = session.post("https://wappass.baidu.com/wp/api/login", data=data, timeout=35, headers={
            "Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json",
            "Referer": "https://wappass.baidu.com/", "X-Requested-With": "XMLHttpRequest"})
        result = response.json()
        code = str((result.get("errInfo") or {}).get("no"))
        if code == "0":
            session.get("https://pan.baidu.com/disk/main", timeout=35)
            cookie = "; ".join(f"{c.name}={c.value}" for c in session.cookies if "baidu.com" in (c.domain or ""))
            if "BDUSS=" not in cookie:
                raise RuntimeError("登录成功但未取得 BDUSS，请改用扫码")
            return cookie
        if code == "500002":
            codestring = (result.get("data") or {}).get("codeString") or ""
            if not captcha_input:
                raise RuntimeError("百度要求图形验证码，请在命令行执行密码登录，或改用扫码")
            image = session.get("https://wappass.baidu.com/cgi-bin/genimage?" + codestring, timeout=30).content
            captcha = captcha_input(image)
            continue
        if code in ("400101", "400023"):
            raise RuntimeError("百度要求手机或邮箱二次验证，请改用扫码登录")
        if code == "400010":
            raise RuntimeError("账号或密码不正确")
        raise RuntimeError((result.get("errInfo") or {}).get("msg") or "百度密码登录失败")
    raise RuntimeError("验证码尝试次数过多")
