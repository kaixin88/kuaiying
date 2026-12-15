"""Business regressions for the 2026-12-12 code and logic review."""
from __future__ import annotations

import gc
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

import account
import core
import downloads
import housekeeping
import jobs
import library
import localfiles
import web
import gy_share
import ai
import kuaisou
from baidu_share import Baidu, list_files
from filelock import FileLock
from tests.test_library_baidu import FakeBaidu, entry


class UpgradeCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.temp.name)
        self.old = {key: getattr(core, key) for key in ("HOME_DIR", "DATA_DIR", "DB_FILE", "CONFIG_FILE", "AUTH_FILE")}
        core.HOME_DIR = self.root
        core.DATA_DIR = self.root / "data"
        core.DB_FILE = core.DATA_DIR / "test.db"
        core.CONFIG_FILE = self.root / "config.json"
        core.AUTH_FILE = core.DATA_DIR / "auth" / "cookies.json"
        self.cfg = dict(core.DEFAULT_CONFIG, download_root=str(self.root / "downloads"),
                        verify_links=False, kuaisou_enabled=False, qualities=["1080p"])
        core.save_config(self.cfg)
        core.db_connect().close()
        self.sub_id = core.add_subscription("Review Show", ["1080p"], "quark")

    def tearDown(self):
        for key, value in self.old.items():
            setattr(core, key, value)
        gc.collect()
        self.temp.cleanup()

    def candidate(self, end=1, pan="quark"):
        host = "pan.quark.cn" if pan == "quark" else "pan.baidu.com"
        return {"signature": f"{pan}:review", "pan_type": pan, "share_url": f"https://{host}/s/review",
                "quality": "1080p", "raw_title": f"Review Show 1080p 更新至{end}集",
                "coverage": [{"season": 1, "start": 1, "end": end}], "file_count": end}

    def row(self):
        with closing(core.db_connect()) as db:
            return db.execute("SELECT * FROM subscriptions WHERE id=?", (self.sub_id,)).fetchone()

    def insert_file(self, location, episode=1, drive="quark", path=None):
        with closing(core.db_connect()) as db:
            db.execute("""INSERT INTO subscription_files(subscription_id,location,drive,path,name,episode)
                VALUES (?,?,?,?,?,?)""", (self.sub_id, location, drive, path or f"/show/E{episode}.mp4",
                                          f"E{episode}.mp4", episode))


