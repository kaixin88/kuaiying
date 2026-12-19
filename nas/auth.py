#!/usr/bin/env python3
"""统一网盘授权：扫码、Cookie；凭据只保存在本机 data/auth。"""
from __future__ import annotations

import base64
import getpass
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import account
import baidu_auth
import core
import gy_share
from core import (AUTH_FILE, BASE_DIR, DATA_DIR, DRIVE_NAMES, auth_env, clear_drive_auth,
                  load_auth, log, log_activity, remember_first_drive, save_drive_cookie, save_to_drive)

# 不同网盘授权完成后自动转存一份测试文件，验证转存链路连通并建好快影目录；测试文件保留不删除。
AUTH_TEST_SHARES: dict[str, dict[str, str]] = {
    "quark": {
        "share_url": "https://pan.quark.cn/s/7a3b5cb256f2",
        "passcode": "",
    },
    "baidu": {
        "share_url": "https://pan.baidu.com/s/1ALHofUbw1FAbWQfcJwxK-Q?pwd=9ecf",
        "passcode": "9ecf",
    },
}


def _auth_test_marker(drive: str) -> Path:
    return DATA_DIR / f"auth_test_{drive}.done"


def save_auth_test_file(drive: str, cfg: dict | None = None) -> dict:
    """授权完成后保存对应网盘的连通性测试文件（不创建任务卡、不自动删除）。

    每个网盘只在首次授权时转存一次（成功后写标记），之后重新授权/刷新 Cookie 不再重复写入用户网盘。
    """
    spec = AUTH_TEST_SHARES.get(str(drive or "").strip())
    if not spec:
        return {"ok": False, "skipped": True}
    if not configured(drive):
        return {"ok": False, "skipped": True, "reason": "not_authorized"}
    eff_cfg = dict(cfg or core.load_config())
    candidate = {
        "pan_type": drive,
        "share_url": spec["share_url"],
        "passcode": spec.get("passcode") or "",
        "quality": "",
        "raw_title": "授权连通测试",
    }
    drive_label = DRIVE_NAMES.get(drive, drive)
    try:
        res = save_to_drive(drive, candidate, "授权连通测试", eff_cfg)
        folder = res.get("folder") or eff_cfg.get("save_root") or "/快影自动追剧"
        try:
            _auth_test_marker(drive).write_text(str(int(time.time())), encoding="utf-8")
        except OSError:
            pass
        log_activity(f"{drive_label}网盘授权验证：已自动转存测试文件至 {folder}")
        return {"ok": True, "drive": drive, "folder": folder}
    except Exception as exc:
        log(f"{drive_label}网盘授权后测试文件保存未完成（不影响已保存授权）：{exc}")
        return {"ok": False, "drive": drive, "error": str(exc)}


def trigger_auth_test_save(drive: str) -> bool:
    """后台异步执行授权后测试文件保存，不阻塞扫码或 Cookie 保存响应。"""
    if drive not in AUTH_TEST_SHARES:
        return False
    if _auth_test_marker(drive).exists():
        return False
    expected_auth = core.AUTH_FILE
    expected_db = core.DB_FILE

    def _worker():
        if core.AUTH_FILE != expected_auth or core.DB_FILE != expected_db or not expected_auth.exists():
            return
        save_auth_test_file(drive)

    threading.Thread(target=_worker, name=f"auth-test-save-{drive}", daemon=True).start()
    return True

SESSIONS: dict[str, dict] = {}
SESSION_LOCK = threading.Lock()
PRESENCE_CACHE: dict[str, tuple[float, bool]] = {}


SESSION_TTL = 1800


def _evict_sessions(now: float | None = None) -> None:
    now = now or time.time()
    stale = [sid for sid, data in SESSIONS.items() if now - float(data.get("created_at") or now) > SESSION_TTL]
    for sid in stale:
        SESSIONS.pop(sid, None)


def _set_session(session_id: str, **values) -> None:
    with SESSION_LOCK:
        _evict_sessions()
        entry = SESSIONS.setdefault(session_id, {"created_at": time.time()})
        entry.update(values)


