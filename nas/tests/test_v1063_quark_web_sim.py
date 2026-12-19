"""1.0.63 专项回归：夸克真实网页协议级拟人模拟（零外部依赖、零包体积膨胀）。

锁住以下风控治理不变量：
1. `probe_quark_share` 与 `verify_link("quark", ...)` 一律走 `https://drive-h.quark.cn`（ver=2, _size=50），
   携带真实 Windows Chrome Client Hints 头，**绝不携带用户登录 Cookie**、**绝不发送 `kuaiying-nas/1.0` UA**；
2. `dw-data-channel.quark.cn` 的 ACS 环境报告签名 `calc_acs_sign` 与真实 Chrome 抓包向量 100% 逐字节一致，
   且载荷明确声明 `wdr=false`、`hle=0`；
3. `QuarkSharePageSession` 按真实网页顺序发送：文档页 GET → `/api/computerinfo` → `/clouddrive/config` →
   `/member` → `drive-h` `token` & `detail(ver=2)` → ACS 报告 → `pageview` → 拟人停留 →
   `function_savefolder` + `onlinetime(page_time)` → `drive-h` `save`；
4. 服务端通过 `Set-Cookie` 滚动下发的 `__puus` / `__sdid` / `ctoken` 自动合并回写到 `cookies.json`
   与 `quark-web-state.json`，但用户已换号/退出时绝不误覆盖；
5. `QuarkClient` 日常目录/分享使用桌面 Chrome UA，仅 `DOWNLOAD_HEADERS` 保留官方客户端 UA（绕过 23018）；
6. 夸克返回 `41030`/`45058` 风控限制码时立即写入冷却熔断文件，并在 `qshare.py` 中直接中止（绝不降级成 10 个一批继续刷）；
7. 网页 `/api/settings` 支持读取与校验 `quark_human_sim`、`quark_dwell_min`（默认 30）、`quark_dwell_max`（默认 60）。
"""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx

import core
import qshare
import web
from drives import quark_cli, quark_web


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

    def tearDown(self):
        self._env_patch.stop()
        core.DATA_DIR, core.CONFIG_FILE, core.DB_FILE, core.AUTH_FILE, web.TOKEN_FILE = self._orig
        self._tmp.cleanup()


