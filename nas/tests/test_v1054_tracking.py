"""1.0.54 专项回归：多目录追踪 + 杂包过滤（云初令实测暴露）。

1. 已知总集数时，无集号且文件数凑不够集数的开放式杂包（如「4K 长期每日更新」3 个文件）不再被转存；
   真正够集数的未标集号整包仍可用。
2. 同一部剧的两次转存落到不同目录时，各自保留任务记录（不覆盖旧 remote_folder），已入库集数不再被清零。
"""
from __future__ import annotations

import gc
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

import core


class _Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.temp.name)
        self.old = {k: getattr(core, k) for k in ("HOME_DIR", "DATA_DIR", "DB_FILE", "CONFIG_FILE", "AUTH_FILE")}
        core.HOME_DIR = self.root
        core.DATA_DIR = self.root / "data"
        core.DB_FILE = core.DATA_DIR / "test.db"
        core.CONFIG_FILE = self.root / "config.json"
        core.AUTH_FILE = core.DATA_DIR / "auth" / "cookies.json"
        core.save_config(dict(core.DEFAULT_CONFIG, verify_links=False, kuaisou_enabled=False,
                              qualities=["1080p"], subscription_save_mode="cloud"))
        core.db_connect().close()

    def tearDown(self):
        gc.collect()
        for obj in gc.get_objects():
            if isinstance(obj, sqlite3.Connection):
                try:
                    obj.close()
                except Exception:
                    pass
        for k, v in self.old.items():
            setattr(core, k, v)
        self.temp.cleanup()


class JunkPackGuardTests(_Base):
    def test_unlabeled_promo_pack_with_too_few_files_is_skipped(self):
        sub_id = core.add_subscription("云初令", ["1080p"], "quark", episode_total=24, media_type="tv")
        junk = {"signature": "quark:ycl4k", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/ycl4k",
                "raw_title": "云初令.长期每日更新.4K", "quality": "2160p", "coverage": [],
                "file_count": 3, "probed": True}
        with closing(core.db_connect()) as db:
            row = db.execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
        with mock.patch.object(core, "aggregate_search", return_value=([dict(junk)], {})), \
             mock.patch.object(core, "save_to_drive") as save, \
             mock.patch.object(core, "reconcile_local", create=True):
            res = core.run_subscription(row, core.load_config())
        self.assertEqual(res["saved"], 0)
        save.assert_not_called()

    def test_unlabeled_pack_with_enough_files_is_still_allowed(self):
        sub_id = core.add_subscription("全集剧", ["1080p"], "quark", episode_total=12, media_type="tv")
        pack = {"signature": "quark:full", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/full",
                "raw_title": "全集剧 全集 1080p", "quality": "1080p", "coverage": [],
                "file_count": 12, "probed": True}
        with closing(core.db_connect()) as db:
            row = db.execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
        called = []

        def fake_save(drive, item, title, cfg):
            called.append(item["signature"])
            with closing(core.db_connect()) as db:
                for ep in range(1, 13):
                    db.execute("""INSERT OR IGNORE INTO subscription_files(subscription_id,location,drive,path,name,episode)
                                  VALUES (?,'cloud','quark',?,?,?)""",
                               (sub_id, f"/s/E{ep}.mp4", f"E{ep}.mp4", ep))
            return {"drive": drive, "folder": "/快影自动追剧/全集剧"}

        import library
        with mock.patch.object(core, "aggregate_search", return_value=([dict(pack)], {})), \
             mock.patch.object(core, "save_to_drive", side_effect=fake_save), \
             mock.patch.object(library, "sync", return_value={"cloud": 12, "unit": "集"}):
            res = core.run_subscription(row, core.load_config())
        self.assertEqual(called, ["quark:full"])
        self.assertGreaterEqual(res["saved"], 1)


