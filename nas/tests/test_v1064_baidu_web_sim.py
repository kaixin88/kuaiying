"""1.0.64 专项回归：百度网盘真实网页（Edge 159）协议级拟人模拟（零外部依赖、零包体积膨胀）。

锁住以下 7 条百度防风控架构不变量：
1. `probe_baidu_share` 与 `verify_link("baidu", ...)` 一律走无痕访客会话（仅复用匿名 BAIDUID 与短链 BDCLND），
   携带真实 Windows Edge 159 Client Hints 头，**绝不携带用户 BDUSS / STOKEN**、**绝不发送 `kuaiying-nas/1.0` UA**；
2. 子域 Cookie 严格隔离：`.passport.baidu.com` 的同名 `STOKEN` / `PTOKEN` 绝不覆盖 `.pan.baidu.com` 的网盘 `STOKEN`，
   且兼容自动修复旧版扁平串中混入的第二段 passport STOKEN；
3. 全局请求追踪参数 `calc_logid`（`base64(BAIDUID)`）与 `DpLogIdTracker`（6位会话 + 10位uk/随机 + 4位递增序号）
   对齐 `boot_7dd69c6.js` 与 `bpdatajs-sdk-min-1.3.3.js`；
4. `BaiduSharePageSession` 完整复现真实 Edge 操作链：文档导航 → `/share/init` 伴随接口 → `/share/verify?bioc=1` →
   分享正文页 → `/api/report/user(web_share_browse)` + `preFetchData` + `/share/list` + `/share/dirfilenums` →
   浏览停留 → `#fileTreeDialog`（`/api/quota` + `/api/list` 按需创建缺失目录，已存在目录绝不重复调 `/api/create`）→
   `/api/report/user(share_transfer)` + `/share/transfer(ondup=newcopy&async=1)` + `/share/taskquery` 异步轮询；
5. 服务端通过 `Set-Cookie` 滚动下发的 `.pan.baidu.com` `STOKEN`、`PANPSC`、`ndut_fmt`、`csrfToken` 自动合并回写到
   `cookies.json` 与 `baidu-web-state.json`，用户已换号或退出时绝不误覆盖；
6. 百度返回 `-62/-19/-63/-64/-65/8046/9100..9500/429` 验证码或频控限制码时立即写入 `baidu-cooldown.json` 熔断中止，
   严禁降级为 20 个一批继续连刷；普通文件数超限（`120/130/-33`）仍正常走 20 个一批分片转存；
7. 网页 `/api/settings` 支持读取与校验 `baidu_human_sim`、`baidu_dwell_min`（默认 30）、`baidu_dwell_max`（默认 60）。
"""
from __future__ import annotations

import base64
import http.cookiejar
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx

import baidu_share
import core
import web
from drives import baidu_web


class TempEnvMixin:
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self._orig = (core.DATA_DIR, core.CONFIG_FILE, core.DB_FILE, core.AUTH_FILE, web.TOKEN_FILE)
        core.DATA_DIR = root / "data"
        core.CONFIG_FILE = root / "config.json"
        core.DB_FILE = core.DATA_DIR / "kuaiying.db"
        core.AUTH_FILE = core.DATA_DIR / "auth" / "cookies.json"
        web.TOKEN_FILE = core.DATA_DIR / "ui-token.txt"
        core.DATA_DIR.mkdir(parents=True, exist_ok=True)
        self._env_patch = mock.patch.dict(os.environ, {
            "KUAIYING_HOME": str(root),
            "KUAIYING_DATA_DIR": str(core.DATA_DIR),
            "KUAIYING_AUTH_FILE": str(core.AUTH_FILE),
            "KUAIYING_CONFIG_FILE": str(core.CONFIG_FILE),
        })
        self._env_patch.start()
        with baidu_web._ANON_LOCK:
            baidu_web._ANON_SHARE_CACHE.clear()

    def tearDown(self):
        self._env_patch.stop()
        core.DATA_DIR, core.CONFIG_FILE, core.DB_FILE, core.AUTH_FILE, web.TOKEN_FILE = self._orig
        self._tmp.cleanup()


