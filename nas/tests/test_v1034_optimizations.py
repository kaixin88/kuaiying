"""Regression tests for 1.0.34 optimizations:
1. Strict quality selection (no unselected 4K ranked first or auto-picked).
2. Non-blocking cloud transfers while slow NAS downloads are running.
3. Clear '转存完成' visibility across transfer & two-phase download jobs.
4. Accurate search states (no premature '没片源' before search / auth / service ready).
5. Incremental episode download, fast large-file manifest, isolated job delete, and loop guards.
"""
from __future__ import annotations

import gc
import json
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.request
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import core
import downloads
import jobs
import library
import localfiles
import web


class V1034Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.temp.name)
        self.saved = {k: getattr(core, k) for k in ("HOME_DIR", "DATA_DIR", "DB_FILE", "CONFIG_FILE", "AUTH_FILE")}
        self.saved_token = web.TOKEN_FILE
        core.HOME_DIR = self.root
        core.DATA_DIR = self.root / "data"
        core.DB_FILE = core.DATA_DIR / "test.db"
        core.CONFIG_FILE = self.root / "config.json"
        core.AUTH_FILE = core.DATA_DIR / "auth" / "cookies.json"
        web.TOKEN_FILE = core.DATA_DIR / "ui-token.txt"
        core.save_config(dict(core.DEFAULT_CONFIG, download_root=str(self.root / "downloads"),
                              verify_links=False, kuaisou_enabled=False))
        core.db_connect().close()
        web.clear_search_state()

    def tearDown(self):
        web.clear_search_state()
        gc.collect()
        for obj in gc.get_objects():
            if isinstance(obj, sqlite3.Connection):
                try:
                    obj.close()
                except Exception:
                    pass
        for k, v in self.saved.items():
            setattr(core, k, v)
        web.TOKEN_FILE = self.saved_token
        self.temp.cleanup()


