"""Regression suite for v1.0.30 bug fixes, VM field-test issues (BUG-129-01..07), and upgrades."""
from __future__ import annotations

import gc
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import account
import auth
import core
import downloads
import gy_share
import housekeeping
import jobs
import kuaiying
import library
import localfiles
import maintenance
import mcp_server
import web
from drives.quark_cli import CookieManager, QuarkClient


class V1030Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.temp.name)
        self.saved_core = {k: getattr(core, k) for k in ("HOME_DIR", "DATA_DIR", "DB_FILE", "CONFIG_FILE", "AUTH_FILE")}
        self.saved_token = web.TOKEN_FILE
        core.HOME_DIR = self.root
        core.DATA_DIR = self.root / "data"
        core.DB_FILE = core.DATA_DIR / "test.db"
        core.CONFIG_FILE = self.root / "config.json"
        core.AUTH_FILE = core.DATA_DIR / "auth" / "cookies.json"
        web.TOKEN_FILE = core.DATA_DIR / "ui-token.txt"
        cfg = dict(core.DEFAULT_CONFIG, download_root=str(self.root / "downloads"),
                   verify_links=False, kuaisou_enabled=False, qualities=["1080p"])
        core.save_config(cfg)
        core.db_connect().close()

    def tearDown(self):
        web.clear_search_state()
        gc.collect()
        for obj in gc.get_objects():
            if isinstance(obj, sqlite3.Connection):
                try:
                    obj.close()
                except Exception:
                    pass
        for k, v in self.saved_core.items():
            setattr(core, k, v)
        web.TOKEN_FILE = self.saved_token
        self.temp.cleanup()


