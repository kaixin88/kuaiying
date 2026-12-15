from __future__ import annotations

import json
import gc
import os
import sqlite3
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import core
import jobs
import maintenance


class SearchHandler(BaseHTTPRequestHandler):
    calls = []
    empty_ports = set()
    def log_message(self, *_):
        pass
    def do_GET(self):
        type(self).calls.append(self.path)
        if self.server.server_port in type(self).empty_ports:
            payload = {}
        else:
            payload = {"code": 0, "data": {"merged_by_type": {
                "quark": [{"url": "https://pan.quark.cn/s/abc123", "note": "测试剧 2160p 全10集", "password": ""}],
                "baidu": [{"url": "https://pan.baidu.com/s/1def456?pwd=abcd", "note": "测试剧 1080p 更新至8集"}],
                "guangya": [{"url": "https://www.guangyapan.com/s/xyz789", "note": "测试剧 1080p 全集"}],
                "other": [{"url": "https://example.com/s/no", "note": "测试剧 1080p"}]
            }}}
        raw = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class CoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self._saved = {k: getattr(core, k) for k in ("HOME_DIR", "DATA_DIR", "DB_FILE", "CONFIG_FILE", "AUTH_FILE")}
        core.HOME_DIR = Path(self.temp.name)
        core.DATA_DIR = core.HOME_DIR / "data"
        core.DATA_DIR.mkdir(parents=True, exist_ok=True)
        core.DB_FILE = core.DATA_DIR / "test.db"
        core.CONFIG_FILE = core.DATA_DIR / "config.json"
        core.AUTH_FILE = core.DATA_DIR / "auth.json"

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(core, k, v)
        gc.collect()
        self.temp.cleanup()

    def test_load_config_keeps_empty_search_services(self):
        core.CONFIG_FILE.write_text(json.dumps({"search_services": []}), encoding="utf-8")
        cfg = core.load_config()
        self.assertEqual(cfg["search_services"], [])

    def test_init_config_removes_local_search_services(self):
        core.CONFIG_FILE.write_text(json.dumps({
            "search_services": ["http://127.0.0.1:8898", "https://remote.example"],
            "search_services_configured": True}), encoding="utf-8")
        core.init_config()
        cfg = core.load_config()
        self.assertEqual(cfg["search_services"], ["https://remote.example"])
        self.assertFalse(cfg["internal_search_services"])

    def test_internal_search_services_env_not_persisted(self):
        core.CONFIG_FILE.write_text(json.dumps({"search_services": []}), encoding="utf-8")
        with mock.patch.dict(os.environ, {
                "KUAIYING_INTERNAL_SEARCH_SERVICES": "http://127.0.0.1:18899"}, clear=False):
            cfg = core.load_config()
            self.assertEqual(cfg["internal_search_services"], ["http://127.0.0.1:18899"])
            core.save_config(cfg)
        saved = json.loads(core.CONFIG_FILE.read_text(encoding="utf-8"))
        self.assertNotIn("internal_search_services", saved)

    def test_aggregate_search_uses_internal_search_services(self):
        core.CONFIG_FILE.write_text(json.dumps({
            "search_services": [], "kuaisou_enabled": False,
            "source_drives": ["quark"], "qualities": ["1080p"]}), encoding="utf-8")
        row = {"signature": "quark:abc", "pan_type": "quark",
               "share_url": "https://pan.quark.cn/s/abc", "passcode": "",
               "raw_title": "测试剧 1080p 全10集", "quality": "1080p",
               "coverage": [{"end": 10}]}
        with mock.patch.dict(os.environ, {
                "KUAIYING_INTERNAL_SEARCH_SERVICES": "http://127.0.0.1:18899"}, clear=False), \
                mock.patch.object(core, "search_one", return_value=[row]) as search_one:
            rows = core.aggregate_search("测试剧", core.load_config())
        self.assertEqual(len(rows), 1)
        search_one.assert_called_once()
        self.assertEqual(search_one.call_args.args[0], "http://127.0.0.1:18899")

    def test_load_config_dedupes_search_services(self):
        core.CONFIG_FILE.write_text(json.dumps({
            "search_services": ["https://pansou.example", "https://pansou.example/",
                                "https://other.example"]}), encoding="utf-8")
        cfg = core.load_config()
        self.assertEqual(cfg["search_services"], ["https://pansou.example", "https://other.example"])

    def test_remove_subscription_cancels_its_jobs(self):
        sub_id = core.add_subscription("测试剧", ["1080p"], "quark")
        candidate = {"pan_type": "quark", "share_url": "https://pan.quark.cn/s/abc",
                     "passcode": "", "raw_title": "测试剧 1080p", "quality": "1080p"}
        job_id = core.create_transfer_job(candidate, "测试剧", "download", "quark", False,
                                          subscription_id=sub_id)
        self.assertIsNotNone(core.find_duplicate_job("测试剧", candidate["share_url"], "download"))
        core.remove_subscription(sub_id)
        db = core.db_connect()
        self.assertIsNone(db.execute("SELECT * FROM transfer_jobs WHERE id=?", (job_id,)).fetchone())
        self.assertTrue(core.job_canceled(job_id))

    def test_start_job_dedupes_same_title_and_link(self):
        candidate = {"pan_type": "quark", "share_url": "https://pan.quark.cn/s/abc?pwd=1234",
                     "passcode": "1234", "raw_title": "测试剧 1080p", "quality": "1080p"}
        with mock.patch.object(jobs.threading, "Thread") as thread:
            first = jobs.start_job(candidate, "测试剧", "transfer", "quark", False)
            second = jobs.start_job(candidate, "测试剧", "transfer", "quark", False)
        self.assertEqual(second["id"], first["id"])
        thread.assert_called_once()

    def test_start_job_allows_redo_after_completed(self):
        candidate = {"pan_type": "quark", "share_url": "https://pan.quark.cn/s/abc",
                     "passcode": "", "raw_title": "测试剧 1080p", "quality": "1080p"}
        done = core.create_transfer_job(candidate, "测试剧", "download", "quark", False)
        core.update_transfer_job(done, status="completed")
        with mock.patch.object(jobs.threading, "Thread") as thread:
            again = jobs.start_job(candidate, "测试剧", "download", "quark", False)
        self.assertNotEqual(again["id"], done)
        self.assertFalse(again.get("duplicate"))
        thread.assert_called_once()

    def test_remove_subscription_keeps_finished_jobs(self):
        sub_id = core.add_subscription("测试剧", ["1080p"], "quark")
        candidate = {"pan_type": "quark", "share_url": "https://pan.quark.cn/s/abc",
                     "passcode": "", "raw_title": "测试剧 1080p", "quality": "1080p"}
        running = core.create_transfer_job(candidate, "测试剧", "download", "quark", False,
                                           subscription_id=sub_id)
        finished = core.create_transfer_job(candidate, "测试剧", "transfer", "quark", False,
                                            subscription_id=sub_id)
        core.update_transfer_job(finished, status="completed")
        core.remove_subscription(sub_id)
        db = core.db_connect()
        self.assertIsNone(db.execute("SELECT id FROM transfer_jobs WHERE id=?", (running,)).fetchone())
        self.assertIsNotNone(db.execute("SELECT id FROM transfer_jobs WHERE id=?", (finished,)).fetchone())

    def test_failed_auto_download_releases_resource(self):
        sub_id = core.add_subscription("测试剧", ["1080p"], "quark")
        db = core.db_connect()
        db.execute("""INSERT INTO resources(subscription_id,signature,pan_type,share_url,passcode,
          raw_title,quality,availability,transferred_at) VALUES (?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)""",
          (sub_id, "quark:abc", "quark", "https://pan.quark.cn/s/abc?pwd=1", "1",
           "测试剧 1080p", "1080p", "active"))
        db.commit()
        core.release_subscription_resource(sub_id, "https://pan.quark.cn/s/abc")
        row = db.execute("SELECT transferred_at FROM resources WHERE subscription_id=?", (sub_id,)).fetchone()
        self.assertIsNone(row["transferred_at"])

    def test_run_once_reruns_after_new_subscription(self):
        core._request_rerun()
        with mock.patch.object(core, "_acquire_run_lock", return_value=("thread", None)), \
             mock.patch.object(core, "_release_run_lock"), \
             mock.patch.object(core, "_run_once_unlocked", return_value=[]) as once:
            core.run_once()
        self.assertEqual(once.call_count, 2)
        self.assertFalse(core._take_rerun())

    def test_run_once_busy_round_registers_rerun(self):
        with mock.patch.object(core, "_acquire_run_lock", return_value=None):
            self.assertEqual(core.run_once(), [])
        self.assertTrue(core._take_rerun())

    def test_interval_has_twenty_minute_floor(self):
        core.CONFIG_FILE.write_text(json.dumps({"interval_minutes": 3}), encoding="utf-8")
        self.assertEqual(core.load_config()["interval_minutes"], 20)

    def test_empty_search_services_still_uses_kuaisou(self):
        core.CONFIG_FILE.write_text(
            json.dumps({"search_services": [], "kuaisou_enabled": True}), encoding="utf-8")
        row = {"signature": "quark:abc", "pan_type": "quark",
               "share_url": "https://pan.quark.cn/s/abc", "passcode": "",
               "raw_title": "测试剧 1080p 全10集", "quality": "1080p",
               "coverage": [{"end": 10}]}
        with mock.patch("kuaisou.search", return_value=[row]) as search:
            rows = core.aggregate_search("测试剧", core.load_config())
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["pan_type"], "quark")
        search.assert_called_once()

    def test_parse_three_drives_and_quality(self):
        data = {"data": {"merged_by_type": {
            "quark": [{"url": "https://pan.quark.cn/s/abc123", "note": "测试剧 2160p 全10集"}],
            "baidu": [{"url": "https://pan.baidu.com/s/1def456?pwd=abcd", "note": "测试剧 1080p 更新至8集"}],
            "guangya": [{"url": "https://www.guangyapan.com/s/xyz789", "note": "测试剧 720p 全集"}],
        }}}
        rows = core.candidates_from_response(data, "测试剧")
        self.assertEqual({r["pan_type"] for r in rows}, {"quark", "baidu", "guangya"})
        self.assertEqual(rows[0]["quality"], "2160p")
        self.assertEqual(rows[0]["coverage"][0]["end"], 10)

    def test_subscription_local_mode_queues_download(self):
        sub_id = core.add_subscription("测试剧", ["2160p"], "quark")
        row = core.db_connect().execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
        candidates = [{"signature": "quark:a", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/a",
                       "passcode": "", "raw_title": "测试剧 2160p 全10集", "quality": "2160p",
                       "coverage": [{"end": 10}]}]
        cfg = core.load_config()
        cfg["verify_links"] = False
        cfg["subscription_save_mode"] = "local"
        with mock.patch.object(core, "aggregate_search", return_value=candidates), \
             mock.patch("jobs.start_job", return_value={"id": 99}) as start:
            result = core.run_subscription(row, cfg)
        self.assertEqual(result["saved"], 1)
        self.assertEqual(start.call_args.args[2], "download")
        core.remove_subscription(sub_id)

    def test_falls_back_to_closest_quality_when_nothing_matches(self):
        sub_id = core.add_subscription("测试剧", ["2160p"], "quark")
        row = core.db_connect().execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
        candidates = [
            {"signature": "quark:720", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/720",
             "passcode": "", "raw_title": "测试剧 720p 全10集", "quality": "720p", "coverage": [{"end": 10}]},
            {"signature": "quark:1080", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/1080",
             "passcode": "", "raw_title": "测试剧 1080p 全10集", "quality": "1080p", "coverage": [{"end": 10}]},
        ]
        cfg = core.load_config()
        cfg["verify_links"] = False
        seen = []

        def fake_save(drive, item, title, cfg):
            seen.append(item["signature"])
            # 转存后入库，模拟真实扫描结果，后续复检不再重复转同 coverage 的片源
            db = core.db_connect()
            for episode in range(1, 11):
                db.execute("""INSERT INTO subscription_files(subscription_id,location,drive,path,name,
                  season,episode,quality,size_bytes) VALUES (?,?,?,?,?,?,?,?,?)""",
                  (sub_id, "cloud", drive, f"/快影自动追剧/S01E{episode:02d}.mp4",
                   f"S01E{episode:02d}.mp4", 1, episode, item["quality"], 100))
            db.commit()
            return {"drive": drive, "share_url": "", "passcode": "", "folder": "/快影自动追剧"}

        with mock.patch.object(core, "aggregate_search", return_value=candidates), \
             mock.patch.object(core, "save_to_drive", side_effect=fake_save):
            result = core.run_subscription(row, cfg)
        self.assertEqual(result["saved"], 1)
        self.assertEqual(seen, ["quark:1080"])  # 2160p 设置下 1080p 比 720p 更接近
        messages = [a["message"] for a in core.recent_activity(10)]
        self.assertTrue(any("退回最接近" in m for m in messages), messages)
        core.remove_subscription(sub_id)

    def test_no_fallback_when_everything_already_transferred(self):
        sub_id = core.add_subscription("测试剧", ["1080p"], "quark")
        row = core.db_connect().execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
        candidates = [{"signature": "quark:a", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/a",
                       "passcode": "", "raw_title": "测试剧 720p 全10集", "quality": "720p",
                       "coverage": [{"end": 10}]}]
        cfg = core.load_config()
        cfg["verify_links"] = False
        with mock.patch.object(core, "aggregate_search", return_value=candidates), \
             mock.patch.object(core, "save_to_drive", side_effect=lambda *a: {
                 "drive": a[0], "share_url": "", "passcode": "", "folder": "/快影自动追剧"}):
            self.assertEqual(core.run_subscription(row, cfg)["saved"], 1)
            again = core.run_subscription(row, cfg)
        self.assertEqual(again["saved"], 0)  # 已转存过的不再重复提交
        core.remove_subscription(sub_id)

    def test_subscription_card_shows_last_run_note(self):
        sub_id = core.add_subscription("测试剧", ["1080p"], "quark")
        db = core.db_connect()
        core.record_activity(db, "测试剧 1080p：已转存到夸克")
        core.record_activity(db, "测试剧第二季：不应命中")
        target = [r for r in core.list_subscriptions() if r["id"] == sub_id][0]
        self.assertEqual(target["last_note"], "1080p：已转存到夸克")
        core.remove_subscription(sub_id)

    def test_subscription_and_local_records(self):
        sub_id = core.add_subscription("测试剧", ["2160p", "1080p"], "quark")
        row = core.db_connect().execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
        candidates = [
            {"signature": "quark:a", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/a",
             "passcode": "", "raw_title": "测试剧 2160p 全10集", "quality": "2160p", "coverage": [{"end": 10}]},
            {"signature": "baidu:b", "pan_type": "baidu", "share_url": "https://pan.baidu.com/s/1b",
             "passcode": "", "raw_title": "测试剧 1080p 全10集", "quality": "1080p", "coverage": [{"end": 10}]},
        ]
        cfg = core.load_config()
        cfg["verify_links"] = False

        def fake_save(drive, item, title, cfg):
            db = core.db_connect()
            for episode in range(1, 11):
                db.execute("""INSERT INTO subscription_files(subscription_id,location,drive,path,name,
                  season,episode,quality,size_bytes) VALUES (?,?,?,?,?,?,?,?,?)""",
                  (sub_id, "cloud", drive, f"/快影自动追剧/S01E{episode:02d}.mp4",
                   f"S01E{episode:02d}.mp4", 1, episode, item["quality"], 100))
            db.commit()
            return {"drive": drive, "share_url": "", "passcode": "", "folder": "/快影自动追剧"}

        with mock.patch.object(core, "aggregate_search", return_value=candidates), \
             mock.patch.object(core, "save_to_drive", side_effect=fake_save):
            result = core.run_subscription(row, cfg)
        self.assertEqual(result["saved"], 1)
        transferred = core.db_connect().execute(
            "SELECT COUNT(*) FROM resources WHERE subscription_id=? AND transferred_at IS NOT NULL",
            (sub_id,)).fetchone()[0]
        self.assertEqual(transferred, 1)
        core.remove_subscription(sub_id)
        self.assertEqual(core.db_connect().execute(
            "SELECT COUNT(*) FROM resources WHERE subscription_id=?", (sub_id,)).fetchone()[0], 0)

    def test_status_uses_owned_and_total_episodes(self):
        sub_id = core.add_subscription("测试剧", ["2160p"], "quark", episode_total=30)
        db = core.db_connect()
        db.execute("""INSERT INTO subscription_files(subscription_id,location,drive,path,name,
          season,episode,quality,size_bytes) VALUES (?,?,?,?,?,?,?,?,?)""",
          (sub_id, "cloud", "quark", "/a/S01E01.mp4", "S01E01.mp4", 1, 1, "2160p", 100))
        db.commit()
        row = next(x for x in core.list_subscriptions() if x["id"] == sub_id)
        self.assertEqual(row["status_label"], "追剧中 1/30")
        self.assertEqual(row["progress_pct"], 3)
        core.remove_subscription(sub_id)

    def test_source_coverage_does_not_count_as_owned_without_files(self):
        sub_id = core.add_subscription("测试剧", ["2160p"], "quark", episode_total=12)
        db = core.db_connect()
        db.execute("""INSERT INTO resources(subscription_id,signature,pan_type,share_url,passcode,
          raw_title,quality,coverage_json,availability) VALUES (?,?,?,?,?,?,?,?,?)""",
          (sub_id, "quark:a", "quark", "https://pan.quark.cn/s/a", "", "测试剧 更至6集",
           "2160p", json.dumps([{"season": 1, "start": 1, "end": 6}]), "active"))
        db.commit()
        row = next(x for x in core.list_subscriptions() if x["id"] == sub_id)
        self.assertEqual(row["episode_owned"], 0)
        self.assertEqual(row["status_label"], "等待首集 · 共 12 集")
        core.remove_subscription(sub_id)

    def test_same_title_with_another_douban_id_is_rejected(self):
        core.add_subscription("同名剧", ["2160p"], "quark", douban_id="111")
        with self.assertRaisesRegex(ValueError, "同名剧"):
            core.add_subscription("同名剧", ["2160p"], "quark", douban_id="222")

    def test_same_coverage_is_not_transferred_twice(self):
        sub_id = core.add_subscription("测试剧", ["2160p", "1080p"], "quark")
        row = core.db_connect().execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
        first = [
            {"signature": "quark:a", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/a",
             "passcode": "", "raw_title": "测试剧 2160p 更至10集", "quality": "2160p",
             "coverage": [{"season": 1, "start": 1, "end": 10}]},
            {"signature": "quark:b", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/b",
             "passcode": "", "raw_title": "测试剧 2160p 更新至10集", "quality": "2160p",
             "coverage": [{"season": 1, "start": 1, "end": 10}]},
        ]
        cfg = core.load_config()
        cfg["verify_links"] = False
        calls = []

        def fake_save(drive, item, title, cfg):
            calls.append(item["signature"])
            db = core.db_connect()
            for episode in range(1, 11):
                db.execute("""INSERT INTO subscription_files(subscription_id,location,drive,path,name,
                  season,episode,quality,size_bytes) VALUES (?,?,?,?,?,?,?,?,?)""",
                  (sub_id, "cloud", "quark", f"/a/S01E{episode:02d}.mp4",
                   f"S01E{episode:02d}.mp4", 1, episode, "2160p", 100))
            db.commit()
            return {"drive": "quark", "share_url": "", "passcode": "", "folder": "/快影自动追剧"}

        with mock.patch.object(core, "aggregate_search", return_value=first), \
             mock.patch.object(core, "save_to_drive", side_effect=fake_save):
            self.assertEqual(core.run_subscription(row, cfg)["saved"], 1)
            self.assertEqual(core.run_subscription(row, cfg)["saved"], 0)
        self.assertEqual(len(calls), 1)
        latest = core.recent_activity(1)[0]["message"]
        self.assertIn("已是最新", latest)

    def test_first_run_keeps_checking_until_episodes_are_complete(self):
        sub_id = core.add_subscription("太阳雨", ["2160p"], "quark", episode_total=12)
        row = core.db_connect().execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
        candidates = [
            {"signature": "quark:a", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/a",
             "passcode": "", "raw_title": "太阳雨 2160p 更新至4集", "quality": "2160p",
             "coverage": [{"season": 1, "start": 1, "end": 4}]},
            {"signature": "quark:b", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/b",
             "passcode": "", "raw_title": "太阳雨 2160p 更新至8集", "quality": "2160p",
             "coverage": [{"season": 1, "start": 1, "end": 8}]},
            {"signature": "quark:c", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/c",
             "passcode": "", "raw_title": "太阳雨 2160p 第5-12集", "quality": "2160p",
             "coverage": [{"season": 1, "start": 5, "end": 12}]},
        ]

        def fake_save(drive, item, title, cfg):
            part = item["coverage"][0]
            start, end = int(part.get("start") or 1), int(part["end"])
            db = core.db_connect()
            for episode in range(start, end + 1):
                db.execute("""INSERT OR IGNORE INTO subscription_files(subscription_id,location,drive,path,name,
                  season,episode,quality,size_bytes) VALUES (?,?,?,?,?,?,?,?,?)""",
                  (sub_id, "cloud", drive, f"/快影自动追剧/S01E{episode:02d}.mp4",
                   f"S01E{episode:02d}.mp4", 1, episode, item["quality"], 100))
            db.commit()
            return {"drive": drive, "share_url": "", "passcode": "", "folder": "/快影自动追剧"}

        cfg = core.load_config()
        cfg["verify_links"] = False
        with mock.patch.object(core, "aggregate_search", return_value=candidates), \
             mock.patch.object(core, "save_to_drive", side_effect=fake_save):
            result = core.run_subscription(row, cfg)
        # 同一轮里会往后翻候选：先转第 5-12 集，再补第 1-4 集，拼成完整 12 集
        self.assertEqual(result["saved"], 2)
        self.assertGreaterEqual(result["rounds"], 1)
        self.assertEqual((result["owned"], result["total"]), (12, 12))
        message = core.recent_activity(1)[0]["message"]
        self.assertIn("尝试 2 条候选", message)
        self.assertIn("本次复检", message)
        core.remove_subscription(sub_id)

    def test_regular_run_checks_only_once(self):
        sub_id = core.add_subscription("太阳雨", ["2160p"], "quark", episode_total=24)
        db = core.db_connect()
        db.execute("UPDATE subscriptions SET last_run_at=CURRENT_TIMESTAMP WHERE id=?", (sub_id,))
        db.commit()
        row = db.execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
        candidates = [{"signature": "quark:a", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/a",
                       "passcode": "", "raw_title": "太阳雨 2160p 更新至6集", "quality": "2160p",
                       "coverage": [{"season": 1, "start": 1, "end": 6}]}]

        def fake_save(drive, item, title, cfg):
            db = core.db_connect()
            for episode in range(1, 7):
                db.execute("""INSERT OR IGNORE INTO subscription_files(subscription_id,location,drive,path,name,
                  season,episode,quality,size_bytes) VALUES (?,?,?,?,?,?,?,?,?)""",
                  (sub_id, "cloud", drive, f"/快影自动追剧/S01E{episode:02d}.mp4",
                   f"S01E{episode:02d}.mp4", 1, episode, item["quality"], 100))
            db.commit()
            return {"drive": drive, "share_url": "", "passcode": "", "folder": "/快影自动追剧"}

        cfg = core.load_config()
        cfg["verify_links"] = False
        with mock.patch.object(core, "aggregate_search", return_value=candidates), \
             mock.patch.object(core, "save_to_drive", side_effect=fake_save):
            result = core.run_subscription(row, cfg)
        self.assertEqual(result["rounds"], 1)  # 日常巡检只查一轮，不拖慢周期
        self.assertEqual(result["saved"], 1)
        core.remove_subscription(sub_id)

    def test_round_summary_says_what_is_missing(self):
        sub_id = core.add_subscription("测试剧", ["2160p"], "quark", episode_total=12)
        db = core.db_connect()
        for episode in range(1, 7):
            db.execute("""INSERT INTO subscription_files(subscription_id,location,drive,path,name,
              season,episode,quality,size_bytes) VALUES (?,?,?,?,?,?,?,?,?)""",
              (sub_id, "cloud", "quark", f"/a/S01E{episode:02d}.mp4", f"S01E{episode:02d}.mp4",
               1, episode, "2160p", 100))
        db.commit()
        owned, total, summary = core._round_summary(db, sub_id, 12, [{"coverage": [{"end": 6}]}])
        self.assertEqual((owned, total), (6, 12))
        self.assertIn("缺第 7、8、9、10、11、12 集", summary)
        self.assertIn("片源最多更新到第 6 集", summary)
        self.assertEqual(core._round_summary(db, sub_id, 0, [])[2], "已入库 6 集，暂时没有总集数信息")
        core.remove_subscription(sub_id)

    def test_first_round_looks_at_five_candidates(self):
        sub_id = core.add_subscription("太阳雨", ["2160p"], "quark", episode_total=12)
        row = core.db_connect().execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
        candidates = []
        for index, start in enumerate(range(1, 13, 2), 1):
            candidates.append({
                "signature": f"quark:{index}", "pan_type": "quark",
                "share_url": f"https://pan.quark.cn/s/{index}", "passcode": "",
                "raw_title": f"太阳雨 2160p 第{start}-{start + 1}集", "quality": "2160p",
                "coverage": [{"season": 1, "start": start, "end": start + 1}]})

        def fake_save(drive, item, title, cfg):
            part = item["coverage"][0]
            db = core.db_connect()
            for episode in range(int(part["start"]), int(part["end"]) + 1):
                db.execute("""INSERT OR IGNORE INTO subscription_files(subscription_id,location,drive,path,name,
                  season,episode,quality,size_bytes) VALUES (?,?,?,?,?,?,?,?,?)""",
                  (sub_id, "cloud", drive, f"/快影自动追剧/S01E{episode:02d}.mp4",
                   f"S01E{episode:02d}.mp4", 1, episode, item["quality"], 100))
            db.commit()
            return {"drive": drive, "share_url": "", "passcode": "", "folder": "/快影自动追剧"}

        cfg = core.load_config()
        cfg["verify_links"] = False
        with mock.patch.object(core, "aggregate_search", return_value=candidates), \
             mock.patch.object(core, "save_to_drive", side_effect=fake_save):
            result = core.run_subscription(row, cfg)
        # 6 条候选各 2 集：第一轮要看 5 条，第二轮补最后 1 条，不能只看排序第一
        self.assertEqual(result["saved"], 6)
        self.assertEqual(result["rounds"], 2)
        self.assertEqual(result["owned"], 12)
        self.assertIn("尝试 6 条候选", core.recent_activity(1)[0]["message"])
        core.remove_subscription(sub_id)

    def test_coverage_label_speaks_plainly(self):
        self.assertEqual(core.coverage_label(core.coverage_of("测试剧 1080p 更新至24集"), "测试剧 1080p 更新至24集"),
                         "更新至 24 集")
        self.assertEqual(core.coverage_label(core.coverage_of("测试剧 2160p 全40集"), "测试剧 2160p 全40集"),
                         "全 40 集")
        self.assertEqual(core.coverage_label(core.coverage_of("测试剧 720p 全集"), "测试剧 720p 全集"), "全集")
        self.assertEqual(core.coverage_of("庆余年 全2季 2019-2024 4K"), [])
        self.assertEqual(core.coverage_label(core.coverage_of("庆余年 全2季 2019-2024 4K"), "庆余年 全2季 2019-2024 4K"),
                         "全 2 季")
        self.assertEqual(core.coverage_of("【此刻的生活2026】【4K+1080】【更12】"),
                         [{"season": 1, "start": 1, "end": 12}])
        self.assertEqual(core.coverage_of("更4K 高码率"), [])

    def test_4k_quality_before_chinese_text(self):
        """「4K更至13」没有空格，4K 后直接是中文，也必须识别成 2160p。"""
        self.assertEqual(core.quality_of("云初令 4K更至13"), "2160p")
        self.assertEqual(core.quality_of("云初令 4K更11"), "2160p")
        self.assertEqual(core.quality_of("云初令 4K 更至13"), "2160p")
        self.assertEqual(core.quality_of("云初令 1080p 更至13"), "1080p")
        self.assertIsNone(core.quality_of("云初令 p4k 更至13"))

    def test_size_preference_for_tv_and_movie(self):
        """体积只是偏好：电视剧单集 >2GB、电影整部 >2GB 降权；全是超大盘时仍可回退。"""
        def tv(quality, per_ep_gb, episodes):
            return {"quality": quality, "coverage": [{"season": 1, "start": 1, "end": episodes}],
                    "size_bytes": int(per_ep_gb * 1024 ** 3 * episodes), "file_count": episodes,
                    "source": "pansou:yingso", "raw_title": f"测试剧 {quality} 更至{episodes}集"}

        # 正常体积的 1080p 优先于超大盘 4K（单集 2GB 以上算偏大）。
        self.assertLess(core.candidate_sort_key(tv("1080p", 1.0, 13)),
                        core.candidate_sort_key(tv("2160p", 2.3, 9)))
        # 1.8GB/集 在 1.0.52 起算正常体积（用户明确 1.8G 也可以）。
        self.assertEqual(core.candidate_size_tier(tv("2160p", 1.8, 11), False), 0)
        # 都在 2GB/集以内时，清晰度优先。
        self.assertLess(core.candidate_sort_key(tv("2160p", 1.4, 13)),
                        core.candidate_sort_key(tv("1080p", 1.0, 13)))
        # 只有超大盘时，4K 仍然排在 1080p 前面。
        self.assertLess(core.candidate_sort_key(tv("2160p", 2.3, 9)),
                        core.candidate_sort_key(tv("1080p", 2.6, 9)))

        def movie(quality, size_gb):
            return {"quality": quality, "coverage": [], "size_bytes": int(size_gb * 1024 ** 3),
                    "file_count": 1, "source": "pansou:yingso", "raw_title": f"测试电影 {quality}"}

        # 1.0.52：电影正常档由 4GB 收紧到 2GB——2GB 内的 1080p 优先于 5GB 的 2160p。
        self.assertLess(core.candidate_sort_key(movie("1080p", 1.8), True),
                        core.candidate_sort_key(movie("2160p", 5), True))
        self.assertEqual(core.candidate_size_tier(movie("1080p", 2.0), True), 0)
        self.assertEqual(core.candidate_size_tier(movie("1080p", 2.1), True), 1)
        # 都超过 2GB 时按清晰度排，不因为偏大就不用。
        self.assertLess(core.candidate_sort_key(movie("2160p", 3.5), True),
                        core.candidate_sort_key(movie("1080p", 3), True))
        self.assertEqual(core.candidate_size_tier({"size_bytes": 0}), 0)
        self.assertEqual(core.per_episode_size_bytes("云初令 4K [1GB集]"), 1024 ** 3)
        self.assertEqual(core.per_episode_size_bytes("云初令 单集1.5G"), int(1.5 * 1024 ** 3))

    def test_probe_quark_share_reads_nested_sizes(self):
        """夸克分享根目录是文件夹时，要递归拿到真实总大小和文件数。"""
        core._SIZE_PROBE_CACHE.clear()
        responses = [
            {"data": {"stoken": "s"}},
            {"data": {"list": [{"dir": True, "fid": "f1", "file_name": "第 1 季"},
                                {"dir": False, "size": 100, "file_name": "a.mkv"}]}},
            {"data": {"list": [{"dir": False, "size": 200, "file_name": "b.mkv"},
                                {"dir": False, "size": 300, "file_name": "c.mkv"}]}},
        ]
        with mock.patch.object(core, "load_auth", return_value={"quark": {"cookie": "x"}}), \
             mock.patch.object(core, "http_json", side_effect=responses):
            meta = core.probe_quark_share("https://pan.quark.cn/s/abc")
        self.assertEqual(meta, {"size_bytes": 600, "file_count": 3})

    def test_invalid_configs_are_normalized(self):
        core.save_config({"source_drives": ["quark", "bad"], "target_drive": "bad", "qualities": ["bad"]})
        cfg = core.load_config()
        self.assertEqual(cfg["source_drives"], ["quark"])
        self.assertEqual(cfg["target_drive"], "quark")
        self.assertEqual(cfg["qualities"], ["1080p"])

    def test_download_threads_are_clamped(self):
        """每个文件强制 4–6 段：老配置里的 1/8 也在保存时收敛到区间内。"""
        self.assertEqual(core.load_config()["download_threads"], 4)
        core.save_config({"download_threads": 99})
        self.assertEqual(core.load_config()["download_threads"], 6)
        core.save_config({"download_threads": 1})
        self.assertEqual(core.load_config()["download_threads"], 4)
        core.save_config({"download_threads": "abc"})
        self.assertEqual(core.load_config()["download_threads"], 4)

    def test_old_database_upgrades_without_losing_data(self):
        """老用户从旧版本升级：旧库缺新列时自动补齐，已有数据不能丢。"""
        if core.DB_FILE.exists():
            core.DB_FILE.unlink()
        old = sqlite3.connect(core.DB_FILE)
        old.executescript("""
        CREATE TABLE subscriptions (
          id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL UNIQUE,
          enabled INTEGER NOT NULL DEFAULT 1, qualities_json TEXT, target_drive TEXT,
          last_run_at TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE subscription_files (
          id INTEGER PRIMARY KEY AUTOINCREMENT, subscription_id INTEGER NOT NULL,
          location TEXT NOT NULL, drive TEXT NOT NULL DEFAULT '', path TEXT NOT NULL,
          name TEXT NOT NULL, season INTEGER NOT NULL DEFAULT 1, episode INTEGER NOT NULL DEFAULT 0,
          quality TEXT NOT NULL DEFAULT '', size_bytes INTEGER NOT NULL DEFAULT 0,
          seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          UNIQUE(subscription_id,location,path)
        );
        CREATE TABLE resources (
          id INTEGER PRIMARY KEY AUTOINCREMENT, subscription_id INTEGER NOT NULL,
          signature TEXT NOT NULL, pan_type TEXT NOT NULL, share_url TEXT NOT NULL,
          passcode TEXT NOT NULL DEFAULT '', raw_title TEXT NOT NULL DEFAULT '', quality TEXT,
          coverage_json TEXT NOT NULL DEFAULT '[]', availability TEXT NOT NULL DEFAULT 'active',
          last_checked_at TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          UNIQUE(subscription_id,signature)
        );
        CREATE TABLE activity (
          id INTEGER PRIMARY KEY AUTOINCREMENT, message TEXT NOT NULL,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE transfer_jobs (
          id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, raw_title TEXT NOT NULL DEFAULT '',
          quality TEXT, source_pan TEXT NOT NULL, source_url TEXT NOT NULL,
          source_passcode TEXT NOT NULL DEFAULT '', target_drive TEXT NOT NULL, action TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'queued', own_url TEXT NOT NULL DEFAULT '',
          own_passcode TEXT NOT NULL DEFAULT '', remote_folder TEXT NOT NULL DEFAULT '',
          download_root TEXT NOT NULL DEFAULT '', local_path TEXT NOT NULL DEFAULT '',
          cleanup_requested INTEGER NOT NULL DEFAULT 0,
          cleanup_status TEXT NOT NULL DEFAULT 'not_requested',
          progress INTEGER NOT NULL DEFAULT 0, downloaded_bytes INTEGER NOT NULL DEFAULT 0,
          total_bytes INTEGER NOT NULL DEFAULT 0, message TEXT NOT NULL DEFAULT '',
          error TEXT NOT NULL DEFAULT '',
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        INSERT INTO subscriptions(title, qualities_json, target_drive)
          VALUES ('老剧', '["1080p"]', 'quark');
        INSERT INTO subscription_files(subscription_id, location, drive, path, name, season, episode)
          VALUES (1, 'cloud', 'quark', '/快影自动追剧/S01E01.mp4', 'S01E01.mp4', 1, 1);
        INSERT INTO resources(subscription_id, signature, pan_type, share_url, raw_title, quality)
          VALUES (1, 'quark:old', 'quark', 'https://pan.quark.cn/s/old', '老剧 1080p 更新至5集', '1080p');
        INSERT INTO activity(message) VALUES ('旧版本留下的运行记录');
        """)
        old.commit()
        old.close()

        db = core.db_connect()  # 打开旧库，应自动补列
        sub = db.execute("SELECT * FROM subscriptions WHERE title='老剧'").fetchone()
        self.assertIsNotNone(sub)
        self.assertEqual(sub["douban_id"], "")
        self.assertEqual(sub["episode_total"], 0)
        self.assertEqual(sub["qualities_json"], '["1080p"]')
        files = db.execute("SELECT COUNT(*) n FROM subscription_files").fetchone()["n"]
        self.assertEqual(files, 1)
        resource = db.execute("SELECT * FROM resources").fetchone()
        self.assertIsNone(resource["transferred_at"])
        self.assertEqual(resource["source_label"], "")
        self.assertEqual(resource["file_count"], 0)
        self.assertEqual(db.execute("SELECT COUNT(*) n FROM activity").fetchone()["n"], 1)
        job_columns = {row["name"] for row in db.execute("PRAGMA table_info(transfer_jobs)")}
        for name in ("source_label", "cancel_requested", "subscription_id"):
            self.assertIn(name, job_columns)
        # 升级后的库要能被正常读取和写回
        subs = [row for row in core.list_subscriptions() if row["title"] == "老剧"]
        self.assertEqual(len(subs), 1)
        core.remove_subscription(subs[0]["id"])
        self.assertEqual(db.execute("SELECT COUNT(*) n FROM subscriptions").fetchone()["n"], 0)

    def test_first_authorized_drive_becomes_default_receiver(self):
        core.remember_first_drive("baidu")
        cfg = core.load_config()
        self.assertEqual(cfg["target_drive"], "baidu")
        self.assertEqual(cfg["source_drives"], ["baidu"])
        self.assertEqual(cfg["first_drive"], "baidu")
        # 之后再授权别的网盘，不会改掉用户已经定下的默认
        core.remember_first_drive("quark")
        self.assertEqual(core.load_config()["target_drive"], "baidu")

    def test_saving_cookie_sets_first_drive(self):
        core.save_drive_cookie("baidu", "BDUSS=abc")
        cfg = core.load_config()
        self.assertEqual((cfg["target_drive"], cfg["source_drives"]), ("baidu", ["baidu"]))

    def test_second_aggregator_fills_missing_result(self):
        SearchHandler.calls = []
        servers = [ThreadingHTTPServer(("127.0.0.1", 0), SearchHandler) for _ in range(2)]
        threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in servers]
        for thread in threads:
            thread.start()
        SearchHandler.empty_ports = {servers[0].server_port}
        try:
            cfg = core.load_config()
            cfg["qualities"] = ["2160p"]
            cfg["search_services"] = [f"http://127.0.0.1:{s.server_port}" for s in servers]
            rows = core.aggregate_search("测试剧", cfg)
            self.assertTrue(rows)
            self.assertEqual(len(SearchHandler.calls), 2)
            self.assertEqual(rows[0]["quality"], "2160p")
        finally:
            for server in servers:
                server.shutdown()
                server.server_close()


