from __future__ import annotations

import unittest
from unittest import mock

import core
import kuaisou


class TitleCoreTests(unittest.TestCase):
    def test_type_words_are_stripped(self):
        self.assertEqual(core.title_core("逆徒 漫剧"), ("逆徒", ["漫剧"]))
        self.assertEqual(core.title_core("逆徒 短剧 4K"), ("逆徒", ["短剧", "4k"]))
        self.assertEqual(core.title_core("逆徒"), ("逆徒", []))
        self.assertEqual(core.title_core(""), ("", []))

    def test_type_word_inside_name_is_kept(self):
        # 「电影」单独成词才是类型词，出现在片名里不能被拆掉。
        self.assertEqual(core.title_core("电影往事")[0], "电影往事")

    def test_variants_fall_back_to_text_before_space(self):
        # 类型词不在词表里也认：空格前那段就是片名。
        self.assertEqual(core.title_variants("逆徒 古风仙侠双男主"), ["逆徒 古风仙侠双男主", "逆徒"])
        self.assertEqual(core.title_variants("逆徒 漫剧"), ["逆徒 漫剧", "逆徒"])
        self.assertEqual(core.title_variants("逆徒"), ["逆徒"])
        self.assertEqual(core.title_variants("逆 徒"), ["逆 徒"])

    def test_few_results_triggers_relaxed_query(self):
        cfg = {"kuaisou_enabled": False,
               "internal_search_services": [{"url": "http://pansou.local"}],
               "search_services": [], "request_timeout": 5,
               "source_drives": ["quark"], "qualities": ["1080p"]}
        payload = {"data": {"merged_by_type": {"quark": [
            {"note": "逆徒 全 62 集 1080p", "url": "https://pan.quark.cn/s/hit"}]}}}
        empty = {"data": {"merged_by_type": {}}}
        with mock.patch.object(core, "http_json", side_effect=[empty, payload]) as http:
            rows = core.aggregate_search("逆徒 古风仙侠双男主", cfg)
        self.assertEqual(len(rows), 1)
        # 第一轮原串没结果，第二轮才用空格前的「逆徒」
        self.assertIn("kw=%E9%80%86%E5%BE%92&", http.call_args_list[1].args[0])

    def test_type_word_inside_name_is_kept(self):
        # 「电影」单独成词才是类型词，出现在片名里不能被拆掉。
        self.assertEqual(core.title_core("电影往事")[0], "电影往事")


def _pansou_payload(*notes):
    return {"data": {"merged_by_type": {"quark": [
        {"note": note, "url": f"https://pan.quark.cn/s/{i}", "password": ""}
        for i, note in enumerate(notes)
    ]}}}


class LooseMatchTests(unittest.TestCase):
    def test_query_with_type_word_still_matches(self):
        data = _pansou_payload("逆徒 全62集 漫剧 1080p")
        rows = core.candidates_from_response(data, "逆徒 漫剧")
        self.assertEqual(len(rows), 1)

    def test_unrelated_title_is_filtered(self):
        data = _pansou_payload("别的剧 全12集 1080p")
        self.assertEqual(core.candidates_from_response(data, "逆徒 漫剧"), [])

    def test_loose_keeps_everything(self):
        data = _pansou_payload("别的剧 全12集 1080p", "逆徒 全62集 1080p")
        self.assertEqual(len(core.candidates_from_response(data, "逆徒 漫剧", loose=True)), 2)


class AllResultsTests(unittest.TestCase):
    def test_dumps_unfiltered_rows_sorted_by_file_count(self):
        cfg = {"kuaisou_enabled": False,
               "internal_search_services": [{"url": "http://pansou.local"}],
               "search_services": [], "request_timeout": 5, "qualities": ["2160p"]}
        payload = {"data": {"merged_by_type": {"quark": [
            {"note": "别的剧 全 3 集 720p", "url": "https://pan.quark.cn/s/a", "file_count": 3},
            {"note": "逆徒 全 62 集 480p", "url": "https://pan.quark.cn/s/b", "file_count": 62},
        ]}}}
        with mock.patch.object(core, "http_json", return_value=payload) as http:
            rows, error = core.all_results("逆徒 漫剧", cfg)
        self.assertEqual(error, "")
        self.assertEqual([x["file_count"] for x in rows], [62, 3])
        # 原串和剥掉类型词的片名各查一轮
        self.assertEqual(http.call_count, 2)
        self.assertIn("kw=%E9%80%86%E5%BE%92", http.call_args.args[0])


class KuaisouFuzzyTests(unittest.TestCase):
    def test_catalog_entry_with_suffix_is_accepted(self):
        entry = {"title": "逆徒（漫剧）", "douban_id": "123", "resource_count": 4}
        item = {"title": "逆徒（漫剧）", "episodes_count": 0, "resources": [
            {"share_url": "https://pan.quark.cn/s/xyz", "quality": "1080p"}]}
        with mock.patch.object(kuaisou, "_search_catalog", return_value=[entry]), \
             mock.patch.object(kuaisou, "_item", return_value=item):
            rows = kuaisou.search("逆徒 漫剧", "", {"kuaisou_cache_seconds": 1})
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["pan_type"], "quark")


if __name__ == "__main__":
    unittest.main()