def configured(drive: str) -> bool:
    if drive in ("quark", "baidu"):
        return bool((load_auth().get(drive) or {}).get("cookie"))
    if drive != "guangya":
        return False
    # 光鸭只看本机是否保存了令牌，不在 20 秒一次的状态轮询里启动 Node。
    return gy_share.has_credentials()


def preflight(drive: str) -> dict:
    """授权前检查，只有用户点光鸭授权时才探测 Node。"""
    if drive == "guangya":
        status = gy_share.node_status(refresh=True)
        return {**status, "pan": drive, "requires_node": True}
    if drive in ("quark", "baidu"):
        return {"ok": True, "pan": drive, "requires_node": False,
                "message": f"{DRIVE_NAMES[drive]}无需额外运行时"}
    raise ValueError("未知网盘")


def get_session(session_id: str) -> dict:
    with SESSION_LOCK:
        _evict_sessions()
        return dict(SESSIONS.get(session_id) or {"state": "error", "message": "授权会话不存在或已过期"})


def start_quark_qr(session_id: str) -> None:
    from drives.quark_cli import QRLogin
    session = SESSIONS[session_id]
    try:
        client = QRLogin(timeout=240)
        token, payload = client.get_qr_token()
        _set_session(session_id, qr=baidu_auth.qr_data_uri(payload), payload=payload,
                     message="请用夸克 App 扫码并确认")
        deadline = time.time() + 240
        while time.time() < deadline and not session.get("cancel"):
            result = client.check_login_status(token)
            if result:
                ticket = result["data"]["members"]["service_ticket"]
                cookie = client._get_cookie_by_ticket(ticket)
                if not cookie:
                    raise RuntimeError("扫码成功，但没有取得 Cookie")
                save_drive_cookie("quark", cookie)
                account.forget("quark")
                trigger_auth_test_save("quark")
                _set_session(session_id, state="success", message="夸克网盘授权成功", qr=None, payload=None)
                return
            time.sleep(2)
        if not session.get("cancel"):
            raise RuntimeError("二维码已过期，请重新获取")
    except Exception as exc:
        _set_session(session_id, state="error", message=str(exc))


def start_baidu_qr(session_id: str) -> None:
    baidu_auth.start_qr(SESSIONS[session_id])


def start_guangya_qr(session_id: str) -> None:
    try:
        gy_share.ensure_node()
        result = gy_share.run_command("login", device_login=True, timeout=90)
        data = result.get("data") or {}
        if data.get("logged_in") is True or result.get("code") == "OK":
            PRESENCE_CACHE["guangya"] = (time.time(), True)
            remember_first_drive("guangya")
            _set_session(session_id, state="success", message="光鸭网盘已授权")
            return
        qr_path = data.get("qr_code_path")
        if not qr_path:
            raise RuntimeError("没有取得二维码：" + str(result)[:700])
        image = Path(qr_path).read_bytes()
        qr = "data:image/png;base64," + base64.b64encode(image).decode()
        _set_session(session_id, qr=qr, message="请用光鸭 App 扫码并确认", expires_at=data.get("expires_at"),
                     agreement=data.get("user_agreement_url"), privacy=data.get("privacy_policy_url"))
        deadline = time.time() + 240
        while time.time() < deadline and not SESSIONS[session_id].get("cancel"):
            status = gy_share.run_command("login-status", timeout=45)
            value = status.get("data") or {}
            if value.get("logged_in") is True:
                PRESENCE_CACHE["guangya"] = (time.time(), True)
                account.forget("guangya")
                remember_first_drive("guangya")
                trigger_auth_test_save("guangya")
                _set_session(session_id, state="success", message="光鸭网盘授权成功", qr=None)
                return
            if status.get("code") == "LOGIN_DENIED" or value.get("state") == "CANCELLED":
                raise RuntimeError("已取消光鸭授权")
            time.sleep(2)
        if not SESSIONS[session_id].get("cancel"):
            raise RuntimeError("二维码已过期，请重新获取")
    except Exception as exc:
        _set_session(session_id, state="error", message=str(exc))