class JobCancelAndPartialTests(V1030Base):
    """BUG-129-01: single-job cancel API, fast parallel abort, write fence, and .part cleanup."""

    def _candidate(self, pan="quark", slug="abc"):
        host = {"quark": "pan.quark.cn", "baidu": "pan.baidu.com", "guangya": "www.guangyapan.com"}[pan]
        return {"signature": f"{pan}:{slug}", "pan_type": pan, "share_url": f"https://{host}/s/{slug}",
                "passcode": "", "raw_title": "测试剧 1080p 更新至4集", "quality": "1080p",
                "coverage": [{"season": 1, "start": 1, "end": 4}]}

    def test_cancel_queued_and_active_download_job(self):
        # 1. Queued job without active worker lock cancels immediately
        queued_id = core.create_transfer_job(self._candidate("quark", "q1"), "排队剧", "download", "quark", False,
                                             str(self.root / "downloads"))
        canceled = jobs.cancel_job(queued_id)
        self.assertEqual(canceled["status"], "error")
        self.assertEqual(canceled["cancel_requested"], 1)
        self.assertIn("任务已取消", canceled["message"])

        # 2. Active downloading job aborts, cleans owned .part before releasing DOWNLOAD_LOCK, and writes terminal status
        dl_root = core.download_root_path()
        sibling = dl_root / "sibling"
        sibling.mkdir(parents=True, exist_ok=True)
        (sibling / "keep.mp4.part").write_bytes(b"keep")

        active_id = core.create_transfer_job(self._candidate("quark", "a1"), "下载剧", "download", "quark", False,
                                             str(dl_root))
        started = threading.Event()

        def fake_download(drive, folder, root, title, progress):
            dest = downloads._destination(root, title)
            (dest / "E01.mp4.part").write_bytes(b"partial-bytes")
            started.set()
            for step in range(1, 40):
                time.sleep(0.03)
                progress(step * 10, 1000, "E01.mp4")
            return {"path": str(dest), "files": 1, "bytes": 1000}

        with mock.patch.object(core, "save_to_drive", return_value={"folder": "/快影自动追剧/下载剧", "drive": "quark"}), \
             mock.patch.object(downloads, "download_remote", side_effect=fake_download):
            worker = threading.Thread(target=jobs.run_job, args=(active_id,))
            worker.start()
            self.assertTrue(started.wait(3))
            result = jobs.cancel_job(active_id)
            worker.join(3)

        self.assertFalse(worker.is_alive())
        final = core.get_transfer_job(active_id)
        self.assertEqual(final["status"], "error")
        self.assertIn("任务已取消", final["message"])
        self.assertIn("已清理 1 个未完成分片", final["message"])
        self.assertEqual(list(Path(final["local_path"]).glob("*.part")), [])
        self.assertTrue((sibling / "keep.mp4.part").exists())
        self.assertEqual(result["status"], "error")

    def test_quark_parallel_download_aborts_without_retries_on_cancel(self):
        client = QuarkClient(cookie="__pus=test")
        calls = []

        class FakeResp:
            status_code = 206
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def iter_content(self, size):
                for _ in range(8):
                    time.sleep(0.02)
                    yield b"x" * 1024

        def fake_get(*args, **kwargs):
            calls.append(1)
            return FakeResp()

        def cancel_progress(written):
            raise RuntimeError("任务已取消")

        part_file = self.root / "video.mp4.part"
        t0 = time.monotonic()
        with mock.patch("requests.get", side_effect=fake_get):
            with self.assertRaisesRegex(RuntimeError, "任务已取消"):
                client._parallel_download("https://dl.quark.example/f", str(part_file),
                                          20 * 1024 * 1024, 4, cancel_progress)
        elapsed = time.monotonic() - t0
        # Must NOT sleep 1.5 + 3.0 + 4.5 = 9s retrying 4 times
        self.assertLess(elapsed, 2.0)
        self.assertLessEqual(len(calls), 4)

    def test_remove_subscription_and_reset_clean_partials_before_delete(self):
        dl_root = core.download_root_path()
        sub_id = core.add_subscription("追剧分片清理", ["1080p"], "quark")
        j1 = core.create_transfer_job(self._candidate("quark", "s1"), "追剧分片清理", "download", "quark", False,
                                      str(dl_root), subscription_id=sub_id)
        d1 = dl_root / "sub-job"
        d1.mkdir()
        localfiles.mark(d1, core.get_transfer_job(j1))
        (d1 / "01.mp4.part").write_bytes(b"part1")
        core.update_transfer_job(j1, status="downloading", local_path=str(d1))

        core.remove_subscription(sub_id)
        self.assertFalse((d1 / "01.mp4.part").exists())

        j2 = core.create_transfer_job(self._candidate("quark", "s2"), "重置分片清理", "download", "quark", False,
                                      str(dl_root))
        d2 = dl_root / "reset-job"
        d2.mkdir()
        localfiles.mark(d2, core.get_transfer_job(j2))
        (d2 / "02.mp4.part").write_bytes(b"part2")
        core.update_transfer_job(j2, status="downloading", local_path=str(d2))

        housekeeping.reset_records("清空", confirm=True)
        self.assertFalse((d2 / "02.mp4.part").exists())

    def test_mcp_exposes_cancel_job_and_interval_minimum_20(self):
        tools = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
        by_name = {t["name"]: t for t in tools}
        self.assertIn("cancel_job", by_name)
        interval_prop = by_name["update_settings"]["inputSchema"]["properties"]["settings"]["properties"]["interval_minutes"]
        self.assertEqual(interval_prop["minimum"], 20)
        with mock.patch.object(mcp_server, "_request", return_value={"ok": True, "job": {"id": 5}}) as req:
            res = mcp_server.call_tool("cancel_job", {"job_id": 5})
        self.assertFalse(res["isError"])
        req.assert_called_once_with("POST", "/api/jobs/5/cancel", {}, timeout=20)


