from __future__ import annotations

import gc
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import core


class ReportFixesBase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self._saved = {k: getattr(core, k) for k in ("HOME_DIR", "DATA_DIR", "DB_FILE", "CONFIG_FILE", "AUTH_FILE")}
        core.HOME_DIR = Path(self.temp.name)
        core.DATA_DIR = core.HOME_DIR / "data"
        core.DB_FILE = core.DATA_DIR / "test.db"
        core.CONFIG_FILE = core.HOME_DIR / "config.json"
        core.AUTH_FILE = core.DATA_DIR / "auth.json"
        core.db_connect().close()

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(core, k, v)
        gc.collect()
        self.temp.cleanup()


class DownloadRootEnvTests(ReportFixesBase):
    """1.0.21 实测：设置页改了下载根，被生命周期脚本的 env 又覆盖回去。"""

    def test_saved_root_wins_over_env(self):
        custom = str(core.HOME_DIR / "custom_dl")
        core.CONFIG_FILE.write_text(json.dumps({"download_root": custom}), encoding="utf-8")
        with mock.patch.dict(os.environ, {"KUAIYING_DOWNLOAD_ROOT": "/vol1/@appshare/KuaiyingAuto/downloads"}):
            self.assertEqual(core.load_config()["download_root"], custom)

    def test_default_root_still_follows_env(self):
        core.CONFIG_FILE.write_text(json.dumps({"download_root": "downloads"}), encoding="utf-8")
        with mock.patch.dict(os.environ, {"KUAIYING_DOWNLOAD_ROOT": "/vol1/@appshare/KuaiyingAuto/downloads"}):
            self.assertEqual(core.load_config()["download_root"],
                             "/vol1/@appshare/KuaiyingAuto/downloads")

    def test_saved_save_mode_wins_over_env(self):
        core.CONFIG_FILE.write_text(json.dumps({"subscription_save_mode": "local"}), encoding="utf-8")
        with mock.patch.dict(os.environ, {"KUAIYING_SUBSCRIPTION_SAVE_MODE": "cloud"}):
            self.assertEqual(core.load_config()["subscription_save_mode"], "local")


class DownloadRootValidationTests(ReportFixesBase):
    def test_rejects_dotdot(self):
        with self.assertRaises(ValueError):
            core.validate_download_root("../../../../etc")

    def test_rejects_system_dir(self):
        with self.assertRaises(ValueError):
            core.validate_download_root("/etc")
        with self.assertRaises(ValueError):
            core.validate_download_root("/tmp")

    def test_accepts_temp_and_plain_name(self):
        self.assertEqual(core.validate_download_root("downloads"), "downloads")
        target = str(Path(self.temp.name) / "small")
        self.assertEqual(core.validate_download_root(target), target)

    def test_assert_path_allowed_blocks_etc(self):
        with self.assertRaises(PermissionError):
            core.assert_path_allowed(Path("/etc"))

    def test_trim_share_path_is_allowed(self):
        share = Path(self.temp.name) / "share" / "downloads"
        share.mkdir(parents=True)
        with mock.patch.dict(os.environ, {"TRIM_DATA_SHARE_PATHS": str(share)}):
            self.assertEqual(core.validate_download_root(str(share)), str(share))

    def test_trim_authorized_path_is_allowed(self):
        target = Path(self.temp.name) / "photos"
        target.mkdir()
        with mock.patch.dict(os.environ, {"TRIM_DATA_ACCESSIBLE_PATHS": str(target)}):
            self.assertEqual(core.validate_download_root(str(target)), str(target))

    def test_vol_path_outside_share_is_rejected(self):
        # 平台把用户文件访问交给授权目录；应用不能自己放开 /vol*。
        with self.assertRaises(ValueError):
            core.validate_download_root("/vol1/1000/别人的目录")

    def test_safe_job_root_falls_back_when_invalid(self):
        root = core.safe_job_download_root("/etc")
        self.assertTrue(str(root).startswith(str(Path(self.temp.name))) or root.is_dir())


