from __future__ import annotations

import json
import gc
import tempfile
import sqlite3
import threading
import time
import unittest
import urllib.error
import urllib.request
import http.client
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import core
import jobs
import localfiles
import web


class TempCore:
    def __init__(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.temp.name)
        self.old = (core.CONFIG_FILE, core.DB_FILE, core.AUTH_FILE, core.DATA_DIR, web.TOKEN_FILE)
        core.CONFIG_FILE = self.root / "config.json"
        core.DB_FILE = self.root / "test.db"
        core.AUTH_FILE = self.root / "auth" / "cookies.json"
        core.DATA_DIR = self.root / "data"
        web.TOKEN_FILE = self.root / "data" / "ui-token.txt"
        cfg = dict(core.DEFAULT_CONFIG)
        cfg["search_services"] = []
        cfg["download_root"] = str(self.root / "downloads")
        cfg["verify_links"] = False
        core.save_config(cfg)
        core.save_drive_cookie("quark", "__pus=test-cookie")

    def close(self):
        gc.collect()
        for obj in gc.get_objects():
            if isinstance(obj, sqlite3.Connection):
                try:
                    obj.close()
                except Exception:
                    pass
        core.CONFIG_FILE, core.DB_FILE, core.AUTH_FILE, core.DATA_DIR, web.TOKEN_FILE = self.old
        self.temp.cleanup()


