"""Regression tests for 1.0.33 fixes from the 1.0.32 VM report."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import core
import localfiles
import maintenance
from drives.quark_cli import QuarkClient


class V1033Base(unittest.TestCase):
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
        core.db_connect().close()

    def tearDown(self):
        for key, value in self.saved.items():
            setattr(core, key, value)
        self.temp.cleanup()


class RemoveSubscriptionCleanupTests(V1033Base):
    def test_remove_subscription_cleans_owned_partials_without_local_path(self):
        download_root = str(self.root / "downloads")
        sub = core.add_subscription("QA删除剧", ["1080p"], "quark")
        job = core.create_transfer_job(
            {"pan_type": "quark", "share_url": "https://pan.quark.cn/s/qa133",
             "raw_title": "QA删除剧 1080p", "quality": "1080p"},
            "QA删除剧", "download", "quark", False, download_root, subscription_id=sub)
        # 模拟排队/刚取消的任务：local_path 还没有写，只有 owner 标记。
        folder = Path(download_root) / "QA删除剧"
        folder.mkdir(parents=True)
        localfiles.mark(folder, core.get_transfer_job(job), "download")
        (folder / "EP01.mkv.part").write_bytes(b"x" * 4096)
        (folder / "EP01.mkv").write_bytes(b"done")
        sibling = Path(download_root) / "QA兄弟"
        sibling.mkdir(parents=True)
        (sibling / "keep.part").write_bytes(b"x")

        core.remove_subscription(sub)

        self.assertFalse((folder / "EP01.mkv.part").exists())
        self.assertTrue((folder / "EP01.mkv").exists())
        self.assertTrue((sibling / "keep.part").exists())
        self.assertFalse(core.list_subscriptions())


class QuarkPathTests(unittest.TestCase):
    def test_resolve_path_accepts_dir_boolean(self):
        client = QuarkClient(cookie="__pus=test")
        rows = {
            "0": [{"file_name": "快影自动追剧", "dir": True, "fid": "dir-1"}],
            "dir-1": [{"file_name": "qa133-dir", "dir": True, "fid": "dir-2"}],
        }

        def fake_list(folder_id, page=1, size=100):
            return {"status": 200, "data": {"list": rows.get(folder_id, [])}}

        with mock.patch.object(client, "list_files", side_effect=fake_list):
            self.assertEqual(client._resolve_path("/快影自动追剧/qa133-dir"), "dir-2")


class MaintenancePathTests(unittest.TestCase):
    def test_scan_accepts_string_path(self):
        import os
        import time
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
            root = Path(temp)
            part = root / "EP01.mkv.part"
            part.write_bytes(b"x")
            old = time.time() - 7200
            os.utime(part, (old, old))
            result = maintenance.scan(str(root), 1)
            self.assertEqual(result["partial_count"], 1)


if __name__ == "__main__":
    unittest.main()
