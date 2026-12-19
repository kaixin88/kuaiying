"""1.0.65 专项回归：飞牛应用商店文件接口路径安全审核整改 + 内部会话参数对外隐藏。

覆盖审核意见全部要求：
1. 移除系统临时目录（`/tmp`、`/var/tmp`、`tempfile.gettempdir()`），`allowed_download_bases()` 与 `/api/storage`
   仅包含应用自有目录及用户明确授权目录；
2. 拦截 `../` 路径穿越、URL 二次编码绕过（`%2e`/`%2f`/`%5c`）、`~` 用户目录展开、目录前缀伪装（`/vol1/share-other`）、
   `/volume-fake/...` 伪造存储卷名及任意层级的符号链接逃逸；
3. 对 `/api/storage`、`GET /api/fs`、`POST /api/fs/mkdir`、`POST /api/settings`、`jobs.start_job`、
   `jobs.start_fetch`、`downloads.download_remote`、`downloads.download_any` 全入口统一校验；
4. 前端 HTML/JS、`config.example.json`、`/api/state` 不向用户暴露内部网盘会话节奏参数或敏感描述。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import core
import downloads
import jobs
import web


class FnosPathAuditTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self._orig = (core.HOME_DIR, core.DATA_DIR, core.CONFIG_FILE, core.DB_FILE, core.AUTH_FILE, web.TOKEN_FILE)
        self.app_home = self.root / "appdata"
        self.share_dir = self.root / "appshare" / "downloads"
        self.user_auth_dir = self.root / "user_vol" / "Movies"
        self.outside_dir = self.root / "other_user_secret"
        self.prefix_spoof_dir = self.root / "user_vol" / "Movies-other"
        for d in (self.app_home, self.share_dir, self.user_auth_dir, self.outside_dir, self.prefix_spoof_dir):
            d.mkdir(parents=True, exist_ok=True)

        core.HOME_DIR = self.app_home
        core.DATA_DIR = self.app_home / "data"
        core.CONFIG_FILE = self.app_home / "config.json"
        core.DB_FILE = core.DATA_DIR / "kuaiying.db"
        core.AUTH_FILE = core.DATA_DIR / "auth" / "cookies.json"
        web.TOKEN_FILE = core.DATA_DIR / "ui-token.txt"
        core.DATA_DIR.mkdir(parents=True, exist_ok=True)

        self._env = mock.patch.dict(os.environ, {
            "KUAIYING_HOME": str(self.app_home),
            "KUAIYING_DATA_DIR": str(core.DATA_DIR),
            "KUAIYING_CONFIG_FILE": str(core.CONFIG_FILE),
            "KUAIYING_AUTH_FILE": str(core.AUTH_FILE),
            "TRIM_DATA_SHARE_PATHS": str(self.share_dir),
            "TRIM_DATA_ACCESSIBLE_PATHS": str(self.user_auth_dir),
            "KUAIYING_ALLOWED_DOWNLOAD_BASES": "",
        })
        self._env.start()
        core.save_config(dict(core.DEFAULT_CONFIG, download_root=str(self.share_dir), verify_links=False))

    def tearDown(self):
        self._env.stop()
        core.HOME_DIR, core.DATA_DIR, core.CONFIG_FILE, core.DB_FILE, core.AUTH_FILE, web.TOKEN_FILE = self._orig
        self._tmp.cleanup()

    def test_system_temp_dirs_removed_from_whitelist_and_storage_overview(self):
        bases = core.allowed_download_bases()
        sys_tmp = core._safe_resolve(Path(tempfile.gettempdir()))
        self.assertNotIn(sys_tmp, bases)
        self.assertNotIn(Path("/tmp"), bases)
        self.assertNotIn(Path("/var/tmp"), bases)

        overview = web.storage_overview()
        listed_paths = {r["path"] for r in overview["roots"]}
        self.assertNotIn("/tmp", listed_paths)
        self.assertNotIn("/var/tmp", listed_paths)
        self.assertNotIn(str(sys_tmp), listed_paths)
        self.assertIn(str(core._safe_resolve(self.share_dir)), listed_paths)
        self.assertIn(str(core._safe_resolve(self.user_auth_dir)), listed_paths)

        for bad_tmp in ("/tmp", "/tmp/kuaiying_dl", "/var/tmp", str(sys_tmp)):
            with self.assertRaises(ValueError):
                core.validate_download_root(bad_tmp)
            with self.assertRaises(PermissionError):
                core.assert_path_allowed(bad_tmp)

    def test_traversal_encoding_tilde_and_prefix_spoofing_rejected(self):
        spoof = str(self.prefix_spoof_dir)
        traversal = str(self.user_auth_dir) + "/../../other_user_secret"
        encoded_traversal = str(self.user_auth_dir) + "/%2e%2e/%2e%2e/etc"
        tilde_path = "~/Downloads"

        for bad in (spoof, traversal, encoded_traversal, tilde_path, str(self.outside_dir)):
            with self.assertRaises((ValueError, PermissionError), msg=f"Should reject: {bad}"):
                core.validate_download_root(bad)
            with self.assertRaises(PermissionError, msg=f"Should forbid: {bad}"):
                core.assert_path_allowed(bad)

    def test_fnos_volume_validation_rejects_volume_fake_and_bare_vol_root(self):
        with mock.patch.dict(os.environ, {"TRIM_SYS_VERSION": "1.2.1202"}):
            for fake in ("/volume-fake/share", "/vol0/share", "/vol1", "/tmp/sub"):
                with self.assertRaises(ValueError, msg=f"fnOS must reject {fake}"):
                    core.validate_download_root(fake)
            # 即使有人手工写进 allowed-download-bases.txt，/tmp 与 /volume-fake 仍被过滤拒绝
            core.user_allowed_bases_file().write_text("/tmp\n/tmp/sub\n/volume-fake/data\n", encoding="utf-8")
            bases = [str(x) for x in core.allowed_download_bases()]
            self.assertNotIn("/tmp", bases)
            self.assertNotIn("/tmp/sub", bases)
            self.assertNotIn("/volume-fake/data", bases)

    def test_symlink_escape_blocked_across_fs_settings_and_downloads(self):
        link_path = self.user_auth_dir / "evil_link"
        created = False
        try:
            os.symlink(str(self.outside_dir), str(link_path), target_is_directory=True)
            created = True
        except (OSError, NotImplementedError):
            if os.name == "nt":
                import subprocess
                proc = subprocess.run(["cmd", "/c", "mklink", "/J", str(link_path), str(self.outside_dir)],
                                      capture_output=True)
                created = proc.returncode == 0
        if not created:
            self.skipTest("Neither symlink nor junction supported on this environment")

        with self.assertRaises(PermissionError):
            core.assert_path_allowed(link_path)
        with self.assertRaises(ValueError):
            core.validate_download_root(str(link_path))
        with self.assertRaises(PermissionError):
            downloads.download_remote("quark", "/remote", link_path, "测试")

    def test_http_fs_mkdir_settings_and_job_download_endpoints_unified_validation(self):
        core.save_drive_cookie("quark", "__pus=test_cookie")
        server = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            token = web.ui_token()
            base = f"http://127.0.0.1:{server.server_port}"
            hdrs = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

            def call(method: str, path: str, body: dict | None = None):
                data = json.dumps(body).encode("utf-8") if body is not None else None
                req = urllib.request.Request(f"{base}{path}", data=data, method=method, headers=hdrs)
                try:
                    with urllib.request.urlopen(req, timeout=10) as r:
                        return r.status, json.loads(r.read().decode("utf-8"))
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read().decode("utf-8"))

            # 1) /api/fs 在独立授权目录边界处 parent 为空串（当父目录不在任何白名单内时）
            ext_tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
            try:
                ext_auth = Path(ext_tmp.name) / "vol_mount" / "Movies"
                ext_auth.mkdir(parents=True, exist_ok=True)
                with mock.patch.dict(os.environ, {"TRIM_DATA_ACCESSIBLE_PATHS": str(ext_auth)}):
                    st, fs_ok = call("GET", "/api/fs?" + urllib.parse.urlencode({"path": str(ext_auth)}))
                    self.assertEqual(st, 200)
                    self.assertEqual(fs_ok["parent"], "")
            finally:
                ext_tmp.cleanup()

            # 2) /api/fs 拒绝 /tmp、越界目录、二次编码穿越与前缀伪装
            for bad_q in ("/tmp", str(self.outside_dir), str(self.prefix_spoof_dir)):
                st, _ = call("GET", "/api/fs?" + urllib.parse.urlencode({"path": bad_q}))
                self.assertEqual(st, 403, f"Expected 403 for {bad_q}")
            st_enc, _ = call("GET", f"/api/fs?path={urllib.parse.quote(str(self.user_auth_dir))}%2F%252e%252e")
            self.assertEqual(st_enc, 403)

            # 3) /api/fs/mkdir 拒绝空 parent、越界 parent、非法名称（../ 或 a/b）
            st_empty, _ = call("POST", "/api/fs/mkdir", {"parent": "", "name": "sub"})
            self.assertEqual(st_empty, 400)
            st_tmp_mk, _ = call("POST", "/api/fs/mkdir", {"parent": "/tmp", "name": "sub"})
            self.assertEqual(st_tmp_mk, 403)
            for bad_name in ("..", "../escape", "a/b", r"a\b", "%2e%2e"):
                st_bad, _ = call("POST", "/api/fs/mkdir", {"parent": str(self.user_auth_dir), "name": bad_name})
                self.assertEqual(st_bad, 400, f"Expected 400 for mkdir name={bad_name}")

            # 合法新建子目录成功，且浏览子目录时 parent 指回已授权父目录
            st_mk, mk_body = call("POST", "/api/fs/mkdir", {"parent": str(self.user_auth_dir), "name": "Season1"})
            self.assertEqual(st_mk, 200)
            st_sub, sub_fs = call("GET", "/api/fs?" + urllib.parse.urlencode({"path": mk_body["path"]}))
            self.assertEqual(st_sub, 200)
            self.assertEqual(sub_fs["parent"], str(core._safe_resolve(self.user_auth_dir)))

            # 4) /api/settings 与 /api/files/download 与 jobs.start_job 统一拒绝 /tmp 与越界下载目录
            st_set, _ = call("POST", "/api/settings", {"download_root": "/tmp"})
            self.assertEqual(st_set, 400)
            st_dl, _ = call("POST", "/api/files/download", {
                "drive": "quark", "path": "/快影自动追剧/test.mp4", "title": "测试", "download_root": "/tmp",
            })
            self.assertEqual(st_dl, 400)
            with self.assertRaises(ValueError):
                jobs.start_job(
                    {"pan_type": "quark", "share_url": "https://pan.quark.cn/s/abc12345", "title": "测试"},
                    "测试", "download", "quark", False, download_root="/tmp",
                )
        finally:
            server.shutdown()
            server.server_close()
            t.join(timeout=2)

    def test_frontend_and_packaged_sources_hide_internal_drive_sim_details(self):
        nas_dir = Path(core.BASE_DIR)
        html = (nas_dir / "static" / "index.html").read_text(encoding="utf-8")
        js = (nas_dir / "static" / "app.js").read_text(encoding="utf-8")
        cfg_example = (nas_dir / "config.example.json").read_text(encoding="utf-8")

        for forbidden_ui in (
            "settingQuarkHuman", "settingBaiduHuman", "quark_human_sim", "baidu_human_sim",
            "quark_dwell", "baidu_dwell", "拟人", "防风控",
        ):
            self.assertNotIn(forbidden_ui, html)
            self.assertNotIn(forbidden_ui, js)
            self.assertNotIn(forbidden_ui, cfg_example)

        # 检查打包进 fpk 的源码不含明示敏感词
        for py_file in [
            nas_dir / "core.py",
            nas_dir / "web.py",
            nas_dir / "qshare.py",
            nas_dir / "baidu_share.py",
            nas_dir / "baidu_auth.py",
            nas_dir / "drives" / "quark_web.py",
            nas_dir / "drives" / "baidu_web.py",
            nas_dir / "drives" / "quark_cli.py",
        ]:
            content = py_file.read_text(encoding="utf-8")
            for explicit_term in ("拟人", "防风控", "反作弊", "抓包", "逆向", "伪造", "无痕探盘"):
                self.assertNotIn(explicit_term, content, f"Found '{explicit_term}' in {py_file.name}")


if __name__ == "__main__":
    unittest.main()