class QualitySelectionTests(V1034Base):
    def test_default_config_prefers_1080p_without_4k(self):
        self.assertEqual(core.DEFAULT_CONFIG["qualities"], ["1080p"])
        self.assertEqual(core.load_config()["qualities"], ["1080p"])

    def test_pansou_aggregate_keeps_other_qualities_but_ranks_preferred_first(self):
        cfg = dict(core.load_config(), qualities=["1080p"], source_drives=["quark"],
                   internal_search_services=["http://pansou.local"])
        pansou_rows = [
            {"signature": "quark:4k", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/4k",
             "raw_title": "测试剧 4K臻彩 全24集", "quality": core.quality_of("测试剧 4K臻彩 全24集"),
             "coverage": [{"season": 1, "start": 1, "end": 24}], "size_bytes": 0, "file_count": 24},
            {"signature": "quark:dual", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/dual",
             "raw_title": "测试剧 【4K+1080】全24集", "quality": core.quality_of("测试剧 【4K+1080】全24集"),
             "coverage": [{"season": 1, "start": 1, "end": 24}], "size_bytes": 0, "file_count": 48},
            {"signature": "quark:1080", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/1080",
             "raw_title": "测试剧 1080p 全24集", "quality": "1080p",
             "coverage": [{"season": 1, "start": 1, "end": 24}], "size_bytes": 0, "file_count": 24},
        ]
        with mock.patch.object(core, "search_one", return_value=pansou_rows):
            rows, meta = core.aggregate_search("测试剧", cfg, with_meta=True)
        # 1.0.52：清晰度只是偏好——1080p 排第一，4K/双版本包保留在后面兜底，不再被过滤掉。
        self.assertEqual(rows[0]["signature"], "quark:1080")
        self.assertEqual(set(r["signature"] for r in rows), {"quark:1080", "quark:4k", "quark:dual"})
        self.assertEqual(meta["filtered_quality"], 0)

    def test_user_quality_order_puts_1080p_before_2160p_when_both_checked(self):
        cfg = dict(core.load_config(), qualities=["1080p", "2160p"], source_drives=["quark"],
                   internal_search_services=["http://pansou.local"])
        pansou_rows = [
            {"signature": "quark:4k", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/4k",
             "raw_title": "测试剧 2160p 全10集", "quality": "2160p",
             "coverage": [{"season": 1, "start": 1, "end": 10}], "size_bytes": 0, "file_count": 10},
            {"signature": "quark:1080", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/1080",
             "raw_title": "测试剧 1080p 全10集", "quality": "1080p",
             "coverage": [{"season": 1, "start": 1, "end": 10}], "size_bytes": 0, "file_count": 10},
        ]
        with mock.patch.object(core, "search_one", return_value=pansou_rows):
            rows = core.aggregate_search("测试剧", cfg)
        self.assertEqual([r["quality"] for r in rows], ["1080p", "2160p"])

    def test_size_tier_ranks_before_quality_when_both_selected(self):
        """用户要求：1.5GB/集以上降分；即使 1080p 被勾选，过大也应让位给正常体积的 2160p。"""
        cfg = dict(core.load_config(), qualities=["1080p", "2160p"], source_drives=["quark"],
                   internal_search_services=["http://pansou.local"])
        rows = [
            {"signature": "quark:huge1080", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/huge",
             "raw_title": "体积测试剧 1080p 全10集", "quality": "1080p",
             "coverage": [{"season": 1, "start": 1, "end": 10}],
             "size_bytes": 30 * 1024 ** 3, "file_count": 10},
            {"signature": "quark:normal4k", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/normal",
             "raw_title": "体积测试剧 2160p 全10集", "quality": "2160p",
             "coverage": [{"season": 1, "start": 1, "end": 10}],
             "size_bytes": 12 * 1024 ** 3, "file_count": 10},
        ]
        with mock.patch.object(core, "search_one", return_value=rows):
            got = core.aggregate_search("体积测试剧", cfg)
        self.assertEqual([r["signature"] for r in got], ["quark:normal4k", "quark:huge1080"])

    def test_unknown_size_4k_does_not_outrank_known_1080(self):
        """线上复现：4K 没标大小、快搜 1080 标了 25GB，4K 不能因为“未知”排第一。"""
        cfg = dict(core.load_config(), qualities=["1080p", "2160p"], source_drives=["quark"],
                   internal_search_services=["http://pansou.local"])
        rows = [
            {"signature": "pansou:4k", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/4k",
             "raw_title": "蒸蒸日上 全22集 4K高清", "quality": "2160p",
             "coverage": [{"season": 1, "start": 1, "end": 22}],
             "size_bytes": 0, "file_count": 0},
            {"signature": "kuaisou:1080", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/1080",
             "raw_title": "蒸蒸日上 1080p 更新至 22 集", "quality": "1080p",
             "coverage": None, "size_bytes": 25 * 1024 ** 3, "file_count": 14},
        ]
        with mock.patch.object(core, "search_one", return_value=rows):
            got = core.aggregate_search("蒸蒸日上", cfg)
        self.assertEqual([r["signature"] for r in got], ["kuaisou:1080", "pansou:4k"])

    def test_auto_follow_falls_back_to_other_quality_only_when_no_preferred(self):
        """1.0.52：勾选清晰度只是偏好——只有 4K 时照常下载；有未标/偏好清晰度时仍优先它。"""
        sub_id = core.add_subscription("追剧不选4K", ["1080p"], "quark")
        row = core.db_connect().execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
        only_4k = [
            {"signature": "quark:4k", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/4k",
             "passcode": "", "raw_title": "追剧不选4K 4K更至9", "quality": "2160p",
             "coverage": [{"season": 1, "start": 1, "end": 9}]},
        ]
        picked = []

        def fake_save(drive, item, title, cfg):
            picked.append(item["signature"])
            with closing(core.db_connect()) as db:
                for ep in range(1, 10):
                    db.execute("""INSERT OR IGNORE INTO subscription_files(subscription_id,location,drive,path,name,episode)
                                  VALUES (?,'cloud','quark',?,?,?)""",
                               (sub_id, f"/s/E{ep}.mp4", f"E{ep}.mp4", ep))
            return {"drive": drive, "folder": "/快影自动追剧/追剧不选4K"}

        # Case 1: 只有 4K → 不再空等，直接转存 4K（否则每轮反复搜索、永远下不了）
        with mock.patch.object(core, "aggregate_search", return_value=(only_4k, {"filtered_quality": 0})), \
             mock.patch.object(core, "save_to_drive", side_effect=fake_save):
            res = core.run_subscription(row, core.load_config())
        self.assertEqual(res["saved"], 1)
        self.assertEqual(picked, ["quark:4k"])

        # Case 2: 4K 与未标/1080p 同时存在 → 优先未标/勾选清晰度，4K 只是靠后
        sub2 = core.add_subscription("追剧有1080", ["1080p"], "quark")
        row2 = core.db_connect().execute("SELECT * FROM subscriptions WHERE id=?", (sub2,)).fetchone()
        picked.clear()
        mixed = [
            {"signature": "quark:4k", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/4k2",
             "passcode": "", "raw_title": "追剧有1080 4K更至9", "quality": "2160p",
             "coverage": [{"season": 1, "start": 1, "end": 9}]},
            {"signature": "quark:plain", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/plain",
             "passcode": "", "raw_title": "追剧有1080 更新至9集", "quality": None,
             "coverage": [{"season": 1, "start": 1, "end": 9}]},
        ]

        def fake_save2(drive, item, title, cfg):
            picked.append(item["signature"])
            with closing(core.db_connect()) as db:
                for ep in range(1, 10):
                    db.execute("""INSERT OR IGNORE INTO subscription_files(subscription_id,location,drive,path,name,episode)
                                  VALUES (?,'cloud','quark',?,?,?)""",
                               (sub2, f"/s/E{ep}.mp4", f"E{ep}.mp4", ep))
            return {"drive": drive, "folder": "/快影自动追剧/追剧有1080"}

        with mock.patch.object(core, "aggregate_search", return_value=(mixed, {})), \
             mock.patch.object(core, "save_to_drive", side_effect=fake_save2):
            res2 = core.run_subscription(row2, core.load_config())
        self.assertEqual(res2["saved"], 1)
        self.assertEqual(picked, ["quark:plain"])

    def test_library_dedupe_respects_user_selected_quality(self):
        files = [
            {"fid": "f4k", "drive": "quark", "name": "S01E01.2160p.mkv", "season": 1, "episode": 1,
             "quality": "2160p", "size": 3000},
            {"fid": "f1080", "drive": "quark", "name": "S01E01.1080p.mkv", "season": 1, "episode": 1,
             "quality": "1080p", "size": 800},
        ]
        keep, removed = library._dedupe(files, preferred_qualities=["1080p"])
        self.assertEqual([x["fid"] for x in keep], ["f1080"])
        self.assertEqual([x["fid"] for x in removed], ["f4k"])


