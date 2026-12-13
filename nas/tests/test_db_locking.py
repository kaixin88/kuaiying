from __future__ import annotations

import gc
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import core


class SqliteLockTests(unittest.TestCase):
    """网页请求和后台巡检会同时写库，这里锁住「不报 database is locked」的底线。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self._saved = {k: getattr(core, k) for k in ("HOME_DIR", "DATA_DIR", "DB_FILE", "CONFIG_FILE", "AUTH_FILE")}
        core.HOME_DIR = Path(self.temp.name)
        core.DATA_DIR = core.HOME_DIR / "data"
        core.DB_FILE = core.DATA_DIR / "test.db"
        core.CONFIG_FILE = core.DATA_DIR / "config.json"
        core.AUTH_FILE = core.DATA_DIR / "auth.json"
        core.db_connect().close()

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(core, k, v)
        gc.collect()
        self.temp.cleanup()

    def test_pragmas_allow_waiting_instead_of_failing(self):
        db = core.db_connect()
        self.assertEqual(db.execute("PRAGMA busy_timeout").fetchone()[0], 30000)
        self.assertEqual(str(db.execute("PRAGMA journal_mode").fetchone()[0]).lower(), "wal")
        db.close()

    def test_log_activity_waits_for_other_writer(self):
        holder = core.db_connect()
        holder.execute("BEGIN IMMEDIATE")
        holder.execute("INSERT INTO activity(message) VALUES ('占着写锁')")
        done = []

        def write():
            core.log_activity("网页在写日志")
            done.append(True)

        worker = threading.Thread(target=write, daemon=True)
        worker.start()
        time.sleep(0.8)
        self.assertEqual(done, [])       # 还在排队，没有直接抛 database is locked
        holder.commit()
        holder.close()
        worker.join(timeout=10)
        self.assertEqual(done, [True])
        rows = [r["message"] for r in core.db_connect().execute("SELECT message FROM activity")]
        self.assertIn("网页在写日志", rows)

    def test_log_activity_gives_up_without_breaking_caller(self):
        holder = core.db_connect()
        holder.execute("BEGIN IMMEDIATE")
        holder.execute("INSERT INTO activity(message) VALUES ('长期占锁')")
        with mock.patch.object(core, "db_connect", side_effect=core.sqlite3.OperationalError(
                "database is locked")):
            core.log_activity("写不进去也不能炸")   # 不应抛异常
        holder.rollback()
        holder.close()

    def test_upgrade_keeps_old_tables_and_adds_columns(self):
        import sqlite3
        gc.collect()
        for suffix in ("", "-wal", "-shm"):
            path = Path(str(core.DB_FILE) + suffix)
            if path.exists():
                path.unlink()
        old = sqlite3.connect(core.DB_FILE)
        old.executescript("""
        CREATE TABLE subscriptions (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL UNIQUE,
          enabled INTEGER NOT NULL DEFAULT 1, qualities_json TEXT, target_drive TEXT,
          last_run_at TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
        INSERT INTO subscriptions(title) VALUES ('逆徒');
        """)
        old.commit()
        old.close()
        db = core.db_connect()
        cols = {r["name"] for r in db.execute("PRAGMA table_info(subscriptions)")}
        self.assertTrue({"douban_id", "cover", "meta", "episode_total"}.issubset(cols))
        self.assertEqual(db.execute("SELECT title FROM subscriptions").fetchone()["title"], "逆徒")
        db.close()


if __name__ == "__main__":
    unittest.main()
