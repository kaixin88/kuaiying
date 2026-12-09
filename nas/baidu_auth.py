#!/usr/bin/env python3
"""百度账号授权：官方 passport 扫码；密码登录遇验证码时转交互处理。"""
from __future__ import annotations

import base64
import http.cookiejar
import io
import json
import random
import re
import string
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


def _callback() -> str:
    return "bd__cbs__" + "".join(random.choice(string.ascii_lowercase) for _ in range(6))


def _login_cert(session, stamp: int, gid: str) -> tuple[str, str, str]:
    """取登录 token 与 RSA 公钥（PEM）及配套 key。"""
    data = _loose_json(session.get(
        "https://passport.baidu.com/v2/api/?getapi&tpl=netdisk&apiver=v3&class=login"
        f"&tt={stamp}&logid={stamp}&callback={_callback()}", timeout=30).text)
    token = str((data.get("data") or {}).get("token") or "")
    if not token:
        raise RuntimeError("百度登录接口没有返回 token，请改用扫码或 Cookie")
    cert = _loose_json(session.get("https://passport.baidu.com/v2/getpublickey", params={
        "token": token, "tpl": "netdisk", "apiver": "v3", "tt": stamp, "gid": gid,
        "callback": _callback()}, timeout=30).text)
    pem = str(cert.get("pubkey") or "").replace("\\n", "\n").strip()
    key = str(cert.get("key") or "")
    if not pem or "BEGIN PUBLIC KEY" not in pem or not key:
        raise RuntimeError("百度登录公钥接口已变化，请改用扫码或 Cookie")
    return token, pem, key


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
        session.update(state="success", message="百度网盘授权成功", qr=None, payload=None)
    except Exception as exc:
        session.update(state="error", message=str(exc))


def _login_form(username: str, token: str, rsakey: str, encrypted: str, stamp: int,
                captcha: str = "", codestring: str = "") -> dict:
    """passport v2 登录表单；密码是 jsencrypt 密文，必须带 rsakey 与 crypttype=12。"""
    return {
        "charset": "UTF-8", "token": token, "t": str(stamp), "cm": "1", "id": username,
        "apiver": "v3", "tt": str(stamp), "subpro": "netdisk_web", "tpl": "netdisk",
        "ppui_logintime": "31000", "callback": "parent." + _callback(),
        "password": encrypted, "rsakey": rsakey, "crypttype": "12",
        "verifycode": captcha, "codestring": codestring, "u": "https://pan.baidu.com/",
        "staticpage": "https://wappass.baidu.com/static/cache/successV3.html",
        "logLoginType": "pc_loginBasic", "loginType": "basic",
    }


_LOGIN_STATES: dict[str, dict] = {}
_LOGIN_TTL = 300


def _login_attempt(state: dict) -> dict:
    """提交一次密码登录；返回成功 Cookie，或需要图形验证码时的会话信息。"""
    session = state["session"]
    form = _login_form(state["username"], state["token"], state["rsakey"], state["encrypted"],
                       state["stamp"], state.get("captcha", ""), state.get("codestring", ""))
    response = session.post("https://passport.baidu.com/v2/api/?login", data=form,
                            timeout=35, headers={"Content-Type": "application/x-www-form-urlencoded"})
    text = response.text
    match = re.search(r"err_no=(\d+)", text)
    errno = match.group(1) if match else ""
    if not errno:
        try:
            errno = str((_loose_json(text).get("errInfo") or {}).get("no") or "")
        except Exception:
            errno = ""
    if errno in ("0", ""):
        session.get("https://pan.baidu.com/disk/main", timeout=35)
        cookie = "; ".join(f"{c.name}={c.value}" for c in session.cookies
                           if "baidu.com" in (c.domain or ""))
        if "BDUSS=" not in cookie:
            raise RuntimeError("登录成功但未取得 BDUSS，请改用扫码")
        return {"ok": True, "cookie": cookie}
    if errno in ("257", "400010"):
        found = re.search(r"codestring=([0-9a-zA-Z]+)", text)
        if found:
            state["codestring"] = found.group(1)
            image = session.get("https://passport.baidu.com/cgi-bin/genimage?" + state["codestring"],
                                timeout=30).content
            if image:
                # 清理过期会话，避免内存常驻
                now = time.time()
                for key in [k for k, v in _LOGIN_STATES.items() if v.get("expires", 0) < now]:
                    _LOGIN_STATES.pop(key, None)
                sid = uuid.uuid4().hex
                state["expires"] = now + _LOGIN_TTL
                _LOGIN_STATES[sid] = state
                return {"ok": False, "need_captcha": True, "sid": sid,
                        "image": "data:image/png;base64," + base64.b64encode(image).decode()}
        if "switchtobind=1" in text:
            raise RuntimeError("百度要求这个账号先做一次安全验证（常见是短信或设备确认）；"
                               "这一步只能在百度 App 或网页里完成，请改用扫码登录")
        raise RuntimeError("账号或密码不正确；如果确认无误，说明百度触发了安全风控，请改用扫码")
    if errno in ("400023", "400101", "400031"):
        raise RuntimeError("百度要求手机或邮箱二次验证，请改用扫码登录")
    message = re.search(r'"msg"\s*:\s*"([^"]+)"', text)
    raise RuntimeError(message.group(1) if message else f"百度密码登录失败（错误码 {errno}）")


def password_start(username: str, password: str) -> dict:
    """发起密码登录。密码只用于本次请求，不保存。

    百度已把登录加密换成标准 jsencrypt：公钥来自 v2/getpublickey（PEM），
    密码用 RSA PKCS#1 v1.5 加密后 base64，并随表单提交 rsakey 与 crypttype=12。
    """
    try:
        import requests
        import rsa
    except ImportError as exc:
        raise RuntimeError("密码登录需要依赖：pip install requests rsa") from exc
    session = requests.Session()
    session.headers.update({"User-Agent": UA, "Referer": "https://passport.baidu.com/v2/?login"})
    session.get("https://www.baidu.com/", timeout=30)
    stamp = int(time.time() * 1000)
    gid = str(uuid.uuid4()).upper()
    token, pem, rsakey = _login_cert(session, stamp, gid)
    try:
        pubkey = rsa.PublicKey.load_pkcs1_openssl_pem(pem.encode())
    except Exception as exc:
        raise RuntimeError("百度登录公钥格式无法解析，请改用扫码或 Cookie") from exc
    encrypted = base64.b64encode(rsa.encrypt(password.encode(), pubkey)).decode()
    return _login_attempt({"session": session, "username": username, "token": token,
                           "rsakey": rsakey, "encrypted": encrypted, "stamp": stamp})


def password_resume(sid: str, captcha: str) -> dict:
    """带图形验证码重试一次；会话只保留 5 分钟。"""
    state = _LOGIN_STATES.pop(str(sid), None)
    if not state or state.get("expires", 0) < time.time():
        raise RuntimeError("验证码已过期，请重新点登录获取新验证码")
    state["captcha"] = str(captcha or "")
    return _login_attempt(state)


def password_login(username: str, password: str, captcha_input=None) -> str:
    """命令行/脚本入口：需要图形验证码时通过回调取输入。"""
    result = password_start(username, password)
    for _ in range(4):
        if result.get("ok"):
            return result["cookie"]
        if not result.get("need_captcha"):
            break
        if not captcha_input:
            raise RuntimeError("百度要求图形验证码，请在网页上完成，或改用扫码")
        image = base64.b64decode(str(result["image"]).split(",", 1)[-1])
        result = password_resume(result["sid"], captcha_input(image))
    raise RuntimeError("验证码尝试次数过多")
