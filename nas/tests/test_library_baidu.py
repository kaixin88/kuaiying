from __future__ import annotations

import gc
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import core
import library


class FakeBaidu:
    """用内存目录树模拟百度网盘的列目录和删除。"""

    def __init__(self, tree: dict):
        self.tree = {k: list(v) for k, v in tree.items()}
        self.deleted = []

    def list_own(self, path, with_dlink=False):
        return [dict(x, path=path.rstrip("/") + "/" + x["server_filename"])
                for x in self.tree.get(path.rstrip("/"), [])]

    def token(self):
        return "token"

    def req(self, api, params=None, data=None):
        if api == "/api/filemanager" and (params or {}).get("opera") == "delete":
            for path in json.loads(data["filelist"]):
                self.deleted.append(path)
                self.tree.pop(path.rstrip("/"), None)
        return {"errno": 0}


def entry(name, size=0, isdir=0):
    return {"server_filename": name, "size": size, "isdir": isdir}


class BaiduLibraryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self._saved = {k: getattr(core, k) for k in ("HOME_DIR", "DATA_DIR", "DB_FILE", "CONFIG_FILE", "AUTH_FILE")}
        core.HOME_DIR = Path(self.temp.name)
        core.DATA_DIR = core.HOME_DIR / "data"
        core.DATA_DIR.mkdir(parents=True, exist_ok=True)
        core.DB_FILE = core.DATA_DIR / "test.db"
        core.CONFIG_FILE = core.DATA_DIR / "config.json"
        core.AUTH_FILE = core.DATA_DIR / "auth.json"
        core.AUTH_FILE.write_text(json.dumps({"baidu": {"cookie": "BDUSS=abc"}}), encoding="utf-8")
        self.cfg = core.load_config()
        self.cfg["save_root"] = "/快影自动追剧"
        self.root = "/快影自动追剧/测试剧 1080p"

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(core, k, v)
        gc.collect()
        self.temp.cleanup()

    def test_baidu_progress_counts_episodes_and_cleans_duplicates(self):
        sub_id = core.add_subscription("测试剧", ["1080p"], "baidu")
        fake = FakeBaidu({
            "/快影自动追剧": [entry("测试剧 1080p", isdir=1)],
            self.root: [entry("测试剧.E01.mkv", 3000), entry("测试剧.E01.mp4", 1000),
                        entry("测试剧.E02.mkv", 5000), entry("说明.txt", 10),
                        entry("花絮", isdir=1)],
            self.root + "/花絮": [entry("测试剧.E03.mkv", 700)],
        })
        with mock.patch.object(library, "_baidu_client", return_value=fake):
            result = library.sync(sub_id, self.cfg, prune=True)
        self.assertEqual(result["cloud"], 3)
        self.assertEqual(result["duplicates"], 1)
        self.assertEqual(result["removed"]["removed"], 1)  # 只清重复集，保留说明与媒体附件。
        self.assertNotIn(self.root + "/说明.txt", fake.deleted)
        self.assertEqual(result["removed"]["empty_folders"], 0)
        self.assertIn(self.root + "/测试剧.E01.mp4", fake.deleted)
        self.assertNotIn(self.root + "/测试剧.E01.mkv", fake.deleted)
        rows = core.db_connect().execute(
            "SELECT location,drive,episode FROM subscription_files WHERE subscription_id=?",
            (sub_id,)).fetchall()
        self.assertEqual(sorted((r["location"], r["drive"], r["episode"]) for r in rows),
                         [("cloud", "baidu", 1), ("cloud", "baidu", 2), ("cloud", "baidu", 3)])
        card = core.list_subscriptions()[0]
        self.assertEqual(card["episode_owned"], 3)
        self.assertEqual(card["cloud_count"], 3)

    def test_baidu_never_deletes_outside_save_root(self):
        fake = FakeBaidu({})
        self.assertEqual(library._baidu_delete(fake, ["/其他目录/文件.mkv", "/快影自动追剧"], "/快影自动追剧"), 0)
        self.assertEqual(fake.deleted, [])

    def test_guangya_does_not_report_cloud_files(self):
        sub_id = core.add_subscription("测试剧", ["1080p"], "guangya")
        result = library.sync(sub_id, self.cfg)
        self.assertFalse(result["cloud_ok"])
        self.assertEqual(result["cloud"], 0)


if __name__ == "__main__":
    unittest.main()