class NonBlockingTransferAndStatusTests(V1034Base):
    def _cand(self, slug: str, quality: str = "1080p", end: int = 5) -> dict:
        return {"title": "并发测试剧", "raw_title": f"并发测试剧 {quality} 更新至{end}集",
                "quality": quality, "pan_type": "quark",
                "share_url": f"https://pan.quark.cn/s/{slug}", "passcode": "",
                "coverage": [{"season": 1, "start": 1, "end": end}]}

    def test_slow_download_never_blocks_transfer_or_cloud_phase_of_next_download(self):
        dl_root = str(self.root / "downloads")
        dl1 = core.create_transfer_job(self._cand("slow4k"), "慢速下载剧", "download", "quark", False, dl_root)
        tr2 = core.create_transfer_job(self._cand("fasttr"), "秒存剧", "transfer", "quark", False)
        dl3 = core.create_transfer_job(self._cand("nextdl"), "第二部下载剧", "download", "quark", False, dl_root)

        dl1_downloading = threading.Event()
        release_dl1 = threading.Event()
        dl3_transferred = threading.Event()

        def fake_save(drive, candidate, title, cfg):
            folder = f"/快影自动追剧/{title}"
            return {"drive": drive, "folder": folder, "share_url": "", "passcode": ""}

        def fake_download(drive, folder, root, title, progress):
            target = downloads._destination(root, title)
            (target / "E01.mp4").write_bytes(b"video")
            if "慢速下载剧" in title:
                progress(10, 100, "E01.mp4")
                dl1_downloading.set()
                release_dl1.wait(5)
            return localfiles.save_manifest(target, [{"id": title, "relative": "E01.mp4", "size": 5}])

        with mock.patch.object(core, "save_to_drive", side_effect=fake_save), \
             mock.patch.object(downloads, "download_remote", side_effect=fake_download):
            t1 = threading.Thread(target=jobs.run_job, args=(dl1,))
            t1.start()
            self.assertTrue(dl1_downloading.wait(3))

            # While dl1 holds DOWNLOAD_LOCK:
            # 1) Pure transfer job completes immediately without waiting!
            t0 = time.monotonic()
            jobs.run_job(tr2)
            self.assertLess(time.monotonic() - t0, 1.0)
            tr2_state = core.get_transfer_job(tr2)
            self.assertEqual(tr2_state["status"], "completed")
            self.assertTrue(tr2_state["transfer_done"])
            self.assertEqual(tr2_state["status_label"], "转存完成")

            # 2) Second download job ALSO finishes its cloud transfer immediately and exposes transfer_done=True!
            t3 = threading.Thread(target=jobs.run_job, args=(dl3,))
            t3.start()
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                s3 = core.get_transfer_job(dl3)
                if s3 and s3["transfer_done"] and s3["status"] == "queued":
                    dl3_transferred.set()
                    break
                time.sleep(0.05)
            self.assertTrue(dl3_transferred.is_set())
            s3 = core.get_transfer_job(dl3)
            self.assertEqual(s3["status_label"], "转存完成 · 等待下载")
            self.assertIn("转存完成", s3["message"])

            # Release slow download #1 -> #3 finishes cleanly
            release_dl1.set()
            t1.join(3)
            t3.join(3)

        self.assertEqual(core.get_transfer_job(dl1)["status_label"], "下载完成")
        self.assertEqual(core.get_transfer_job(dl3)["status_label"], "下载完成")

    def test_slow_transferring_job_does_not_block_ready_fetch_slot(self):
        # Job 1 is still stuck in 'transferring' (remote_folder='')
        j1 = core.create_transfer_job(self._cand("stuck"), "卡转存", "download", "quark", False, str(self.root / "downloads"))
        core.update_transfer_job(j1, status="transferring", remote_folder="")
        # Job 2 is a ready fetch job -> must acquire DOWNLOAD_LOCK immediately without waiting for j1!
        j2 = core.create_transfer_job({"pan_type": "quark", "share_url": "/快影自动追剧/a.mp4", "quality": "file"},
                                      "直接拉取", "fetch", "quark", False, str(self.root / "downloads"))
        self.assertTrue(jobs._wait_download_slot(j2))
        downloads.DOWNLOAD_LOCK.release()