class DoubanSearchFilterTests(unittest.TestCase):
    def setUp(self):
        core._DOUBAN_CACHE.clear()

    def tearDown(self):
        core._DOUBAN_CACHE.clear()

    def test_chart_and_celebrity_items_are_dropped(self):
        payload = {"subjects": {"items": [
            {"target_type": "tv", "target": {"id": "37296949", "title": "蒸蒸日上",
             "card_subtitle": "中国大陆 / 剧情 喜剧", "cover_url": "", "rating": {"value": 7.8, "count": 59362}}},
            {"target_type": "chart", "target": {"id": "tv_chinese_best_weekly", "title": "华语口碑剧集榜",
             "card_subtitle": "235656人关注"}},
            {"target_type": "movie", "target": {"id": "1292052", "title": "肖申克的救赎",
             "card_subtitle": "美国 / 1994 / 剧情 犯罪"}},
            {"target_type": "celebrity", "target": {"id": "1000001", "title": "某演员", "card_subtitle": ""}},
        ]}}
        with mock.patch.object(core, "http_json", return_value=payload):
            out = core.douban_search("蒸蒸日上")
        self.assertEqual([row["title"] for row in out], ["蒸蒸日上", "肖申克的救赎"])
        self.assertEqual(out[1]["year"], "1994")

    def test_missing_type_with_follower_count_is_dropped(self):
        payload = {"subjects": {"items": [
            {"target": {"id": "no_type_chart", "title": "近期热门剧榜", "card_subtitle": "35161人关注"}},
            {"target": {"id": "1234567", "title": "正常电影", "card_subtitle": "中国大陆 / 2024"}},
        ]}}
        with mock.patch.object(core, "http_json", return_value=payload):
            out = core.douban_search("榜")
        self.assertEqual([row["title"] for row in out], ["正常电影"])


class CloudFetchJobTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self._saved = {k: getattr(core, k) for k in ("HOME_DIR", "DATA_DIR", "DB_FILE", "CONFIG_FILE", "AUTH_FILE")}
        core.HOME_DIR = Path(self.temp.name)
        core.DATA_DIR = core.HOME_DIR / "data"
        core.DATA_DIR.mkdir(parents=True, exist_ok=True)
        core.DB_FILE = core.DATA_DIR / "test.db"
        core.CONFIG_FILE = core.DATA_DIR / "config.json"
        core.AUTH_FILE = core.DATA_DIR / "auth.json"

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(core, k, v)
        gc.collect()
        self.temp.cleanup()

    def test_fetch_uses_remote_path_without_transfer(self):
        root = core.HOME_DIR / "downloads"
        root.mkdir(parents=True, exist_ok=True)
        with mock.patch.object(jobs, "run_fetch"):
            job = jobs.start_fetch("quark", "/快影自动追剧/测试剧/01.mp4", "file", "测试剧", str(root))
        self.assertEqual(job["action"], "fetch")
        self.assertEqual(job["source_url"], "/快影自动追剧/测试剧/01.mp4")
        self.assertEqual(job["quality"], "file")
        self.assertEqual(job["target_drive"], "quark")

    def test_fetch_rejects_unknown_drive(self):
        with self.assertRaises(ValueError):
            jobs.start_fetch("bad", "/a.mp4", "file", "测试剧")

    def test_fetch_requires_remote_path(self):
        with self.assertRaises(ValueError):
            jobs.start_fetch("quark", "  ", "file", "测试剧")


