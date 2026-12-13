#!/usr/bin/env python3
"""清理与 AI 清洗的回归测试。"""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import ai
import core
import maintenance


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "downloads"
        self.root.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def _blob(self, relative: str, size: int) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        with path.open("r+b") as handle:
            handle.truncate(size)
        return path

    def test_partial_freshness_and_clean(self):
        old = self._blob("show/01.mkv.part", 1024)
        fresh = self._blob("show/02.mkv.part", 1024)
        old_time = time.time() - 48 * 3600
        os.utime(old, (old_time, old_time))
        scan = maintenance.scan(self.root, 24)
        self.assertEqual(scan["partial_count"], 1)
        result = maintenance.clean(self.root, "partials", confirm=True, min_age_hours=24)
        self.assertEqual(result["removed"], 1)
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())

    def test_partial_marker_inside_media_name_is_not_removed(self):
        movie = self._blob("Movie.Part.1.mkv", 1024)
        episode = self._blob("Series.S01E01.Part.2.mp4", 1024)
        old_time = time.time() - 48 * 3600
        os.utime(movie, (old_time, old_time))
        os.utime(episode, (old_time, old_time))
        self.assertEqual(maintenance.scan(self.root, 24)["partial_count"], 0)
        result = maintenance.clean(self.root, "partials", confirm=True, min_age_hours=24)
        self.assertEqual(result["removed"], 0)
        self.assertTrue(movie.exists())
        self.assertTrue(episode.exists())

    def test_duplicate_keeps_largest_and_ignores_close_sizes(self):
        large = self._blob("Show/01.mkv", 10 * 1024 * 1024)
        small = self._blob("Show (2)/01.mkv", 5 * 1024 * 1024)
        close_a = self._blob("Show/02.mkv", 10 * 1024 * 1024)
        close_b = self._blob("Show (2)/02.mkv", 9 * 1024 * 1024)
        scan = maintenance.scan(self.root, 24)
        self.assertEqual(scan["duplicate_count"], 1)
        result = maintenance.clean(self.root, "duplicates", confirm=True)
        self.assertEqual(result["removed"], 1)
        self.assertTrue(large.exists())
        self.assertFalse(small.exists())
        self.assertTrue(close_a.exists())
        self.assertTrue(close_b.exists())

    def test_clean_requires_confirm(self):
        with self.assertRaises(ValueError):
            maintenance.clean(self.root, "partials", confirm=False)

    def test_season_one_and_two_are_not_duplicates(self):
        self._blob("Show/Season 1/01.mkv", 10 * 1024 * 1024)
        self._blob("Show/Season 2/01.mkv", 5 * 1024 * 1024)
        self._blob("Show/S01/02.mkv", 10 * 1024 * 1024)
        self._blob("Show/S02/02.mkv", 5 * 1024 * 1024)
        scan = maintenance.scan(self.root, 24)
        self.assertEqual(scan["duplicate_count"], 0)

    def test_same_season_still_detected(self):
        self._blob("Show/Season 1/01.mkv", 10 * 1024 * 1024)
        self._blob("Show (2)/Season 1/01.mkv", 5 * 1024 * 1024)
        scan = maintenance.scan(self.root, 24)
        self.assertEqual(scan["duplicate_count"], 1)
        self.assertEqual(scan["duplicates"][0]["season"], 1)

    def test_chinese_season_in_filename_is_not_cross_merged(self):
        self._blob("Show/第1季 第01集.mkv", 10 * 1024 * 1024)
        self._blob("Show/第2季 第01集.mkv", 5 * 1024 * 1024)
        scan = maintenance.scan(self.root, 24)
        self.assertEqual(scan["duplicate_count"], 0)


