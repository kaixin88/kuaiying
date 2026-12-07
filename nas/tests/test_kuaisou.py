from __future__ import annotations

import unittest
from datetime import datetime, timezone
from unittest import mock

import core
import kuaisou


def _candidate(source="pansou:meitizy", quality="2160p", size=100, coverage=None):
    return {
        "signature": f"quark:{source}:{quality}",
        "pan_type": "quark",
        "share_url": f"https://pan.quark.cn/s/{source.replace(':', '')}{quality}",
        "passcode": "",
        "raw_title": f"测试剧 {quality} 更新至 6 集",
        "quality": quality,
        "coverage": coverage or [{"season": 1, "start": 1, "end": 6}],
        "size_bytes": size,
        "source": source,
        "source_label": "快搜优选" if source == "kuaisou" else "Pansou · meitizy",
    }


class KuaiSouTests(unittest.TestCase):
    def setUp(self):
        kuaisou._CACHE.clear()

    def test_normalize_resource_keeps_quality_coverage_and_source(self):
        item = {"title": "古乐风华录", "episodes_count": 40}
        resource = {
            "quality": "2160p", "pan_type": "quark",
            "share_url": "https://pan.quark.cn/s/abc123",
            "passcode": None, "size_bytes": 123,
            "file_count": 16, "checked_at": datetime.now(timezone.utc).isoformat(),
            "coverage": {"ep_max": 18, "videos": 16, "junk": 0, "archives": 0},
        }
        row = kuaisou.normalize_resource(item, resource)
        self.assertEqual(row["source"], "kuaisou")
        self.assertEqual(row["source_label"], "快搜优选")
        self.assertEqual(row["quality"], "2160p")
        self.assertEqual(row["coverage"][0]["end"], 18)
        self.assertEqual(row["file_count"], 16)
        self.assertTrue(row["trusted"])

    def test_normalize_resource_skips_dirty_archive_and_dead(self):
        item = {"title": "测试剧"}
        base = {"quality": "1080p", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/a",
                "coverage": {"ep_max": 10, "junk": 0, "archives": 0}}
        self.assertIsNotNone(kuaisou.normalize_resource(item, base))
        self.assertIsNone(kuaisou.normalize_resource(item, dict(base, coverage={"ep_max": 10, "junk": 2})))
        self.assertIsNone(kuaisou.normalize_resource(item, dict(base, availability="dead")))

    def test_search_by_douban_id_falls_back_to_catalog_when_item_has_no_resources(self):
        item = {"title": "疾风劲草", "resources": []}
        catalog_item = {"title": "疾风劲草", "douban_id": "37463990", "has_resources": True,
                        "resource_count": 1, "resources": [
                            {"quality": "1080p", "pan_type": "quark",
                             "share_url": "https://pan.quark.cn/s/abc", "coverage": {"ep_max": 6}}
                        ]}
        with mock.patch.object(kuaisou, "_item", side_effect=[item, catalog_item]), \
             mock.patch.object(kuaisou, "_search_catalog", return_value=[{
                 "title": "疾风劲草", "douban_id": "37463990", "has_resources": True,
                 "resource_count": 1}]):
            rows = kuaisou.search("疾风劲草", "37463990", {"kuaisou_cache_seconds": 30})
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source"], "kuaisou")

    def test_priority_is_source_after_quality_by_default(self):
        q = _candidate("kuaisou", "1080p", 50)
        p = _candidate("pansou:meitizy", "2160p", 100)
        self.assertLess(core.candidate_sort_key(p), core.candidate_sort_key(q))
        self.assertLess(core.candidate_sort_key(q, True), core.candidate_sort_key(p, True))

    def test_dedupe_prefers_kuaisou_for_same_quality(self):
        ks = _candidate("kuaisou", "2160p", 10)
        pan = _candidate("pansou:meitizy", "2160p", 100)
        out = core.dedupe_candidates([pan, ks])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["source"], "kuaisou")

    def _cfg(self):
        return {
            "source_drives": ["quark"], "target_drive": "quark",
            "qualities": ["2160p", "1080p"], "search_services": ["http://pansou"],
            "kuaisou_enabled": True, "kuaisou_first": True,
            "kuaisou_strict_priority": False, "ai_clean_enabled": False,
            "request_timeout": 10,
        }

    def test_aggregate_still_queries_pansou_after_kuaisou_has_both_qualities(self):
        ks = [_candidate("kuaisou", "2160p", 10), _candidate("kuaisou", "1080p", 9)]
        pan = [_candidate("pansou:meitizy", "2160p", 100)]
        with mock.patch("kuaisou.search", return_value=ks), \
             mock.patch.object(core, "search_one", return_value=pan) as search_one:
            rows, meta = core.aggregate_search("测试剧", self._cfg(), True)
        self.assertEqual(search_one.call_count, 1)
        self.assertEqual(meta["kuaisou"]["used"], 2)
        self.assertEqual(rows[0]["source"], "kuaisou")

    def test_aggregate_falls_back_when_kuaisou_fails(self):
        pan = [_candidate("pansou:meitizy", "2160p", 100)]
        with mock.patch("kuaisou.search", side_effect=kuaisou.KuaiSouError("403")), \
             mock.patch.object(core, "search_one", return_value=pan):
            rows, meta = core.aggregate_search("测试剧", self._cfg(), True)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source"], "pansou:meitizy")
        self.assertIn("403", meta["kuaisou"]["error"])


if __name__ == "__main__":
    unittest.main()
