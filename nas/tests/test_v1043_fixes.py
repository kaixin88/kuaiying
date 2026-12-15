"""1.0.43 专项回归测试（1.0.42 真机测试报告 BUG-142-01 ~ 08）：

1. 片名匹配必须「是这部剧」而不是「包含这几个字」：短剧/电子书/同名电影不得命中。
2. 没有视频文件的分享（纯电子书/广告图）判「无有效正片」，不得整包转存。
3. 单文件电影命名里的 404 不得被识别成第 404 集。
4. 总集数未知时，一轮最多转存一条片源，成功后立即停。
5. 有 Cookie 能实探时，探不出集数的候选不盲转。
6. 没有 douban_id 的追剧也要能按剧名补总集数。
"""
from __future__ import annotations

import gc
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import core
import maintenance


class TitleMatchTests(unittest.TestCase):
    def test_rejects_other_shows_that_merely_contain_the_name(self):
        wrong = [
            "S死亡开端【337全集】",
            "牵手七夕，我在娱乐圈演开端（75集）",
            "2024-04《龙卧亭事件：隐秘的角落》【豆瓣评分7.6】",
            "我的开端",
        ]
        for text in wrong:
            self.assertFalse(core.title_is_target(text, "开端" if "开端" in text else "隐秘的角落"),
                             f"{text} 不该命中")

    def test_accepts_the_show_with_decorations(self):
        right = [
            "开端 更15集", "开端 (2026)【更至15】[古装爱情]|", "【开端】全15集 1080P",
            "☁️ 云初令【更新09】", "[国剧]《云初令》（2026）古装[夸克网盘]",
            "Y 隐秘的角落   12集全  2020", "隐秘的角落(美版)", "逆徒 漫剧 全80集",
        ]
        for text in right:
            wanted = "云初令" if "云初令" in text else ("隐秘的角落" if "隐秘的角落" in text
                                                        else ("逆徒" if "逆徒" in text else "开端"))
            self.assertTrue(core.title_is_target(text, wanted), f"{text} 应该命中")

    def test_audiobook_and_ebook_titles_are_extra(self):
        self.assertTrue(core.is_extra_title("K 开端白敬亭,赵今麦主演影视剧原著无限流解谜多人有声剧89集"))
        self.assertTrue(core.is_extra_title("2024-04《龙卧亭事件：隐秘的角落》.epub"))
        self.assertFalse(core.is_extra_title("开端 Begyndelser (2025)"))


class ShareFilterTests(unittest.TestCase):
    def test_pure_ebook_share_has_no_valid_episodes(self):
        entries = [
            {"relative": "2024-04《龙卧亭事件：隐秘的角落》.epub", "name": "2024-04《龙卧亭事件：隐秘的角落》.epub", "size": 100},
            {"relative": "更多资源进群加VX：ZJF994664_.jpg", "name": "更多资源进群加VX：ZJF994664_.jpg", "size": 10},
        ]
        kept, meta = core.filter_share_entries(entries, {"qualities": ["1080p"], "is_movie": False})
        self.assertEqual(kept, [])
        self.assertTrue(meta["no_valid_episodes"])

    def test_single_movie_file_is_not_episode_404(self):
        entries = [{"relative": "开端/开端 Begyndelser (2025)/Beginnings.2025.1080p.中英字幕.404.mp4",
                    "name": "Beginnings.2025.1080p.中英字幕.404.mp4", "size": 2_897_054_883}]
        kept, meta = core.filter_share_entries(entries, {"qualities": ["1080p"], "is_movie": False})
        self.assertEqual(len(kept), 1)
        self.assertEqual(meta["real_coverage"], [])

    def test_inferred_episode_is_capped(self):
        self.assertIsNone(maintenance._episode("Beginnings.2025.1080p.中英字幕.404.mp4"))
        self.assertEqual(maintenance._episode("开端 第15集.mp4")[1], 15)
        self.assertEqual(maintenance._episode("01.mp4")[1], 1)


class RoundGuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.temp.name)
        self.saved = {k: getattr(core, k) for k in ("HOME_DIR", "DATA_DIR", "DB_FILE", "CONFIG_FILE", "AUTH_FILE")}
        core.HOME_DIR = self.root
        core.DATA_DIR = self.root / "data"
        core.DB_FILE = core.DATA_DIR / "test.db"
        core.CONFIG_FILE = self.root / "config.json"
        core.AUTH_FILE = core.DATA_DIR / "auth" / "cookies.json"
        core.save_config(dict(core.DEFAULT_CONFIG, download_root=str(self.root / "downloads"),
                              verify_links=False, qualities=["1080p"]))
        core.db_connect().close()

    def tearDown(self):
        gc.collect()
        for obj in gc.get_objects():
            if isinstance(obj, sqlite3.Connection):
                try:
                    obj.close()
                except Exception:
                    pass
        for k, v in self.saved.items():
            setattr(core, k, v)
        self.temp.cleanup()

    def _candidate(self, sig: str, start: int, end: int) -> dict:
        return {"signature": sig, "pan_type": "quark", "share_url": f"https://pan.quark.cn/s/{sig}",
                "passcode": "", "raw_title": f"开端 更新至{end}集", "quality": "1080p",
                "coverage": [{"season": 1, "start": start, "end": end}]}

    def test_unknown_total_transfers_only_one_candidate_per_round(self):
        sub_id = core.add_subscription("开端", ["1080p"], "quark")  # 没有总集数
        row = core.db_connect().execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
        candidates = [self._candidate("quark:a", 1, 15), self._candidate("quark:b", 16, 75),
                      self._candidate("quark:c", 1, 337)]
        submitted: list[str] = []

        def fake_save(drive, item, title, cfg):
            submitted.append(item["signature"])
            return {"drive": drive, "share_url": "", "passcode": "", "folder": "/快影自动追剧/开端 1080p"}

        with mock.patch.object(core, "authorized_source_drives", return_value=["quark"]), \
             mock.patch.object(core, "ensure_subscription_identity", return_value={}), \
             mock.patch.object(core, "aggregate_search", return_value=candidates), \
             mock.patch.object(core, "save_to_drive", side_effect=fake_save), \
             mock.patch("library.sync", return_value={"cloud": 0, "unit": "集"}):
            result = core.run_subscription(row, core.load_config())
        self.assertEqual(result["saved"], 1)
        self.assertEqual(len(submitted), 1)
        messages = [a["message"] for a in core.recent_activity(20)]
        self.assertTrue(any("总集数还没补全" in m for m in messages), messages)

    def test_unprobeable_candidate_is_not_blindly_transferred(self):
        """已有集数之后，探不出真实集数的候选不许再盲转（1.0.42 反复转同范围片源的根因）。"""
        sub_id = core.add_subscription("开端", ["1080p"], "quark", episode_total=15)
        db = core.db_connect()
        for episode in (2, 4, 5):
            db.execute("""INSERT INTO subscription_files(subscription_id,location,drive,path,name,season,episode)
                          VALUES (?,'cloud','quark',?,?,1,?)""",
                       (sub_id, f"/快影自动追剧/开端/{episode:02d}.mp4", f"{episode:02d}.mp4", episode))
        db.commit(); db.close()
        row = core.db_connect().execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
        candidates = [self._candidate("quark:a", 1, 15)]
        with mock.patch.object(core, "authorized_source_drives", return_value=["quark"]), \
             mock.patch.object(core, "aggregate_search", return_value=candidates), \
             mock.patch.object(core, "enrich_candidate_sizes", return_value=candidates), \
             mock.patch.object(core, "load_auth", return_value={"quark": {"cookie": "a=1"}}), \
             mock.patch("library.sync", return_value={"cloud": 0, "unit": "集"}), \
             mock.patch.object(core, "save_to_drive") as save:
            result = core.run_subscription(row, core.load_config())
        self.assertEqual(result["saved"], 0)
        save.assert_not_called()

    def test_title_by_douban_id_fills_total(self):
        sub_id = core.add_subscription("开端", ["1080p"], "quark")
        with mock.patch.object(core, "douban_search",
                               return_value=[{"id": "999", "title": "开端", "kind": "tv"}]), \
             mock.patch.object(core, "douban_episode_total", return_value=15):
            core.fill_episode_totals()
        row = core.db_connect().execute("SELECT douban_id,episode_total FROM subscriptions WHERE id=?",
                                        (sub_id,)).fetchone()
        self.assertEqual((row["douban_id"], row["episode_total"]), ("999", 15))


if __name__ == "__main__":
    unittest.main()