class EpisodeNamingTests(unittest.TestCase):
    """网盘里一堆视频只认出 1 集时，问题通常出在文件名里的集数写法。"""

    def test_title_glued_episode_is_recognized(self):
        for name, expected in [
            ("后会有期.01.2160p.mkv", 1),
            ("后会有期 12.mp4", 12),
            ("后会有期01.mkv", 1),
            ("后会友期.05.1080p.WEB-DL.mp4", 5),
            ("后会友期.EP07.2160p.mkv", 7),
            ("后会有期 1080p 08.mkv", 8),
            ("后会有期 第08集.mp4", 8),
        ]:
            with self.subTest(name=name):
                self.assertEqual((maintenance._episode(name) or (0, 0))[1], expected)

    def test_resolution_year_and_codec_are_not_episodes(self):
        for name in ["后会有期.2026.1080p.mkv", "后会有期.2026.2160p.HDR.mkv",
                     "后会有期 4K.mkv", "后会有期 10bit.mkv"]:
            with self.subTest(name=name):
                self.assertIsNone(maintenance._episode(name))

    def test_season_and_episode_keeps_season(self):
        self.assertEqual(maintenance._episode("后会有期.S01E01.2160p.mkv"), (1, 1, True))
        self.assertEqual(maintenance._episode("后会有期.第2季.01.mkv"), (2, 1, True))
        self.assertEqual(maintenance._episode("后会有期 第二季 01.mkv"), (2, 1, True))
        self.assertEqual(maintenance._episode("后会有期.第十季.03.mkv"), (10, 3, True))
        self.assertEqual(maintenance._season_hint("后会有期 S02/08.mkv"), 2)
        self.assertEqual(maintenance._season_hint("后会有期 第二季/08.mkv"), 2)


if __name__ == "__main__":
    unittest.main()

