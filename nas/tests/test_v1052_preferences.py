"""1.0.52 专项回归：清晰度只是偏好、体积偏好扩大、偏大片源不再无限重试。

规则（用户 2026-12-15 明确）：
- 勾选清晰度只是偏好：勾选的优先，实在没有其他清晰度也能选（4K/Remux 不再被过滤/判死）。
- 体积偏好：电影 2GB 内算正常（原 4GB），剧集按单集 1.5GB；偏大也能用，只是排在后面。
- 只有偏大片源时直接下载，不再「偏大 → 删除 → 重搜」反复循环。
"""
from __future__ import annotations

import gc
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import core


class QualityPreferenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.temp.name)
        self.old = {k: getattr(core, k) for k in ("HOME_DIR", "DATA_DIR", "DB_FILE", "CONFIG_FILE", "AUTH_FILE")}
        core.HOME_DIR = self.root
        core.DATA_DIR = self.root / "data"
        core.DB_FILE = core.DATA_DIR / "test.db"
        core.CONFIG_FILE = self.root / "config.json"
        core.AUTH_FILE = core.DATA_DIR / "auth" / "cookies.json"
        core.save_config(dict(core.DEFAULT_CONFIG, verify_links=False, kuaisou_enabled=False, qualities=["1080p"]))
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

    def test_4k_only_share_is_no_longer_rejected_as_no_valid_episodes(self):
        """只有 4K 视频的分享：照常返回文件与真实覆盖，不再判 no_valid_episodes。"""
        spec = {"qualities": ["1080p"], "is_movie": False, "owned": [], "sub_season": 1}
        entries = [{"relative": f"S01E{n:02d}.2160p.mkv", "size": 2_000_000_000} for n in (1, 2, 3)]
        needed, meta = core.filter_share_entries(entries, spec)
        self.assertFalse(meta["no_valid_episodes"])
        self.assertEqual(len(needed), 3)
        self.assertEqual(meta["real_coverage"], [{"season": 1, "start": 1, "end": 3}])

    def test_mixed_share_keeps_one_file_per_episode_preferring_checked_quality(self):
        """同一分享里同一集有 1080p 与 4K 两套时，只留勾选偏好的 1080p，不重复转存两套。"""
        spec = {"qualities": ["1080p"], "is_movie": False, "owned": [[1, 1, ""], [1, 2, ""]], "sub_season": 1}
        entries = [
            {"relative": "1080P/S01E03.mp4", "size": 500_000_000},
            {"relative": "4K臻彩/S01E03.2160p.mkv", "size": 2_000_000_000},
        ]
        needed, meta = core.filter_share_entries(entries, spec)
        self.assertEqual([x["relative"] for x in needed], ["1080P/S01E03.mp4"])

    def test_only_other_quality_available_uses_closest_not_endless_wait(self):
        spec = {"qualities": ["1080p"], "is_movie": False, "owned": [[1, 1, ""]], "sub_season": 1}
        entries = [{"relative": "4K臻彩/S01E02.2160p.mkv", "size": 2_000_000_000}]
        needed, meta = core.filter_share_entries(entries, spec)
        self.assertEqual([x["relative"] for x in needed], ["4K臻彩/S01E02.2160p.mkv"])


class SizePreferenceTests(unittest.TestCase):
    def test_movie_normal_threshold_is_2gb(self):
        self.assertEqual(core.candidate_size_tier({"size_bytes": int(1.99 * 1024 ** 3)}, True), 0)
        self.assertEqual(core.candidate_size_tier({"size_bytes": 2 * 1024 ** 3}, True), 0)
        self.assertEqual(core.candidate_size_tier({"size_bytes": 2 * 1024 ** 3 + 1}, True), 1)
        # 1.8G 这种「刚好超 1.5G」的电影现在算正常体积
        self.assertEqual(core.candidate_size_tier({"size_bytes": int(1.8 * 1024 ** 3)}, True), 0)

    def test_tv_per_episode_threshold_is_2gb(self):
        item = {"size_bytes": int(1.8 * 1024 ** 3) * 11, "coverage": [{"season": 1, "start": 5, "end": 15}],
                "file_count": 11}
        self.assertEqual(core.candidate_size_tier(item, False), 0)   # 云初令 1.80GB/集 现在算正常
        item["size_bytes"] = int(2.1 * 1024 ** 3) * 11
        self.assertEqual(core.candidate_size_tier(item, False), 1)


class OversizeSoftGateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.temp.name)
        self.old = {k: getattr(core, k) for k in ("HOME_DIR", "DATA_DIR", "DB_FILE", "CONFIG_FILE", "AUTH_FILE")}
        core.HOME_DIR = self.root
        core.DATA_DIR = self.root / "data"
        core.DB_FILE = core.DATA_DIR / "test.db"
        core.CONFIG_FILE = self.root / "config.json"
        core.AUTH_FILE = core.DATA_DIR / "auth" / "cookies.json"
        core.save_config(dict(core.DEFAULT_CONFIG, verify_links=False, kuaisou_enabled=False, qualities=["1080p"]))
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

    def _add(self, title, url, availability="active"):
        sub_id = core.add_subscription(title, ["1080p"], "quark")
        cand = {"signature": core.signature("quark", url), "pan_type": "quark", "share_url": url,
                "raw_title": title + " 1080p", "quality": "1080p", "coverage": [{"season": 1, "start": 1, "end": 1}]}
        with closing(core.db_connect()) as db:
            core.store_resources(db, sub_id, [cand], False)
            if availability != "active":
                db.execute("UPDATE resources SET availability=? WHERE subscription_id=?", (availability, sub_id))
                db.commit()
        return sub_id

    def test_oversize_mark_is_not_revived_by_search_metadata(self):
        """线上死循环复现：同一条偏大片源转存→删除→重搜→又被激活→再转存……
        根因是任务流程与巡检用不同入参算内容指纹；指纹对不上就被当成新内容。"""
        sub_id = core.add_subscription("云初令", ["1080p"], "quark")
        url = "https://pan.quark.cn/s/xyz"
        probed = {"signature": core.signature("quark", url), "pan_type": "quark", "share_url": url,
                  "raw_title": "云初令 2160p 更新至15集", "quality": "2160p",
                  "coverage": [{"season": 1, "start": 5, "end": 15}], "file_count": 11, "probed": True}
        with closing(core.db_connect()) as db:
            self.assertEqual(len(core.store_resources(db, sub_id, [dict(probed)], False)), 1)
            row = db.execute("SELECT id FROM resources WHERE subscription_id=?", (sub_id,)).fetchone()
            # 任务流程回写真实覆盖时用 file_count=0 算指纹
            job_version = core.content_version({"coverage": probed["coverage"], "file_count": 0})
            db.execute("UPDATE resources SET content_version=? WHERE id=?", (job_version, row["id"]))
            db.commit()
            core.mark_resource_oversize(sub_id, url)
            # 下一轮巡检带回同一条（带 file_count=11 的指纹）——不能再被当成新内容激活
            self.assertEqual(core.store_resources(db, sub_id, [dict(probed)], False), [])
            # 搜索结果只有标题元数据（未实探、覆盖范围不同）也不能解除 oversize
            unprobed = dict(probed, probed=False, coverage=[{"season": 1, "start": 1, "end": 15}], file_count=0)
            self.assertEqual(core.store_resources(db, sub_id, [unprobed], False), [])
            avail = db.execute("SELECT availability FROM resources WHERE subscription_id=?",
                               (sub_id,)).fetchone()["availability"]
        self.assertEqual(avail, "oversize")

    def test_alternative_and_budget_logic(self):
        url_a = "https://pan.quark.cn/s/aaa"
        sub_id = self._add("测试剧A", url_a)
        self.assertFalse(core.oversize_alternatives_left(sub_id, url_a))   # 只有自己 → 没有替代
        self.assertTrue(core.oversize_retry_budget_left(sub_id))           # 还没做过偏大回退

        url_b = "https://pan.quark.cn/s/bbb"
        with closing(core.db_connect()) as db:
            core.store_resources(db, sub_id, [{"signature": core.signature("quark", url_b), "pan_type": "quark",
                                               "share_url": url_b, "raw_title": "测试剧A 1080p", "quality": "1080p",
                                               "coverage": [{"season": 1, "start": 1, "end": 1}]}], False)
        self.assertTrue(core.oversize_alternatives_left(sub_id, url_a))    # 有别的候选 → 可以先找小的
        # 已经标记 2 条 oversize 后预算用完，之后强制接受偏大，避免反复重试
        core.mark_resource_oversize(sub_id, url_a)
        core.mark_resource_oversize(sub_id, url_b)
        self.assertFalse(core.oversize_retry_budget_left(sub_id))


if __name__ == "__main__":
    unittest.main()
