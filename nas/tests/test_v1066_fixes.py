"""1.0.66：GitHub issue #1 / #2 修复回归。

- issue #2 夸克本地下载：新版设备指纹让 web-grey-id 同时挂在 pan.quark.cn 和 .quark.cn，
  requests 收到 httpx.Cookies 时在同一名字上抛 CookieConflict → 下载请求改传按域名去重后的普通 dict。
- issue #2 光鸭授权：官方客户端 1.0.3 的 credentials.json 是 backend 嵌套结构（或 secret-service 条目），
  has_credentials 只认顶层 accessToken → 扫码授权成功也一直显示未授权。
- issue #1 同名剧：追剧默认不同步同名剧（same_name_sync=False）。快搜目录兜底只认同一个豆瓣条目；
  Pansou 等没有豆瓣编号的候选，在豆瓣存在同名不同作品时直接剔除；开启 same_name_sync 恢复旧行为。
"""
from __future__ import annotations

import gc
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import requests

import core
import gy_share
import kuaisou
from drives.quark_cli import QuarkClient


class QuarkDownloadCookieTests(unittest.TestCase):
    def _client(self):
        client = QuarkClient(cookie="__pus=test")
        client.client.cookies.set("web-grey-id", "pan-value", domain="pan.quark.cn")
        client.client.cookies.set("web-grey-id", "root-value", domain=".quark.cn")
        return client

    def test_download_cookies_dedupe_same_name_by_host(self):
        client = self._client()
        # 旧写法：httpx.Cookies 交给 requests，同名多域直接 CookieConflict
        with self.assertRaises(Exception) as ctx:
            requests.cookies.cookiejar_from_dict(client.client.cookies)
        self.assertIn("web-grey-id", str(ctx.exception))
        # 新写法：按下载 URL 主机只留最匹配的一份
        pan = client._download_cookies("https://pan.quark.cn/file")
        self.assertEqual(pan["web-grey-id"], "pan-value")
        self.assertEqual(pan["__pus"], "test")
        dl = client._download_cookies("https://dl-pc-zb.quark.cn/file")
        self.assertEqual(dl["web-grey-id"], "root-value")
        jar = requests.cookies.cookiejar_from_dict(dl)
        self.assertEqual(jar.get("web-grey-id"), "root-value")

    def test_probe_and_single_download_pass_plain_cookie_dict(self):
        client = self._client()
        captured = []

        class ProbeResp:
            status_code = 206
            headers = {"Content-Range": "bytes 0-0/1024"}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        class FullResp:
            status_code = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def raise_for_status(self):
                pass

            def iter_content(self, size):
                yield b"hello"

        responses = [ProbeResp(), FullResp()]

        def fake_get(url, headers=None, cookies=None, **kwargs):
            captured.append(cookies)
            return responses.pop(0)

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
            target = Path(temp) / "single.bin"
            with mock.patch("requests.get", side_effect=fake_get):
                self.assertEqual(client._probe_download("https://dl-pc-zb.quark.cn/f"), 1024)
                client._single_download("https://dl-pc-zb.quark.cn/f", str(target), 5, None)
            self.assertEqual(target.read_bytes(), b"hello")
        self.assertEqual(len(captured), 2)
        for cookies in captured:
            self.assertIsInstance(cookies, dict)
            self.assertEqual(cookies.get("web-grey-id"), "root-value")

    def test_parallel_download_passes_plain_cookie_dict(self):
        client = self._client()
        payload = b"0123456789abcdef"
        captured = []

        class RangeResp:
            status_code = 206

            def __init__(self, data):
                self.data = data

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def iter_content(self, size):
                yield self.data

        def fake_get(url, headers=None, cookies=None, **kwargs):
            captured.append(cookies)
            start, end = (int(x) for x in re.search(r"bytes=(\d+)-(\d+)", headers["Range"]).groups())
            return RangeResp(payload[start:end + 1])

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp, \
                mock.patch.object(client, "split_ranges", return_value=[(0, 7), (8, 15)]), \
                mock.patch("requests.get", side_effect=fake_get):
            target = Path(temp) / "parallel.bin"
            ok = client._parallel_download("https://dl-pc-zb.quark.cn/f", str(target), len(payload), 2, None)
            self.assertTrue(ok)
            self.assertEqual(target.read_bytes(), payload)
        self.assertTrue(captured)
        self.assertTrue(all(isinstance(cookies, dict) for cookies in captured))
        self.assertTrue(all(cookies.get("web-grey-id") == "root-value" for cookies in captured))


class GuangyaCredentialRecordTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.temp.name)
        self.saved = {k: getattr(core, k) for k in ("HOME_DIR", "DATA_DIR", "DB_FILE", "CONFIG_FILE", "AUTH_FILE")}
        core.HOME_DIR = self.root
        core.DATA_DIR = self.root / "data"
        core.DB_FILE = core.DATA_DIR / "test.db"
        core.CONFIG_FILE = self.root / "config.json"
        core.AUTH_FILE = core.DATA_DIR / "auth" / "cookies.json"
        self.account = core.DATA_DIR / "auth" / "guangya-state" / "agents" / ("a" * 64) / "account"
        self.account.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        for key, value in self.saved.items():
            setattr(core, key, value)
        gc.collect()
        self.temp.cleanup()

    def _write(self, obj, name="credentials.json"):
        path = self.account / name
        if obj is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        return path

    def test_linux_file_backend_nested_credentials_is_authorized(self):
        self._write({"version": 1, "generation": 3, "backend": "file",
                     "credentials": {"accessToken": "at", "refreshToken": "rt", "accountId": "acc"}})
        self.assertTrue(gy_share.has_credentials())

    def test_revoked_pending_or_empty_records_are_not_authorized(self):
        self._write({"version": 1, "generation": 3, "backend": "revoked"})
        self.assertFalse(gy_share.has_credentials())
        self._write({"version": 1, "generation": 3, "backend": "file", "credentials": {}})
        self.assertFalse(gy_share.has_credentials())
        self._write({"version": 1, "generation": 3, "backend": "secret-service",
                     "entry": "123e4567-e89b-12d3-a456-426614174000", "pending": True})
        self.assertFalse(gy_share.has_credentials())
        self._write(None)
        self.assertFalse(gy_share.has_credentials())

    def test_secret_service_legacy_flat_and_logged_out_marker(self):
        self._write({"version": 1, "generation": 4, "backend": "secret-service",
                     "entry": "123e4567-e89b-12d3-a456-426614174000"})
        self.assertTrue(gy_share.has_credentials())
        self._write({"version": 1, "generation": 4, "backend": "secret-service", "entry": "not-a-uuid"})
        self.assertFalse(gy_share.has_credentials())
        self._write({"accessToken": "legacy-token"})
        self.assertTrue(gy_share.has_credentials())
        (self.account / "credentials.json.logged-out").write_text("logged-out\n", encoding="utf-8")
        self.assertFalse(gy_share.has_credentials())
        (self.account / "credentials.json.logged-out").unlink()

    def test_dpapi_record_and_logged_out_marker(self):
        self._write({"version": 1, "protected": "BASE64CIPHER"}, name="credentials.dpapi.json")
        self.assertTrue(gy_share.has_credentials())
        (self.account / "credentials.dpapi.json.logged-out").write_text("logged-out\n", encoding="utf-8")
        self.assertFalse(gy_share.has_credentials())