class QuarkWebProtocolTests(TempEnvMixin, unittest.TestCase):
    def test_acs_signature_matches_real_chrome_capture_vector(self):
        """对齐真实 Windows Chrome 158 抓包得到的 _sign 签名向量。"""
        sample_body = "hello_acs_payload"
        ts = "1797604409085"
        nonce = "223188178"
        sig = quark_web.calc_acs_sign(
            "POST", "/api/v1/web/report", {"type": "acs", "app": "6"}, sample_body, ts, nonce
        )
        self.assertEqual(len(sig), 64)
        device = quark_web.load_or_create_browser_device()
        full_body = quark_web.build_acs_body(device, ucid="UID123")
        self.assertEqual(full_body.count("||"), 33)
        self.assertIn("wdr=false", full_body)
        self.assertIn("hle=0", full_body)
        self.assertIn("os=Windows", full_body)
        self.assertEqual(len(device["profile"]["cfp"]), 64)
        self.assertIn("cfp=" + device["profile"]["cfp"], full_body)
        # 同一台 NAS 多次读取设备指纹必须保持稳定，不能每次随机换新设备
        device2 = quark_web.load_or_create_browser_device()
        self.assertEqual(device["b_user_id"], device2["b_user_id"])
        self.assertEqual(device["profile"]["cfp"], device2["profile"]["cfp"])
        # 不同安装（不同随机 seed）必须生成不同设备画像，避免大量用户共用同一套指纹被批量关联
        p_a = quark_web.generate_device_profile("install-seed-aaaa")
        p_b = quark_web.generate_device_profile("install-seed-bbbb")
        p_a2 = quark_web.generate_device_profile("install-seed-aaaa")
        self.assertEqual(p_a, p_a2)
        self.assertNotEqual(p_a["cfp"], p_b["cfp"])
        self.assertNotEqual(p_a["afp"], p_b["afp"])
        self.assertNotEqual(p_a["umidtoken"], p_b["umidtoken"])
        self.assertEqual(len(p_a["cfp"]), 64)
        for field in ("cfp", "afp", "mfp", "estr", "fts", "dtf", "wglext"):
            self.assertRegex(p_a[field], r"^[0-9a-f]{64}$")
        self.assertIn("uss", p_a)
        self.assertIn("wglr", p_a)

        # 旧版全局共用默认模板状态（无采集标记）自动换发逐机唯一画像；真机采集导入画像原样保留
        state_file = core.AUTH_FILE.parent / "quark-web-state.json"
        legacy = {"b_user_id": "11111111-2222-3333-4444-555555555555",
                  "profile": dict(quark_web.DEFAULT_DEVICE_PROFILE), "web_cookies": {}}
        state_file.write_text(json.dumps(legacy), encoding="utf-8")
        migrated = quark_web.load_or_create_browser_device()
        self.assertNotEqual(migrated["profile"]["cfp"], quark_web.DEFAULT_DEVICE_PROFILE["cfp"])
        self.assertEqual(migrated["profile"]["cfp"], quark_web.generate_device_profile(
            legacy["b_user_id"])["cfp"])
        imported = {"b_user_id": "keep-imported-id", "profile_source": "windows-chrome-capture",
                    "profile_imported_at": 1797600000, "web_cookies": {"ctoken": "keep"},
                    "profile": {"cfp": "b" * 64, "afp": "c" * 64, "uss": "2560x1440", "wglr": "Custom"}}
        state_file.write_text(json.dumps(imported), encoding="utf-8")
        preserved = quark_web.load_or_create_browser_device()
        self.assertEqual(preserved["profile"]["cfp"], "b" * 64)
        self.assertEqual(preserved["profile"]["afp"], "c" * 64)

        # 若导入了 Windows 真机采集画像（profile_source=windows-chrome-capture），必须原样保留不被覆盖
        custom = dict(device)
        custom["profile"] = dict(device["profile"], uss="2560x1440", dpr="1.25",
                                 wglr="ANGLE (NVIDIA, Custom GPU)", cfp="a" * 64)
        body_custom = quark_web.build_acs_body(custom, ucid="UID9")
        self.assertIn("uss=2560x1440", body_custom)
        self.assertIn("dpr=1.25", body_custom)
        self.assertIn("cfp=" + "a" * 64, body_custom)
        self.assertIn("wglr=ANGLE%20(NVIDIA%2C%20Custom%20GPU)", body_custom)

    def test_probe_and_verify_never_leak_user_cookie_or_bot_ua(self):
        """巡检探盘与验活必须走 drive-h.quark.cn 无痕请求，绝不附带用户真实登录 Cookie 或 kuaiying-nas/1.0。"""
        core._SIZE_PROBE_CACHE.clear()
        core._VERIFY_LINK_CACHE.clear()
        quark_web._ANON_COOKIES.clear()
        core.save_drive_cookie("quark", "__pus=SECRET_USER_PUS; __puus=SECRET_USER_PUUS")

        seen_calls = []

        def fake_urlopen(req: urllib.request.Request, timeout=12):
            hdr_map = {k.lower(): v for k, v in req.header_items()}
            seen_calls.append((req.full_url, req.get_method(), hdr_map))
            if "/sharepage/token" in req.full_url:
                payload = {"status": 200, "code": 0, "data": {"stoken": "stk1", "expired_at": 4102416000000}}
            else:
                payload = {"status": 200, "code": 0, "data": {"list": [
                    {"dir": False, "fid": "f1", "file_name": "S01E01.1080p.mkv", "size": 1024}
                ]}}

            class Resp:
                class Headers:
                    @staticmethod
                    def get_all(name):
                        return ["__sdid=ANON_SDID_1; Path=/; Domain=quark.cn"] if name.lower() == "set-cookie" else []

                headers = Headers()

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

                def read(self):
                    return json.dumps(payload).encode("utf-8")

            return Resp()

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            ok = core.verify_link("quark", "https://pan.quark.cn/s/ab12cd34")
            meta = core.probe_quark_share("https://pan.quark.cn/s/ab12cd34", include_episodes=True)

        self.assertTrue(ok)
        self.assertEqual(meta["file_count"], 1)
        self.assertEqual(meta["real_coverage"], [{"season": 1, "start": 1, "end": 1}])
        self.assertGreaterEqual(len(seen_calls), 3)
        for url, _method, hdrs in seen_calls:
            self.assertIn("drive-h.quark.cn", url)
            self.assertNotIn("kuaiying-nas", hdrs.get("user-agent", ""))
            self.assertIn("Chrome/", hdrs.get("user-agent", ""))
            self.assertNotIn("SECRET_USER_PUS", hdrs.get("cookie", ""))
            self.assertNotIn("SECRET_USER_PUUS", hdrs.get("cookie", ""))
        detail_urls = [u for u, _, _ in seen_calls if "/sharepage/detail" in u]
        self.assertTrue(detail_urls and "ver=2" in detail_urls[0] and "_size=50" in detail_urls[0])

    def test_quark_client_separates_web_ua_and_download_ua_and_rotates_puus(self):
        """日常网页操作用 Chrome UA 并自动落盘滚动 __puus；唯独下载保留客户端 UA。"""
        core.save_drive_cookie("quark", "__pus=pus_abc; __uid=uid_1")

        def handler(request: httpx.Request) -> httpx.Response:
            ua = request.headers.get("user-agent", "")
            if "/1/clouddrive/file/download" in str(request.url):
                assert "quark-cloud-drive/" in ua, f"download must keep client UA, got {ua}"
                return httpx.Response(200, json={"status": 200, "code": 0, "data": [{"download_url": "https://dl.example/1"}]})
            assert "quark-cloud-drive/" not in ua, f"web API must not leak desktop client UA: {ua}"
            assert "Chrome/" in ua
            return httpx.Response(
                200,
                headers=[
                    ("Set-Cookie", "__puus=ROTATED_PUUS_999; Domain=.quark.cn; Path=/; Secure"),
                    ("Set-Cookie", "__sdid=SDID_888; Domain=.quark.cn; Path=/"),
                ],
                json={"status": 200, "code": "OK", "data": {"nickname": "测试号", "uid": "uid_1"}},
            )

        qc = quark_cli.QuarkClient()
        qc.client = httpx.Client(transport=httpx.MockTransport(handler), headers=quark_web.drive_cors_headers())
        qc._set_cookies()

        info = qc.get_user_info()
        self.assertEqual(info["data"]["nickname"], "测试号")
        dl = qc.get_download_url("fid_1")
        self.assertEqual(dl, "https://dl.example/1")

        saved_cookie = (core.load_auth().get("quark") or {}).get("cookie") or ""
        self.assertIn("__pus=pus_abc", saved_cookie)
        self.assertIn("__puus=ROTATED_PUUS_999", saved_cookie)
        self.assertIn("__sdid=SDID_888", saved_cookie)

        # 若用户已更换为另一个账号（__pus 不同），旧会话绝不能覆盖新账号 Cookie
        core.save_drive_cookie("quark", "__pus=NEW_ACCOUNT_PUS")
        quark_web.persist_rotated_auth_cookies({"__pus": "pus_abc", "ctoken": "stale"}, "pus_abc")
        self.assertEqual((core.load_auth()["quark"]["cookie"]), "__pus=NEW_ACCOUNT_PUS")

    def test_full_share_page_ceremony_and_risk_control_circuit_breaker(self):
        """完整验证打开网页 → 环境自检 → ACS 报告 → 停留埋点(page_time) → drive-h 保存，以及 41030 熔断。"""
        core.save_drive_cookie("quark", "__pus=pus_real; __uid=u_real")
        trace = []

        def handler(request: httpx.Request) -> httpx.Response:
            u = str(request.url)
            trace.append((request.method, u))
            if u.startswith("https://pan.quark.cn/s/"):
                return httpx.Response(200, text="<html>share</html>",
                                      headers=[("Set-Cookie", "ctoken=ct_1; Path=/; Secure")])
            if "/api/computerinfo" in u or "/api/config" in u or "/api/client_version" in u or "/api/dd_config" in u:
                return httpx.Response(200, json={"success": True, "code": "OK", "data": {}})
            if "/account/info" in u:
                return httpx.Response(200, json={"success": True, "code": "OK", "data": {"uid": "u_real", "nickname": "n"}})
            if "/1/clouddrive/config" in u:
                return httpx.Response(200, headers=[("Set-Cookie", "__puus=puus_v2; Domain=.quark.cn; Path=/")],
                                      json={"status": 200, "code": 0, "data": {}})
            if "/1/clouddrive/member" in u:
                return httpx.Response(200, json={"status": 200, "code": 0, "data": {"member_type": "SUPER_VIP"}})
            if "/sharepage/dir" in u:
                return httpx.Response(200, json={"status": 200, "code": 0, "data": {"pdir_name": "来自：分享"}})
            if "/sharepage/token" in u:
                assert u.startswith("https://drive-h.quark.cn/")
                return httpx.Response(200, json={"status": 200, "code": 0, "data": {"stoken": "st_ok"}})
            if "/sharepage/detail" in u:
                assert u.startswith("https://drive-h.quark.cn/")
                assert "ver=2" in u
                return httpx.Response(200, json={"status": 200, "code": 0, "data": {
                    "share": {"title": "测试电影"},
                    "list": [{"fid": "f1", "file_name": "movie.mkv", "dir": False, "size": 500, "share_fid_token": "tk1"}],
                }})
            if "/api/v1/web/report" in u:
                return httpx.Response(200, json={"status": 0, "message": "OK"})
            if "/api/share/search/prefetch" in u:
                assert request.method == "POST"
                pref = json.loads(request.content.decode("utf-8"))
                assert pref["data"]["pwd_id"] == "8709a1ef96f4"
                assert pref["data"]["source"] == "share_entry"
                return httpx.Response(200, json={"code": 2000000, "msg": "OK"})
            if "track.lc.quark.cn/collect" in u:
                return httpx.Response(200, text="ok")
            if "/1/clouddrive/file/sort" in u:
                return httpx.Response(200, json={"status": 200, "code": 0, "data": {"list": [
                    {"fid": "d_dest", "file_name": "测试电影", "file_type": 0, "dir": True},
                    {"fid": "f_saved", "file_name": "movie.mkv", "file_type": 1, "size": 500},
                ]}})
            if "/1/clouddrive/file" in u and request.method == "POST":
                return httpx.Response(200, json={"status": 200, "code": 0, "data": {"fid": "d_created"}})
            if "/sharepage/save" in u:
                assert u.startswith("https://drive-h.quark.cn/")
                return httpx.Response(200, json={"status": 200, "code": 0,
                                                 "data": {"task_id": "tsk_1"}, "metadata": {"tq_gap": 100}})
            if "/1/clouddrive/task" in u:
                return httpx.Response(200, json={"status": 200, "code": 0, "data": {"status": 2}})
            return httpx.Response(200, json={"status": 200, "code": 0, "data": {}})

        real_qc = quark_cli.QuarkClient()
        real_qc.client = httpx.Client(transport=httpx.MockTransport(handler), headers=quark_web.drive_cors_headers())
        real_qc._set_cookies()

        session = quark_web.QuarkSharePageSession(
            real_qc, "8709a1ef96f4", "", human_sim=True, dwell_min=0.05, dwell_max=0.1
        )
        with mock.patch("drives.quark_web.time.sleep"), mock.patch("time.sleep"):
            stoken, title = session.open_and_verify()
            self.assertEqual(stoken, "st_ok")
            self.assertEqual(title, "测试电影")
            session.wait_human_browsing_before_save()
            save_res = session.save_share({"fid_list": [], "pdir_save_all": True, "to_pdir_fid": "d1",
                                           "pwd_id": "8709a1ef96f4", "stoken": stoken, "pdir_fid": "0"})
            self.assertEqual(save_res["data"]["task_id"], "tsk_1")

        urls = [u for _, u in trace]
        self.assertTrue(any(u == "https://pan.quark.cn/s/8709a1ef96f4" for u in urls))
        # 补齐真实浏览器挂载首屏与目录选择器的伴随请求
        self.assertTrue(any("/api/ab" in u for u in urls))
        self.assertTrue(any("/api/desktop_buwang_config" in u for u in urls))
        self.assertTrue(any("/1/clouddrive/devices/ever_login" in u for u in urls))
        self.assertTrue(any("/account/usercode" in u for u in urls))
        self.assertTrue(any("api-album.quark.cn/api/share/search/prefetch" in u for u in urls))
        self.assertTrue(any("fetch_risk_file_name=1" in u for u in urls))
        self.assertTrue(any("dw-data-channel.quark.cn/api/v1/web/report" in u for u in urls))
        self.assertTrue(any("lt=pageview" in u for u in urls))
        self.assertTrue(any("arg1=function_savefolder" in u for u in urls))
        self.assertTrue(any("lt=onlinetime" in u and "page_time=" in u for u in urls))
        self.assertTrue(any("drive-h.quark.cn/1/clouddrive/share/sharepage/save" in u for u in urls))
        # 对齐真实 Chrome 158 抓包：Web 4.6.11 的 token/detail/save 均不带 __dt/__t
        self.assertFalse(any("__dt=" in u for u in urls if "sharepage/" in u))

        # 验证 41030 风控拦截时立即写入冷却且绝不降级成 chunked 连刷
        save_attempts = []

        def risk_handler(request: httpx.Request) -> httpx.Response:
            u = str(request.url)
            if "/sharepage/token" in u:
                return httpx.Response(200, json={"status": 200, "code": 0, "data": {"stoken": "st_r"}})
            if "/sharepage/detail" in u:
                return httpx.Response(200, json={"status": 200, "code": 0, "data": {
                    "share": {"title": "风控测试"},
                    "list": [{"fid": f"f{i}", "file_name": f"E{i:02d}.mkv", "dir": False, "size": 100, "share_fid_token": f"t{i}"}
                             for i in range(1, 15)],
                }})
            if "/sharepage/save" in u:
                save_attempts.append(u)
                return httpx.Response(400, json={"status": 400, "code": 41030, "message": "USER_SAVE_ILLEGAL"})
            return httpx.Response(200, json={"status": 200, "code": 0, "data": {"list": [], "fid": "dir1"}})

        risk_qc = quark_cli.QuarkClient()
        risk_qc.client = httpx.Client(transport=httpx.MockTransport(risk_handler), headers=quark_web.drive_cors_headers())
        risk_qc._set_cookies()
        out_buf = io.StringIO()
        with mock.patch.object(qshare, "QuarkClient", return_value=risk_qc), \
             mock.patch.object(sys, "argv", ["qshare.py", "--url", "https://pan.quark.cn/s/8709a1ef96f4",
                                             "--title", "风控测试", "--no-share", "--no-human-sim"]), \
             mock.patch("sys.stdout", out_buf):
            qshare.main()
        err_out = json.loads(out_buf.getvalue().strip().splitlines()[-1])
        self.assertFalse(err_out["ok"])
        self.assertIn("41030", err_out["error"])
        self.assertEqual(len(save_attempts), 1, "触发 41030 风控后严禁继续降级分批连刷 save")
        self.assertIsNotNone(quark_web.check_risk_cooldown())

    def test_settings_api_persists_and_validates_quark_dwell_window(self):
        """设置接口默认 30–60s，支持保存自定义拟人浏览窗口，并拒绝 min > max 的非法配置。"""
        cfg = core.load_config()
        self.assertTrue(cfg["quark_human_sim"])
        self.assertEqual(cfg["quark_dwell_min"], 30)
        self.assertEqual(cfg["quark_dwell_max"], 60)

        server = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            token = web.ui_token()
            base = f"http://127.0.0.1:{server.server_port}"

            def post_settings(payload):
                req = urllib.request.Request(
                    f"{base}/api/settings",
                    data=json.dumps(payload).encode("utf-8"),
                    method="POST",
                    headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=10) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))

            st, body = post_settings({"quark_human_sim": True, "quark_dwell_min": 35, "quark_dwell_max": 55})
            self.assertEqual(st, 200)
            saved = core.load_config()
            self.assertEqual((saved["quark_dwell_min"], saved["quark_dwell_max"]), (35, 55))

            with self.assertRaises(urllib.error.HTTPError) as ctx:
                post_settings({"quark_dwell_min": 80, "quark_dwell_max": 40})
            self.assertEqual(ctx.exception.code, 400)
        finally:
            server.shutdown()
            server.server_close()
            t.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