class IncrementalAndSafetyBugfixTests(V1034Base):
    def test_incremental_subscription_download_skips_owned_local_episodes_and_4k_subdir(self):
        sub_id = core.add_subscription("增量剧", ["1080p"], "quark")
        dl_root = core.download_root_path()
        prev_dir = dl_root / "增量剧 1080p"
        prev_dir.mkdir(parents=True)
        ep1 = prev_dir / "S01E01.mp4"
        ep1.write_bytes(b"ep1data")
        localfiles.save_manifest(prev_dir, [{"id": "1", "relative": "S01E01.mp4", "size": 7}])
        with closing(core.db_connect()) as db:
            db.execute("""INSERT INTO subscription_files(subscription_id,location,drive,path,name,season,episode,size_bytes)
                          VALUES (?,'local','nas',?,'S01E01.mp4',1,1,7)""", (sub_id, str(ep1)))

        job_id = core.create_transfer_job(
            {"pan_type": "quark", "share_url": "https://pan.quark.cn/s/inc", "quality": "1080p"},
            "增量剧", "download", "quark", False, str(dl_root), subscription_id=sub_id)
        downloads.set_job(core.get_transfer_job(job_id))
        try:
            remote_files = [
                {"id": "f1", "relative": "1080P/S01E01.mp4", "size": 100},
                {"id": "f2", "relative": "1080P/S01E02.mp4", "size": 200},
                {"id": "f4k", "relative": "4K臻彩/S01E02.2160p.mp4", "size": 900},
                {"id": "ad", "relative": "关注频道.url", "size": 12},
            ]
            filtered, shortcut = downloads._filter_subscription_files(remote_files)
            self.assertIsNone(shortcut)
            self.assertEqual([x["id"] for x in filtered], ["f2"])
        finally:
            downloads.set_job(None)

    def test_sampled_fingerprint_for_large_files_and_manual_download_skips_oversize_delete(self):
        folder = core.download_root_path() / "大文件校验"
        folder.mkdir(parents=True)
        big = folder / "movie.mkv"
        with mock.patch.object(localfiles, "FAST_HASH_THRESHOLD", 1024), \
             mock.patch.object(localfiles, "FAST_HASH_SAMPLE", 128):
            big.write_bytes(b"A" * 2048)
            manifest = localfiles.save_manifest(folder, [{"id": "m1", "relative": "movie.mkv", "size": 2048}])
            self.assertTrue(manifest["verified"])
            data = localfiles.read_json(folder / localfiles.MANIFEST)
            self.assertTrue(data["files"][0]["sha256"].startswith("sample256:"))
            # Force mtime mismatch to trigger sampled hash verification
            data["files"][0]["mtime_ns"] = 1
            core.atomic_json(folder / localfiles.MANIFEST, data)
            self.assertTrue(localfiles.verify_manifest(folder))
            # Mutate middle byte -> must fail verification
            raw = bytearray(big.read_bytes())
            raw[1024] = ord("Z")
            big.write_bytes(bytes(raw))
            self.assertFalse(localfiles.verify_manifest(folder))

        # Manual download (subscription_id=None) of 8GB movie is NOT deleted by oversize check
        cand = {"title": "手动蓝光电影", "raw_title": "手动蓝光电影 1080p", "quality": "1080p",
                "pan_type": "quark", "share_url": "https://pan.quark.cn/s/manual8g", "passcode": ""}
        manual_job = core.create_transfer_job(cand, "手动蓝光电影", "download", "quark", False,
                                              str(core.download_root_path()), subscription_id=None)

        def fake_dl(drive, remote_folder, root, title, progress):
            d = downloads._destination(root, title)
            (d / "film.mkv").write_bytes(b"ok")
            return localfiles.save_manifest(d, [{"id": "1", "relative": "film.mkv", "size": 2}])

        with mock.patch.object(core, "save_to_drive", return_value={"folder": "/快影自动追剧/NAS下载/手动蓝光电影"}), \
             mock.patch.object(downloads, "inspect_remote", return_value={"bytes": 8 * 1024 ** 3, "episodes": 0, "files": 1}) as inspect_mock, \
             mock.patch.object(downloads, "cleanup_remote") as cleanup_mock, \
             mock.patch.object(downloads, "download_remote", side_effect=fake_dl):
            jobs.run_job(manual_job)
        inspect_mock.assert_not_called()
        cleanup_mock.assert_not_called()
        self.assertEqual(core.get_transfer_job(manual_job)["status"], "completed")

    def test_single_job_delete_does_not_wipe_other_subscription_episodes(self):
        sub_id = core.add_subscription("多集保护剧", ["1080p"], "quark")
        dl_root = core.download_root_path()
        dir1, dir2 = dl_root / "batch1", dl_root / "batch2"
        dir1.mkdir(parents=True)
        dir2.mkdir(parents=True)
        (dir1 / "E01.mp4").write_bytes(b"111")
        (dir2 / "E02.mp4").write_bytes(b"222")
        with closing(core.db_connect()) as db:
            db.execute("INSERT INTO subscription_files(subscription_id,location,drive,path,name,episode) VALUES (?,'local','nas',?,'E01.mp4',1)",
                       (sub_id, str(dir1 / "E01.mp4")))
            db.execute("INSERT INTO subscription_files(subscription_id,location,drive,path,name,episode) VALUES (?,'local','nas',?,'E02.mp4',2)",
                       (sub_id, str(dir2 / "E02.mp4")))
        j2 = core.create_transfer_job({"pan_type": "quark", "share_url": "https://pan.quark.cn/s/b2", "quality": "1080p"},
                                      "多集保护剧", "download", "quark", False, str(dl_root), subscription_id=sub_id)
        core.update_transfer_job(j2, status="completed", local_path=str(dir2))
        res = library.delete_job_files(j2, "local")
        self.assertEqual(res["local"], 1)
        self.assertFalse(dir2.exists())
        self.assertTrue((dir1 / "E01.mp4").is_file())
        with closing(core.db_connect()) as db:
            eps = [r[0] for r in db.execute("SELECT episode FROM subscription_files WHERE subscription_id=?", (sub_id,)).fetchall()]
        self.assertEqual(eps, [1])

    def test_local_mode_does_not_infinitely_redownload_exaggerated_share(self):
        sub_id = core.add_subscription("虚标集数剧", ["1080p"], "quark")
        row = core.db_connect().execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
        cfg = dict(core.load_config(), subscription_save_mode="local")
        dl_dir = core.download_root_path(cfg) / "虚标集数剧 1080p"
        dl_dir.mkdir(parents=True)
        for ep in range(1, 5):
            (dl_dir / f"S01E0{ep}.mp4").write_bytes(b"x")
        # Share claims 5 episodes, but actually only had 4 episodes and already completed downloading once!
        cand = {"signature": "quark:exag", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/exag",
                "passcode": "", "raw_title": "虚标集数剧 1080p 更新至5集", "quality": "1080p",
                "coverage": [{"season": 1, "start": 1, "end": 5}]}
        with closing(core.db_connect()) as db:
            db.execute("""INSERT INTO resources(subscription_id,signature,pan_type,share_url,raw_title,quality,
                          coverage_json,availability,content_version,transferred_at)
                          VALUES (?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)""",
                       (sub_id, "quark:exag", "quark", cand["share_url"], cand["raw_title"], "1080p",
                        json.dumps(cand["coverage"]), "active", core.content_version(cand)))
        done_job = core.create_transfer_job(cand, "虚标集数剧", "download", "quark", False,
                                            str(core.download_root_path(cfg)), subscription_id=sub_id)
        core.update_transfer_job(done_job, status="completed", local_path=str(dl_dir))

        with mock.patch.object(core, "aggregate_search", return_value=([cand], {})), \
             mock.patch.object(jobs, "start_job") as start_mock:
            res = core.run_subscription(row, cfg)
        self.assertEqual(res["saved"], 0)
        start_mock.assert_not_called()

    def test_cancel_temp_download_cleans_temp_remote_folder(self):
        cand = {"pan_type": "quark", "share_url": "https://pan.quark.cn/s/tmp", "quality": "1080p"}
        jid = core.create_transfer_job(cand, "取消清临时", "download", "quark", True, str(core.download_root_path()))
        temp_folder = f"{jobs.TEMP_REMOTE_ROOT}/取消清临时 · 临时下载 {jid} 1080p"
        core.update_transfer_job(jid, status="queued", remote_folder=temp_folder)
        with mock.patch.object(downloads, "cleanup_remote") as clean_remote:
            canceled = jobs.cancel_job(jid)
        clean_remote.assert_called_once_with("quark", temp_folder)
        self.assertEqual(canceled["cleanup_status"], "done")
        self.assertIn("已清理临时网盘转存", canceled["message"])


