from __future__ import annotations

import time
import unittest
from unittest import mock

import account


class AccountProfileTests(unittest.TestCase):
    def setUp(self):
        account.forget()
        account.CACHE.clear()
        account.LOCKS.clear()

    def tearDown(self):
        account.forget()
        account.CACHE.clear()
        account.LOCKS.clear()

    def test_clean_fields(self):
        value = account._profile("  测试\n账号  ", "http://image.quark.cn/avatar/1.jpg")
        self.assertEqual(value["name"], "测试账号")
        self.assertTrue(value["avatar"].startswith("https://image.quark.cn/"))
        self.assertEqual(account._clean_avatar("javascript:alert(1)"), "")
        self.assertEqual(len(account._clean_name("x" * 60)), 40)

    def test_profile_is_cached_and_unbound_is_empty(self):
        with mock.patch.object(account, "fetch_profile", return_value={"name": "夸克用户", "avatar": ""}) as fetch:
            self.assertEqual(account.profile("quark", True)["name"], "夸克用户")
            self.assertEqual(account.profile("quark", True)["name"], "夸克用户")
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(account.profile("quark", False), {"name": "", "avatar": ""})

    def test_profiles_only_queries_authorized_drives(self):
        with mock.patch.object(account, "fetch_profile", side_effect=lambda drive: {"name": drive, "avatar": ""}) as fetch:
            values = account.profiles({"quark": True, "baidu": False, "guangya": True})
        self.assertEqual(set(values), {"quark", "guangya"})
        self.assertEqual(fetch.call_count, 2)

    def test_forget_allows_new_account_profile(self):
        with mock.patch.object(account, "fetch_profile", side_effect=[{"name": "旧账号", "avatar": ""},
                                                                    {"name": "新账号", "avatar": ""}]):
            self.assertEqual(account.profile("quark", True)["name"], "旧账号")
            account.forget("quark")
            self.assertEqual(account.profile("quark", True)["name"], "新账号")

    def test_empty_result_uses_short_cache(self):
        with mock.patch.object(account, "fetch_profile", return_value={"name": "", "avatar": ""}) as fetch:
            account.profile("baidu", True)
            account.profile("baidu", True)
            self.assertEqual(fetch.call_count, 1)
            account.CACHE["baidu"] = (time.time() - account.FAIL_TTL - 1, {"name": "", "avatar": ""})
            account.profile("baidu", True)
            self.assertEqual(fetch.call_count, 2)


if __name__ == "__main__":
    unittest.main()
