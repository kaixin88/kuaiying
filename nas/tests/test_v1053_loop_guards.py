"""1.0.53 专项回归：更新逻辑里的「反复重转 / 永久卡死」类循环守卫。

1. 未实探的搜索元数据与库里实探结果不一致，不得清空 transferred_at（否则同一分享被反复转存）。
2. 实探到内容真的变了（原地加新集）才清 transferred_at 触发追更。
3. 云端转存失败的任务不把该片源永久挡死：限频重试（60 分钟内最多 2 次失败），有成功/进行中任务时不重试。
"""
from __future__ import annotations

import gc
import json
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


class FingerprintGuardTests(_Base):
    def _store(self, sub_id, item):
        with closing(core.db_connect()) as db:
            kept = core.store_resources(db, sub_id, [dict(item)], False)
            row = db.execute("SELECT transferred_at,availability FROM resources WHERE subscription_id=? AND signature=?",
                             (sub_id, item["signature"])).fetchone()
        return kept, dict(row)

    def _cand(self, coverage, probed=True, file_count=11, quality="2160p", title="云初令 2160p 更新至15集"):
        return {"signature": "quark:cloud", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/cloud",
                "raw_title": title, "quality": quality, "coverage": coverage,
                "file_count": file_count, "probed": probed}

    def test_unprobed_metadata_change_keeps_transferred_at(self):
        sub_id = core.add_subscription("云初令", ["1080p"], "quark")
        probed = self._cand([{"season": 1, "start": 5, "end": 15}])
        self._store(sub_id, probed)
        with closing(core.db_connect()) as db:
            db.execute("UPDATE resources SET transferred_at=CURRENT_TIMESTAMP WHERE subscription_id=?", (sub_id,))
            db.commit()
        # 下一轮搜索只带回标题元数据（未实探），覆盖范围/文件数都跟库里实探结果不同
        unprobed = self._cand([{"season": 1, "start": 1, "end": 15}], probed=False, file_count=0,
                              title="云初令 4K 全15集")
        self._store(sub_id, unprobed)
        _, row = self._store(sub_id, unprobed)
        self.assertIsNotNone(row["transferred_at"], "未实探的元数据抖动不能清空 transferred_at，否则会反复重转同一分享")

    def test_probed_new_episodes_clears_transferred_at(self):
        sub_id = core.add_subscription("追更剧", ["1080p"], "quark")
        old = self._cand([{"season": 1, "start": 1, "end": 10}], title="追更剧 1080p 更新至10集")
        self._store(sub_id, old)
        with closing(core.db_connect()) as db:
            db.execute("UPDATE resources SET transferred_at=CURRENT_TIMESTAMP WHERE subscription_id=?", (sub_id,))
            db.commit()
        grown = self._cand([{"season": 1, "start": 1, "end": 12}], title="追更剧 1080p 更新至10集")
        self._store(sub_id, grown)
        _, row = self._store(sub_id, grown)
        self.assertIsNone(row["transferred_at"], "实探到原地加新集应清空 transferred_at，恢复追更")


class WrongShowGuardTests(_Base):
    def test_title_with_other_year_suffix_is_not_target(self):
        """《繁花》不能把同名短剧《繁花1990》当成自己；带本剧年份的标题仍认。"""
        self.assertFalse(core.title_is_target("繁花1990", "繁花"))
        self.assertFalse(core.title_is_target("繁花1990 全88集", "繁花"))
        self.assertFalse(core.title_is_target("繁花向阳", "繁花"))          # 另一部短剧
        self.assertTrue(core.title_is_target("繁花 2023 全30集 4K", "繁花"))
        self.assertTrue(core.title_is_target("繁花1990", "繁花1990"))
        self.assertTrue(core.title_is_target("狂飙 全39集", "狂飙"))
        self.assertTrue(core.title_is_target("繁花 沪语版 全30集", "繁花"))  # 同剧语言版
        self.assertTrue(core.title_is_target("庆余年 第二季 全36集", "庆余年"))

    def test_candidate_with_far_more_episodes_than_total_is_skipped(self):
        """已知 30 集的《繁花》遇到实探 1-88 集的同名短剧：跳过不转存。"""
        sub_id = core.add_subscription("繁花", ["1080p"], "quark", episode_total=30, media_type="tv")
        wrong = {"signature": "quark:fanhua1990", "pan_type": "quark",
                 "share_url": "https://pan.quark.cn/s/fanhua1990", "raw_title": "繁花1990",
                 "quality": "1080p", "coverage": [{"season": 1, "start": 1, "end": 88}],
                 "file_count": 88, "probed": True}
        right = {"signature": "quark:fanhua", "pan_type": "quark",
                 "share_url": "https://pan.quark.cn/s/fanhua", "raw_title": "繁花 2023 全30集",
                 "quality": "1080p", "coverage": [{"season": 1, "start": 1, "end": 30}],
                 "file_count": 30, "probed": True}
        with closing(core.db_connect()) as db:
            row = db.execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
        picked = []

        def fake_save(drive, item, title, cfg):
            picked.append(item["signature"])
            with closing(core.db_connect()) as db:
                for ep in range(1, 31):
                    db.execute("""INSERT OR IGNORE INTO subscription_files(subscription_id,location,drive,path,name,episode)
                                  VALUES (?,'cloud','quark',?,?,?)""",
                               (sub_id, f"/s/E{ep}.mp4", f"E{ep}.mp4", ep))
            return {"drive": drive, "folder": "/快影自动追剧/繁花"}

        with mock.patch.object(core, "aggregate_search", return_value=([dict(wrong), dict(right)], {})), \
             mock.patch.object(core, "save_to_drive", side_effect=fake_save):
            res = core.run_subscription(row, core.load_config())
        self.assertEqual(picked, ["quark:fanhua"])
        self.assertEqual(res["saved"], 1)