class DuplicatePreventionTests(V1034Base):
    def test_open_ended_coverage_is_capped_to_episode_total(self):
        item = {"coverage": [{"season": 1, "start": 1, "end": 999}]}
        owned = {}
        core._merge_coverage(owned, item, 22)
        self.assertEqual(owned[1], set(range(1, 23)))
        self.assertTrue(core._already_covered(item, owned, 22))
        self.assertFalse(core._already_covered(item, owned))  # 不知道总集数时不能乱判覆盖

    def test_run_subscription_only_submits_one_open_ended_candidate(self):
        """线上复现：全集 999 + 两条无集数候选，不能一次生成下载 14/15/16 三条重复任务。"""
        sub_id = core.add_subscription("蒸蒸日上", ["1080p"], "quark", episode_total=22, media_type="tv")
        cfg = dict(core.load_config(), subscription_save_mode="local",
                   download_root=str(self.root / "downloads"))
        rows = [
            {"signature": "quark:full", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/full",
             "raw_title": "[蒸蒸日上]全集 完结", "quality": "1080p",
             "coverage": [{"season": 1, "start": 1, "end": 999}]},
            {"signature": "quark:plain1", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/plain1",
             "raw_title": "[电视剧]蒸蒸日上", "quality": "1080p", "coverage": []},
            {"signature": "quark:plain2", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/plain2",
             "raw_title": "蒸蒸日上 全集", "quality": "1080p", "coverage": []},
        ]
        with closing(core.db_connect()) as db:
            row = db.execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
        submitted = []

        def fake_start(item, *args, **kwargs):
            submitted.append(item["signature"])
            return {"id": 900 + len(submitted)}

        with mock.patch.object(core, "aggregate_search", return_value=(rows, {})), \
             mock.patch.object(jobs, "start_job", side_effect=fake_start), \
             mock.patch.object(core, "reconcile_local", create=True):
            result = core.run_subscription(row, cfg)
        self.assertEqual(submitted, ["quark:full"])
        self.assertEqual(result["saved"], 1)

    def test_full_coverage_stops_before_next_duplicate_candidate(self):
        """已知 22 集时，第一条 1-22 全集的候选提交后立即停止，不再排第二条全集。"""
        sub_id = core.add_subscription("蒸蒸日上", ["1080p"], "quark", episode_total=22, media_type="tv")
        cfg = dict(core.load_config(), subscription_save_mode="local",
                   download_root=str(self.root / "downloads"))
        rows = [
            {"signature": "quark:full1", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/full1",
             "raw_title": "蒸蒸日上 全22集", "quality": "1080p",
             "coverage": [{"season": 1, "start": 1, "end": 22}]},
            {"signature": "quark:full2", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/full2",
             "raw_title": "蒸蒸日上 全集", "quality": "1080p",
             "coverage": [{"season": 1, "start": 1, "end": 999}]},
        ]
        with closing(core.db_connect()) as db:
            row = db.execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
        submitted = []

        def fake_start(item, *args, **kwargs):
            submitted.append(item["signature"])
            return {"id": 900 + len(submitted)}

        with mock.patch.object(core, "aggregate_search", return_value=(rows, {})), \
             mock.patch.object(jobs, "start_job", side_effect=fake_start), \
             mock.patch.object(core, "reconcile_local", create=True):
            result = core.run_subscription(row, cfg)
        self.assertEqual(len(submitted), 1)
        self.assertIn(submitted[0], {"quark:full1", "quark:full2"})
        self.assertEqual(result["saved"], 1)
        with closing(core.db_connect()) as db:
            latest = db.execute("SELECT message FROM activity ORDER BY id DESC LIMIT 1").fetchone()["message"]
        self.assertIn("已提交覆盖全部 22 集", latest)

    def test_next_search_uses_transferred_cloud_coverage(self):
        """第一条全集已转存并排队后，第二次搜索看到云端覆盖 1-22，不能重复再排。"""
        sub_id = core.add_subscription("蒸蒸日上", ["1080p"], "quark", episode_total=22, media_type="tv")
        cfg = dict(core.load_config(), subscription_save_mode="local",
                   download_root=str(self.root / "downloads"))
        first = {"signature": "quark:cloudfull", "pan_type": "quark",
                 "share_url": "https://pan.quark.cn/s/cloudfull", "raw_title": "[蒸蒸日上]全集 完结",
                 "quality": "1080p", "coverage": [{"season": 1, "start": 1, "end": 999}]}
        with closing(core.db_connect()) as db:
            db.execute("""INSERT INTO resources(subscription_id,signature,pan_type,share_url,raw_title,quality,
                          coverage_json,availability,content_version,transferred_at)
                          VALUES (?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)""",
                       (sub_id, first["signature"], "quark", first["share_url"], first["raw_title"], "1080p",
                        json.dumps(first["coverage"]), "active", core.content_version(first)))
            db.commit()
            row = db.execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
        queued = core.create_transfer_job(first, "蒸蒸日上", "download", "quark", False,
                                          str(core.download_root_path(cfg)), subscription_id=sub_id)
        core.update_transfer_job(queued, status="queued")

        with mock.patch.object(core, "aggregate_search") as search, \
             mock.patch.object(jobs, "start_job") as start_mock:
            result = core.run_subscription(row, cfg)
        search.assert_not_called()
        start_mock.assert_not_called()
        self.assertEqual(result["saved"], 0)