class SubscriptionAndMovieTests(V1030Base):
    """BUG-129-02, BUG-129-03, Item 3, Item 4, Item 5, Item 7, Item 8."""

    def test_store_resources_concurrent_cache_and_deleted_sub_fk_guard(self):
        core._VERIFY_LINK_CACHE.clear()
        sub_id = core.add_subscription("莲花楼", ["1080p"], "quark")
        candidates = [
            {"signature": f"quark:c{i}", "pan_type": "quark", "share_url": f"https://pan.quark.cn/s/c{i}",
             "passcode": "", "raw_title": f"莲花楼 第{i}集 1080p", "quality": "1080p",
             "coverage": [{"season": 1, "start": i, "end": i}]}
            for i in range(1, 5)
        ]
        calls = []

        def slow_verify(pan, url, passcode=""):
            calls.append(url)
            time.sleep(0.15)
            return True

        db = core.db_connect()
        t0 = time.monotonic()
        with mock.patch.object(core, "verify_link", side_effect=slow_verify):
            kept = core.store_resources(db, sub_id, candidates, verify=True)
            # Second call hits cache -> 0 additional verify_link calls
            kept_cached = core.store_resources(db, sub_id, candidates, verify=True)
        elapsed = time.monotonic() - t0
        self.assertEqual(len(kept), 4)
        self.assertEqual(len(kept_cached), 4)
        self.assertEqual(len(calls), 4)
        self.assertLess(elapsed, 0.55)  # 4 x 0.15s in parallel << 0.60s serial

        # Deleting subscription mid-verify must NOT raise sqlite3.IntegrityError
        def delete_mid_verify(pan, url, passcode=""):
            core.remove_subscription(sub_id)
            return True

        core._VERIFY_LINK_CACHE.clear()
        fresh = [{"signature": "quark:late", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/late",
                  "passcode": "", "raw_title": "莲花楼 全40集", "quality": "1080p", "coverage": []}]
        with mock.patch.object(core, "verify_link", side_effect=delete_mid_verify):
            self.assertEqual(core.store_resources(db, sub_id, fresh, verify=True), [])

    def test_readded_subscription_does_not_inherit_stale_activity_note(self):
        sub1 = core.add_subscription("莲花楼", ["1080p"], "quark")
        core.log_activity("莲花楼：本轮没有找到可用片源")
        self.assertEqual(core.list_subscriptions()[0]["last_note"], "本轮没有找到可用片源")
        core.remove_subscription(sub1)

        # Re-add within the exact same second
        core.add_subscription("莲花楼", ["1080p"], "quark")
        readded = core.list_subscriptions()[0]
        self.assertEqual(readded["last_note"], "")

    def test_coverage_regex_and_schema_v5_migration_and_999_sentinel(self):
        # BUG-129-03: "1080P 9.0分" must NOT match P9
        self.assertEqual(core.coverage_of("疯狂动物城 1080P 9.0分 国英双语"), [])
        self.assertEqual(core.coverage_of("速度与激情9 2160P 8.5分"), [])
        self.assertEqual(core.coverage_of("逆徒 S01E12 1080p"), [{"season": 1, "start": 12, "end": 12}])
        self.assertEqual(core.coverage_of("逆徒 EP08 1080p"), [{"season": 1, "start": 8, "end": 8}])
        self.assertEqual(core.coverage_of("某番剧 P05 1080p"), [{"season": 1, "start": 5, "end": 5}])

        # Schema v4 -> v5 migration fixes polluted coverage_json in existing DB
        sub_id = core.add_subscription("老库电影", ["1080p"], "quark")
        db = core.db_connect()
        db.execute("""INSERT INTO resources(subscription_id,signature,pan_type,share_url,raw_title,coverage_json,availability)
                      VALUES (?,?,?,?,?,?,?)""",
                   (sub_id, "quark:zootopia", "quark", "https://pan.quark.cn/s/z",
                    "疯狂动物城 1080P 9.0分", '[{"season": 1, "start": 9, "end": 9}]', "active"))
        db.execute("PRAGMA user_version=4")
        db.commit()
        core._prepare_schema(db)
        migrated = db.execute("SELECT coverage_json FROM resources WHERE signature='quark:zootopia'").fetchone()[0]
        self.assertEqual(migrated, "[]")

        # "全集" (end=999) must never display "更新至 999 集"
        sub2 = core.add_subscription("全集测试剧", ["1080p"], "quark")
        db.execute("""INSERT INTO resources(subscription_id,signature,pan_type,share_url,raw_title,coverage_json,availability)
                      VALUES (?,?,?,?,?,?,?)""",
                   (sub2, "quark:full", "quark", "https://pan.quark.cn/s/f",
                    "全集测试剧 全集 1080p", json.dumps(core.coverage_of("全集测试剧 全集 1080p")), "active"))
        db.commit()
        card = next(x for x in core.list_subscriptions() if x["id"] == sub2)
        self.assertEqual(card["episode_end"], 0)
        self.assertNotIn("999", card["episode_label"])
        self.assertEqual(card["episode_label"], "全集")

    def test_maintenance_noise_numbers_and_movie_lifecycle(self):
        self.assertIsNone(maintenance._episode("疯狂动物城.2016.BD1080P.9.0分.AAC5.1.mp4"))
        self.assertIsNone(maintenance._episode("星际穿越.2014.2160p.H.265.7.1ch.9.4分.4.5GB.mkv"))
        self.assertEqual(maintenance._episode("后会有期.01.2160p.mkv"), (1, 1, False))

        # Movie subscription end-to-end (cloud & local)
        movie_id = core.add_subscription("流浪地球2", ["2160p"], "quark", douban_id="35267208",
                                         meta="2023 / 中国大陆 / 科幻 冒险 灾难", media_type="movie")
        card_waiting = next(x for x in core.list_subscriptions() if x["id"] == movie_id)
        self.assertTrue(card_waiting["is_movie"])
        self.assertEqual(card_waiting["status_label"], "等待片源 · 电影")

        dl_dir = core.download_root_path() / "流浪地球2 2160p"
        dl_dir.mkdir(parents=True)
        (dl_dir / "流浪地球2.2023.2160p.mkv").write_bytes(b"movie-data")
        core.save_config(dict(core.load_config(), subscription_save_mode="local"))
        library.reconcile_local(movie_id, core.load_config())
        card_done = next(x for x in core.list_subscriptions() if x["id"] == movie_id)
        self.assertTrue(card_done["episode_full"])
        self.assertEqual(card_done["status_label"], "已入库 · 电影")
        self.assertEqual(card_done["local_count"], 1)

        # Already-owned movie will not re-transfer on next patrol
        row = core.db_connect().execute("SELECT * FROM subscriptions WHERE id=?", (movie_id,)).fetchone()
        with mock.patch.object(core, "aggregate_search") as search:
            res = core.run_subscription(row, core.load_config())
        search.assert_not_called()
        self.assertEqual(res["owned"], 1)

    def test_multiseason_missing_episodes_and_single_file_retry_cleanup(self):
        sub_id = core.add_subscription("庆余年 第二季", ["2160p"], "quark", episode_total=5)
        db = core.db_connect()
        for ep in (1, 2, 3, 5):
            db.execute("""INSERT INTO subscription_files(subscription_id,location,drive,path,name,season,episode)
                          VALUES (?,'cloud','quark',?,?,2,?)""",
                       (sub_id, f"/s2/S02E0{ep}.mp4", f"S02E0{ep}.mp4", ep))
        db.commit()
        self.assertEqual(core._missing_episodes(db, sub_id, 5, "cloud"), [4])

        # Item 5: retry_cleanup when local_path is a single file
        folder = core.download_root_path() / "单文件清理"
        folder.mkdir(parents=True)
        single = folder / "E01.mp4"
        single.write_bytes(b"1234")
        cand = {"pan_type": "quark", "share_url": "https://pan.quark.cn/s/s1", "quality": "1080p"}
        jid = core.create_transfer_job(cand, "单文件清理", "download", "quark", True, str(core.download_root_path()))
        localfiles.mark(folder, core.get_transfer_job(jid))
        localfiles.save_manifest(folder, [{"id": "fid1", "relative": "E01.mp4", "size": 4}])
        remote = jobs.TEMP_REMOTE_ROOT + "/single-1"
        core.update_transfer_job(jid, status="completed", cleanup_status="failed",
                                 local_path=str(single), remote_folder=remote)
        done_evt = threading.Event()
        with mock.patch.object(downloads, "cleanup_remote", side_effect=lambda *a: done_evt.set()):
            jobs.retry_cleanup(jid)
            self.assertTrue(done_evt.wait(3))
        for _ in range(20):
            if core.get_transfer_job(jid)["cleanup_status"] == "done":
                break
            time.sleep(0.05)
        self.assertEqual(core.get_transfer_job(jid)["cleanup_status"], "done")

    def test_guangya_folder_list_ids_and_safe_title(self):
        items = [{"id": "f1", "type": "file"}, {"id": "d1", "type": "directory"}, {"id": "", "type": "file"}]
        with mock.patch.object(gy_share, "list_folder", return_value=items):
            self.assertEqual(gy_share.list_ids("root"), ["f1", "d1"])
        captured = []
        with mock.patch.object(sys, "argv", ["gy_share.py", "--url", "https://www.guangyapan.com/s/1",
                                             "--title", "A/B:C*D", "--no-share"]), \
             mock.patch.object(gy_share, "ensure_path", side_effect=lambda p: (captured.append(p), "fid")[1]), \
             mock.patch.object(gy_share, "run_ops", return_value=({}, [{"state": "SUCCEEDED"}])), \
             mock.patch.object(gy_share, "list_ids", return_value=["d1"]):
            gy_share.main()
        self.assertEqual(captured, ["/快影自动追剧/A B C D"])

    def test_target_drive_auth_precheck_and_cli_save_detect_pan_and_library_fixes(self):
        # Item 7: unauthorized target drive skips search when require_auth=True
        sub_id = core.add_subscription("未授权盘剧", ["1080p"], "baidu")
        row = core.db_connect().execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
        with mock.patch.object(core, "authorized_source_drives", return_value=["quark"]), \
             mock.patch.object(core, "aggregate_search") as search:
            res = core.run_subscription(row, core.load_config(), require_auth=True)
        self.assertEqual(res.get("skipped_reason"), "unauthorized")
        search.assert_not_called()

        # Item 7: kuaiying.py save auto-detects baidu URL even when target_drive is quark
        with mock.patch.object(sys, "argv", ["kuaiying.py", "save", "https://pan.baidu.com/s/1xyz", "--title", "测试"]), \
             mock.patch.object(kuaiying, "save_to_drive", return_value={"ok": True}) as save_mock:
            kuaiying.main()
        self.assertEqual(save_mock.call_args.args[0], "baidu")
        self.assertEqual(save_mock.call_args.args[1]["pan_type"], "baidu")

        # Item 8: _ensure_auto_job uses cfg["target_drive"] when sub["target_drive"] is None, and fetch folder delete cleans child files
        sub2 = core.add_subscription("默认盘继承", ["1080p"], None)
        s2_row = dict(core.db_connect().execute("SELECT * FROM subscriptions WHERE id=?", (sub2,)).fetchone())
        cfg_baidu = dict(core.load_config(), target_drive="baidu")
        library._ensure_auto_job(s2_row, cfg_baidu, 3)
        auto_job = core.db_connect().execute("SELECT * FROM transfer_jobs WHERE subscription_id=?", (sub2,)).fetchone()
        self.assertEqual(auto_job["target_drive"], "baidu")

        fetch_dir = core.download_root_path() / "整目录下载"
        fetch_dir.mkdir(parents=True)
        f1, f2 = fetch_dir / "E01.mp4", fetch_dir / "E02.mp4"
        f1.write_bytes(b"1")
        f2.write_bytes(b"2")
        db = core.db_connect()
        for ep, fp in ((1, f1), (2, f2)):
            db.execute("""INSERT INTO subscription_files(subscription_id,location,drive,path,name,episode)
                          VALUES (?,'local','nas',?,?,?)""", (sub2, str(fp), fp.name, ep))
        db.commit()
        fjob = core.create_transfer_job({"pan_type": "baidu", "share_url": "/dir", "quality": "folder"},
                                        "默认盘继承", "fetch", "baidu", False,
                                        str(core.download_root_path()), subscription_id=sub2)
        core.update_transfer_job(fjob, status="completed", local_path=str(fetch_dir))
        del_res = library.delete_job_files(fjob, "local")
        self.assertEqual(del_res["local"], 2)
        left = db.execute("SELECT COUNT(*) FROM subscription_files WHERE subscription_id=?", (sub2,)).fetchone()[0]
        self.assertEqual(left, 0)