class DatabaseTransactionTests(ReportFixesBase):
    """I1：写失败/连接泄漏不能把写锁挂到进程重启；K2：重复 ALTER 不能把首启打挂。"""

    def test_connect_is_autocommit(self):
        db = core.db_connect()
        db.execute("INSERT INTO activity(message) VALUES ('自动提交')")
        self.assertFalse(db.in_transaction)
        other = core.db_connect()
        other.execute("INSERT INTO activity(message) VALUES ('另一个连接也能写')")
        rows = [r["message"] for r in other.execute("SELECT message FROM activity")]
        self.assertIn("自动提交", rows)
        self.assertIn("另一个连接也能写", rows)

    def test_upgrade_columns_is_idempotent(self):
        db = core.db_connect()
        self.assertFalse(core._upgrade_columns(db))
        self.assertFalse(core._upgrade_columns(db))

    def test_duplicate_column_error_is_swallowed(self):
        db = core.db_connect()
        real = db.execute

        def fake(sql, *args):
            if sql.startswith("ALTER TABLE"):
                raise core.sqlite3.OperationalError("duplicate column name: douban_id")
            return real(sql, *args)

        with mock.patch.object(db, "execute", side_effect=fake):
            self.assertFalse(core._upgrade_columns(db))


class MovieEpisodeTests(ReportFixesBase):
    def test_top074_is_not_episode_74(self):
        self.assertEqual(core.coverage_of("Top074.让子弹飞.1080p.国语中字"), [])

    def test_real_episode_patterns_still_work(self):
        self.assertEqual(core.coverage_end({"coverage": core.coverage_of("逆徒 S01E12 1080p")}), 12)
        self.assertEqual(core.coverage_end({"coverage": core.coverage_of("更新至24集")}), 24)


class AllResultsErrorTests(ReportFixesBase):
    def _cfg(self):
        return {"kuaisou_enabled": False,
                "internal_search_services": [{"url": "http://pansou.local"}],
                "search_services": [], "request_timeout": 5, "qualities": ["1080p"]}

    def test_timeout_surfaces_human_error(self):
        with mock.patch.object(core, "search_one", side_effect=TimeoutError("timed out")):
            rows, error = core.all_results("逆徒", self._cfg())
        self.assertEqual(rows, [])
        self.assertIn("搜索服务", error)

    def test_budget_stops_long_waits(self):
        def slow(*args, **kwargs):
            time.sleep(1.2)
            return []

        started = time.time()
        with mock.patch.object(core, "search_one", side_effect=slow):
            rows, error = core.all_results("逆徒 漫剧", self._cfg(), budget=1.5)
        self.assertEqual(rows, [])
        self.assertLess(time.time() - started, 4.5)
        self.assertTrue(error)


class AtomicJsonTests(ReportFixesBase):
    def test_concurrent_writes_do_not_collide(self):
        target = Path(self.temp.name) / "config.json"
        errors = []

        def writer(index):
            try:
                for _ in range(20):
                    core.atomic_json(target, {"index": index})
            except Exception as exc:   # 固定 .tmp 名字时会抛 FileNotFoundError
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertIn("index", json.loads(target.read_text(encoding="utf-8")))

    def test_save_config_writes_back_threads(self):
        cfg = dict(core.DEFAULT_CONFIG)
        cfg["download_threads"] = 8
        core.save_config(cfg)
        saved = json.loads(core.CONFIG_FILE.read_text(encoding="utf-8"))
        self.assertEqual(saved["download_threads"], 6)


class PartialCleanupTests(ReportFixesBase):
    def test_clear_partials_removes_only_parts(self):
        import downloads
        root = Path(self.temp.name) / "downloads"
        (root / "剧").mkdir(parents=True)
        part = root / "剧" / "第01集.mp4.part"
        part.write_bytes(b"x" * 10)
        keep = root / "剧" / "第02集.mp4"
        keep.write_bytes(b"y")
        self.assertEqual(downloads.clear_partials(root), 1)
        self.assertFalse(part.exists())
        self.assertTrue(keep.exists())