class CloudFailedTransferRetryTests(_Base):
    def _prepare(self, failed=0, completed=False):
        sub_id = core.add_subscription("失败重试剧", ["1080p"], "quark", episode_total=12, media_type="tv")
        cand = {"signature": "quark:retry", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/retry",
                "raw_title": "失败重试剧 1080p 全12集", "quality": "1080p",
                "coverage": [{"season": 1, "start": 1, "end": 12}], "file_count": 12}
        with closing(core.db_connect()) as db:
            core.store_resources(db, sub_id, [cand], False)
            db.execute("UPDATE resources SET transferred_at=CURRENT_TIMESTAMP WHERE subscription_id=?", (sub_id,))
            for _ in range(failed):
                db.execute("""INSERT INTO transfer_jobs(title,raw_title,quality,source_pan,source_url,target_drive,
                              action,status,error,subscription_id) VALUES ('失败重试剧','失败重试剧 1080p','1080p',
                              'quark',?,'quark','transfer','error','转存失败：网盘接口超时',?)""",
                           (cand["share_url"], sub_id))
            if completed:
                db.execute("""INSERT INTO transfer_jobs(title,raw_title,quality,source_pan,source_url,target_drive,
                              action,status,subscription_id) VALUES ('失败重试剧','失败重试剧 1080p','1080p',
                              'quark',?,'quark','transfer','completed',?)""", (cand["share_url"], sub_id))
            db.commit()
            row = db.execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
        return sub_id, cand, row

    def _run(self, row, cand):
        saved_calls = []

        def fake_save(drive, item, title, cfg):
            saved_calls.append(item["signature"])
            with closing(core.db_connect()) as db:
                for ep in range(1, 13):
                    db.execute("""INSERT OR IGNORE INTO subscription_files(subscription_id,location,drive,path,name,episode)
                                  VALUES (?,'cloud','quark',?,?,?)""",
                               (row["id"], f"/s/E{ep}.mp4", f"E{ep}.mp4", ep))
            return {"drive": drive, "folder": "/快影自动追剧/失败重试剧"}

        with mock.patch.object(core, "aggregate_search", return_value=([dict(cand)], {})), \
             mock.patch.object(core, "save_to_drive", side_effect=fake_save), \
             mock.patch.object(core, "reconcile_local", create=True):
            res = core.run_subscription(row, core.load_config())
        return res, saved_calls

    def test_failed_transfer_is_retried_but_bounded(self):
        # 1 次失败记录 → 允许再试一次
        sub_id, cand, row = self._prepare(failed=1)
        res, calls = self._run(row, cand)
        self.assertEqual(res["saved"], 1)
        self.assertEqual(calls, ["quark:retry"])

        # 已有 2 次失败（60 分钟内）→ 不再自动重试，避免无限循环
        core._GAP_FILL_TS.clear()
        sub2, cand2, row2 = self._prepare(failed=2)
        res2, calls2 = self._run(row2, cand2)
        self.assertEqual(res2["saved"], 0)
        self.assertEqual(calls2, [])

    def test_completed_transfer_is_not_retried(self):
        sub_id, cand, row = self._prepare(failed=1, completed=True)
        res, calls = self._run(row, cand)
        self.assertEqual(res["saved"], 0)
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