class WebStorageAuthAndConfigTests(V1030Base):
    """BUG-129-04, BUG-129-05, BUG-129-07, Item 6, Item 10, Item 11, Item 13, Item 14."""

    def setUp(self):
        super().setUp()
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
        super().tearDown()

    def request(self, path, method="GET", body=None):
        headers = {"Authorization": "Bearer " + self.key}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = resp.read()
            ctype = resp.headers.get("Content-Type", "")
            return resp.status, resp.headers, (json.loads(raw) if raw and "json" in ctype else raw)

    def test_storage_roots_all_pass_settings_validation_and_permission_resolve(self):
        # BUG-129-04: every root returned by /api/storage must be accepted by /api/settings
        _, _, storage = self.request("/api/storage")
        self.assertTrue(storage["roots"])
        for entry in storage["roots"]:
            self.assertEqual(core.validate_download_root(entry["path"]), entry["path"])

        # Simulate 0000 parent causing Path.resolve() PermissionError
        locked = self.root / "locked_parent" / "allowed_child"
        with mock.patch.object(Path, "resolve", side_effect=PermissionError("EACCES")):
            resolved = core._safe_resolve(locked)
        self.assertTrue(resolved.is_absolute())

    def test_guangya_download_auto_disables_cleanup_and_cancel_route(self):
        # Item 6: cleanup_after_download=True globally, guangya job without explicit cleanup auto-sets cleanup=False
        core.save_config(dict(core.load_config(), cleanup_after_download=True))
        cand = {"title": "光鸭测试", "raw_title": "光鸭测试 1080p", "quality": "1080p",
                "pan_type": "guangya", "share_url": "https://www.guangyapan.com/s/gy1", "passcode": ""}
        with web.SEARCH_LOCK:
            web.SEARCH_CACHE["gy-id"] = (time.time(), cand)
        with mock.patch.object(jobs, "run_job"):
            status, _, res = self.request("/api/jobs", "POST", {"id": "gy-id", "action": "download", "title": "光鸭测试"})
        self.assertEqual(status, 200)
        self.assertEqual(res["job"]["cleanup_requested"], 0)

        # Cancel via HTTP route
        status, _, cancelled = self.request(f"/api/jobs/{res['job']['id']}/cancel", "POST", {})
        self.assertEqual(status, 200)
        self.assertEqual(cancelled["job"]["status"], "error")

    def test_auth_drive_alias_logout_cache_clear_hermes_isolation_and_adopt_guangya(self):
        # BUG-129-05: drive alias works alongside pan
        status, _, pre = self.request("/api/auth/preflight?drive=quark")
        self.assertEqual(status, 200)
        self.assertTrue(pre["ok"])

        with mock.patch.object(account, "validate_cookie", return_value={"name": "tester", "avatar": ""}):
            status, _, saved = self.request("/api/auth/cookie", "POST", {"drive": "quark", "cookie": "__pus=ok"})
        self.assertEqual(status, 200)
        self.assertTrue(saved["verified"])

        with web.SEARCH_LOCK:
            web.SEARCH_CACHE["stale"] = (time.time(), {"title": "x"})
        status, _, out = self.request("/api/auth/logout", "POST", {"drive": "quark", "confirm": True})
        self.assertEqual(status, 200)
        self.assertTrue(out["ok"])
        self.assertEqual(web.SEARCH_CACHE, {})

        # CookieManager must NOT read ~/.hermes when KUAIYING_AUTH_FILE is set
        fake_hermes = self.root / "fake_hermes.json"
        fake_hermes.write_text(json.dumps({"cookie": "__pus=leaked"}), encoding="utf-8")
        with mock.patch.object(CookieManager, "CONFIG_FILE", fake_hermes), \
             mock.patch.dict(os.environ, {"KUAIYING_AUTH_FILE": str(core.AUTH_FILE)}, clear=False):
            os.environ.pop("QUARK_COOKIE", None)
            self.assertIsNone(CookieManager.get_cookie())

        # adopt_first_drive supports guangya when only guangya is configured
        core.save_config(dict(core.DEFAULT_CONFIG, first_drive="", target_drive="quark"))
        with mock.patch.object(auth, "configured", side_effect=lambda d: d == "guangya"):
            web.adopt_first_drive()
        self.assertEqual(core.load_config()["first_drive"], "guangya")
        self.assertEqual(core.load_config()["target_drive"], "guangya")

    def test_head_method_session_eviction_and_config_backfill(self):
        # Item 13: HEAD /api/health returns 200, non-zero Content-Length, and empty body
        status, headers, raw = self.request("/api/health", method="HEAD")
        self.assertEqual(status, 200)
        self.assertGreater(int(headers.get("Content-Length") or "0"), 0)
        self.assertEqual(raw, b"")

        # Item 13: auth.SESSIONS TTL eviction
        with auth.SESSION_LOCK:
            auth.SESSIONS["expired"] = {"state": "running", "created_at": time.time() - auth.SESSION_TTL - 10}
        self.assertEqual(auth.get_session("expired")["state"], "error")
        self.assertNotIn("expired", auth.SESSIONS)

        # BUG-129-07 / Item 14: init_config backfills all missing DEFAULT_CONFIG keys into partial config.json
        core.CONFIG_FILE.write_text(json.dumps({
            "first_drive": "quark", "target_drive": "quark",
            "source_drives": ["quark"], "download_threads": 4
        }), encoding="utf-8")
        core.init_config()
        persisted = json.loads(core.CONFIG_FILE.read_text(encoding="utf-8"))
        expected_keys = {k for k in core.DEFAULT_CONFIG if k != "internal_search_services"}
        self.assertEqual(set(persisted.keys()), expected_keys)
        self.assertEqual(persisted["first_drive"], "quark")


if __name__ == "__main__":
    unittest.main()
