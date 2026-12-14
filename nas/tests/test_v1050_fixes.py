"""1.0.50 专项回归测试：

1. 综艺日期命名（20261212期.mp4）按日期排期号：已收期数能算、完结能判、跨分享同一期能去重。
2. 云端模式转存后仍有缺集 + 还有没试过的候选 → 90 秒冷却后自动补跑一轮。
3. 守护进程写「下次巡检」运行时标志，/api/state 暴露给页面；POST /api/patrol/run 可手动立即巡检。
4. /api/cleanup/reset 默认不动网盘（只有显式 clear_cloud=true 才清），页面默认勾选状态与之对齐。
5. 日志超过 5MB 原地保留尾部，避免长期运行把系统盘写满。
"""
from __future__ import annotations

import gc
import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import core
import library
import web


class DateEpisodeTests(unittest.TestCase):
    def test_dates_map_to_ordinal_episodes(self):
        files = [
            {"name": "奔跑吧.20261108期.mp4", "path": "/a/奔跑吧/奔跑吧.20261108期.mp4", "episode": 0},
            {"name": "奔跑吧.20261101期.mp4", "path": "/a/奔跑吧/奔跑吧.20261101期.mp4", "episode": 0},
            {"name": "奔跑吧.20261115上.mp4", "path": "/a/奔跑吧/奔跑吧.20261115上.mp4", "episode": 0},
            {"name": "奔跑吧.20261115下.mp4", "path": "/a/奔跑吧/奔跑吧.20261115下.mp4", "episode": 0},
            {"name": "片头.mp4", "path": "/a/奔跑吧/片头.mp4", "episode": 0},
        ]
        mapped = library._assign_date_episodes(files)
        self.assertEqual(mapped, 4)
        by_name = {f["name"]: f["episode"] for f in files}
        self.assertEqual(by_name["奔跑吧.20261101期.mp4"], 1)
        self.assertEqual(by_name["奔跑吧.20261108期.mp4"], 2)
        self.assertEqual(by_name["奔跑吧.20261115上.mp4"], 3)
        self.assertEqual(by_name["奔跑吧.20261115下.mp4"], 3)
        self.assertEqual(by_name["片头.mp4"], 0)  # 无日期不动
        self.assertEqual(files[0]["episode_source"], "date")

    def test_same_date_in_two_shares_is_deduped(self):
        a = [{"name": "综艺.20261101期.mp4", "path": "/剧/分享A/综艺.20261101期.mp4", "episode": 0,
              "fid": "f1", "size": 900, "drive": "quark", "quality": ""}]
        b = [{"name": "综艺.20261101期.mp4", "path": "/剧/分享B/综艺.20261101期.mp4", "episode": 0,
              "fid": "f2", "size": 500, "drive": "quark", "quality": ""}]
        c = [{"name": "综艺.20261108期.mp4", "path": "/剧/分享B/综艺.20261108期.mp4", "episode": 0,
              "fid": "f3", "size": 700, "drive": "quark", "quality": ""}]
        files = a + b + c
        library._assign_date_episodes(files)
        keep, removed = library._dedupe(files, ["1080p"])
        self.assertEqual([x["fid"] for x in removed], ["f2"])   # 同一期保大弃小
        self.assertEqual(sorted(x["fid"] for x in keep), ["f1", "f3"])
        self.assertEqual({x["episode"] for x in keep}, {1, 2})

    def test_numeric_episode_files_are_untouched(self):
        files = [{"name": "剧.01.mp4", "path": "/剧/01.mp4", "episode": 1}]
        self.assertEqual(library._assign_date_episodes(files), 0)
        self.assertEqual(files[0]["episode"], 1)


class GapFillTests(unittest.TestCase):
    def setUp(self):
        core._GAP_FILL_TS.clear()

    def test_conditions(self):
        self.assertFalse(core.should_gap_fill(1, saved=0, complete=False, has_untried=True, now=1000.0))
        self.assertFalse(core.should_gap_fill(1, saved=1, complete=True, has_untried=True, now=1000.0))
        self.assertFalse(core.should_gap_fill(1, saved=1, complete=False, has_untried=False, now=1000.0))
        self.assertTrue(core.should_gap_fill(1, saved=1, complete=False, has_untried=True, now=1000.0))

    def test_cooldown_90_seconds(self):
        self.assertTrue(core.should_gap_fill(2, 1, False, True, now=1000.0))
        self.assertFalse(core.should_gap_fill(2, 1, False, True, now=1040.0))
        self.assertFalse(core.should_gap_fill(2, 1, False, True, now=1089.0))
        self.assertTrue(core.should_gap_fill(2, 1, False, True, now=1091.0))
        # 不同剧互不影响
        self.assertTrue(core.should_gap_fill(3, 1, False, True, now=1000.0))

    def test_rerun_flag_deferred_until_due_then_cleared(self):
        env = TempCore()
        try:
            core.request_rerun_after(90)
            raw = core.get_runtime_flag("rerun_at")
            self.assertTrue(raw.isdigit())
            self.assertFalse(core.due_rerun())                       # 没到点不跑
            self.assertTrue(core.due_rerun(now=int(raw) + 1))        # 到点
            self.assertEqual(core.get_runtime_flag("rerun_at"), "")  # 取走即清
            self.assertFalse(core.due_rerun(now=int(raw) + 100))
        finally:
            env.close()