class AiCleanTests(unittest.TestCase):
    def setUp(self):
        ai.reset_runtime_state()
        self.rows = [
            {"raw_title": "目标剧 1080p 全10集", "quality": "1080p", "pan_type": "quark",
             "size_bytes": 1000 * 1024 * 1024},
            {"raw_title": "同名动画 第1季", "quality": "1080p", "pan_type": "quark",
             "size_bytes": 20 * 1024 * 1024},
            {"raw_title": "目标剧 1080p 全10集 另一个分享", "quality": "1080p", "pan_type": "baidu",
             "size_bytes": 900 * 1024 * 1024},
            {"raw_title": "目标剧 预告", "quality": "1080p", "pan_type": "quark",
             "size_bytes": 10 * 1024 * 1024},
        ]
        self.cfg = {"ai_clean_enabled": True, "ai_api_key": "sk-test", "ai_model": "test",
                    "ai_base_url": "https://api.example.com/v1", "ai_min_candidates": 1}

    def test_ai_filters_candidates(self):
        with mock.patch.object(ai, "chat", return_value=json.dumps(
                {"keep": [1, 3], "drop": [{"id": 2, "reason": "另一部动画"}]}, ensure_ascii=False)):
            kept, meta = ai.clean_candidates("目标剧", self.rows, self.cfg)
        self.assertEqual(len(kept), 2)
        self.assertTrue(meta["used"])
        self.assertEqual(meta["dropped"], 2)

    def test_ai_failure_falls_back(self):
        with mock.patch.object(ai, "chat", side_effect=RuntimeError("offline")):
            kept, meta = ai.clean_candidates("目标剧", self.rows, self.cfg)
        self.assertEqual(kept, self.rows)
        self.assertFalse(meta["used"])
        self.assertIn("offline", meta["error"])

    def test_not_configured_does_nothing(self):
        cfg = dict(self.cfg, ai_api_key="")
        with mock.patch.object(ai, "chat") as chat:
            kept, meta = ai.clean_candidates("目标剧", self.rows, cfg)
        chat.assert_not_called()
        self.assertEqual(kept, self.rows)
        self.assertFalse(meta["used"])

    def test_empty_keep_requires_per_item_reasons(self):
        with mock.patch.object(ai, "chat", return_value='{"keep":[]}'):
            kept, meta = ai.clean_candidates("目标剧", self.rows, self.cfg)
        self.assertEqual(kept, self.rows)
        self.assertFalse(meta["used"])
        self.assertIn("缺少逐条剔除理由", meta["error"])

    def test_explicit_empty_keep_is_honored(self):
        drop = [{"id": i, "reason": "不是目标作品"} for i in range(1, len(self.rows) + 1)]
        reply = json.dumps({"keep": [], "drop": drop}, ensure_ascii=False)
        with mock.patch.object(ai, "chat", return_value=reply):
            kept, meta = ai.clean_candidates("目标剧", self.rows, self.cfg)
        self.assertEqual(kept, [])
        self.assertTrue(meta["used"])

    def test_same_candidates_use_cache(self):
        reply = json.dumps({"keep": [1, 3]}, ensure_ascii=False)
        with mock.patch.object(ai, "chat", return_value=reply) as chat:
            first, _ = ai.clean_candidates("目标剧", self.rows, self.cfg)
            second, meta = ai.clean_candidates("目标剧", list(self.rows), self.cfg)
        chat.assert_called_once()
        self.assertEqual([x["raw_title"] for x in first], [x["raw_title"] for x in second])
        self.assertTrue(meta["cached"])

    def test_failure_sets_short_cooldown(self):
        with mock.patch.object(ai, "chat", side_effect=RuntimeError("HTTP 429")):
            kept, meta = ai.clean_candidates("目标剧", self.rows, self.cfg)
        self.assertFalse(meta["used"])
        self.assertIn("429", meta["error"])
        with mock.patch.object(ai, "chat") as chat:
            again, second = ai.clean_candidates("目标剧", self.rows, self.cfg)
        chat.assert_not_called()
        self.assertEqual(again, self.rows)
        self.assertIn("冷却", second["error"])

    def test_local_dedupe_keeps_largest(self):
        rows = [
            {"raw_title": "目标剧 1080p 全10集", "quality": "1080p", "pan_type": "quark",
             "coverage": [{"season": 1, "start": 1, "end": 10}], "size_bytes": 900},
            {"raw_title": "目标剧 1080p 全10集", "quality": "1080p", "pan_type": "baidu",
             "coverage": [{"season": 1, "start": 1, "end": 10}], "size_bytes": 1000},
        ]
        kept = core.dedupe_candidates(rows, "quark")
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["size_bytes"], 1000)


if __name__ == "__main__":
    unittest.main()
