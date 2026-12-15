"""1.0.56 专项回归：添加追剧时先确认「电影还是剧集 + 总集数」。

用户反馈：豆瓣上电视剧有集数，电影没有；纯片名添加的电影（如《欢迎来龙餐馆》）既没类型也没集数，
被当成「没有集数的剧集」每轮换一条分享重复转存。现在两条路都要能确认身份：
1. 豆瓣：同名优先剧集，其次电影；命中后查详情拿 episodes_count（电影 0 集 → 判 movie）。
2. 豆瓣查不到时用片源自身特征兜底（「全24集/更新至15集/第2季/S01E01」=剧集；多条都带电影词=电影），
   但只在证据足够时才采信，避免把引流虚标的「全337集」当成真实总集数。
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
        core._DOUBAN_IDENT_CACHE.clear()
        core._DOUBAN_TOTAL_CACHE.clear()
        core._DOUBAN_KIND_CACHE.clear()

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
        core._DOUBAN_IDENT_CACHE.clear()
        core._DOUBAN_TOTAL_CACHE.clear()
        core._DOUBAN_KIND_CACHE.clear()
        self.temp.cleanup()


class DoubanIdentifyTests(_Base):
    def test_movie_is_identified_with_zero_episodes(self):
        rows = [{"id": "35811064", "title": "欢迎来龙餐馆", "kind": "movie", "year": "2026", "subtitle": ""}]

        def fake_total(douban_id):
            core._DOUBAN_KIND_CACHE[douban_id] = "movie"
            return 0

        with mock.patch.object(core, "douban_search", return_value=rows), \
             mock.patch.object(core, "douban_episode_total", side_effect=fake_total):
            info = core.douban_identify("欢迎来龙餐馆")
        self.assertEqual(info["kind"], "movie")
        self.assertEqual(info["episode_total"], 0)
        self.assertEqual(info["douban_id"], "35811064")

    def test_tv_wins_over_movie_when_both_same_title(self):
        rows = [
            {"id": "100", "title": "开端", "kind": "movie", "year": "2025", "subtitle": ""},
            {"id": "200", "title": "开端", "kind": "tv", "year": "2022", "subtitle": ""},
        ]

        def fake_total(douban_id):
            if douban_id == "200":
                core._DOUBAN_KIND_CACHE[douban_id] = "tv"
                return 15
            core._DOUBAN_KIND_CACHE[douban_id] = "movie"
            return 0

        with mock.patch.object(core, "douban_search", return_value=rows), \
             mock.patch.object(core, "douban_episode_total", side_effect=fake_total):
            info = core.douban_identify("开端")
        self.assertEqual((info["kind"], info["episode_total"]), ("tv", 15))

    def test_falls_back_to_movie_when_only_movie_found(self):
        rows = [{"id": "300", "title": "某电影", "kind": "movie", "year": "2024", "subtitle": ""}]

        def fake_total(douban_id):
            core._DOUBAN_KIND_CACHE[douban_id] = "movie"
            return 0

        with mock.patch.object(core, "douban_search", return_value=rows), \
             mock.patch.object(core, "douban_episode_total", side_effect=fake_total):
            info = core.douban_identify("某电影")
        self.assertEqual(info["kind"], "movie")

    def test_unknown_title_returns_empty(self):
        with mock.patch.object(core, "douban_search", return_value=[]):
            self.assertEqual(core.douban_identify("不存在的片子"), {})


class EnsureIdentityTests(_Base):
    def test_plain_movie_gets_media_type_movie(self):
        sub_id = core.add_subscription("欢迎来龙餐馆", ["1080p"], "quark")   # 无类型无集数
        with closing(core.db_connect()) as db:
            with mock.patch.object(core, "douban_identify",
                                   return_value={"douban_id": "35811064", "kind": "movie",
                                                 "episode_total": 0, "title": "欢迎来龙餐馆", "year": "2026"}):
                info = core.ensure_subscription_identity(db, sub_id)
            row = db.execute("SELECT media_type,episode_total,douban_id FROM subscriptions WHERE id=?",
                             (sub_id,)).fetchone()
        self.assertEqual(info["kind"], "movie")
        self.assertEqual(row["media_type"], "movie")
        self.assertEqual(row["douban_id"], "35811064")
        self.assertEqual(int(row["episode_total"] or 0), 0)

    def test_plain_tv_gets_episode_total(self):
        sub_id = core.add_subscription("开端", ["1080p"], "quark")
        with closing(core.db_connect()) as db:
            with mock.patch.object(core, "douban_identify",
                                   return_value={"douban_id": "35332289", "kind": "tv",
                                                 "episode_total": 15, "title": "开端", "year": "2022"}):
                core.ensure_subscription_identity(db, sub_id)
            row = db.execute("SELECT media_type,episode_total FROM subscriptions WHERE id=?",
                             (sub_id,)).fetchone()
        self.assertEqual(row["media_type"], "tv")
        self.assertEqual(int(row["episode_total"]), 15)

    def test_existing_movie_is_not_queried_again(self):
        sub_id = core.add_subscription("已有电影", ["1080p"], "quark", media_type="movie")
        with closing(core.db_connect()) as db:
            with mock.patch.object(core, "douban_identify") as ident:
                core.ensure_subscription_identity(db, sub_id)
        ident.assert_not_called()


class InferFromCandidatesTests(_Base):
    def test_tv_total_needs_two_agreeing_candidates(self):
        cands = [{"raw_title": "某剧 全24集", "coverage": []},
                 {"raw_title": "某剧 更新至24集", "coverage": []},
                 {"raw_title": "某剧 引流 全337集", "coverage": []}]
        info = core.infer_identity_from_candidates("某剧", cands)
        self.assertEqual(info["kind"], "tv")
        self.assertEqual(info["episode_total"], 24)   # 只采信「两条以上一致」的值，不采信单条 337

    def test_single_bogus_total_is_ignored(self):
        cands = [{"raw_title": "某剧 全337集", "coverage": []},
                 {"raw_title": "某剧", "coverage": []}]
        info = core.infer_identity_from_candidates("某剧", cands)
        self.assertEqual(info.get("episode_total") or 0, 0)

    def test_movie_words_mark_movie(self):
        cands = [{"raw_title": "龙餐馆 电影 蓝光", "coverage": []},
                 {"raw_title": "龙餐馆 剧场版 WEB-DL", "coverage": []}]
        info = core.infer_identity_from_candidates("龙餐馆", cands)
        self.assertEqual(info["kind"], "movie")

    def test_no_evidence_returns_empty(self):
        self.assertEqual(core.infer_identity_from_candidates("龙餐馆", [{"raw_title": "龙餐馆", "coverage": []}]), {})


class PlainMovieRunTests(_Base):
    def test_movie_identified_on_first_run_does_not_repeat(self):
        """第一次巡检就先识别成电影：只转一条，第二轮不再换分享。"""
        sub_id = core.add_subscription("欢迎来龙餐馆", ["1080p"], "quark")
        cand = {"signature": "quark:lr1", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/lr1",
                "raw_title": "欢迎来龙餐馆 1080p", "quality": "1080p", "coverage": [], "file_count": 1,
                "probed": True}
        other = dict(cand, signature="quark:lr2", share_url="https://pan.quark.cn/s/lr2",
                     raw_title="欢迎来龙餐馆 4K")
        saved = []

        def fake_save(drive, item, title, cfg):
            saved.append(item["signature"])
            with closing(core.db_connect()) as db:
                db.execute("""INSERT OR IGNORE INTO subscription_files(subscription_id,location,drive,path,name,season,episode,size_bytes)
                              VALUES (?,'cloud','quark',?,'龙餐馆.mkv',1,0,123)""",
                           (sub_id, f"/快影自动追剧/欢迎来龙餐馆/{item['signature']}.mkv"))
            return {"drive": drive, "folder": "/快影自动追剧/欢迎来龙餐馆"}

        import library
        with closing(core.db_connect()) as db:
            row = db.execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
        with mock.patch.object(core, "douban_identify",
                               return_value={"douban_id": "35811064", "kind": "movie", "episode_total": 0}), \
             mock.patch.object(core, "aggregate_search", return_value=([dict(cand)], {})), \
             mock.patch.object(core, "save_to_drive", side_effect=fake_save), \
             mock.patch.object(library, "sync", return_value={"cloud": 1, "unit": "部"}):
            res = core.run_subscription(row, core.load_config())
        self.assertGreaterEqual(res["saved"], 1)
        self.assertEqual(saved, ["quark:lr1"])
        with closing(core.db_connect()) as db:
            row2 = db.execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
        self.assertEqual(row2["media_type"], "movie")
        with mock.patch.object(core, "aggregate_search", return_value=([dict(other)], {})), \
             mock.patch.object(core, "save_to_drive", side_effect=fake_save), \
             mock.patch.object(library, "sync", return_value={"cloud": 1, "unit": "部"}):
            res2 = core.run_subscription(row2, core.load_config())
        self.assertEqual(res2["saved"], 0)
        self.assertEqual(saved, ["quark:lr1"], "识别为电影后第二轮不能再转别的分享")


if __name__ == "__main__":
    unittest.main()