class TempCore:
    def __init__(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.temp.name)
        self.old = {k: getattr(core, k) for k in ("HOME_DIR", "DATA_DIR", "DB_FILE", "CONFIG_FILE", "AUTH_FILE")}
        self.old_token = web.TOKEN_FILE
        core.HOME_DIR = self.root
        core.DATA_DIR = self.root / "data"
        core.DB_FILE = core.DATA_DIR / "test.db"
        core.CONFIG_FILE = self.root / "config.json"
        core.AUTH_FILE = core.DATA_DIR / "auth" / "cookies.json"
        web.TOKEN_FILE = core.DATA_DIR / "ui-token.txt"
        core.save_config(dict(core.DEFAULT_CONFIG, download_root=str(self.root / "downloads"),
                              verify_links=False, kuaisou_enabled=False, qualities=["1080p"]))
        core.db_connect().close()

    def close(self):
        gc.collect()
        for obj in gc.get_objects():
            if isinstance(obj, sqlite3.Connection):
                try:
                    obj.close()
                except Exception:
                    pass
        for k, v in self.old.items():
            setattr(core, k, v)
        web.TOKEN_FILE = self.old_token
        self.temp.cleanup()


class WebPatrolAndResetTests(unittest.TestCase):
    def setUp(self):
        self.env = TempCore()
        self.profile_patch = mock.patch.object(web.account, "profiles", return_value={})
        self.profile_patch.start()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.key = web.ui_token()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.profile_patch.stop()
        self.env.close()

    def request(self, path, method="GET", body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Authorization": "Bearer " + self.key,
                                              "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read())

    def test_state_exposes_next_patrol_and_schedule(self):
        core.set_runtime_flag("next_patrol", "2026-12-15 07:09")
        state = self.request("/api/state")
        self.assertEqual(state["next_patrol_at"], "2026-12-15 07:09")
        self.assertIn("巡检一次", state["patrol_schedule"])
        self.assertEqual(core.get_runtime_flag("next_patrol"), "2026-12-15 07:09")

    def test_manual_patrol_run_route(self):
        with mock.patch.object(core, "trigger_run_now", return_value=True) as trig, \
             mock.patch.object(core, "is_patrol_active", return_value=False):
            out = self.request("/api/patrol/run", "POST", {})
        self.assertTrue(out["ok"])
        self.assertFalse(out["already_running"])
        trig.assert_called_once()
        with mock.patch.object(core, "trigger_run_now", return_value=True), \
             mock.patch.object(core, "is_patrol_active", return_value=True):
            out = self.request("/api/patrol/run", "POST", {})
        self.assertTrue(out["already_running"])

    def test_reset_defaults_to_local_only(self):
        with mock.patch.object(web.housekeeping, "clear_cloud_save_roots",
                               return_value={"cloud_deleted": 0}) as cloud:
            out = self.request("/api/cleanup/reset", "POST", {"phrase": "清空", "confirm": True})
        self.assertTrue(out["ok"])
        cloud.assert_not_called()   # 不传 clear_cloud 时绝不碰网盘
        with mock.patch.object(web.housekeeping, "clear_cloud_save_roots",
                               return_value={"cloud_deleted": 3}) as cloud:
            out = self.request("/api/cleanup/reset", "POST",
                               {"phrase": "清空", "confirm": True, "clear_cloud": True})
        cloud.assert_called_once()
        self.assertEqual(out["result"]["cloud_deleted"], 3)


class LogRotationTests(unittest.TestCase):
    def test_large_log_is_truncated_keeping_tail(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            target = Path(tmp) / "kuaiying.log"
            head = b"OLD-LINE\n" * 700_000          # ~6.3MB
            tail = b"TAIL-LINE\n" * 100
            target.write_bytes(head + tail)
            self.assertGreater(target.stat().st_size, core.LOG_ROTATE_BYTES)
            core._LOG_CHECK_TS[0] = 0.0
            core.maybe_rotate_log(target)
            data = target.read_bytes()
            self.assertLessEqual(len(data), 256 * 1024 + len(tail))
            self.assertTrue(data.endswith(tail))
            self.assertLess(len(data), 400 * 1024)   # 6.3MB 被截到约 256KB
            # 小文件不动
            small = Path(tmp) / "small.log"
            small.write_bytes(b"hello\n")
            core._LOG_CHECK_TS[0] = 0.0
            core.maybe_rotate_log(small)
            self.assertEqual(small.read_bytes(), b"hello\n")


if __name__ == "__main__":
    unittest.main()