class SizeGateTests(UpgradeCase):
    def test_remote_size_verdict_uses_transferred_bytes(self):
        job = {"raw_title": "Review Show 1080p 更新至9集", "subscription_id": self.sub_id}
        big = jobs._remote_size_verdict(job, {"bytes": 20 * 1024 ** 3, "episodes": 9, "files": 9})
        ok = jobs._remote_size_verdict(job, {"bytes": 9 * 1024 ** 3, "episodes": 9, "files": 9})
        # 1.0.52：电影正常档由 4GB 收紧到 2GB（1.8GB 电影属正常，3GB 算偏大但仍可下载）
        movie_big = jobs._remote_size_verdict(
            {"raw_title": "电影 2160p"},
            {"bytes": 5 * 1024 ** 3, "episodes": 0, "files": 1})
        movie_ok = jobs._remote_size_verdict(
            {"raw_title": "电影 1080p"},
            {"bytes": 18 * 1024 ** 3 // 10, "episodes": 0, "files": 1})
        self.assertTrue(big["oversized"])
        self.assertFalse(ok["oversized"])
        self.assertTrue(movie_big["oversized"])
        self.assertFalse(movie_ok["oversized"])

    def test_quark_folder_accepts_dir_true(self):
        with mock.patch.object(downloads, "_all_quark",
                               return_value=[{"file_name": "剧", "fid": "f1", "dir": True}]):
            self.assertEqual(downloads._quark_folder(mock.Mock(), "/剧"), "f1")

    def test_inspect_remote_counts_real_episodes(self):
        files = [{"relative": "第1季/E01.mkv", "size": 2},
                 {"relative": "第1季/E02.mkv", "size": 2},
                 {"relative": "第1季/花絮.mkv", "size": 2}]
        with mock.patch.object(downloads, "QuarkClient"), \
             mock.patch.object(downloads, "_quark_folder", return_value="fid"), \
             mock.patch.object(downloads, "_quark_collect", return_value=files):
            info = downloads.inspect_remote("quark", "/快影自动追剧/NAS下载/剧")
        self.assertEqual(info, {"files": 3, "bytes": 6, "episodes": 2})

    def test_oversize_mark_survives_next_search(self):
        candidate = self.candidate(end=9)
        with closing(core.db_connect()) as db:
            self.assertEqual(len(core.store_resources(db, self.sub_id, [candidate], False)), 1)
            core.mark_resource_oversize(self.sub_id, candidate["share_url"])
            self.assertEqual(core.store_resources(db, self.sub_id, [candidate], False), [])
            row = db.execute("SELECT availability FROM resources WHERE subscription_id=? AND signature=?",
                             (self.sub_id, candidate["signature"])).fetchone()
        self.assertEqual(row["availability"], "oversize")

    def _oversize_job(self, candidate):
        with closing(core.db_connect()) as db:
            core.store_resources(db, self.sub_id, [candidate], False)
        return core.create_transfer_job(candidate, "Review Show", "download", "quark",
                                        False, str(self.root / "downloads"),
                                        subscription_id=self.sub_id)

    def test_oversized_transfer_retries_only_when_another_candidate_exists(self):
        """1.0.52：还有别的候选时才删掉偏大的重找；否则直接下载。"""
        candidate = self.candidate(end=9)
        job_id = self._oversize_job(candidate)
        other = dict(candidate, signature="quark:review-other",
                     share_url="https://pan.quark.cn/s/review-other")
        with closing(core.db_connect()) as db:
            core.store_resources(db, self.sub_id, [other], False)
        with mock.patch.object(core, "save_to_drive",
                               return_value={"folder": "/快影自动追剧/NAS下载/Review Show"}), \
             mock.patch.object(downloads, "inspect_remote",
                               return_value={"bytes": 20 * 1024 ** 3, "episodes": 9, "files": 9}), \
             mock.patch.object(downloads, "cleanup_remote") as cleanup, \
             mock.patch.object(downloads, "download_remote") as download, \
             mock.patch.object(core, "trigger_run_now") as rerun:
            jobs.run_job(job_id)
        cleanup.assert_called_once()
        download.assert_not_called()
        rerun.assert_called_once()
        job = core.get_transfer_job(job_id)
        self.assertEqual(job["status"], "error")
        self.assertIn("片源偏大", job["message"])
        self.assertIn("更小体积", job["message"])

    def test_oversized_transfer_downloads_when_no_alternative(self):
        """1.0.52：库里没有别的候选时，偏大的也直接接受下载（不再反复删除/重搜）。"""
        candidate = self.candidate(end=1)
        job_id = self._oversize_job(candidate)
        folder = core.download_root_path() / "Review Show 1080p"
        folder.mkdir(parents=True, exist_ok=True)

        def fake_dl(drive, remote_folder, root, title, progress):
            dest = downloads._destination(root, title)
            (dest / "E01.mp4").write_bytes(b"payload")
            return localfiles.save_manifest(dest, [{"id": "1", "relative": "E01.mp4", "size": 7}])

        with mock.patch.object(core, "save_to_drive",
                               return_value={"folder": "/快影自动追剧/NAS下载/Review Show"}), \
             mock.patch.object(downloads, "inspect_remote",
                               return_value={"bytes": 3 * 1024 ** 3, "episodes": 0, "files": 1}), \
             mock.patch.object(downloads, "cleanup_remote") as cleanup, \
             mock.patch.object(downloads, "download_remote", side_effect=fake_dl) as download, \
             mock.patch.object(core, "trigger_run_now") as rerun:
            jobs.run_job(job_id)
        cleanup.assert_not_called()
        download.assert_called_once()
        rerun.assert_not_called()
        job = core.get_transfer_job(job_id)
        self.assertEqual(job["status"], "completed")
        with closing(core.db_connect()) as db:
            acts = [r["message"] for r in db.execute("SELECT message FROM activity ORDER BY id DESC LIMIT 5")]
        self.assertTrue(any("改用偏大体积片源" in m for m in acts), acts)

class OwnershipTests(UpgradeCase):
    def test_delete_and_scan_do_not_include_another_season_or_personal_prefix(self):
        base = core.download_root_path(self.cfg)
        names = ["Review Show 1080p", "Review Show 第二季 1080p", "Review Show 番外", "Review Show personal"]
        for name in names:
            folder = base / name
            folder.mkdir()
            (folder / "E01.mp4").write_bytes(b"x")
        sub = dict(self.row())
        self.assertEqual(len(library._scan_local(sub, self.cfg)), 1)
        job = core.create_transfer_job(self.candidate(), sub["title"], "download", "quark", False,
                                       str(base), self.sub_id)
        core.update_transfer_job(job, status="completed", local_path=str(base / names[0]))
        result = library.delete_job_files(job, "local")
        self.assertEqual(result["local"], 1)
        for name in names[1:]:
            self.assertTrue((base / name / "E01.mp4").is_file())

    def test_marker_overrides_similar_legacy_name(self):
        folder = core.download_root_path(self.cfg) / "Review Show 1080p"
        folder.mkdir()
        (folder / "E01.mp4").write_bytes(b"x")
        localfiles.mark(folder, {"id": 1, "subscription_id": self.sub_id + 1, "title": "Other"})
        self.assertEqual(library._scan_local(dict(self.row()), self.cfg), [])

    def test_single_fetch_delete_preserves_sibling_and_its_index(self):
        folder = core.download_root_path(self.cfg) / "Review Show"
        folder.mkdir()
        first, second = folder / "E01.mp4", folder / "E02.mp4"
        first.write_bytes(b"1")
        second.write_bytes(b"2")
        self.insert_file("local", 1, "nas", str(first))
        self.insert_file("local", 2, "nas", str(second))
        job = core.create_transfer_job(self.candidate(), "Review Show", "fetch", "quark", False,
                                       str(folder.parent), self.sub_id)
        core.update_transfer_job(job, status="completed", local_path=str(first))
        result = library.delete_job_files(job, "local")
        self.assertEqual(result["local"], 1)
        self.assertFalse(first.exists())
        self.assertTrue(second.exists())
        with closing(core.db_connect()) as db:
            self.assertEqual([r[0] for r in db.execute("SELECT episode FROM subscription_files")], [2])

    def test_failed_local_delete_retains_retry_record(self):
        folder = core.download_root_path(self.cfg) / "Review Show"
        folder.mkdir()
        (folder / "E01.mp4").write_bytes(b"1")
        job = core.create_transfer_job(self.candidate(), "Review Show", "download", "quark", False, str(folder.parent))
        core.update_transfer_job(job, status="completed", local_path=str(folder))
        with mock.patch.object(library.shutil, "rmtree", side_effect=PermissionError("busy")):
            result = library.delete_job_files(job, "local")
        self.assertTrue(result["record_retained"])
        self.assertIsNotNone(core.get_transfer_job(job))

    def test_link_outside_download_root_is_not_followed(self):
        outside = self.root / "other"
        outside.mkdir()
        (outside / "E01.mp4").write_bytes(b"1")
        base = core.download_root_path(self.cfg)
        link = base / "Review Show 1080p"
        try:
            link.symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("symlink creation requires privileges on this system")
        job = core.create_transfer_job(self.candidate(), "Review Show", "download", "quark", False, str(base))
        core.update_transfer_job(job, status="completed", local_path=str(link))
        self.assertEqual(library.delete_job_files(job, "local")["local"], 0)
        self.assertTrue((outside / "E01.mp4").exists())


class ManifestTests(UpgradeCase):
    def test_baidu_normalized_names_preserve_all_remote_files(self):
        import io
        class Client:
            def __init__(self):
                self.opener = self
            def list_own(self, path, with_dlink=False):
                return [{"fs_id": "first", "server_filename": "a:b.mp4", "size": 4, "dlink": "https://download/1"},
                        {"fs_id": "second", "server_filename": "a?b.mp4", "size": 4, "dlink": "https://download/2"}]
            def open(self, request, timeout):
                return io.BytesIO(b"aaaa" if request.full_url.endswith("1") else b"bbbb")
        with mock.patch.object(downloads, "Baidu", return_value=Client()), \
             mock.patch.object(downloads, "load_auth", return_value={"baidu": {"cookie": "BDUSS=good"}}):
            result = downloads._download_baidu("/show", core.download_root_path(self.cfg), "Review Show", None)
        folder = Path(result["path"])
        self.assertEqual({p.read_bytes() for p in folder.glob("*.mp4")}, {b"aaaa", b"bbbb"})
        self.assertTrue(localfiles.verify_manifest(folder))

    def test_long_illegal_and_case_collisions_download_every_remote_id(self):
        names = ["a" * 140 + "one.mp4", "a" * 140 + "two.mp4", "a:b.mp4", "a?b.mp4", "Clip.mp4", "clip.mp4"]

        class Client:
            downloaded = []
            def list_files(self, folder, **kwargs):
                return {"data": {"list": [{"fid": str(n), "file_name": name, "file_type": 1, "size": 4}
                                         for n, name in enumerate(names)]}}
            def download_file(self, fid, path, **kwargs):
                self.downloaded.append(fid)
                Path(path).write_bytes(fid.encode() * 4)

        client = Client()
        with mock.patch.object(downloads, "QuarkClient", return_value=client), \
             mock.patch.object(downloads, "load_auth", return_value={"quark": {"cookie": "a=b"}}), \
             mock.patch.object(downloads, "_quark_folder", return_value="folder"):
            result = downloads._download_quark("/show", core.download_root_path(self.cfg), "Review Show", None)
        folder = Path(result["path"])
        media = list(folder.glob("*.mp4"))
        self.assertEqual(len(media), 6)
        self.assertEqual(len(client.downloaded), 6)
        self.assertEqual(len({p.name.casefold() for p in media}), 6)
        self.assertTrue(localfiles.verify_manifest(folder))

    def test_manifest_mutation_or_missing_file_blocks_remote_cleanup(self):
        folder = core.download_root_path(self.cfg) / "Review Show"
        folder.mkdir()
        target = folder / "E01.mp4"
        target.write_bytes(b"good")
        localfiles.save_manifest(folder, [{"id": "1", "relative": target.name, "size": 4}])
        job = core.create_transfer_job(self.candidate(), "Review Show", "download", "quark", True)
        remote = jobs.TEMP_REMOTE_ROOT + "/review-1"
        core.update_transfer_job(job, status="completed", local_path=str(folder), remote_folder=remote)
        target.write_bytes(b"evil")  # same size, different contents
        with mock.patch.object(downloads, "cleanup_remote") as cleanup:
            self.assertFalse(jobs._cleanup(job, "quark", remote)[0])
        cleanup.assert_not_called()

    def test_single_file_cleanup_uses_parent_manifest(self):
        folder = core.download_root_path(self.cfg) / "Review Show single"
        folder.mkdir()
        target = folder / "E01.mp4"
        target.write_bytes(b"good")
        job_id = core.create_transfer_job(self.candidate(), "Review Show", "download", "quark", True)
        job = core.get_transfer_job(job_id)
        localfiles.mark(folder, job)
        localfiles.save_manifest(folder, [{"id": "1", "relative": target.name, "size": 4}])
        remote = jobs.TEMP_REMOTE_ROOT + "/review-single"
        core.update_transfer_job(job_id, status="completed", local_path=str(target), remote_folder=remote)
        with mock.patch.object(downloads, "cleanup_remote") as cleanup:
            ok, _ = jobs._cleanup(job_id, "quark", remote)
        self.assertTrue(ok)
        cleanup.assert_called_once_with("quark", remote)

    def test_duplicate_ids_and_traversal_cannot_form_verified_manifest(self):
        folder = core.download_root_path(self.cfg) / "Review Show"
        folder.mkdir()
        (folder / "a.mp4").write_bytes(b"a")
        (folder / "b.mp4").write_bytes(b"b")
        with self.assertRaises(RuntimeError):
            localfiles.save_manifest(folder, [{"id": "same", "relative": "a.mp4", "size": 1},
                                               {"id": "same", "relative": "b.mp4", "size": 1}])
        with self.assertRaises(RuntimeError):
            localfiles.save_manifest(folder, [{"id": "bad", "relative": "../outside.mp4", "size": 1}])

    def test_long_unicode_name_keeps_extension_and_filesystem_byte_limit(self):
        name = core.safe_filename("剧" * 200 + ".mkv")
        self.assertTrue(name.endswith(".mkv"))
        self.assertLessEqual(len(name.encode("utf-8")), 240)


class ResidueAndResetTests(UpgradeCase):
    def staging(self, name, contents="a.part", active=False, recent=False):
        folder = core.download_root_path(self.cfg) / name
        folder.mkdir()
        target = folder / contents
        target.write_bytes(b"x")
        job_id = core.create_transfer_job(self.candidate(), name, "download", "quark", False)
        job = core.get_transfer_job(job_id)
        if not active:
            core.update_transfer_job(job_id, status="error")
        localfiles.mark(folder, job, "staging")
        old = time.time() - 48 * 3600
        for item in folder.iterdir():
            os.utime(item, (old, old))
        os.utime(folder, (old, old))
        if recent:
            os.utime(target, None)
        return folder

    def test_residue_keeps_personal_media_active_and_recent_directories(self):
        personal = core.download_root_path(self.cfg) / "个人收藏 临时下载 已完成"
        personal.mkdir()
        (personal / "film.mp4").write_bytes(b"complete")
        old = time.time() - 48 * 3600
        os.utime(personal, (old, old))
        media = self.staging("marked-media", "film.mp4")
        active = self.staging("active", active=True)
        writing = self.staging("writing", recent=True)
        orphan = self.staging("orphan")
        result = housekeeping.clean_residue(self.cfg, confirm=True)
        self.assertEqual(result["temp_dirs"], 1)
        self.assertFalse(orphan.exists())
        for folder in (personal, media, active, writing):
            self.assertTrue(folder.exists())

    def test_reset_fences_running_worker_and_does_not_reuse_ids(self):
        old = core.create_transfer_job(self.candidate(), "Review Show", "transfer", "quark", False)
        entered, resume = threading.Event(), threading.Event()
        def save(*args):
            entered.set()
            resume.wait(5)
            return {"folder": "/safe/old", "drive": "quark"}
        with mock.patch.object(core, "save_to_drive", side_effect=save):
            worker = threading.Thread(target=jobs.run_job, args=(old,))
            worker.start()
            self.assertTrue(entered.wait(3))
            with self.assertRaises(TimeoutError):
                housekeeping.reset_records("清空", True)
            self.assertIsNotNone(core.get_transfer_job(old))
            resume.set()
            worker.join(5)
            self.assertFalse(worker.is_alive())
            housekeeping.reset_records("清空", True)
            new = core.create_transfer_job(self.candidate(), "Review Show", "transfer", "quark", False)
        self.assertGreater(new, old)
        self.assertTrue(core.job_canceled(old))
        self.assertEqual(core.get_transfer_job(new)["status"], "queued")
        self.assertEqual(core.get_transfer_job(new)["remote_folder"], "")


class TrackingTests(UpgradeCase):
    def test_repeated_scan_of_same_cloud_id_never_deletes_the_file_itself(self):
        with closing(core.db_connect()) as db:
            db.execute("UPDATE subscriptions SET target_drive='baidu' WHERE id=?", (self.sub_id,))
        path = "/快影自动追剧/Review Show 1080p/E01.mp4"
        item = {"fid": path, "path": path, "name": "E01.mp4", "season": 1, "episode": 1,
                "quality": "1080p", "size": 4, "location": "cloud", "drive": "baidu"}
        fake = FakeBaidu({})
        with mock.patch.object(library, "_baidu_client", return_value=fake), \
             mock.patch.object(library, "_scan_cloud_baidu", return_value=([item, dict(item, quality="720p")], [], True, [], [])):
            result = library.sync(self.sub_id, self.cfg, prune=True)
        self.assertEqual(result["duplicates"], 0)
        self.assertEqual(fake.deleted, [])
        self.assertEqual(result["cloud"], 1)

    def test_same_share_updates_1_2_3_without_repeating_unchanged_contents(self):
        def save(drive, item, title, cfg):
            for number in range(1, item["file_count"] + 1):
                with closing(core.db_connect()) as db:
                    db.execute("""INSERT OR IGNORE INTO subscription_files(subscription_id,location,drive,path,name,episode)
                        VALUES (?,'cloud','quark',?,?,?)""", (self.sub_id, f"/show/E{number}.mp4", f"E{number}.mp4", number))
            return {"drive": drive, "folder": "/快影自动追剧/Review Show 1080p"}
        with mock.patch.object(core, "authorized_source_drives", return_value=["quark"]), \
             mock.patch.object(core, "save_to_drive", side_effect=save) as transfer, \
             mock.patch.object(library, "sync", return_value={"cloud": 1}):
            for end in (1, 2, 3):
                # 1.0.53：只有实探（probed）确认内容变化才会清 transferred_at 恢复追更；真实流程里候选都会先被实探。
                with mock.patch.object(core, "aggregate_search",
                                       return_value=[dict(self.candidate(end), probed=True)]):
                    self.assertEqual(core.run_subscription(self.row(), self.cfg)["saved"], 1)
                    self.assertEqual(core.run_subscription(self.row(), self.cfg)["saved"], 0)
        self.assertEqual(transfer.call_count, 3)

    def test_other_drive_candidate_never_reaches_target_adapter(self):
        with mock.patch.object(core, "authorized_source_drives", return_value=["quark", "baidu"]), \
             mock.patch.object(core, "aggregate_search", return_value=[self.candidate(pan="baidu")]), \
             mock.patch.object(core, "save_to_drive") as save:
            result = core.run_subscription(self.row(), self.cfg)
        self.assertEqual(result["saved"], 0)
        save.assert_not_called()
        with self.assertRaises(ValueError):
            core.save_to_drive("quark", self.candidate(pan="baidu"), "Review Show", self.cfg)

    def test_target_drive_outside_global_sources_still_searches_target(self):
        # 老配置可能只把百度设为全局来源，但这部署在夸克；不能因此让追剧永远零候选。
        cfg = dict(self.cfg, source_drives=["baidu"])
        with mock.patch.object(core, "aggregate_search", return_value=[]) as search, \
             mock.patch.object(library, "sync", return_value={}):
            core.run_subscription(self.row(), cfg)
        self.assertEqual(search.call_args.args[1]["source_drives"], ["quark"])

    def test_cloud_files_do_not_mask_local_missing_episodes(self):
        self.insert_file("cloud")
        cfg = dict(self.cfg, subscription_save_mode="local")
        with mock.patch.object(core, "aggregate_search", return_value=[self.candidate()]), \
             mock.patch.object(jobs, "start_job", return_value={"id": 100}) as start:
            result = core.run_subscription(self.row(), cfg)
        self.assertEqual(result["saved"], 1)
        start.assert_called_once()

    def test_download_indexes_actual_files_before_publishing_completion(self):
        job = core.create_transfer_job(self.candidate(), "Review Show", "download", "quark", False,
                                       self.cfg["download_root"], self.sub_id)
        def download(drive, folder, root, title, progress):
            target = downloads._destination(root, title)
            (target / "S01E01.mp4").write_bytes(b"good")
            return localfiles.save_manifest(target, [{"id": "1", "relative": "S01E01.mp4", "size": 4}])
        with mock.patch.object(core, "save_to_drive", return_value={"folder": "/safe/review"}), \
             mock.patch.object(downloads, "download_remote", side_effect=download), \
             mock.patch.object(library, "_client", return_value=None):
            jobs.run_job(job)
        self.assertEqual(core.get_transfer_job(job)["status"], "completed")
        with closing(core.db_connect()) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM subscription_files WHERE location='local'").fetchone()[0], 1)

    def test_home_progress_in_local_mode_counts_only_local_episodes(self):
        core.save_config({"subscription_save_mode": "local"})
        self.insert_file("cloud", episode=1)
        self.insert_file("cloud", episode=2)
        self.insert_file("local", episode=1, drive="nas", path=str(self.root / "E01.mp4"))
        card = core.list_subscriptions()[0]
        self.assertEqual((card["episode_owned"], card["cloud_count"], card["local_count"]), (1, 2, 1))

    def test_ai_conflicts_preserve_originals_and_media_attachments(self):
        with closing(core.db_connect()) as db:
            db.execute("UPDATE subscriptions SET target_drive='baidu' WHERE id=?", (self.sub_id,))
        folder = "/快影自动追剧/Review Show 1080p"
        fake = FakeBaidu({folder: [entry("alpha.mp4", 4), entry("beta.mp4", 4), entry("E01.srt"),
                                  entry("E01.ass"), entry("show.nfo"), entry("poster.jpg")]})
        with mock.patch.object(library, "_baidu_client", return_value=fake), \
             mock.patch("ai.guess_episodes", return_value={"alpha.mp4": 1, "beta.mp4": 1}):
            result = library.sync(self.sub_id, self.cfg, prune=True)
        self.assertEqual(fake.deleted, [])
        self.assertEqual(result["cloud"], 0)
        self.assertEqual(len(result["episode_suggestions"]), 2)

    def test_successful_empty_scan_clears_stale_index_but_network_error_keeps_it(self):
        with closing(core.db_connect()) as db:
            db.execute("UPDATE subscriptions SET target_drive='baidu' WHERE id=?", (self.sub_id,))
        self.insert_file("cloud", drive="baidu")
        fake = FakeBaidu({})
        with mock.patch.object(library, "_baidu_client", return_value=fake):
            self.assertTrue(library.sync(self.sub_id, self.cfg)["cloud_ok"])
        with closing(core.db_connect()) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM subscription_files").fetchone()[0], 0)
        self.insert_file("cloud", drive="baidu")
        with mock.patch.object(fake, "list_own", side_effect=TimeoutError("offline")), \
             mock.patch.object(library, "_baidu_client", return_value=fake):
            self.assertFalse(library.sync(self.sub_id, self.cfg)["cloud_ok"])
        with closing(core.db_connect()) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM subscription_files").fetchone()[0], 1)


class ConcurrencyTests(UpgradeCase):
    def test_cancel_cleans_only_current_job_partials(self):
        root = core.download_root_path(self.cfg)
        first, second = root / "first", root / "second"
        first.mkdir()
        second.mkdir()
        (first / "E01.mp4.part").write_bytes(b"a")
        (second / "E02.mp4.part").write_bytes(b"b")
        job_id = core.create_transfer_job(self.candidate(), "Review Show", "download", "quark", False, str(root))
        job = core.get_transfer_job(job_id)
        localfiles.mark(first, job)
        core.update_transfer_job(job_id, local_path=str(first))
        self.assertEqual(jobs._cancel_partials(job, self.cfg), 1)
        self.assertFalse((first / "E01.mp4.part").exists())
        self.assertTrue((second / "E02.mp4.part").exists())

    def test_sync_transaction_rolls_back_incomplete_file_inventory(self):
        self.insert_file("local", 1, "nas", str(self.root / "old.mp4"))
        with self.assertRaises(KeyError):
            library._store(self.sub_id, [], [{"path": "new.mp4", "name": "new.mp4", "location": "local"},
                                              {"name": "broken.mp4", "location": "local"}], False)
        with closing(core.db_connect()) as db:
            self.assertEqual([r[0] for r in db.execute("SELECT path FROM subscription_files")], [str(self.root / "old.mp4")])

    def test_concurrent_submissions_share_one_execution_but_different_roots_do_not(self):
        ids, errors = [], []
        barrier = threading.Barrier(6)
        def submit():
            try:
                barrier.wait()
                ids.append(jobs.start_job(self.candidate(), "Review Show", "download", "quark", False,
                                           self.cfg["download_root"], self.sub_id)["id"])
            except Exception as exc:
                errors.append(exc)
        with mock.patch.object(jobs.threading, "Thread") as worker:
            # Thread is shared with the stdlib module, so obtain the real class beforehand.
            threads = [RealThread(target=submit) for _ in range(6)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)
            self.assertEqual(worker.call_count, 1)
            other = jobs.start_job(self.candidate(), "Review Show", "download", "quark", False,
                                   str(self.root / "other"), self.sub_id)
        self.assertEqual(errors, [])
        self.assertEqual(len(set(ids)), 1)
        self.assertNotIn(other["id"], ids)

    def test_concurrent_authorizations_retain_both_drives(self):
        errors = []
        def save(drive, cookie):
            try:
                core.save_drive_cookie(drive, cookie)
            except Exception as exc:
                errors.append(exc)
        threads = [threading.Thread(target=save, args=(drive, cookie)) for drive, cookie in
                   (("quark", "__pus=quark"), ("baidu", "BDUSS=baidu"))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        self.assertEqual(errors, [])
        self.assertEqual(set(core.load_auth()), {"quark", "baidu"})

    def test_process_lock_excludes_independent_interpreter(self):
        env = dict(os.environ, KUAIYING_HOME=str(self.root), KUAIYING_DATA_DIR=str(core.DATA_DIR),
                   PYTHONIOENCODING="utf-8")
        script = "import downloads; ok=downloads.DOWNLOAD_LOCK.acquire(blocking=False); print(int(ok)); downloads.DOWNLOAD_LOCK.release() if ok else None"
        with downloads.DOWNLOAD_LOCK:
            result = subprocess.run([sys.executable, "-c", script], cwd=core.BASE_DIR, env=env,
                                    capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "0")

    def test_recovery_marks_orphan_and_preserves_active_worker_in_another_process(self):
        orphan = core.create_transfer_job(self.candidate(), "orphan", "download", "quark", False)
        active = core.create_transfer_job(self.candidate(), "active", "download", "quark", False)
        env = dict(os.environ, KUAIYING_HOME=str(self.root), KUAIYING_DATA_DIR=str(core.DATA_DIR), PYTHONIOENCODING="utf-8")
        script = "import sys,jobs; lock=jobs._job_lock(int(sys.argv[1])); lock.acquire(); print('ready',flush=True); sys.stdin.readline(); lock.release()"
        process = subprocess.Popen([sys.executable, "-c", script, str(active)], cwd=core.BASE_DIR,
                                   env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(process.stdout.readline().strip(), "ready")
            self.assertEqual(jobs.recover_interrupted(grace_seconds=0), 1)
            self.assertEqual(core.get_transfer_job(orphan)["status"], "error")
            self.assertEqual(core.get_transfer_job(active)["status"], "queued")
        finally:
            process.communicate("done\n", timeout=10)

    def test_cross_process_rerun_is_persisted(self):
        env = dict(os.environ, KUAIYING_HOME=str(self.root), KUAIYING_DATA_DIR=str(core.DATA_DIR),
                   KUAIYING_CONFIG_FILE=str(core.CONFIG_FILE), PYTHONIOENCODING="utf-8")
        # Use the same DB filename as the subprocess's normal configuration.
        original = core.DB_FILE
        core.DB_FILE = core.DATA_DIR / "kuaiying.db"
        try:
            core.db_connect().close()
            process = subprocess.run([sys.executable, "-c", "import core; core._request_rerun()"],
                                     cwd=core.BASE_DIR, env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(process.returncode, 0, process.stderr)
            self.assertTrue(core._take_rerun())
            self.assertFalse(core._take_rerun())
        finally:
            core.DB_FILE = original


RealThread = threading.Thread


class ProtocolTests(UpgradeCase):
    def test_transfer_ignores_global_download_cleanup(self):
        with mock.patch.object(jobs.threading, "Thread"):
            job = jobs.start_job(self.candidate(), "Review Show", "transfer", "quark", True)
        self.assertFalse(job["cleanup_requested"])

    def test_declared_container_mount_is_accepted_and_invalid_root_does_not_silently_fallback(self):
        mount = self.root / "mount"
        with mock.patch.object(core, "allowed_download_bases", return_value=[mount]):
            self.assertEqual(core.download_root_path(dict(self.cfg, download_root=str(mount))), mount.resolve())
            with self.assertRaises(ValueError):
                core.download_root_path(dict(self.cfg, download_root=str(self.root / "forbidden")))

    def test_deployment_whitelist_reads_only_explicit_mounts(self):
        mount = self.root / "declared-mount"
        with mock.patch.dict(os.environ, {"KUAIYING_ALLOWED_DOWNLOAD_BASES": str(mount)}):
            self.assertIn(mount.resolve(), core.allowed_download_bases())

    def test_baidu_own_and_share_lists_load_all_pages_and_surface_errors(self):
        client = Baidu("BDUSS=test")
        client.bdstoken = "test"
        with mock.patch.object(client, "req", side_effect=[{"errno": 0, "list": [entry(str(n)) for n in range(1000)]},
                                                           {"errno": 0, "list": [entry("last")]}]) as request:
            self.assertEqual(len(client.list_own("/show")), 1001)
            self.assertEqual(request.call_args.args[1]["page"], 2)
        with mock.patch.object(client, "req", side_effect=[{"errno": 0, "list": [entry(str(n)) for n in range(100)]},
                                                           {"errno": 0, "list": [entry("last")]}]):
            self.assertEqual(len(list_files(client, "1", "2")), 101)
        with mock.patch.object(client, "req", return_value={"errno": -6}):
            with self.assertRaises(RuntimeError):
                client.list_own("/show")

    def test_unknown_host_cannot_claim_a_trusted_pan_type(self):
        data = {"items": [{"url": "http://127.0.0.1/private", "title": "Review Show", "pan_type": "quark"}]}
        self.assertEqual(core.candidates_from_response(data, "Review Show", loose=True), [])
        with mock.patch.object(core.urllib.request, "urlopen") as request:
            self.assertFalse(core.verify_link("baidu", "http://127.0.0.1/private"))
        request.assert_not_called()

    def test_guangya_folder_lookup_uses_later_pages(self):
        pages = [({}, [{"state": "SUCCEEDED", "result": {"items": [{"id": "a", "name": "other", "type": "directory"}], "has_more": True}}]),
                 ({}, [{"state": "SUCCEEDED", "result": {"items": [{"id": "b", "name": "wanted", "type": "directory"}], "has_more": False}}])]
        with mock.patch.object(gy_share, "run_ops", side_effect=pages) as operations:
            self.assertEqual(gy_share.find_folder("wanted"), "b")
        self.assertEqual(operations.call_args.args[0][0]["page"], 1)

    def test_exhausted_search_budget_skips_network_and_ai(self):
        cfg = dict(self.cfg, _deadline=time.monotonic() - 1)
        with mock.patch.object(kuaisou, "_request_json") as request:
            with self.assertRaises(TimeoutError):
                kuaisou._search_catalog("Review Show", cfg)
        request.assert_not_called()
        with mock.patch.object(ai, "_post") as post:
            with self.assertRaises((RuntimeError, TimeoutError)):
                ai.chat(dict(cfg, ai_base_url="https://ai.local", ai_model="test"), [])
        post.assert_not_called()

    def test_full_and_raw_search_pools_and_configurations_do_not_collide(self):
        full, raw = self.candidate(), dict(self.candidate(), raw_title="raw")
        web.pool_store("Review Show", [full], True, self.cfg)
        web.pool_store("Review Show", [raw], False, self.cfg)
        with mock.patch.object(web, "build_search_results", side_effect=lambda rows, *a, **kw: rows):
            self.assertNotEqual(web.pool_page("Review Show", 1, self.cfg)[0][0]["raw_title"],
                                web.pool_page("Review Show", 1, self.cfg, "all")[0][0]["raw_title"])
            with self.assertRaises(ValueError):
                web.pool_page("Review Show", 1, dict(self.cfg, qualities=["720p"]))

    def test_finished_full_search_reuses_result(self):
        with mock.patch.object(core, "aggregate_search", return_value=([self.candidate()], {})) as search:
            first = web.full_search_task("Review Show", self.cfg)
            self.assertTrue(first["event"].wait(3))
            second = web.full_search_task("Review Show", self.cfg)
        self.assertIs(first, second)
        self.assertEqual(search.call_count, 1)

    def test_failed_full_search_can_retry_immediately(self):
        with mock.patch.object(core, "aggregate_search",
                               side_effect=[RuntimeError("临时失败"), ([self.candidate()], {})]) as search:
            first = web.full_search_task("Review Retry", self.cfg)
            self.assertTrue(first["event"].wait(3))
            second = web.full_search_task("Review Retry", self.cfg)
            self.assertIsNot(first, second)
            self.assertTrue(second["event"].wait(3))
        self.assertEqual(search.call_count, 2)
        self.assertFalse(second.get("error"))


if __name__ == "__main__":
    unittest.main()