class SameNameSyncTests(unittest.TestCase):
    def setUp(self):
        kuaisou._CACHE.clear()
        core._DOUBAN_CONFLICT_CACHE.clear()

    def _cfg(self, **extra):
        return dict({"source_drives": ["quark"], "target_drive": "quark",
                     "qualities": ["1080p"], "search_services": ["http://pansou"],
                     "kuaisou_enabled": True, "ai_clean_enabled": False,
                     "request_timeout": 10}, **extra)

    @staticmethod
    def _resource(link):
        return {"quality": "1080p", "pan_type": "quark", "share_url": link,
                "coverage": {"ep_max": 30}}

    def test_kuaisou_catalog_fallback_rejects_other_same_title_douban_entry(self):
        chosen = {"title": "繁花", "resources": []}
        other = {"title": "繁花", "douban_id": "999",
                 "resources": [self._resource("https://pan.quark.cn/s/other")]}
        catalog = [{"title": "繁花", "douban_id": "999", "has_resources": True, "resource_count": 1}]
        with mock.patch.object(kuaisou, "_item", side_effect=[chosen, other]), \
                mock.patch.object(kuaisou, "_search_catalog", return_value=catalog):
            rows = kuaisou.search("繁花", "111", {"kuaisou_cache_seconds": 30})
        self.assertEqual(rows, [])
        kuaisou._CACHE.clear()
        with mock.patch.object(kuaisou, "_item", side_effect=[chosen, other]), \
                mock.patch.object(kuaisou, "_search_catalog", return_value=catalog):
            rows = kuaisou.search("繁花", "111", {"kuaisou_cache_seconds": 30, "same_name_sync": True})
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["douban_id"], "999")

    def test_kuaisou_catalog_fallback_accepts_same_douban_id(self):
        chosen = {"title": "繁花", "resources": []}
        same = {"title": "繁花", "douban_id": "111",
                "resources": [self._resource("https://pan.quark.cn/s/same")]}
        catalog = [{"title": "繁花", "douban_id": "111", "has_resources": True, "resource_count": 1}]
        with mock.patch.object(kuaisou, "_item", side_effect=[chosen, same]), \
                mock.patch.object(kuaisou, "_search_catalog", return_value=catalog):
            rows = kuaisou.search("繁花", "111", {"kuaisou_cache_seconds": 30})
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["douban_id"], "111")
        self.assertEqual(rows[0]["share_url"], "https://pan.quark.cn/s/same")

    def test_douban_same_title_conflict_only_counts_same_title_other_entry(self):
        rows = [{"id": "111", "title": "繁花", "kind": "tv"},
                {"id": "222", "title": "繁花", "kind": "movie"}]
        core._DOUBAN_CONFLICT_CACHE.clear()
        with mock.patch.object(core, "douban_search", return_value=rows):
            self.assertTrue(core.douban_same_title_conflict("繁花", "111"))
        core._DOUBAN_CONFLICT_CACHE.clear()
        with mock.patch.object(core, "douban_search", return_value=[{"id": "111", "title": "繁花", "kind": "tv"}]):
            self.assertFalse(core.douban_same_title_conflict("繁花", "111"))

    @staticmethod
    def _row(source, douban_id=""):
        return {"signature": f"quark:{source}", "pan_type": "quark",
                "share_url": f"https://pan.quark.cn/s/{source}", "passcode": "",
                "raw_title": f"繁花 {source} 1080p 全30集", "quality": "1080p",
                "coverage": [{"season": 1, "start": 1, "end": 30}], "size_bytes": 100,
                "source": source, "source_label": source, "douban_id": douban_id}

    def test_aggregate_search_drops_same_name_candidates_by_default(self):
        ks_rows = [self._row("kuaisou", "111"), self._row("kuaisou-other", "999")]
        pan_rows = [self._row("pansou:meitizy")]
        with mock.patch("kuaisou.search", return_value=ks_rows), \
                mock.patch.object(core, "search_one", return_value=pan_rows), \
                mock.patch.object(core, "douban_same_title_conflict", return_value=True):
            rows, meta = core.aggregate_search("繁花", self._cfg(), True, douban_id="111")
        self.assertEqual([r["source"] for r in rows], ["kuaisou"])
        self.assertEqual(meta["same_name_dropped"], 2)

    def test_same_name_sync_switch_restores_old_behavior(self):
        ks_rows = [self._row("kuaisou", "111"), self._row("kuaisou-other", "999")]
        pan_rows = [self._row("pansou:meitizy")]
        with mock.patch("kuaisou.search", return_value=ks_rows), \
                mock.patch.object(core, "search_one", return_value=pan_rows), \
                mock.patch.object(core, "douban_same_title_conflict", return_value=True):
            rows, meta = core.aggregate_search("繁花", self._cfg(same_name_sync=True), True, douban_id="111")
        self.assertEqual(len(rows), 3)
        self.assertEqual(meta["same_name_dropped"], 0)

    def test_unlabelled_candidate_kept_when_no_same_title_conflict(self):
        with mock.patch.object(core, "douban_same_title_conflict", return_value=False):
            self.assertTrue(core.candidate_matches_douban({"share_url": "https://pan.quark.cn/s/x"}, "111", "繁花", True))
        with mock.patch.object(core, "douban_same_title_conflict", return_value=True):
            self.assertFalse(core.candidate_matches_douban({"share_url": "https://pan.quark.cn/s/x"}, "111", "繁花", True))
            self.assertTrue(core.candidate_matches_douban({"douban_id": "999"}, "111", "繁花", False))


if __name__ == "__main__":
    unittest.main()