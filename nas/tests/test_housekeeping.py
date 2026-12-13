from __future__ import annotations

import gc
import os
import tempfile
import time
import unittest
from pathlib import Path

import core
import housekeeping
import localfiles


class HousekeepingTests(unittest.TestCase):
    """升级上来的老库要靠这几把扫帚收尾；错删追剧或授权都是事故。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.temp.name)
        self._saved = {k: getattr(core, k) for k in ("HOME_DIR", "DATA_DIR", "DB_FILE", "CONFIG_FILE", "AUTH_FILE")}
        core.HOME_DIR = self.root
        core.DATA_DIR = self.root / "data"
        core.DATA_DIR.mkdir(parents=True, exist_ok=True)
        core.DB_FILE = core.DATA_DIR / "test.db"
        core.CONFIG_FILE = core.DATA_DIR / "config.json"
        core.AUTH_FILE = core.DATA_DIR / "auth.json"
        self.downloads = self.root / "downloads"
        self.downloads.mkdir(parents=True, exist_ok=True)
        self.cfg = {"download_root": str(self.downloads)}
        core.db_connect().close()
        self.db = core.db_connect()
        # 老版本库里外键没强制，孤儿记录就是这么留下的；这里照老库状态造数据。
        self.db.execute("PRAGMA foreign_keys=OFF")
        self.db.execute("INSERT INTO subscriptions(id,title) VALUES (1,'在追的剧')")
        self.db.execute("INSERT INTO subscription_files(subscription_id,location,path,name) "
                        "VALUES (1,'local','/a/1.mp4','1.mp4')")
        self.db.execute("INSERT INTO subscription_files(subscription_id,location,path,name) "
                        "VALUES (99,'local','/gone/1.mp4','1.mp4')")
        self.db.execute("INSERT INTO resources(subscription_id,signature,pan_type,share_url) "
                        "VALUES (1,'sig-a','quark','https://a')")
        self.db.execute("INSERT INTO resources(subscription_id,signature,pan_type,share_url) "
                        "VALUES (99,'sig-b','quark','https://b')")
        self.db.execute("INSERT INTO own_shares(resource_id,drive,share_url) VALUES (77,'quark','https://c')")
        self.db.execute("INSERT INTO activity(message) VALUES ('旧日志')")
        self.db.commit()

    def tearDown(self):
        try:
            self.db.close()
        except Exception:
            pass
        for k, v in self._saved.items():
            setattr(core, k, v)
        gc.collect()
        self.temp.cleanup()

    def _job(self, status, days_old=0):
        self.db.execute(
            "INSERT INTO transfer_jobs(title,source_pan,source_url,target_drive,action,status,updated_at) "
            "VALUES ('剧','quark','https://x','quark','transfer',?, datetime('now', ?))",
            (status, f"-{days_old} days"))
        self.db.commit()

    def test_clean_jobs_keeps_unfinished_and_recent(self):
        self._job("completed", days_old=10)
        self._job("error", days_old=0)
        self._job("downloading", days_old=0)
        result = housekeeping.clean_jobs(keep_days=3)
        self.assertEqual(result["deleted"], 1)
        left = [row[0] for row in self.db.execute("SELECT status FROM transfer_jobs").fetchall()]
        self.assertEqual(sorted(left), ["downloading", "error"])

    def test_clean_jobs_all_finished_when_keep_days_zero(self):
        self._job("completed")
        self._job("error")
        self._job("queued")
        self.assertEqual(housekeeping.clean_jobs(0)["deleted"], 2)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM transfer_jobs").fetchone()[0], 1)

    def test_scan_finds_orphans_and_stale_temp_dirs(self):
        stale = self.downloads / "某某剧 临时下载"
        stale.mkdir()
        (stale / "a.part").write_bytes(b"x" * 1024)
        localfiles.mark(stale, {"id": 9999, "job_uuid": "orphan-staging"}, "staging")
        old = time.time() - 48 * 3600
        for item in stale.iterdir():
            os.utime(item, (old, old))
        os.utime(stale, (old, old))
        fresh = self.downloads / "另一部 临时下载"
        fresh.mkdir()
        scan = housekeeping.scan(self.cfg)
        self.assertEqual(scan["orphans"], {"files": 1, "resources": 1, "shares": 1, "job_links": 0})
        self.assertEqual(scan["temp_dir_count"], 1)
        self.assertEqual(scan["temp_dirs"][0]["path"], str(stale))

    def test_clean_residue_removes_only_orphans(self):
        stale = self.downloads / "剧 临时下载"
        stale.mkdir()
        (stale / "a.part").write_bytes(b"x" * 1024)
        localfiles.mark(stale, {"id": 9999, "job_uuid": "orphan-staging"}, "staging")
        old = time.time() - 48 * 3600
        for item in stale.iterdir():
            os.utime(item, (old, old))
        os.utime(stale, (old, old))
        result = housekeeping.clean_residue(self.cfg, confirm=True)
        self.assertEqual((result["files"], result["resources"], result["shares"]), (1, 1, 1))
        self.assertEqual(result["temp_dirs"], 1)
        self.assertFalse(stale.exists())
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM subscription_files").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM resources").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM own_shares").fetchone()[0], 0)

    def test_clean_residue_needs_confirm(self):
        with self.assertRaises(ValueError):
            housekeeping.clean_residue(self.cfg, confirm=False)

    def test_reset_requires_phrase(self):
        with self.assertRaises(ValueError):
            housekeeping.reset_records("清掉", confirm=True)
        with self.assertRaises(ValueError):
            housekeeping.reset_records("清空", confirm=False)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM subscriptions").fetchone()[0], 1)

    def test_reset_clears_records_but_keeps_config_and_auth(self):
        core.CONFIG_FILE.write_text('{"download_root":"x"}', encoding="utf-8")
        core.AUTH_FILE.write_text('{"quark":{}}', encoding="utf-8")
        counts = housekeeping.reset_records(" 清空 ", confirm=True)
        self.assertEqual(counts["subscriptions"], 1)
        for table in ("subscriptions", "subscription_files", "resources", "own_shares",
                      "transfer_jobs", "activity"):
            self.assertEqual(core.db_connect().execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
        self.assertTrue(core.CONFIG_FILE.exists())
        self.assertTrue(core.AUTH_FILE.exists())
        seq = core.db_connect().execute(
            "SELECT COUNT(*) FROM sqlite_sequence WHERE name='subscriptions'").fetchone()[0]
        self.assertEqual(seq, 1)  # 执行对象的编号永不复用。
        self.db.execute("INSERT INTO subscriptions(title) VALUES ('重置后还能加')")
        self.db.commit()


if __name__ == "__main__":
    unittest.main()