class WebTests(unittest.TestCase):
    def setUp(self):
        self.temp = TempCore()
        self.profile_patch = mock.patch.object(web.account, "profiles", return_value={})
        self.profile_patch.start()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.key = web.ui_token()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.profile_patch.stop()
        gc.collect()
        self.temp.close()

    def request(self, path, method="GET", body=None, authorized=True):
        headers = {"Authorization": "Bearer " + self.key} if authorized else {}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=5) as response:
            raw = response.read()
            return response.status, json.loads(raw) if "json" in response.headers.get("Content-Type", "") else raw.decode()

    def test_cloud_file_and_job_download_routes(self):
        with mock.patch.object(web.jobs, "start_fetch", return_value={"id": 7, "action": "fetch"}) as fetch:
            _, data = self.request("/api/files/download", "POST", {
                "drive": "quark", "path": "/快影自动追剧/测试剧/01.mp4", "title": "测试剧",
                "mode": "file", "subscription_id": 3})
        self.assertTrue(data["ok"])
        self.assertEqual(fetch.call_args.args[:4],
                         ("quark", "/快影自动追剧/测试剧/01.mp4", "file", "测试剧"))
        job_id = core.create_transfer_job({"pan_type": "quark", "share_url": "https://pan.quark.cn/s/x"},
                                          "测试剧", "transfer", "quark", False)
        with self.assertRaises(urllib.error.HTTPError):
            self.request(f"/api/jobs/{job_id}/download", "POST", {})

    def test_settings_target_drive_narrows_source(self):
        self.assertEqual(core.load_config()["source_drives"], ["quark"])
        self.request("/api/settings", "POST", {"target_drive": "baidu"})
        cfg = core.load_config()
        self.assertEqual(cfg["target_drive"], "baidu")
        self.assertEqual(cfg["source_drives"], ["baidu"])

    def test_page_search_settings_and_directory_picker(self):
        status, page = self.request("/")
        self.assertEqual(status, 200)
        self.assertIn("想看什么，直接搜", page)
        self.assertIn("下载到 NAS", page)
        with self.assertRaises(urllib.error.HTTPError) as denied:
            self.request("/api/state", authorized=False)
        self.assertEqual(denied.exception.code, 401)
        _, state = self.request("/api/state")
        # 授权的第一个网盘会成为默认接收盘与唯一搜索来源
        self.assertEqual(state["config"]["source_drives"], ["quark"])
        candidate = {"title": "测试剧", "raw_title": "测试剧 1080p 全集", "quality": "1080p",
                     "pan_type": "quark", "share_url": "https://pan.quark.cn/s/abc", "passcode": "",
                     "trusted": True}
        with mock.patch.object(core, "aggregate_search", return_value=([candidate], {})) as aggregate, \
             mock.patch.object(core, "fast_search", return_value=[candidate]), \
             mock.patch.object(core, "douban_search", return_value=[]), \
             mock.patch.object(web.jobs, "start_job", return_value={"id": 1, "status": "queued"}):
            _, douban_result = self.request("/api/search", "POST", {"title": "测试剧"})
            self.assertEqual(douban_result["results"], [])
            self.assertIn("douban", douban_result)
            aggregate.assert_not_called()
            _, quick = self.request("/api/search/resources/fast", "POST", {"title": "测试剧"})
            self.assertEqual(quick["results"][0]["quality"], "1080p")
            _, result = self.request("/api/search/resources", "POST", {"title": "测试剧"})
            self.assertEqual(result["results"][0]["quality"], "1080p")
            self.assertTrue(aggregate.call_args.kwargs.get("include_fast", True))
            self.assertEqual(result["drives"], ["quark"])
            _, created = self.request("/api/jobs", "POST", {"id": result["results"][0]["id"],
                "title": "测试剧", "action": "download", "drive": "quark", "cleanup": True})
            self.assertTrue(created["ok"])
        _, listing = self.request("/api/fs")
        self.assertEqual(Path(listing["path"]), Path(self.temp.root / "downloads"))
        _, made = self.request("/api/fs/mkdir", "POST", {"parent": listing["path"], "name": "剧集"})
        self.assertTrue(Path(made["path"]).is_dir())
        _, saved = self.request("/api/settings", "POST", {"source_drives": ["quark", "baidu"],
            "qualities": ["2160p", "1080p"], "target_drive": "quark", "save_root": "/我的剧集",
            "download_root": str(self.temp.root / "video"), "cleanup_after_download": True})
        self.assertTrue(saved["ok"])
        self.assertTrue((self.temp.root / "video").is_dir())
        _, saved_mode = self.request("/api/settings", "POST", {"subscription_save_mode": "local"})
        self.assertTrue(saved_mode["ok"])
        _, storage = self.request("/api/storage")
        self.assertIn("roots", storage)
        self.assertTrue(storage["roots"])
        _, mcp = self.request("/api/mcp/config")
        self.assertIn("mcpServers", mcp["config"])
        self.assertIn("kuaiying", mcp["prompt"])
        _, saved_ai = self.request("/api/settings", "POST", {
            "ai_base_url": "https://api.example.com/v1", "ai_model": "test-model",
            "ai_clean_enabled": True, "ai_api_key": "sk-secret"})
        self.assertTrue(saved_ai["ok"])
        _, state = self.request("/api/state")
        self.assertEqual(state["config"]["ai_api_key"], "")
        self.assertTrue(state["config"]["ai_api_key_set"])
        self.assertNotIn("sk-secret", json.dumps(state))
        _, saved_blank = self.request("/api/settings", "POST", {"ai_api_key": ""})
        self.assertTrue(saved_blank["ok"])
        self.assertTrue(core.load_config()["ai_api_key"])

    def test_job_uses_share_pan_not_default_target(self):
        candidate = {"title": "测试剧", "raw_title": "测试剧 1080p 全集", "quality": "1080p",
                     "pan_type": "baidu", "share_url": "https://pan.baidu.com/s/1def456", "passcode": "",
                     "trusted": True}
        with mock.patch.object(web, "authorized_drives", return_value=["baidu"]), \
             mock.patch.object(core, "fast_search", return_value=[candidate]), \
             mock.patch.object(core, "verify_link", return_value=True), \
             mock.patch.object(web.jobs, "start_job", return_value={"id": 1, "status": "queued"}) as start:
            _, found = self.request("/api/search/resources/fast", "POST", {"title": "测试剧"})
            self.assertEqual(found["results"][0]["pan"], "baidu")
            self.request("/api/jobs", "POST", {"id": found["results"][0]["id"], "title": "测试剧",
                                              "action": "transfer", "drive": "quark"})
        self.assertEqual(start.call_args.args[3], "baidu")

    def test_settings_interval_floor_is_twenty_minutes(self):
        before = core.load_config()["interval_minutes"]
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.request("/api/settings", "POST", {"interval_minutes": 3})
        self.assertEqual(ctx.exception.code, 400)
        self.assertEqual(core.load_config()["interval_minutes"], before)

    def test_add_subscription_triggers_immediate_run(self):
        with mock.patch.object(core, "trigger_run_now") as trigger, \
             mock.patch.object(core, "douban_episode_total", return_value=30):
            _, created = self.request("/api/subscriptions", "POST", {
                "title": "此刻的生活", "douban_id": "36029371", "cover": "", "meta": ""})
        self.assertTrue(created["ok"])
        self.assertEqual(created["run_now"], "queued")
        trigger.assert_called_once_with()
        rows = core.list_subscriptions()
        self.assertEqual(rows[0]["title"], "此刻的生活")

    def test_search_skips_when_no_drive_authorized(self):
        self.assertTrue(core.AUTH_FILE.exists())
        core.AUTH_FILE.unlink()
        with mock.patch.object(core, "aggregate_search") as aggregate, \
             mock.patch.object(core, "douban_search", return_value=[]):
            _, result = self.request("/api/search", "POST", {"title": "测试剧"})
        aggregate.assert_not_called()
        self.assertEqual(result["drives"], [])
        self.assertEqual(result["results"], [])
        self.assertIn("授权", result["resource_error"])

    def test_show_all_results_skips_quality_and_verify(self):
        raw = [{"title": "逆徒", "raw_title": "逆徒 全62集 480p", "quality": "480p",
                "pan_type": "quark", "share_url": "https://pan.quark.cn/s/raw", "passcode": "",
                "coverage": [], "size_bytes": 0, "file_count": 62}]
        with mock.patch.object(core, "all_results", return_value=(raw, "")) as dump, \
             mock.patch.object(core, "verify_link") as verify:
            _, result = self.request("/api/search/resources/all", "POST", {"title": "逆徒 漫剧"})
        dump.assert_called_once()
        verify.assert_not_called()
        self.assertTrue(result["ok"])
        self.assertEqual(len(result["results"]), 1)
        self.assertEqual(result["results"][0]["quality"], "480p")
        self.assertTrue(result["results"][0]["unverified"])

    def test_slow_search_returns_searching_then_status_result(self):
        item = {"title": "测试剧", "raw_title": "测试剧 1080p 全10集", "quality": "1080p",
                "pan_type": "quark", "share_url": "https://pan.quark.cn/s/slow",
                "passcode": "", "coverage": [{"end": 10}], "size_bytes": 0, "file_count": 10}

        def slow(*args, **kwargs):
            time.sleep(1.0)
            return [item], {"warning": ""}

        with mock.patch.object(core, "aggregate_search", side_effect=slow), \
             mock.patch.object(core, "verify_link", return_value=True), \
             mock.patch.object(web, "SEARCH_WAIT", 0.2):
            _, first = self.request("/api/search/resources", "POST", {"title": "测试剧"})
            self.assertTrue(first["searching"])
            time.sleep(1.2)
            _, status = self.request("/api/search/resources/status", "POST", {"title": "测试剧"})
        self.assertFalse(status["searching"])
        self.assertEqual(len(status["results"]), 1)
        self.assertEqual(status["results"][0]["share_url"], "https://pan.quark.cn/s/slow")

    def test_verify_timeout_keeps_result_as_unverified(self):
        item = {"pan_type": "quark", "share_url": "https://pan.quark.cn/s/slowverify",
                "passcode": "", "coverage": [], "raw_title": "测试剧 1080p"}
        web.VERIFY_CACHE.clear()

        def slow(*args, **kwargs):
            time.sleep(0.5)
            return True

        with mock.patch.object(core, "verify_link", side_effect=slow):
            rows = web.verify_candidates([item], workers=1, timeout=0.1)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0].get("unverified"))

    def test_search_pages_with_load_more(self):
        candidates = [{"title": "测试剧", "raw_title": f"测试剧 {i:02d} 1080p", "quality": "1080p",
                       "pan_type": "quark", "share_url": f"https://pan.quark.cn/s/p{i}",
                       "passcode": "", "coverage": [], "size_bytes": 0, "file_count": 1}
                      for i in range(45)]
        with mock.patch.object(core, "aggregate_search", return_value=(candidates, {})), \
             mock.patch.object(core, "douban_search", return_value=[]):
            _, first = self.request("/api/search/resources", "POST", {"title": "测试剧"})
            self.assertEqual(len(first["results"]), 20)
            self.assertEqual(first["total"], 45)
            self.assertTrue(first["has_more"])
            _, second = self.request("/api/search/resources/more", "POST",
                                     {"title": "测试剧", "page": 2})
            self.assertEqual(len(second["results"]), 20)
            self.assertTrue(second["has_more"])
            _, third = self.request("/api/search/resources/more", "POST",
                                    {"title": "测试剧", "page": 3})
            self.assertEqual(len(third["results"]), 5)
            self.assertFalse(third["has_more"])
        # 池子被清掉（服务重启/过了一小时）后再翻页要明确报过期，而不是给空列表。
        web.SEARCH_POOLS.clear()
        with self.assertRaises(urllib.error.HTTPError) as expired:
            self.request("/api/search/resources/more", "POST", {"title": "测试剧", "page": 2})
        self.assertEqual(expired.exception.code, 400)

    def test_logout_only_clears_selected_drive(self):
        core.save_drive_cookie("baidu", "BDUSS=test-baidu")
        _, result = self.request("/api/auth/logout", "POST", {"pan": "quark", "confirm": True})
        self.assertTrue(result["ok"])
        auth = core.load_auth()
        self.assertNotIn("quark", auth)
        self.assertIn("baidu", auth)
        with self.assertRaises(urllib.error.HTTPError) as denied:
            self.request("/api/auth/logout", "POST", {"pan": "quark"})
        self.assertEqual(denied.exception.code, 400)

    def _settings_error(self, payload):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.request("/api/settings", "POST", payload)
        self.assertEqual(ctx.exception.code, 400)
        return json.loads(ctx.exception.read().decode())["error"]

    def test_settings_rejects_bad_download_root_and_ranges(self):
        self.assertIn("不能为空", self._settings_error({"download_root": ""}))
        forbidden = "C:\\Windows" if __import__("os").name == "nt" else "/etc"
        self._settings_error({"download_root": forbidden})
        self.assertIn("最小", self._settings_error({"interval_minutes": 0}))
        self.assertIn("4、5 或 6", self._settings_error({"download_threads": 8}))

    def test_search_rejects_overlong_title_fast(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.request("/api/search/resources", "POST", {"title": "长" * 300})
        self.assertEqual(ctx.exception.code, 400)
        self.assertIn("片名太长", json.loads(ctx.exception.read().decode())["error"])

    def test_add_subscription_returns_before_patrol(self):
        with mock.patch.object(core, "douban_episode_total", side_effect=AssertionError("不应同步请求豆瓣")), \
             mock.patch.object(core, "trigger_run_now") as trigger:
            _, created = self.request("/api/subscriptions", "POST", {"title": "测试剧", "douban_id": "123"})
        self.assertEqual(created["run_now"], "queued")
        trigger.assert_called_once()

    def test_bad_cookie_keeps_existing_working_credential(self):
        before = core.load_auth()["quark"]["cookie"]
        with mock.patch.object(web.account, "validate_cookie", return_value={"name": ""}):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self.request("/api/auth/cookie", "POST", {"pan": "quark", "cookie": "__pus=bad"})
        self.assertEqual(ctx.exception.code, 400)
        self.assertEqual(core.load_auth()["quark"]["cookie"], before)

    def test_request_authentication_precedes_body_read_and_size_is_bounded(self):
        for authorized, size, expected in ((False, "100000000", 401), (True, "-1", 400),
                                           (True, "2000001", 400)):
            connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
            try:
                connection.putrequest("POST", "/api/settings")
                connection.putheader("Content-Length", size)
                if authorized:
                    connection.putheader("Authorization", "Bearer " + self.key)
                connection.endheaders()
                response = connection.getresponse()
                self.assertEqual(response.status, expected)
                response.read()
            finally:
                connection.close()

    def test_invalid_download_root_is_visible_without_breaking_settings(self):
        core.save_config({"download_root": "../../forbidden"})
        _, state = self.request("/api/state")
        self.assertTrue(state["download_root_error"])
        self.assertEqual(state["config"]["download_root"], "../../forbidden")


class JobTests(unittest.TestCase):
    def setUp(self):
        self.temp = TempCore()
        self.candidate = {"title": "测试剧", "raw_title": "测试剧 1080p", "quality": "1080p",
                          "pan_type": "quark", "share_url": "https://pan.quark.cn/s/abc", "passcode": ""}

    def tearDown(self):
        self.temp.close()

    def make_job(self, cleanup=True):
        return core.create_transfer_job(self.candidate, "测试剧", "download", "quark", cleanup,
                                        str(self.temp.root / "downloads"))

    def test_download_verified_before_safe_cleanup(self):
        job_id = self.make_job()
        events = []
        def save(drive, candidate, title, cfg):
            events.append("save")
            self.assertIn(f"临时下载 {job_id}", title)
            return {"ok": True, "share_url": "https://own.invalid/s/1", "passcode": "",
                    "folder": f"{jobs.TEMP_REMOTE_ROOT}/{title} 1080p"}
        def download(drive, folder, root, title, progress):
            events.append("download")
            target = root / "测试剧 1080p"
            target.mkdir(parents=True)
            (target / "episode.mkv").write_bytes(b"complete")
            return localfiles.save_manifest(target, [{"id": "episode-1", "relative": "episode.mkv", "size": 8}])
        def cleanup(drive, folder):
            events.append("cleanup")
            self.assertTrue(folder.startswith(jobs.TEMP_REMOTE_ROOT + "/"))
        before = time.time()
        with mock.patch.object(core, "save_to_drive", side_effect=save), \
             mock.patch.object(jobs.downloads, "download_remote", side_effect=download), \
             mock.patch.object(jobs.downloads, "cleanup_remote", side_effect=cleanup) as clean_mock:
            jobs.run_job(job_id)
        result = core.get_transfer_job(job_id)
        self.assertEqual(events, ["save", "download"])
        clean_mock.assert_not_called()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["cleanup_status"], "pending")
        self.assertGreaterEqual(result["cleanup_due_at"], before + 600 - 1)
        self.assertLessEqual(result["cleanup_due_at"], time.time() + 3600 + 1)
        self.assertIn("自动清理", result["message"])
        self.assertTrue(Path(result["local_path"]).is_dir())
        core.update_transfer_job(job_id, cleanup_due_at=time.time() - 1)
        with mock.patch.object(jobs.downloads, "cleanup_remote", side_effect=cleanup):
            self.assertTrue(jobs._run_delayed_cleanup(job_id))
        result = core.get_transfer_job(job_id)
        self.assertEqual(events, ["save", "download", "cleanup"])
        self.assertEqual(result["cleanup_status"], "done")
        self.assertFalse(result["error"])

    def test_transfer_completes_without_share(self):
        """转存只落盘到网盘，不再生成分享；任务按转存结果正常完成。"""
        job_id = self.make_job(cleanup=False)
        def save(drive, candidate, title, cfg):
            return {"drive": "quark", "share_url": "", "passcode": "",
                    "folder": f"{cfg['save_root']}/{title}"}
        def download(drive, folder, root, title, progress):
            target = root / "测试剧 1080p"
            target.mkdir(parents=True)
            (target / "episode.mkv").write_bytes(b"complete")
            return {"path": str(target), "files": 1, "bytes": 8}
        with mock.patch.object(core, "save_to_drive", side_effect=save), \
             mock.patch.object(jobs.downloads, "download_remote", side_effect=download):
            jobs.run_job(job_id)
        result = core.get_transfer_job(job_id)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["own_url"], "")
        self.assertTrue(result["remote_folder"].endswith("测试剧 · 下载 1"))

    def test_failed_download_never_cleans_cloud(self):
        job_id = self.make_job()
        own = {"ok": True, "share_url": "https://own.invalid/s/1", "folder": jobs.TEMP_REMOTE_ROOT + "/测试 1"}
        with mock.patch.object(core, "save_to_drive", return_value=own), \
             mock.patch.object(jobs.downloads, "download_remote", side_effect=RuntimeError("网络中断")), \
             mock.patch.object(jobs.downloads, "cleanup_remote") as cleanup:
            jobs.run_job(job_id)
        cleanup.assert_not_called()
        self.assertEqual(core.get_transfer_job(job_id)["status"], "error")

    def test_cleanup_failure_keeps_local_files_and_can_be_retried(self):
        job_id = self.make_job()
        own = {"ok": True, "share_url": "https://own.invalid/s/1", "folder": jobs.TEMP_REMOTE_ROOT + "/测试 1"}
        def download(drive, folder, root, title, progress):
            target = root / "done"
            target.mkdir(parents=True)
            (target / "video.mkv").write_bytes(b"ok")
            return localfiles.save_manifest(target, [{"id": "video-1", "relative": "video.mkv", "size": 2}])
        with mock.patch.object(core, "save_to_drive", return_value=own), \
             mock.patch.object(jobs.downloads, "download_remote", side_effect=download), \
             mock.patch.object(jobs.downloads, "cleanup_remote", side_effect=RuntimeError("网盘繁忙")) as cleanup:
            jobs.run_job(job_id)
        cleanup.assert_not_called()
        result = core.get_transfer_job(job_id)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["cleanup_status"], "pending")
        core.update_transfer_job(job_id, cleanup_due_at=time.time() - 1)
        with mock.patch.object(jobs.downloads, "cleanup_remote", side_effect=RuntimeError("网盘繁忙")):
            self.assertFalse(jobs._run_delayed_cleanup(job_id))
        result = core.get_transfer_job(job_id)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["cleanup_status"], "failed")
        self.assertIn("网盘繁忙", result["error"])
        self.assertTrue(Path(result["local_path"]).is_dir())

    def test_delayed_cleanup_only_runs_at_due_time_and_schedules_legacy_pending(self):
        job_id = self.make_job()
        own = {"ok": True, "share_url": "https://own.invalid/s/1", "folder": jobs.TEMP_REMOTE_ROOT + "/定时清理 1"}
        def download(drive, folder, root, title, progress):
            target = root / "定时清理"
            target.mkdir(parents=True)
            (target / "video.mkv").write_bytes(b"ok")
            return localfiles.save_manifest(target, [{"id": "v1", "relative": "video.mkv", "size": 2}])
        with mock.patch.object(jobs, "cleanup_delay_seconds", return_value=900), \
             mock.patch.object(core, "save_to_drive", return_value=own), \
             mock.patch.object(jobs.downloads, "download_remote", side_effect=download), \
             mock.patch.object(jobs.downloads, "cleanup_remote") as cleanup:
            jobs.run_job(job_id)
        cleanup.assert_not_called()
        result = core.get_transfer_job(job_id)
        due = result["cleanup_due_at"]
        self.assertGreaterEqual(due, time.time() + 900 - 5)
        self.assertLessEqual(due, time.time() + 900 + 5)
        with mock.patch.object(jobs.downloads, "cleanup_remote") as cleanup:
            self.assertEqual(jobs.process_due_cleanups(now=due - 1, background=False), 0)
            cleanup.assert_not_called()
            self.assertEqual(jobs.process_due_cleanups(now=due + 1, background=False), 1)
            cleanup.assert_called_once()
        self.assertEqual(core.get_transfer_job(job_id)["cleanup_status"], "done")

        # 升级前遗留的 pending 且没有 due_at：补排期 10–60 分钟，不能立刻删除
        legacy_id = self.make_job()
        folder = jobs.TEMP_REMOTE_ROOT + "/遗留任务 1"
        core.update_transfer_job(legacy_id, status="completed", remote_folder=folder,
                                 local_path=str(self.temp.root / "legacy"), cleanup_status="pending")
        legacy_dir = self.temp.root / "legacy"
        legacy_dir.mkdir()
        (legacy_dir / "video.mkv").write_bytes(b"ok")
        localfiles.save_manifest(legacy_dir, [{"id": "l1", "relative": "video.mkv", "size": 2}])
        now = time.time()
        with mock.patch.object(jobs, "cleanup_delay_seconds", return_value=1200), \
             mock.patch.object(jobs.downloads, "cleanup_remote") as cleanup:
            self.assertEqual(jobs.process_due_cleanups(now=now, background=False), 0)
            cleanup.assert_not_called()
        legacy = core.get_transfer_job(legacy_id)
        self.assertGreaterEqual(legacy["cleanup_due_at"], now + 1200 - 5)
        self.assertLessEqual(legacy["cleanup_due_at"], now + 1200 + 5)
        with mock.patch.object(jobs.downloads, "cleanup_remote") as cleanup:
            self.assertEqual(jobs.process_due_cleanups(now=legacy["cleanup_due_at"] + 1, background=False), 1)
            cleanup.assert_called_once()
        self.assertEqual(core.get_transfer_job(legacy_id)["cleanup_status"], "done")

    def test_guangya_cleanup_is_rejected_and_unsafe_path_is_blocked(self):
        with self.assertRaises(ValueError):
            jobs.start_job(self.candidate, "测试剧", "download", "guangya", True)
        with mock.patch.object(jobs.downloads, "cleanup_remote") as cleanup:
            ok, message = jobs._cleanup(99, "quark", "/快影自动追剧/已有目录")
        self.assertFalse(ok)
        cleanup.assert_not_called()


if __name__ == "__main__":
    unittest.main()
