from __future__ import annotations

import gc
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import core
import gy_share
import kuaisou
import library
import maintenance
from drives.quark_cli import QuarkClient


class FilenameSafetyTests(unittest.TestCase):
    def test_normal_media_names_are_not_partials(self):
        self.assertFalse(maintenance.is_partial("Movie.Part.1.mkv"))
        self.assertFalse(maintenance.is_partial("Series.S01E01.Part.2.mp4"))
        self.assertFalse(maintenance.is_partial("Archive.tmp.mp4"))
        self.assertTrue(maintenance.is_partial("Movie.mkv.part"))
        self.assertTrue(maintenance.is_partial("Movie.mkv.crdownload"))
        self.assertTrue(maintenance.is_partial("Movie.mkv.qkpart"))
        # 分卷号不是集号；没有 SxxExx/第 N 集时不能猜成第 1 集。
        self.assertIsNone(maintenance._episode("Movie.Part.1.mkv"))
        self.assertEqual(maintenance._episode("Series.S01E01.Part.2.mp4"), (1, 1, True))

    def test_chinese_season_and_teens_season_parsing(self):
        self.assertEqual(maintenance._episode("示例.第2季.01.mkv"), (2, 1, True))
        self.assertEqual(maintenance._episode("示例 第二季 01.mkv"), (2, 1, True))
        self.assertEqual(maintenance._episode("示例 第十季 03.mkv"), (10, 3, True))
        self.assertEqual(maintenance._episode("示例 第十二季 05.mkv"), (12, 5, True))
        self.assertEqual(maintenance._episode("示例 第二十一季 第08集.mkv"), (21, 8, True))
        self.assertEqual(maintenance._episode("示例 S02E01.mkv"), (2, 1, True))

    def test_multipart_files_are_not_deduped_or_deleted(self):
        self.assertEqual(maintenance._part("Series.S01E01.Part.1.mkv"), "part1")
        self.assertEqual(maintenance._part("Series.S01E01.Part.2.mkv"), "part2")
        self.assertEqual(maintenance._part("Series S01E01 Pt 1.mp4"), "part1")
        self.assertEqual(maintenance._part("综艺.第10期中.mp4"), "中")
        self.assertEqual(maintenance._part("剧名.S01E01.[中字].mp4"), "")
        self.assertEqual(maintenance._part("剧名.S01E01.[中].mp4"), "")
        self.assertEqual(maintenance._part("Apartment.S01E01.mkv"), "")

        files = [
            {"fid": "1", "name": "Series.S01E01.Part.1.mkv", "season": 1, "episode": 1, "quality": "1080p", "size": 1000},
            {"fid": "2", "name": "Series.S01E01.Part.2.mkv", "season": 1, "episode": 1, "quality": "1080p", "size": 600},
            {"fid": "3", "name": "综艺.第10期上.mp4", "season": 1, "episode": 10, "quality": "1080p", "size": 900},
            {"fid": "4", "name": "综艺.第10期中.mp4", "season": 1, "episode": 10, "quality": "1080p", "size": 850},
            {"fid": "5", "name": "综艺.第10期下.mp4", "season": 1, "episode": 10, "quality": "1080p", "size": 700},
        ]
        keep, removed = library._dedupe(files)
        self.assertEqual(len(keep), 5)
        self.assertEqual(removed, [])

    def test_coverage_aligns_chinese_seasons_across_search_and_library(self):
        self.assertEqual(core.coverage_of("庆余年 第二季 1080p 更新至5集"),
                         [{"season": 2, "start": 1, "end": 5}])
        self.assertEqual(core.coverage_of("乡村爱情 第十六季 全40集"),
                         [{"season": 16, "start": 1, "end": 40}])
        self.assertEqual(core.coverage_of("庆余年 全二季 2019-2024 4K"), [])
        self.assertEqual(core.coverage_label([], "庆余年 全二季 2019-2024 4K"), "全 2 季")
        self.assertEqual(kuaisou._coverage({"ep_max": 5}, "庆余年 第二季"),
                         [{"season": 2, "start": 1, "end": 5}])
        self.assertEqual(kuaisou._coverage({"season": "第二季", "ep_max": 5}, "x"),
                         [{"season": 2, "start": 1, "end": 5}])
        self.assertEqual(kuaisou._coverage({"season": "第2季", "ep_max": 5}, "x"),
                         [{"season": 2, "start": 1, "end": 5}])
        candidate = {"raw_title": "庆余年 第二季 1080p 更新至5集",
                     "coverage": core.coverage_of("庆余年 第二季 1080p 更新至5集")}
        self.assertTrue(core._already_covered(candidate, {2: {1, 2, 3, 4, 5}}))
        self.assertFalse(core._already_covered(candidate, {1: {1, 2, 3, 4, 5}}))


class JobSettlementAndIsolationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.temp.name)
        self.saved = {k: getattr(core, k) for k in ("HOME_DIR", "DATA_DIR", "DB_FILE", "CONFIG_FILE", "AUTH_FILE")}
        core.HOME_DIR = self.root
        core.DATA_DIR = self.root / "data"
        core.DB_FILE = core.DATA_DIR / "test.db"
        core.CONFIG_FILE = self.root / "config.json"
        core.AUTH_FILE = core.DATA_DIR / "auth" / "cookies.json"
        core.save_config(dict(core.DEFAULT_CONFIG, download_root=str(self.root / "downloads")))
        core.db_connect().close()

    def tearDown(self):
        for key, value in self.saved.items():
            setattr(core, key, value)
        gc.collect()
        self.temp.cleanup()

    def test_timeout_preserves_records_and_finished_job_flags(self):
        import housekeeping
        import jobs

        sub_id = core.add_subscription("超时保护剧", ["1080p"], "quark")
        candidate = {"pan_type": "quark", "share_url": "https://pan.quark.cn/s/old",
                     "raw_title": "超时保护剧 1080p", "quality": "1080p"}
        active_id = core.create_transfer_job(candidate, "超时保护剧", "download", "quark", False,
                                             str(self.root / "downloads"), subscription_id=sub_id)
        done_id = core.create_transfer_job(candidate, "已完成剧", "transfer", "quark", False)
        core.update_transfer_job(done_id, status="completed")

        row = core.get_transfer_job(active_id)
        fake_lock = mock.Mock()
        fake_lock.acquire.return_value = False
        with mock.patch.object(jobs, "_job_lock", return_value=fake_lock), \
             mock.patch.object(core, "_clean_job_partials_by_rows") as clean:
            with self.assertRaises(TimeoutError):
                core.settle_job_rows([row], timeout=0)
        clean.assert_not_called()

        with mock.patch.object(core, "settle_job_rows", side_effect=TimeoutError("busy")):
            with self.assertRaises(TimeoutError):
                housekeeping.reset_records("清空", confirm=True)
            with self.assertRaises(TimeoutError):
                core.remove_subscription(sub_id)
        # Active job and subscription remain intact; completed job is NOT marked cancel_requested=1
        self.assertIsNotNone(core.get_transfer_job(active_id))
        self.assertEqual(core.get_transfer_job(done_id)["cancel_requested"], 0)
        self.assertEqual(len(core.list_subscriptions()), 1)

    def test_guangya_paths_follow_core_data_dir(self):
        cred = core.DATA_DIR / "auth" / "guangya-state" / "agents" / "KuaiYing" / "account" / "credentials.json"
        cred.parent.mkdir(parents=True, exist_ok=True)
        cred.write_text('{"accessToken":"tok"}', encoding="utf-8")
        self.assertTrue(gy_share.has_credentials())
        gy_share.clear_local_auth()
        self.assertFalse(gy_share.has_credentials())

    def test_quark_single_download_reuses_200_response_when_range_ignored(self):
        client = QuarkClient(cookie="__pus=test")
        calls = []

        class FakeResp:
            def __init__(self, status_code, body):
                self.status_code = status_code
                self._body = body
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def raise_for_status(self):
                pass
            def iter_content(self, size):
                if isinstance(self._body, Exception):
                    yield b"half"
                    raise self._body
                yield self._body

        responses = [FakeResp(200, ConnectionError("drop")), FakeResp(200, b"full-content")]

        def fake_get(url, headers=None, **kwargs):
            calls.append(dict(headers or {}))
            return responses.pop(0)

        target = self.root / "single.bin"
        with mock.patch("requests.get", side_effect=fake_get), \
             mock.patch("time.sleep"):
            client._single_download("https://dl.quark.example/f", str(target), 12, None)
        self.assertEqual(target.read_bytes(), b"full-content")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1].get("Range"), "bytes=4-")


if __name__ == "__main__":
    unittest.main()
