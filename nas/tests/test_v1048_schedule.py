"""1.0.48 专项回归测试：自动巡检节流

1. 每个用户在 0–59 里固定抽一个分钟，巡检落在 :MM 而不是整点（默认开启，可关闭）。
2. 夜间免打扰：默认 0–7 点不自动巡检，可改起止时间（支持跨零点），可关闭。
3. 两项默认勾选；网页设置可改、非法值被拒绝；老配置没有这些键时按默认值补齐。
"""
from __future__ import annotations

import gc
import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import core
import web


def _cfg(**over):
    cfg = dict(core.DEFAULT_CONFIG)
    cfg.update(over)
    return cfg


class PatrolScheduleTests(unittest.TestCase):
    def test_defaults_are_on(self):
        cfg = _cfg()
        self.assertTrue(cfg["quiet_hours_enabled"])
        self.assertEqual((cfg["quiet_hours_start"], cfg["quiet_hours_end"]), (0, 7))
        self.assertTrue(cfg["random_minute_enabled"])
        self.assertEqual(cfg["random_minute"], -1)

    def test_hourly_runs_at_user_minute_not_on_the_hour(self):
        cfg = _cfg(interval_minutes=60, random_minute=37)
        self.assertEqual(core.next_patrol_at(datetime(2026, 12, 15, 13, 5), cfg),
                         datetime(2026, 12, 15, 13, 37))
        # 刚跑完（13:37:20）下一次是 14:37，不会同一分钟重复触发
        self.assertEqual(core.next_patrol_at(datetime(2026, 12, 15, 13, 37, 20), cfg),
                         datetime(2026, 12, 15, 14, 37))
        # 正好整点也不是整点跑
        self.assertEqual(core.next_patrol_at(datetime(2026, 12, 15, 14, 0), cfg),
                         datetime(2026, 12, 15, 14, 37))

    def test_interval_30_keeps_cadence_at_offset_minute(self):
        cfg = _cfg(interval_minutes=30, random_minute=37, quiet_hours_enabled=False)
        self.assertEqual(core.next_patrol_at(datetime(2026, 12, 15, 1, 0), cfg),
                         datetime(2026, 12, 15, 1, 7))
        self.assertEqual(core.next_patrol_at(datetime(2026, 12, 15, 1, 7), cfg),
                         datetime(2026, 12, 15, 1, 37))
        self.assertEqual(core.next_patrol_at(datetime(2026, 12, 15, 1, 37), cfg),
                         datetime(2026, 12, 15, 2, 7))

    def test_random_minute_disabled_falls_back_to_interval(self):
        cfg = _cfg(interval_minutes=60, random_minute=37, random_minute_enabled=False, quiet_hours_enabled=False)
        self.assertEqual(core.next_patrol_at(datetime(2026, 12, 15, 13, 5), cfg),
                         datetime(2026, 12, 15, 14, 5))

    def test_quiet_hours_0_to_7_skip_until_after_7(self):
        cfg = _cfg(interval_minutes=60, random_minute=37)
        # 23:50 之后的第一格是次日 00:37，落在免打扰里，顺延到 07:37
        self.assertEqual(core.next_patrol_at(datetime(2026, 12, 15, 23, 50), cfg),
                         datetime(2026, 12, 16, 7, 37))
        # 06:50 → 07:37（06:37 已过，07:37 在免打扰之后）
        self.assertEqual(core.next_patrol_at(datetime(2026, 12, 15, 6, 50), cfg),
                         datetime(2026, 12, 15, 7, 37))
        # 07:00 → 07:37，正常跑
        self.assertEqual(core.next_patrol_at(datetime(2026, 12, 15, 7, 0), cfg),
                         datetime(2026, 12, 15, 7, 37))

    def test_quiet_hours_can_be_disabled_or_customized(self):
        off = _cfg(interval_minutes=60, random_minute=37, quiet_hours_enabled=False)
        self.assertEqual(core.next_patrol_at(datetime(2026, 12, 15, 23, 50), off),
                         datetime(2026, 12, 16, 0, 37))
        custom = _cfg(interval_minutes=60, random_minute=37, quiet_hours_start=1, quiet_hours_end=6)
        # 00:50 之后是 01:37，落在 1–6 免打扰里，顺延到 06:37
        self.assertEqual(core.next_patrol_at(datetime(2026, 12, 15, 0, 50), custom),
                         datetime(2026, 12, 15, 6, 37))
        self.assertEqual(core.next_patrol_at(datetime(2026, 12, 15, 6, 50), custom),
                         datetime(2026, 12, 15, 7, 37))
        self.assertEqual(core.next_patrol_at(datetime(2026, 12, 15, 8, 50), custom),
                         datetime(2026, 12, 15, 9, 37))
        # 跨零点 23–7
        wrap = _cfg(interval_minutes=60, random_minute=37, quiet_hours_start=23, quiet_hours_end=7)
        self.assertTrue(core.in_quiet_hours(datetime(2026, 12, 15, 23, 10), wrap))
        self.assertTrue(core.in_quiet_hours(datetime(2026, 12, 15, 6, 59), wrap))
        self.assertFalse(core.in_quiet_hours(datetime(2026, 12, 15, 7, 0), wrap))
        self.assertFalse(core.in_quiet_hours(datetime(2026, 12, 15, 12, 0), wrap))
        self.assertEqual(core.next_patrol_at(datetime(2026, 12, 15, 22, 50), wrap),
                         datetime(2026, 12, 16, 7, 37))

    def test_quiet_hours_equal_start_end_means_no_quiet(self):
        cfg = _cfg(interval_minutes=60, random_minute=37, quiet_hours_start=3, quiet_hours_end=3)
        self.assertFalse(core.in_quiet_hours(datetime(2026, 12, 15, 3, 30), cfg))
        self.assertEqual(core.next_patrol_at(datetime(2026, 12, 15, 3, 0), cfg),
                         datetime(2026, 12, 15, 3, 37))


class PatrolMinutePersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.temp.name)
        self.saved = {k: getattr(core, k) for k in ("HOME_DIR", "DATA_DIR", "DB_FILE", "CONFIG_FILE", "AUTH_FILE")}
        core.HOME_DIR = self.root
        core.DATA_DIR = self.root / "data"
        core.DB_FILE = core.DATA_DIR / "test.db"
        core.CONFIG_FILE = self.root / "config.json"
        core.AUTH_FILE = core.DATA_DIR / "auth" / "cookies.json"
        core.save_config(dict(core.DEFAULT_CONFIG, download_root=str(self.root / "downloads")))

    def tearDown(self):
        gc.collect()
        for obj in gc.get_objects():
            if isinstance(obj, sqlite3.Connection):
                try:
                    obj.close()
                except Exception:
                    pass
        for k, v in self.saved.items():
            setattr(core, k, v)
        self.temp.cleanup()

    def test_first_use_draws_and_persists_a_fixed_minute(self):
        cfg = core.load_config()
        self.assertEqual(cfg["random_minute"], -1)
        minute = core.patrol_minute(cfg)
        self.assertTrue(0 <= minute <= 59)
        saved = json.loads(core.CONFIG_FILE.read_text(encoding="utf-8"))
        self.assertEqual(saved["random_minute"], minute)
        # 之后再读、再算都是同一个分钟
        self.assertEqual(core.patrol_minute(core.load_config()), minute)
        self.assertEqual(core.next_patrol_at(datetime(2026, 12, 15, 9, 1), core.load_config()).minute, minute)

    def test_disabled_returns_no_minute(self):
        cfg = core.load_config()
        cfg["random_minute_enabled"] = False
        core.save_config(cfg)
        self.assertEqual(core.patrol_minute(core.load_config()), -1)

    def test_old_config_without_new_keys_gets_defaults(self):
        core.CONFIG_FILE.write_text(json.dumps({"interval_minutes": 60}), encoding="utf-8")
        cfg = core.load_config()
        self.assertTrue(cfg["quiet_hours_enabled"])
        self.assertEqual((cfg["quiet_hours_start"], cfg["quiet_hours_end"]), (0, 7))
        self.assertTrue(cfg["random_minute_enabled"])
        self.assertEqual(cfg["random_minute"], -1)

    def test_new_keys_survive_save_config(self):
        cfg = core.load_config()
        cfg.update(quiet_hours_enabled=False, quiet_hours_start=23, quiet_hours_end=6,
                   random_minute_enabled=True, random_minute=5)
        core.save_config(cfg)
        saved = json.loads(core.CONFIG_FILE.read_text(encoding="utf-8"))
        self.assertEqual((saved["quiet_hours_enabled"], saved["quiet_hours_start"], saved["quiet_hours_end"],
                          saved["random_minute_enabled"], saved["random_minute"]),
                         (False, 23, 6, True, 5))

    def test_describe_patrol_reads_naturally(self):
        cfg = core.load_config()
        cfg["random_minute"] = 37
        text = core.describe_patrol(cfg)
        self.assertIn("每小时第 37 分巡检一次", text)
        self.assertIn("0–7 点不自动巡检", text)
        self.assertIn("0–7 点不自动巡检", text)


class SettingsApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.temp.name)
        self.saved = {k: getattr(core, k) for k in ("HOME_DIR", "DATA_DIR", "DB_FILE", "CONFIG_FILE", "AUTH_FILE")}
        self.saved_token = web.TOKEN_FILE
        core.HOME_DIR = self.root
        core.DATA_DIR = self.root / "data"
        core.DB_FILE = core.DATA_DIR / "test.db"
        core.CONFIG_FILE = self.root / "config.json"
        core.AUTH_FILE = core.DATA_DIR / "auth" / "cookies.json"
        web.TOKEN_FILE = core.DATA_DIR / "ui-token.txt"
        core.save_config(dict(core.DEFAULT_CONFIG, download_root=str(self.root / "downloads"),
                              verify_links=False, kuaisou_enabled=False, qualities=["1080p"]))
        core.db_connect().close()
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
        gc.collect()
        for obj in gc.get_objects():
            if isinstance(obj, sqlite3.Connection):
                try:
                    obj.close()
                except Exception:
                    pass
        for k, v in self.saved.items():
            setattr(core, k, v)
        web.TOKEN_FILE = self.saved_token
        self.temp.cleanup()

    def post(self, path, body):
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode(),
                                     headers={"Authorization": "Bearer " + self.key,
                                              "Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read())

    def test_settings_toggle_and_validate_new_schedule_keys(self):
        out = self.post("/api/settings", {"quiet_hours_enabled": False, "quiet_hours_start": 23,
                                          "quiet_hours_end": 6, "random_minute_enabled": True,
                                          "random_minute": "auto"})
        self.assertTrue(out["ok"])
        cfg = core.load_config()
        self.assertFalse(cfg["quiet_hours_enabled"])
        self.assertEqual((cfg["quiet_hours_start"], cfg["quiet_hours_end"]), (23, 6))
        self.assertTrue(cfg["random_minute_enabled"])
        self.assertTrue(0 <= cfg["random_minute"] <= 59)   # 空/auto 时保存即抽号并固定
        fixed = cfg["random_minute"]

        self.post("/api/settings", {"random_minute": 5})
        self.assertEqual(core.load_config()["random_minute"], 5)
        # 改别的设置不带 random_minute 时，固定的分钟保持不变
        self.post("/api/settings", {"interval_minutes": 60})
        self.assertEqual(core.load_config()["random_minute"], 5)
        # 明确清空（auto）才重新抽一个
        self.post("/api/settings", {"random_minute": "auto"})
        self.assertTrue(0 <= core.load_config()["random_minute"] <= 59)
        self.post("/api/settings", {"random_minute": 5})

        for bad in ({"random_minute": 60}, {"random_minute": -5}, {"quiet_hours_start": 24},
                    {"quiet_hours_end": -1}, {"quiet_hours_start": "x"}):
            with self.assertRaises(urllib.error.HTTPError) as err:
                self.post("/api/settings", bad)
            self.assertEqual(err.exception.code, 400)
        self.assertEqual(core.load_config()["random_minute"], 5)
        self.assertTrue(fixed >= 0)


if __name__ == "__main__":
    unittest.main()
