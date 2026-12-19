from __future__ import annotations

import threading
import time
import unittest

import core
import downloads
import jobs
from drives.quark_cli import QuarkClient


class SegmentTests(unittest.TestCase):
    """每文件 4–6 段，完全按用户设置，默认 4 段，不按大小自动加段。"""

    def setUp(self):
        import tempfile
        from pathlib import Path
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self._saved = {k: getattr(core, k) for k in ("HOME_DIR", "DATA_DIR", "DB_FILE", "CONFIG_FILE", "AUTH_FILE")}
        core.HOME_DIR = Path(self.temp.name)
        core.DATA_DIR = core.HOME_DIR / "data"
        core.DB_FILE = core.DATA_DIR / "test.db"
        core.CONFIG_FILE = core.HOME_DIR / "config.json"
        core.AUTH_FILE = core.DATA_DIR / "auth.json"

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(core, k, v)
        self.temp.cleanup()

    def test_large_file_keeps_user_setting(self):
        self.assertEqual(QuarkClient.segments_for(3 << 30, 4), 4)
        self.assertEqual(QuarkClient.segments_for(3 << 30, 6), 6)

    def test_normal_file_uses_four_segments(self):
        self.assertEqual(QuarkClient.segments_for(500 << 20, 4), 4)

    def test_user_hint_stays_inside_range(self):
        self.assertEqual(QuarkClient.segments_for(500 << 20, 5), 5)
        self.assertEqual(QuarkClient.segments_for(500 << 20, 99), 6)
        self.assertEqual(downloads._download_threads(), 4)
        core.save_config({"download_threads": 1})
        self.assertEqual(downloads._download_threads(), 4)
        core.save_config({"download_threads": 6})
        self.assertEqual(downloads._download_threads(), 6)

    def test_tiny_file_keeps_single_connection(self):
        self.assertEqual(QuarkClient.segments_for(4 << 20, 4), 1)


def _candidate(title: str = "排队测试") -> dict:
    return {"raw_title": title, "pan_type": "quark", "share_url": "https://pan.quark.cn/s/queue",
            "passcode": "", "quality": "file"}


class DownloadQueueTests(unittest.TestCase):
    """全局同时只下一个文件，按顺序排队。"""

    def setUp(self):
        import gc
        import tempfile
        from pathlib import Path
        self._gc = gc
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
        self._gc.collect()
        self.temp.cleanup()

    def test_global_slot_never_overlaps(self):
        events: list[tuple] = []

        def worker(name: str) -> None:
            with downloads.DOWNLOAD_LOCK:
                events.append(("start", name))
                time.sleep(0.2)
                events.append(("end", name))

        threads = [threading.Thread(target=worker, args=(n,)) for n in ("a", "b", "c")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        self.assertEqual(len(events), 6)
        for index in range(0, 6, 2):
            self.assertEqual(events[index][0], "start")
            self.assertEqual(events[index + 1][0], "end")
            self.assertEqual(events[index][1], events[index + 1][1])

    def test_waiting_job_shows_queued_then_downloads(self):
        job_id = core.create_transfer_job(_candidate(), "排队测试", "fetch", "quark", False, str(core.HOME_DIR / "downloads"))
        held = downloads.DOWNLOAD_LOCK.acquire(blocking=False)
        self.assertTrue(held)
        result: dict = {}
        def wait():
            result["ok"] = jobs._wait_download_slot(job_id)
            if result["ok"]:
                downloads.DOWNLOAD_LOCK.release()
        thread = threading.Thread(target=wait)
        try:
            thread.start()
            time.sleep(0.4)
            job = core.get_transfer_job(job_id)
            self.assertEqual(job["status"], "queued")
            self.assertIn("排队", job["message"])
        finally:
            downloads.DOWNLOAD_LOCK.release()
        thread.join(5)
        self.assertTrue(result.get("ok"))


if __name__ == "__main__":
    unittest.main()
