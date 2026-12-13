from __future__ import annotations

import gc
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import core
import library
from tests.test_library_baidu import FakeBaidu, entry


class DeleteJobFilesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self._saved = {k: getattr(core, k) for k in ("HOME_DIR", "DATA_DIR", "DB_FILE", "CONFIG_FILE", "AUTH_FILE")}
        core.HOME_DIR = Path(self.temp.name)
        core.DATA_DIR = core.HOME_DIR / "data"
        core.DATA_DIR.mkdir(parents=True, exist_ok=True)
        core.DB_FILE = core.DATA_DIR / "test.db"
        core.CONFIG_FILE = core.DATA_DIR / "config.json"
        core.AUTH_FILE = core.DATA_DIR / "auth.json"
        self.root = core.HOME_DIR / "downloads"
        core.CONFIG_FILE.write_text(json.dumps({"download_root": str(self.root)}), encoding="utf-8")
        core.AUTH_FILE.write_text("{}", encoding="utf-8")
        self.candidate = {"title": "测试剧", "raw_title": "测试剧", "quality": "1080p", "pan_type": "baidu",
                          "share_url": "https://pan.baidu.com/s/abc", "passcode": "", "source_label": "测试"}
        self.sub_id = core.add_subscription("测试剧", ["1080p"], "baidu")

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(core, k, v)
        gc.collect()
        self.temp.cleanup()

    def make_job(self, status="completed", local="", sub=True, drive="baidu", folder=""):
        job_id = core.create_transfer_job(self.candidate, "测试剧", "download", drive, False, str(self.root),
                                          subscription_id=self.sub_id if sub else None)
        core.update_transfer_job(job_id, status=status, local_path=local, remote_folder=folder)
        return job_id

    def make_local(self):
        folder = self.root / "测试剧 1080p"
        folder.mkdir(parents=True)
        (folder / "测试剧.E01.mkv").write_bytes(b"x" * 10)
        (folder / "测试剧.E02.mkv").write_bytes(b"x" * 10)
        return folder

    def test_local_delete_removes_folder_rows_and_job(self):
        folder = self.make_local()
        db = core.db_connect()
        db.executemany("""INSERT INTO subscription_files(subscription_id,location,drive,path,name,season,episode)
          VALUES (?,'local','nas',?,?,1,?)""", [(self.sub_id, "a", "测试剧.E01.mkv", 1),
                                               (self.sub_id, "b", "测试剧.E02.mkv", 2)])
        db.execute("INSERT INTO subscription_files(subscription_id,location,drive,path,name,season,episode) VALUES (?,'cloud','baidu','c','x',1,1)",
                   (self.sub_id,))
        db.commit()
        job_id = self.make_job(local=str(folder))
        result = library.delete_job_files(job_id, "local")
        self.assertEqual(result["local"], 2)
        self.assertFalse(folder.exists())
        self.assertIsNone(core.get_transfer_job(job_id))
        rows = db.execute("SELECT location FROM subscription_files WHERE subscription_id=?", (self.sub_id,)).fetchall()
        self.assertEqual([r["location"] for r in rows], ["cloud"])

    def test_fetch_job_never_deletes_cloud_files(self):
        job_id = core.create_transfer_job({"pan_type": "quark", "share_url": "/快影自动追剧/测试剧/01.mp4"},
                                          "测试剧", "fetch", "quark", False, str(self.root),
                                          subscription_id=self.sub_id)
        core.update_transfer_job(job_id, status="completed")
        with mock.patch.object(library, "_delete_job_cloud") as cloud:
            result = library.delete_job_files(job_id, "cloud")
        cloud.assert_not_called()
        self.assertEqual(result["cloud"], 0)
        self.assertTrue(any("没有删除" in note for note in result["notes"]))

    def test_folder_outside_download_root_is_kept(self):
        other = Path(self.temp.name) / "其它目录" / "测试剧 1080p"
        other.mkdir(parents=True)
        (other / "测试剧.E01.mkv").write_bytes(b"x")
        job_id = self.make_job(local=str(other), sub=False)
        result = library.delete_job_files(job_id, "all")
        self.assertEqual(result["local"], 0)
        self.assertTrue((other / "测试剧.E01.mkv").exists())
        self.assertTrue(any("安全" in x for x in result["notes"]))

    def test_running_job_cannot_be_deleted(self):
        job_id = self.make_job(status="downloading")
        with self.assertRaises(ValueError):
            library.delete_job_files(job_id, "all")
        self.assertIsNotNone(core.get_transfer_job(job_id))

    def test_baidu_cloud_delete_removes_show_folders_but_never_root(self):
        core.AUTH_FILE.write_text(json.dumps({"baidu": {"cookie": "BDUSS=abc"}}), encoding="utf-8")
        show = "/快影自动追剧/测试剧 1080p"
        fake = FakeBaidu({"/快影自动追剧": [entry("测试剧 1080p", isdir=1)],
                          show: [entry("测试剧.E01.mkv", 3000), entry("说明.txt", 1)]})
        job_id = self.make_job(drive="baidu", folder="/")
        with mock.patch.object(library, "_baidu_client", return_value=fake):
            result = library.delete_job_files(job_id, "cloud")
        self.assertEqual(result["cloud"], 2)
        self.assertEqual(fake.deleted, [show])
        self.assertEqual(result["notes"], [])

    def test_baidu_delete_skips_when_folder_is_already_gone(self):
        core.AUTH_FILE.write_text(json.dumps({"baidu": {"cookie": "BDUSS=abc"}}), encoding="utf-8")
        fake = FakeBaidu({})
        job_id = self.make_job(drive="baidu", sub=False, folder="/快影自动追剧/测试剧 1080p")
        with mock.patch.object(library, "_baidu_client", return_value=fake):
            result = library.delete_job_files(job_id, "all")
        self.assertEqual((result["cloud"], result["local"]), (0, 0))
        self.assertEqual(fake.deleted, [])
        self.assertEqual(len(result["notes"]), 2)
        self.assertIsNone(core.get_transfer_job(job_id))

    def test_cloud_without_authorization_only_reports(self):
        job_id = self.make_job(drive="quark", folder="/快影自动追剧/测试剧 1080p", sub=False)
        result = library.delete_job_files(job_id, "cloud")
        self.assertEqual(result["cloud"], 0)
        self.assertTrue(any("授权" in x for x in result["notes"]))


if __name__ == "__main__":
    unittest.main()
