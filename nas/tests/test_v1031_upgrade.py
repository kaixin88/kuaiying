"""Regression tests for 1.0.31 fixes from the external VM test report."""
from __future__ import annotations

import json
import sqlite3
import threading
import unittest
from pathlib import Path
from unittest import mock

import core
import housekeeping
import jobs
import localfiles
import mcp_server
import web

from test_v1030_upgrade import V1030Base


class SearchFailureTests(V1030Base):
    def test_budget_exhausted_keeps_source_error_visible(self):
        cfg = dict(core.DEFAULT_CONFIG)
        cfg.update({
            "kuaisou_enabled": False,
            "internal_search_services": [{"url": "http://127.0.0.1:19001"}],
            "search_services": [],
            "request_timeout": 1,
            "qualities": ["1080p"],
        })
        with mock.patch.object(core, "search_one", side_effect=TimeoutError("timed out")), \
             mock.patch.object(core, "search_health_warning", return_value=""):
            rows, meta = core.aggregate_search("测试剧", cfg, True, include_fast=False)
        self.assertEqual(rows, [])
        self.assertIn("搜索源", meta["warning"])
        self.assertTrue(meta["errors"])

    def test_failed_empty_task_is_not_reused(self):
        web.clear_search_state()
        cfg = core.load_config()
        empty_meta = {"warning": "部分搜索源暂时不可用：测试", "errors": ["测试超时"]}
        with mock.patch.object(core, "aggregate_search", return_value=([], empty_meta)):
            first = web.full_search_task("失败剧", cfg)
            self.assertTrue(first["event"].wait(2))
            self.assertTrue(first["failed"])
            second = web.full_search_task("失败剧", cfg)
            self.assertTrue(second["event"].wait(2))
        self.assertIsNot(first, second)
        web.clear_search_state()


class CleanupTests(V1030Base):
    def test_reset_removes_owned_orphan_partials_without_deleting_media(self):
        root = core.download_root_path(core.load_config())
        orphan = root / "orphan-download"
        orphan.mkdir(parents=True)
        localfiles.mark(orphan, {"id": 99, "job_uuid": "orphan-uuid", "title": "孤儿下载"})
        (orphan / "video.mp4.part").write_bytes(b"x" * 32)
        (orphan / "video.mp4").write_bytes(b"keep")
        result = housekeeping.reset_records("清空", confirm=True)
        self.assertEqual(result["partials_removed"], 1)
        self.assertFalse((orphan / "video.mp4.part").exists())
        self.assertTrue((orphan / "video.mp4").exists())

    def test_fetch_job_cleanup_is_rejected_with_hint(self):
        cand = {"pan_type": "quark", "share_url": "https://pan.quark.cn/s/fetch",
                "raw_title": "fetch 剧 1080p", "quality": "1080p"}
        job_id = core.create_transfer_job(cand, "fetch 剧", "fetch", "quark", False,
                                          str(core.download_root_path()), None)
        target = Path(core.download_root_path()) / "fetch-job"
        target.mkdir(parents=True)
        localfiles.mark(target, core.get_transfer_job(job_id))
        core.update_transfer_job(job_id, status="completed", local_path=str(target))
        with self.assertRaises(ValueError) as ctx:
            jobs.retry_cleanup(job_id)
        self.assertIn("fetch", str(ctx.exception))


class UpgradeAndVersionTests(V1030Base):
    def test_v4_empty_job_uuid_is_backfilled_on_upgrade(self):
        cand = {"pan_type": "quark", "share_url": "https://pan.quark.cn/s/old",
                "raw_title": "老任务 1080p", "quality": "1080p"}
        job_id = core.create_transfer_job(cand, "老任务", "download", "quark", False, str(self.root))
        db = sqlite3.connect(core.DB_FILE)
        db.execute("UPDATE transfer_jobs SET job_uuid='' WHERE id=?", (job_id,))
        db.execute("PRAGMA user_version=4")
        db.commit()
        db.close()

        core.db_connect().close()
        db = sqlite3.connect(core.DB_FILE)
        row = db.execute("SELECT job_uuid FROM transfer_jobs WHERE id=?", (job_id,)).fetchone()
        version = db.execute("PRAGMA user_version").fetchone()[0]
        db.close()
        self.assertEqual(version, core._SCHEMA_VERSION)
        self.assertTrue(row[0])

    def test_mcp_reports_current_version(self):
        manifest = (Path(__file__).resolve().parents[2] / "fnos" / "package" / "manifest").read_text(encoding="utf-8")
        version = next(line.split("=", 1)[1].strip() for line in manifest.splitlines()
                       if line.startswith("version ="))
        self.assertEqual(mcp_server.VERSION, version)
        result = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        self.assertEqual(result["result"]["serverInfo"]["version"], version)


if __name__ == "__main__":
    unittest.main()