class WebSearchStateDistinctionTests(V1034Base):
    def setUp(self):
        super().setUp()
        self.profile_patch = mock.patch.object(web.account, "profiles", return_value={})
        self.profile_patch.start()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.key = web.ui_token()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.profile_patch.stop()
        super().tearDown()

    def post(self, path: str, payload: dict) -> dict:
        req = urllib.request.Request(
            self.base + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Authorization": "Bearer " + self.key, "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def test_search_distinguishes_no_auth_service_error_and_filtered_4k(self):
        # 1. No drive authorized -> search_state == 'no_auth'
        r1 = self.post("/api/search/resources", {"title": "测试剧"})
        self.assertEqual(r1["search_state"], "no_auth")

        core.save_drive_cookie("quark", "__pus=ok")

        # 2. Search service error -> search_state == 'service_error'
        with mock.patch.object(core, "aggregate_search",
                               return_value=([], {"warning": "搜片服务未就绪", "errors": ["timeout"]})):
            r2 = self.post("/api/search/resources", {"title": "报错剧"})
        self.assertEqual(r2["search_state"], "service_error")

        # 3. 1.0.52：只存在 4K、用户只勾 1080p 时，4K 作为兜底照常展示（不再报「已隐藏 4 条」）
        web.clear_search_state()
        row4k = {"signature": "quark:only4k", "pan_type": "quark",
                 "share_url": "https://pan.quark.cn/s/only4k", "passcode": "",
                 "raw_title": "纯4K剧 2160p 更至10集", "quality": "2160p",
                 "coverage": [{"season": 1, "start": 1, "end": 10}], "size_bytes": 0, "file_count": 10}
        with mock.patch.object(core, "aggregate_search",
                               return_value=([row4k], {"filtered_quality": 0, "warning": "", "errors": []})):
            r3 = self.post("/api/search/resources", {"title": "纯4K剧"})
        self.assertEqual(r3["search_state"], "done")
        self.assertEqual(len(r3["results"]), 1)
        self.assertEqual(r3["resource_error"], "")


if __name__ == "__main__":
    unittest.main()