def start_qr(drive: str) -> str:
    if drive not in ("quark", "guangya", "baidu"):
        raise ValueError("未知网盘")
    session_id = uuid.uuid4().hex
    now = time.time()
    with SESSION_LOCK:
        _evict_sessions(now)
        SESSIONS[session_id] = {"state": "running", "message": "正在申请二维码",
                                "drive": drive, "created_at": now}
    target = {"quark": start_quark_qr, "baidu": start_baidu_qr,
              "guangya": start_guangya_qr}[drive]
    thread = threading.Thread(target=target, args=(session_id,), daemon=True)
    thread.start()
    return session_id


def cookie_login(drive: str, cookie: str | None = None) -> None:
    if drive not in ("quark", "baidu"):
        raise ValueError(f"{DRIVE_NAMES.get(drive, drive)}不使用 Cookie 登录，请使用官方扫码/账号授权")
    if cookie is None:
        cookie = getpass.getpass(f"粘贴{DRIVE_NAMES[drive]} Cookie（输入不显示）：")
    if not account.validate_cookie(drive, cookie).get("name"):
        raise ValueError("Cookie 验证失败，现有授权已保留")
    save_drive_cookie(drive, cookie)
    account.forget(drive)
    trigger_auth_test_save(drive)
    print(f"{DRIVE_NAMES[drive]} Cookie 已保存到本机")


def sms_login_guangya() -> None:
    """官方客户端会打开本机登录页，可切换手机号验证码登录。"""
    result = gy_share.run_command("login", device_login=False, timeout=90)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    print("请在光鸭官方登录页选择手机号验证码登录；远程无桌面环境请改用扫码。")


def probe(drive: str) -> dict:
    scripts = {"quark": "qshare.py", "guangya": "gy_share.py", "baidu": "baidu_share.py"}
    if drive not in scripts:
        raise ValueError("未知网盘")
    if drive == "guangya" and not gy_share.has_credentials():
        return {"ok": False, "authorized": False, "reason": "not_authorized",
                "message": "尚未授权光鸭"}
    try:
        proc = subprocess.run([sys.executable, str(BASE_DIR / scripts[drive]), "--probe"],
                              cwd=BASE_DIR, env=auth_env(), capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=90)
        line = [x for x in proc.stdout.splitlines() if x.strip()]
        result = json.loads(line[-1]) if line else {"ok": False, "error": proc.stderr[-500:]}
        return result
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def logout(drive: str) -> None:
    if drive in ("quark", "baidu"):
        clear_drive_auth(drive)
    elif drive == "guangya":
        gy_share.logout()
    else:
        raise ValueError("未知网盘")
    PRESENCE_CACHE.pop(drive, None)
    account.forget(drive)
    try:
        import web
        web.clear_search_state()
    except Exception:
        pass
    print(f"已清除本机的{DRIVE_NAMES[drive]}授权")


def wait_qr(session_id: str) -> dict:
    printed = False
    while True:
        session = get_session(session_id)
        if session.get("payload") and not printed:
            import qrcode
            image = qrcode.QRCode(border=1)
            image.add_data(session["payload"])
            image.make(fit=True)
            image.print_ascii(invert=True)
            printed = True
        elif session.get("qr") and not printed:
            print("二维码已生成。若终端不显示图片，请运行 python3 kuaiying.py ui 在浏览器中扫码。")
            printed = True
        print("\r" + session.get("message", "") + "    ", end="", flush=True)
        if session.get("state") in ("success", "error"):
            print()
            return session
        time.sleep(2)


def login_interactive(drive: str, method: str = "qr", cookie: str | None = None) -> None:
    if method == "cookie":
        cookie_login(drive, cookie)
    elif method == "sms":
        if drive != "guangya":
            raise ValueError("短信验证码登录仅用于光鸭")
        sms_login_guangya()
    elif method == "qr":
        session_id = start_qr(drive)
        result = wait_qr(session_id)
        if result.get("state") != "success":
            raise RuntimeError(result.get("message") or "授权失败")
    else:
        raise ValueError("登录方式应为 qr、cookie 或 sms")