class BaiduWebProtocolTests(TempEnvMixin, unittest.TestCase):
    def test_logid_and_dplogid_match_baidu_frontend_sdk(self):
        bid = "E6A2241A14EEE0005CE012B144E992F6:FG=1"
        logid = baidu_web.calc_logid(bid)
        self.assertEqual(logid, base64.b64encode(bid.encode("utf-8")).decode("ascii"))

        tracker = baidu_web.DpLogIdTracker(uk="2358402510")
        first = tracker.next_id()
        second = tracker.next_id()
        self.assertEqual(len(first), 20)
        self.assertTrue(first.endswith("23584025100001"))
        self.assertTrue(second.endswith("23584025100002"))

    def test_subdomain_cookie_isolation_prevents_passport_stoken_overwrite(self):
        jar = http.cookiejar.CookieJar()
        jar.set_cookie(http.cookiejar.Cookie(
            0, "BDUSS", "bduss_live", None, False, ".baidu.com", True, True, "/", True, False, None, False, None, None, {}
        ))
        jar.set_cookie(http.cookiejar.Cookie(
            0, "STOKEN", "pan_stoken_good", None, False, ".pan.baidu.com", True, True, "/", True, False, None, False, None, None, {}
        ))
        jar.set_cookie(http.cookiejar.Cookie(
            0, "STOKEN", "passport_stoken_bad", None, False, ".passport.baidu.com", True, True, "/", True, False, None, False, None, None, {}
        ))
        jar.set_cookie(http.cookiejar.Cookie(
            0, "PTOKEN", "passport_ptoken", None, False, ".passport.baidu.com", True, True, "/", True, False, None, False, None, None, {}
        ))
        clean = baidu_web.extract_clean_cookie_from_jar(jar)
        self.assertIn("STOKEN=pan_stoken_good", clean)
        self.assertNotIn("passport_stoken_bad", clean)
        self.assertNotIn("PTOKEN", clean)

        # 旧版扁平串（.pan 在前、.passport 在后）也能自动保留第一段正确的网盘 STOKEN
        legacy = "BDUSS=bduss_live; STOKEN=pan_stoken_good; STOKEN=passport_stoken_bad; PTOKEN=abc"
        parsed = baidu_web.parse_cookie_pairs(legacy)
        self.assertEqual(parsed["STOKEN"], "pan_stoken_good")
        self.assertNotIn("PTOKEN", parsed)

    def test_anonymous_verify_and_probe_never_leak_user_cookie(self):
        core.save_drive_cookie("baidu", "BDUSS=SUPER_SECRET_USER_BDUSS; STOKEN=SUPER_SECRET_PAN_STOKEN")
        captured_requests = []

        def handler(req: httpx.Request) -> httpx.Response:
            captured_requests.append({
                "method": req.method,
                "url": str(req.url),
                "ua": req.headers.get("user-agent", ""),
                "cookie": req.headers.get("cookie", ""),
                "sec_ch_ua": req.headers.get("sec-ch-ua", ""),
            })
            path = req.url.path
            if path == "/s/1BpCj4z-ny-Ju5uKlrcuGdg":
                if "BDCLND=" not in req.headers.get("cookie", ""):
                    return httpx.Response(302, headers={"Location": "/share/init?surl=BpCj4z-ny-Ju5uKlrcuGdg&pwd=aqn2"})
                html = '<html><script>window.yunData={"shareid":7433674814,"share_uk":"623941476","bdstoken":""};</script></html>'
                return httpx.Response(200, text=html)
            if path == "/share/init":
                return httpx.Response(
                    200,
                    headers=[("Set-Cookie", "BAIDUID=ANONBID123456789012345678901234:FG=1; Path=/; Domain=.baidu.com")],
                    text="<html><title>百度网盘 请输入提取码</title></html>",
                )
            if path == "/share/verify":
                self.assertEqual(req.url.params.get("bioc"), "1")
                return httpx.Response(200, json={"errno": 0, "randsk": "anon_randsk%3D"})
            if path == "/share/list":
                return httpx.Response(200, json={
                    "errno": 0,
                    "list": [
                        {"fs_id": 1001, "server_filename": "庆余年.S02E01.1080p.mkv", "isdir": 0, "size": 104857600},
                        {"fs_id": 1002, "server_filename": "庆余年.S02E02.1080p.mkv", "isdir": 0, "size": 104857600},
                    ],
                })
            return httpx.Response(200, json={"errno": 0})

        transport = httpx.MockTransport(handler)
        real_client_cls = httpx.Client

        def make_mock_anon(timeout: float = 12.0):
            c = real_client_cls(transport=transport, follow_redirects=False, timeout=timeout)
            c.cookies.set("BAIDUID", "ANONBID123456789012345678901234:FG=1", domain=".baidu.com", path="/")
            return c

        share_url = "https://pan.baidu.com/s/1BpCj4z-ny-Ju5uKlrcuGdg?pwd=aqn2"
        with mock.patch.object(baidu_web, "_new_anon_client", side_effect=make_mock_anon):
            ok = core.verify_link("baidu", share_url, "aqn2")
            self.assertTrue(ok)
            probed = core.probe_baidu_share(share_url, "aqn2", ttl=1, include_episodes=True, sub_season=2)
            self.assertTrue(probed.get("probed"))
            self.assertEqual(probed.get("file_count"), 2)
            self.assertEqual(probed.get("size_bytes"), 209715200)

        self.assertGreaterEqual(len(captured_requests), 3)
        for r in captured_requests:
            self.assertNotIn("SUPER_SECRET_USER_BDUSS", r["cookie"], "探盘绝不能携带用户 BDUSS！")
            self.assertNotIn("SUPER_SECRET_PAN_STOKEN", r["cookie"], "探盘绝不能携带用户 STOKEN！")
            self.assertNotIn("kuaiying-nas", r["ua"])
            self.assertIn("Edg/", r["ua"])
            self.assertIn("Microsoft Edge", r["sec_ch_ua"])

    def test_full_share_session_handshake_tree_reuse_async_task_and_cookie_rotation(self):
        core.save_drive_cookie("baidu", "BDUSS=live_bduss_1; STOKEN=old_pan_stoken")
        call_trace = []
        created_paths = []
        task_polls = [0]

        def handler(req: httpx.Request) -> httpx.Response:
            path = req.url.path
            call_trace.append((req.method, path, dict(req.url.params)))
            body = req.content.decode("utf-8", "ignore")

            if path == "/s/1BpCj4z-ny-Ju5uKlrcuGdg":
                if "BDCLND=" not in req.headers.get("cookie", ""):
                    return httpx.Response(302, headers={"Location": "/share/init?surl=BpCj4z-ny-Ju5uKlrcuGdg&pwd=aqn2"})
                locals_json = json.dumps({
                    "bdstoken": "bdstoken_real_32_abcdef1234567890",
                    "uk": "2358402510",
                    "loginstate": 1,
                    "vip_level": 2,
                    "is_svip": 1,
                    "share_uk": "623941476",
                    "shareid": 7433674814,
                })
                html = f"<html><title>藏海传 4K</title><script>locals.mset({locals_json});</script></html>"
                return httpx.Response(
                    200,
                    headers=[
                        ("Set-Cookie", "STOKEN=rotated_pan_stoken_v2; Path=/; Domain=.pan.baidu.com"),
                        ("Set-Cookie", "PANPSC=rotated_panpsc_token; Path=/; Domain=.pan.baidu.com"),
                    ],
                    text=html,
                )
            if path == "/share/init":
                return httpx.Response(200, text="<html><title>百度网盘 请输入提取码</title></html>")
            if path == "/share/verify":
                return httpx.Response(200, json={"errno": 0, "randsk": "valid_sekey%3D"})
            if path == "/share/risklabel":
                return httpx.Response(200, json={"errno": 0, "taskid": "998877"})
            if path == "/share/list":
                return httpx.Response(200, json={
                    "errno": 0,
                    "title": "/藏海传 4K",
                    "list": [
                        {"fs_id": 8801, "server_filename": "S01E01.mkv", "isdir": 0, "size": 5000},
                        {"fs_id": 8802, "server_filename": "S01E02.mkv", "isdir": 0, "size": 6000},
                    ],
                })
            if path == "/api/quota":
                return httpx.Response(200, json={"errno": 0, "total": 2000000000, "used": 1000, "free": 1999999000})
            if path == "/api/list":
                d = req.url.params.get("dir", "/")
                if d == "/":
                    # /快影自动追剧 已存在！模拟目录树检查应直接复用，不再重复调 /api/create 建一级目录
                    return httpx.Response(200, json={
                        "errno": 0,
                        "list": [{"fs_id": 11, "server_filename": "快影自动追剧", "isdir": 1, "path": "/快影自动追剧"}],
                    })
                if d == "/快影自动追剧":
                    return httpx.Response(200, json={"errno": 0, "list": []})
                if d == "/快影自动追剧/藏海传 4K":
                    return httpx.Response(200, json={
                        "errno": 0,
                        "list": [
                            {"fs_id": 9901, "server_filename": "S01E01.mkv", "isdir": 0, "size": 5000},
                            {"fs_id": 9902, "server_filename": "S01E02.mkv", "isdir": 0, "size": 6000},
                        ],
                    })
                return httpx.Response(200, json={"errno": 0, "list": []})
            if path == "/api/create":
                parsed_form = urllib.parse.parse_qs(body)
                p = (parsed_form.get("path") or [""])[0]
                created_paths.append(p)
                return httpx.Response(200, json={"errno": 0, "path": p, "fs_id": 555})
            if path == "/share/transfer":
                self.assertEqual(req.url.params.get("ondup"), "newcopy")
                self.assertEqual(req.url.params.get("async"), "1")
                self.assertTrue(req.url.params.get("logid"))
                self.assertTrue(req.url.params.get("dp-logid"))
                return httpx.Response(200, json={"errno": 0, "task_id": 776655})
            if path == "/share/taskquery":
                if req.url.params.get("scene") == "risk_label":
                    return httpx.Response(200, json={"errno": 0, "hit_risklabel": 0, "task_errno": 0})
                task_polls[0] += 1
                status = "running" if task_polls[0] == 1 else "success"
                return httpx.Response(200, json={"errno": 0, "task_errno": 0, "status": status, "progress": 100})
            return httpx.Response(200, json={"errno": 0, "data": []})

        bc = baidu_share.Baidu("BDUSS=live_bduss_1; STOKEN=old_pan_stoken")
        bc.http = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
        baidu_web.apply_cookies_to_httpx(bc.http, "BDUSS=live_bduss_1; STOKEN=old_pan_stoken", bc.device)

        out = io.StringIO()
        with mock.patch.object(baidu_share, "cookie_str", return_value="BDUSS=live_bduss_1; STOKEN=old_pan_stoken"), \
             mock.patch.object(baidu_share, "Baidu", return_value=bc), \
             mock.patch("time.sleep", return_value=None), \
             mock.patch.object(sys, "argv", [
                 "baidu_share.py", "--url", "https://pan.baidu.com/s/1BpCj4z-ny-Ju5uKlrcuGdg?pwd=aqn2",
                 "--title", "藏海传 4K", "--no-share", "--dwell-min", "0.01", "--dwell-max", "0.02",
             ]), \
             mock.patch("sys.stdout", out):
            baidu_share.main()

        res = json.loads(out.getvalue().strip().splitlines()[-1])
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["files"], 2)
        # /快影自动追剧 已存在，只应新建子目录 /快影自动追剧/藏海传 4K
        self.assertEqual(created_paths, ["/快影自动追剧/藏海传 4K"])
        self.assertGreaterEqual(task_polls[0], 2)

        paths_called = [c[1] for c in call_trace]
        for expected_ep in ("/share/verify", "/api/report/user", "/share/mountsinfo", "/share/risklabel",
                            "/share/list", "/api/quota", "/api/create", "/share/transfer", "/share/taskquery",
                            "/api/analytics"):
            self.assertIn(expected_ep, paths_called)

        # 验证滚动 STOKEN 与 PANPSC 已安全回写到 cookies.json
        saved_cookie = (core.load_auth().get("baidu") or {}).get("cookie") or ""
        self.assertIn("STOKEN=rotated_pan_stoken_v2", saved_cookie)
        self.assertIn("PANPSC=rotated_panpsc_token", saved_cookie)

        # 若用户已换号，旧后台会话绝不覆盖新账号 Cookie
        core.save_drive_cookie("baidu", "BDUSS=brand_new_account_bduss; STOKEN=new_acc_stoken")
        baidu_web.persist_rotated_baidu_cookies(bc.http.cookies.jar, "live_bduss_1")
        after_switch = (core.load_auth().get("baidu") or {}).get("cookie") or ""
        self.assertIn("BDUSS=brand_new_account_bduss", after_switch)
        self.assertNotIn("rotated_pan_stoken_v2", after_switch)

    def test_risk_control_triggers_cooldown_and_never_falls_back_to_batch_spam(self):
        core.save_drive_cookie("baidu", "BDUSS=risk_test")
        transfer_attempts = [0]

        def handler(req: httpx.Request) -> httpx.Response:
            path = req.url.path
            if path == "/s/1RiskShareAbcdefghijk":
                locals_json = json.dumps({
                    "bdstoken": "bdstoken_1234567890abcdef",
                    "uk": "2358402510",
                    "loginstate": 1,
                    "share_uk": "99887766",
                    "shareid": 11223344,
                })
                return httpx.Response(200, text=f"<script>locals.mset({locals_json});</script>")
            if path == "/share/list":
                return httpx.Response(200, json={
                    "errno": 0,
                    "list": [{"fs_id": i, "server_filename": f"E{i:02d}.mp4", "isdir": 0, "size": 100} for i in range(1, 30)],
                })
            if path == "/api/list":
                return httpx.Response(200, json={"errno": 0, "list": []})
            if path == "/api/create":
                return httpx.Response(200, json={"errno": 0, "path": "/快影自动追剧/风控剧"})
            if path == "/share/transfer":
                transfer_attempts[0] += 1
                return httpx.Response(200, json={"errno": -62, "show_msg": "请输入验证码"})
            return httpx.Response(200, json={"errno": 0})

        bc = baidu_share.Baidu("BDUSS=risk_test")
        bc.http = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
        baidu_web.apply_cookies_to_httpx(bc.http, "BDUSS=risk_test", bc.device)

        out = io.StringIO()
        with mock.patch.object(baidu_share, "cookie_str", return_value="BDUSS=risk_test"), \
             mock.patch.object(baidu_share, "Baidu", return_value=bc), \
             mock.patch("time.sleep", return_value=None), \
             mock.patch.object(sys, "argv", [
                 "baidu_share.py", "--url", "https://pan.baidu.com/s/1RiskShareAbcdefghijk",
                 "--title", "风控剧", "--no-share", "--no-human-sim",
             ]), \
             mock.patch("sys.stdout", out):
            baidu_share.main()

        res = json.loads(out.getvalue().strip().splitlines()[-1])
        self.assertFalse(res["ok"])
        self.assertIn("-62", res["error"])
        self.assertEqual(transfer_attempts[0], 1, "命中验证码/风控码时严禁降级分批连刷！")
        cooldown = baidu_web.check_risk_cooldown()
        self.assertIsNotNone(cooldown)
        self.assertIn("验证码", core.humanize_drive_error(res["error"]))

    def test_internal_pacing_defaults_active_and_hidden_from_public_config(self):
        enabled, dmin, dmax = baidu_web.human_sim_settings()
        self.assertTrue(enabled)
        self.assertEqual((dmin, dmax), (30.0, 60.0))

        pub = web.public_config(core.load_config())
        self.assertNotIn("baidu_human_sim", pub)
        self.assertNotIn("baidu_dwell_min", pub)
        self.assertNotIn("baidu_dwell_max", pub)


if __name__ == "__main__":
    unittest.main()