class MultiFolderTrackingTests(_Base):
    def test_two_transfers_to_different_folders_keep_two_job_records(self):
        sub_id = core.add_subscription("多目录剧", ["1080p"], "quark", episode_total=12, media_type="tv")
        cands = [
            {"signature": "quark:part1", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/p1",
             "raw_title": "多目录剧 1080p 1-6集", "quality": "1080p",
             "coverage": [{"season": 1, "start": 1, "end": 6}], "file_count": 6, "probed": True},
            {"signature": "quark:part2", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/p2",
             "raw_title": "多目录剧 2160p 7-12集", "quality": "2160p",
             "coverage": [{"season": 1, "start": 7, "end": 12}], "file_count": 6, "probed": True},
        ]
        with closing(core.db_connect()) as db:
            row = db.execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()

        def fake_save(drive, item, title, cfg):
            folder = "/快影自动追剧/多目录剧" if item["signature"].endswith("part1") else "/快影自动追剧/多目录剧 2160p"
            with closing(core.db_connect()) as db:
                for part in item["coverage"]:
                    for ep in range(part["start"], part["end"] + 1):
                        db.execute("""INSERT OR IGNORE INTO subscription_files(subscription_id,location,drive,path,name,episode)
                                      VALUES (?,'cloud','quark',?,?,?)""",
                                   (sub_id, f"/s/E{ep}.mp4", f"E{ep}.mp4", ep))
            return {"drive": drive, "folder": folder, "real_coverage": item["coverage"]}

        import library
        with mock.patch.object(core, "aggregate_search", return_value=([dict(c) for c in cands], {})), \
             mock.patch.object(core, "save_to_drive", side_effect=fake_save), \
             mock.patch.object(library, "sync", return_value={"cloud": 6, "unit": "集"}):
            res = core.run_subscription(row, core.load_config())
        self.assertEqual(res["saved"], 2)
        with closing(core.db_connect()) as db:
            folders = [r["remote_folder"] for r in db.execute(
                "SELECT remote_folder FROM transfer_jobs WHERE subscription_id=? AND action='transfer' ORDER BY id",
                (sub_id,))]
        self.assertEqual(folders, ["/快影自动追剧/多目录剧", "/快影自动追剧/多目录剧 2160p"])


class SingleFileWorkTests(_Base):
    """1.0.55：纯片名添加的电影（豆瓣没带 media_type、也没总集数）不能每轮换分享再转一份。"""

    def _add_plain_movie(self, title="龙餐馆"):
        return core.add_subscription(title, ["1080p"], "quark")   # 无 media_type、无 episode_total

    def test_plain_movie_with_one_file_stops_repeating(self):
        sub_id = self._add_plain_movie()
        with closing(core.db_connect()) as db:
            db.execute("""INSERT INTO subscription_files(subscription_id,location,drive,path,name,season,episode,size_bytes)
                          VALUES (?,'cloud','quark','/快影自动追剧/龙餐馆/龙餐馆.mp4','龙餐馆.mp4',1,0,123)""", (sub_id,))
            db.commit()
            row = db.execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
        with mock.patch.object(core, "aggregate_search") as search, \
             mock.patch.object(core, "save_to_drive") as save:
            res = core.run_subscription(row, core.load_config())
        search.assert_not_called()
        save.assert_not_called()
        self.assertEqual(res["saved"], 0)
        with closing(core.db_connect()) as db:
            after = db.execute("SELECT completed_at,media_type FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
        self.assertTrue(after["completed_at"])
        self.assertEqual(after["media_type"], "movie")

    def test_plain_movie_second_round_does_not_transfer_another_share(self):
        """第一轮转了一条，第二轮即使搜到别的分享也不能再转。"""
        sub_id = self._add_plain_movie()
        cand = {"signature": "quark:lr1", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/lr1",
                "raw_title": "龙餐馆 1080p", "quality": "1080p", "coverage": [], "file_count": 1, "probed": True}
        other = dict(cand, signature="quark:lr2", share_url="https://pan.quark.cn/s/lr2",
                     raw_title="欢迎来龙餐馆 1080p")
        saved = []

        def fake_save(drive, item, title, cfg):
            saved.append(item["signature"])
            with closing(core.db_connect()) as db:
                db.execute("""INSERT OR IGNORE INTO subscription_files(subscription_id,location,drive,path,name,season,episode,size_bytes)
                              VALUES (?,'cloud','quark',?,'龙餐馆.mp4',1,0,123)""",
                           (sub_id, f"/快影自动追剧/龙餐馆/{item['signature']}.mp4"))
            return {"drive": drive, "folder": "/快影自动追剧/龙餐馆"}

        import library
        with closing(core.db_connect()) as db:
            row = db.execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
        with mock.patch.object(core, "aggregate_search", return_value=([dict(cand)], {})), \
             mock.patch.object(core, "save_to_drive", side_effect=fake_save), \
             mock.patch.object(library, "sync", return_value={"cloud": 1, "unit": "部"}):
            core.run_subscription(row, core.load_config())
        self.assertEqual(saved, ["quark:lr1"])
        with closing(core.db_connect()) as db:
            row2 = db.execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
        with mock.patch.object(core, "aggregate_search", return_value=([dict(other)], {})), \
             mock.patch.object(core, "save_to_drive", side_effect=fake_save), \
             mock.patch.object(library, "sync", return_value={"cloud": 1, "unit": "部"}):
            res2 = core.run_subscription(row2, core.load_config())
        self.assertEqual(res2["saved"], 0)
        self.assertEqual(saved, ["quark:lr1"], "第二轮不能再转别的分享")


if __name__ == "__main__":
    unittest.main()
