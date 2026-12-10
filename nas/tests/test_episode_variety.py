from __future__ import annotations

import unittest
from unittest import mock

import ai
import core
import library
import maintenance


class VarietyNamingTests(unittest.TestCase):
    """综艺的命名常见「第几期上/下」「日期」，这里锁住识别与去重边界。"""

    def setUp(self):
        ai.reset_runtime_state()

    def test_part_marks_upper_and_lower(self):
        self.assertEqual(maintenance._part("综艺.第10期上.mp4"), "上")
        self.assertEqual(maintenance._part("综艺 第10期 下.mkv"), "下")
        self.assertEqual(maintenance._part("综艺.第10期.mp4"), "")
        self.assertEqual(maintenance._part("上游.mp4"), "")
        self.assertEqual(maintenance._part("下饭菜.mp4"), "")

    def test_episode_number_from_period_naming(self):
        self.assertEqual((maintenance._episode("综艺.第10期上.mp4") or (0, 0))[1], 10)
        self.assertEqual((maintenance._episode("综艺 第10期 下.mp4") or (0, 0))[1], 10)

    def test_upper_and_lower_are_not_deduped(self):
        files = [
            {"name": "综艺.第10期上.mp4", "season": 1, "episode": 10, "quality": "1080p", "size": 900},
            {"name": "综艺.第10期下.mp4", "season": 1, "episode": 10, "quality": "1080p", "size": 950},
        ]
        keep, removed = library._dedupe(files)
        self.assertEqual(len(keep), 2)
        self.assertEqual(removed, [])

    def test_unlabeled_candidate_is_not_treated_as_covered(self):
        # 综艺常用日期命名，标题里没有集数；收过 1 集也不能把后面的合集全跳过。
        item = {"raw_title": "综艺 2024-01-05 1080p", "coverage": []}
        self.assertFalse(core._already_covered(item, {1: {1}}))

    def test_ai_guess_is_skipped_without_config(self):
        self.assertEqual(ai.guess_episodes({}, "综艺", ["a.mp4"]), {})

    def test_ai_guess_maps_numbers(self):
        cfg = {"ai_clean_enabled": True, "ai_api_key": "k", "ai_model": "m",
               "ai_base_url": "http://ai.local"}
        reply = '[{"name":"综艺 01-05 上.mp4","no":5},{"name":"乱七八糟.mp4","no":0}]'
        with mock.patch.object(ai, "chat", return_value=reply):
            got = ai.guess_episodes(cfg, "综艺", ["综艺 01-05 上.mp4", "乱七八糟.mp4"])
        self.assertEqual(got, {"综艺 01-05 上.mp4": 5})


if __name__ == "__main__":
    unittest.main()