class WebSurfaceTests(ReportFixesBase):
    def test_public_config_hides_search_services(self):
        import web
        value = web.public_config({"search_services": ["https://secret.example"],
                                   "internal_search_services": ["http://127.0.0.1:18899"]})
        self.assertNotIn("search_services", value)
        self.assertNotIn("internal_search_services", value)

    def test_bad_job_id_is_human_readable(self):
        import web
        with self.assertRaises(ValueError) as ctx:
            web._job_id("/api/jobs/abc/download")
        self.assertEqual(str(ctx.exception), "任务编号不正确")

    def test_humanize_drive_error(self):
        self.assertIn("容量不足", core.humanize_drive_error('{"code":23018,"message":"capacity limit"}'))
        self.assertIn("授权", core.humanize_drive_error("401 Unauthorized"))


class AiControlTests(ReportFixesBase):
    """AI 操控专项：读列表不碰网络、总集数后台补、超长片名快速失败、WAL 可收缩。"""

    def test_list_subscriptions_does_not_call_douban(self):
        core.add_subscription("测试剧", douban_id="12345")
        with mock.patch.object(core, "douban_episode_total", side_effect=AssertionError("读列表不应请求豆瓣")):
            rows = core.list_subscriptions()
        self.assertEqual(rows[0]["title"], "测试剧")

    def test_fill_episode_totals_runs_in_background_path(self):
        sub_id = core.add_subscription("测试剧", douban_id="12345")
        # 1.0.56：补集数走 douban_identify（同时确认电影/剧集），这里模拟豆瓣返回「剧集 24 集」。
        with mock.patch.object(core, "douban_identify",
                               return_value={"douban_id": "12345", "kind": "tv", "episode_total": 24}) as fetch:
            core.fill_episode_totals()
        self.assertEqual(fetch.call_count, 1)
        db = core.db_connect()
        total = db.execute("SELECT episode_total FROM subscriptions WHERE id=?", (sub_id,)).fetchone()[0]
        self.assertEqual(total, 24)

    def test_title_length_guard(self):
        self.assertEqual(core.validate_title(" 让子弹飞 "), "让子弹飞")
        with self.assertRaises(ValueError):
            core.validate_title("长" * (core.MAX_TITLE_LENGTH + 1))

    def test_checkpoint_db_does_not_raise(self):
        core.checkpoint_db()
        core.checkpoint_db()

    def test_pansou_health_parses_tg_state(self):
        payload = {"status": "ok",
                   "liveness": {"channel_total": 0, "plugin_total": 7},
                   "tg": {"reachable": False, "reason": "deadline exceeded"}}
        core._PANSOU_HEALTH.clear()
        with mock.patch.object(core, "http_json", return_value=payload):
            info = core.pansou_health("http://pansou.local")
        self.assertTrue(info["ok"])
        self.assertFalse(info["tg_reachable"])
        self.assertEqual(info["channel_total"], 0)
        self.assertEqual(info["plugin_total"], 7)

    def test_empty_search_explains_dead_tg_channel(self):
        cfg = dict(core.DEFAULT_CONFIG)
        cfg.update({"kuaisou_enabled": False, "search_services": [],
                    "internal_search_services": ["http://pansou.local"],
                    "request_timeout": 5, "source_drives": ["quark"],
                    "target_drive": "quark", "qualities": ["1080p"]})
        with mock.patch.object(core, "search_one", return_value=[]), \
             mock.patch.object(core, "pansou_health",
                               return_value={"ok": True, "tg_reachable": False,
                                             "channel_total": 0, "plugin_total": 7}):
            rows, meta = core.aggregate_search("测试剧", cfg, True)
        self.assertEqual(rows, [])
        self.assertIn("频道", meta["warning"])
        with mock.patch.object(core, "search_one", return_value=[]), \
             mock.patch.object(core, "pansou_health",
                               return_value={"ok": True, "tg_reachable": False,
                                             "channel_total": 0, "plugin_total": 7}):
            rows, error = core.all_results("测试剧", cfg)
        self.assertEqual(rows, [])
        self.assertIn("频道", error)


if __name__ == "__main__":
    unittest.main()
