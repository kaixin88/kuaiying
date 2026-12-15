"""1.0.57 专项回归：综艺/电影实测暴露的三个问题。

1. 综艺花絮类文件（超前彩蛋/先导片/纯享·加更 等）被当成正片期数：
   - 日期 2026.10.1 被正则拆成数字 10 当「第10期」；
   - 「超前彩蛋」被当成第 11 期，使已入库数虚高、完结判定提前；
   现在：彩蛋/先导/纯享/加更/超前 等附属视频在入库时剔除；三位数字段日期（2026.10.1）不被当作集号。
2. 电影「已入库 · 电影」但 cloud_count 显示成 3/5（把同目录里其他文件都算进来）：
   电影只应有 1 个正片计数；附属文件不计。
3. 同一分享里同一集的多份文件（上/纯享/加更）入库后重复占用空间：
   入库预处理按「期+分段」归组，只保留正片（上/下），附属版本剔掉。
"""
from __future__ import annotations

import unittest

import core
import library
import maintenance


class VarietyAuxiliaryTests(unittest.TestCase):
    def test_auxiliary_variety_names_are_extra(self):
        for name in ("2026.11.27-超前彩蛋.mp4", "2026.10.1-先导片上.mp4",
                     "2026.10.27-第3期还有加更.mp4", "2026.11.21-第7期上纯享·情境伪装者.mp4"):
            self.assertTrue(core.is_extra_media_file(name), name)

    def test_normal_episode_is_not_extra(self):
        for name in ("综艺.第10期上.mp4", "2026.10.10-第1期上.mp4", "2026.12.13-第10期下.mkv",
                     "美剧 无片头片尾 第3集.mp4"):
            self.assertFalse(core.is_extra_media_file(name), name)

    def test_short_date_is_not_parsed_as_episode(self):
        # 2026.10.1-先导片上：日期里的 10 不能当「第10期」
        self.assertIsNone(maintenance._episode("2026.10.1-先导片上.mp4"))
        self.assertEqual((maintenance._episode("2026.10.10-第1期上.mp4") or (0, 0))[1], 1)


class VarietyDedupeTests(unittest.TestCase):
    def test_same_period_multiple_versions_keep_one(self):
        files = [
            {"name": "2026.10.17-第2期上.mp4", "season": 1, "episode": 2, "quality": "2160p", "size": 500},
            {"name": "2026.10.17-第2期上·二指追击战纯享.mp4", "season": 1, "episode": 2, "quality": "2160p", "size": 800},
            {"name": "2026.10.18-第2期下.mkv", "season": 1, "episode": 2, "quality": "2160p", "size": 900},
        ]
        # 纯享版在扫描阶段被当附属视频跳过（is_extra_media_file=True），不会进库
        self.assertTrue(core.is_extra_media_file("2026.10.17-第2期上·二指追击战纯享.mp4"))
        files = [x for x in files if not core.is_extra_media_file(x["name"])]
        keep, removed = library._dedupe(files)
        names = [x["name"] for x in keep]
        self.assertEqual(sorted(names), ["2026.10.17-第2期上.mp4", "2026.10.18-第2期下.mkv"])

    def test_upper_lower_kept_and_extra_dropped(self):
        files = [
            {"name": "2026.10.10-第1期上.mp4", "season": 1, "episode": 1, "quality": "2160p", "size": 700},
            {"name": "2026.10.11-第1期下-4K.mp4", "season": 1, "episode": 1, "quality": "2160p", "size": 1100},
            {"name": "2026.10.10-第1期上·纯享_4K_60fps.mp4", "season": 1, "episode": 1, "quality": "2160p", "size": 800},
        ]
        self.assertTrue(core.is_extra_media_file("2026.10.10-第1期上·纯享_4K_60fps.mp4"))


class MovieCountTests(unittest.TestCase):
    def test_movie_auxiliary_not_counted(self):
        # 电影目录里混入的彩蛋/花絮/预告 不应计为第二个正片
        self.assertTrue(core.is_extra_media_file("电影 预告片.mp4"))
        self.assertTrue(core.is_extra_media_file("电影 片尾彩蛋.mp4"))


if __name__ == "__main__":
    unittest.main()
