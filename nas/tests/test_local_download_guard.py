from __future__ import annotations

import gc
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import core


def _candidate(sig: str, end: int, quality: str = "2160p") -> dict:
    return {"signature": sig, "pan_type": "quark", "share_url": f"https://pan.quark.cn/s/{sig}",
            "passcode": "", "raw_title": f"测试剧 {quality} 更新至{end}集", "quality": quality,
            "coverage": [{"season": 1, "start": 1, "end": end}]}


class LocalDownloadGuardTests(unittest.TestCase):
    """本地模式是异步下载：一轮只许提交一条，否则 5 轮复检会把同一部剧下 5 遍。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self._saved = {k: getattr(core, k) for k in ("HOME_DIR", "DATA_DIR", "DB_FILE", "CONFIG_FILE", "AUTH_FILE")}
        core.HOME_DIR = Path(self.temp.name)
        core.DATA_DIR = core.HOME_DIR / "data"
        core.DB_FILE = core.DATA_DIR / "test.db"
        core.CONFIG_FILE = core.DATA_DIR / "config.json"
        core.AUTH_FILE = core.DATA_DIR / "auth.json"
        self.sub_id = core.add_subscription("测试剧", ["2160p"], "quark")
        self.row = core.db_connect().execute(
            "SELECT * FROM subscriptions WHERE id=?", (self.sub_id,)).fetchone()
        self.cfg = core.load_config()
        self.cfg["verify_links"] = False
        self.cfg["subscription_save_mode"] = "local"
        self.cfg["download_root"] = str(core.HOME_DIR / "downloads")

    def tearDown(self):
        core.remove_subscription(self.sub_id)
        for k, v in self._saved.items():
            setattr(core, k, v)
        gc.collect()
        self.temp.cleanup()

    def _fake_start(self, started: list):
        def start(item, title, action, drive, cleanup, root, subscription_id=None):
            job_id = core.create_transfer_job(item, title, action, drive, cleanup, root,
                                              subscription_id=subscription_id)
            # 模拟线程已经开跑：库里是 downloading，但还没有任何 subscription_files
            core.update_transfer_job(job_id, status="downloading", progress=3)
            started.append(job_id)
            return {"id": job_id}
        return start

    def test_first_run_queues_only_one_download(self):
        candidates = [_candidate("quark:a", 5), _candidate("quark:b", 5), _candidate("quark:c", 5)]
        started: list[int] = []
        with mock.patch.object(core, "aggregate_search", return_value=candidates), \
             mock.patch("jobs.start_job", side_effect=self._fake_start(started)):
            result = core.run_subscription(self.row, self.cfg)
        self.assertEqual(result["saved"], 1)
        self.assertEqual(len(started), 1)

    def test_pending_download_still_searches_and_reports_found_episodes(self):
        pending = core.create_transfer_job(_candidate("quark:old", 5), "测试剧", "download",
                                           "quark", False, str(core.HOME_DIR / "downloads"), subscription_id=self.sub_id)
        core.update_transfer_job(pending, status="downloading", progress=40)
        started: list[int] = []
        with mock.patch.object(core, "aggregate_search",
                               return_value=[_candidate("quark:new", 5)]) as search, \
             mock.patch("jobs.start_job", side_effect=self._fake_start(started)) as start:
            result = core.run_subscription(self.row, self.cfg)
        self.assertEqual(result["saved"], 0)
        start.assert_not_called()
        search.assert_called_once()  # 有下载任务也要巡检，确认有没有新集
        messages = [a["message"] for a in core.recent_activity(10)]
        self.assertTrue(any("找到 1 条可用片源" in m and "第 5 集" in m
                            and "已有 1 个下载任务" in m for m in messages), messages)

    def test_pending_download_queues_new_episode_range(self):
        pending = core.create_transfer_job(_candidate("quark:old", 5), "测试剧", "download",
                                           "quark", False, str(core.HOME_DIR / "downloads"), subscription_id=self.sub_id)
        core.update_transfer_job(pending, status="downloading", progress=40)
        started: list[int] = []
        with mock.patch.object(core, "aggregate_search",
                               return_value=[_candidate("quark:new", 9)]), \
             mock.patch("jobs.start_job", side_effect=self._fake_start(started)):
            result = core.run_subscription(self.row, self.cfg)
        self.assertEqual(result["saved"], 1)
        self.assertEqual(len(started), 1)
        messages = [a["message"] for a in core.recent_activity(10)]
        self.assertTrue(any("当前有 2 个下载任务" in m and "第 9 集" in m for m in messages), messages)

    def test_coverage_survives_rounds_in_transfer_mode(self):
        """转存模式回归：同一轮里先提交 1–5 集，再遇到 1–5 集不该重复提交。"""
        self.cfg["subscription_save_mode"] = "cloud"
        candidates = [_candidate("quark:a", 5), _candidate("quark:b", 5)]
        saved: list[str] = []

        def fake_save(drive, item, title, cfg):
            saved.append(item["signature"])
            return {"drive": drive, "share_url": "", "passcode": "", "folder": "/快影自动追剧"}

        with mock.patch.object(core, "aggregate_search", return_value=candidates), \
             mock.patch.object(core, "save_to_drive", side_effect=fake_save), \
             mock.patch("library.sync", return_value={"cloud": 0, "unit": "集", "unrecognized": 0}):
            core.run_subscription(self.row, self.cfg)
        self.assertEqual(len(saved), 1)  # 同范围的两条片源只转一条


if __name__ == "__main__":
    unittest.main()
