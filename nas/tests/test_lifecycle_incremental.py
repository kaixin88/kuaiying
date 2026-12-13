"""End-to-end regression tests for subscription lifecycle optimization:
1. Kuaisou UI mark removal while strictly preserving Kuaisou sort/dedupe priority.
2. Accurate episode coverage parsing (ongoing '全36集 更新至12集', bare '01-16集', variety '期', schema v6 migration).
3. Selective episode-level cloud transfer (Quark & Baidu) — zero duplicate transfers of owned episodes.
4. In-place share folder update detection & exaggerated title interception before transfer.
5. Local NAS incremental download into a single show folder, subfolder all-owned guard, variety 上/下 part skip,
   non-retransferring resume of interrupted downloads, multi-season S02 completion, and quiet post-finale patrol.
"""
from __future__ import annotations

import gc
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import baidu_share
import core
import downloads
import jobs
import kuaisou
import library
import localfiles
import mcp_server
import qshare
import web


class LifecycleBase(unittest.TestCase):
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
        core._SIZE_PROBE_CACHE.clear()
        core._DOUBAN_TOTAL_CACHE.clear()
        kuaisou._CACHE.clear()
        core.save_config(dict(core.DEFAULT_CONFIG, download_root=str(self.root / "downloads"),
                              verify_links=False, kuaisou_enabled=False, qualities=["1080p"]))
        core.db_connect().close()
        web.clear_search_state()

    def tearDown(self):
        web.clear_search_state()
        core._SIZE_PROBE_CACHE.clear()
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


class KuaisouDeLabelAndPriorityTests(LifecycleBase):
    def test_kuaisou_has_no_user_visible_badge_anywhere_but_keeps_top_sort_priority(self):
        item = {"title": "藏海传", "episodes_count": 40}
        res = {
            "quality": "1080p", "pan_type": "quark",
            "share_url": "https://pan.quark.cn/s/ks1",
            "size_bytes": 10 * 1024 ** 3, "file_count": 10,
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "coverage": {"ep_max": 10, "videos": 10, "junk": 0, "archives": 0},
        }
        ks_row = kuaisou.normalize_resource(item, res)
        self.assertEqual(ks_row["source"], "kuaisou")
        self.assertEqual(ks_row["source_label"], "")

        pan_row = {
            "title": "藏海传", "signature": "quark:pan1", "pan_type": "quark",
            "share_url": "https://pan.quark.cn/s/pan1", "passcode": "",
            "raw_title": "藏海传 1080p 更新至 10 集", "quality": "1080p",
            "coverage": [{"season": 1, "start": 1, "end": 10}],
            "size_bytes": 10 * 1024 ** 3, "file_count": 10,
            "source": "pansou:meitizy", "source_label": "Pansou · meitizy",
        }
        # 1) 排序绝对不平权：同清晰度同体积档位下，kuaisou 始终排在 Pansou 前面
        ranked = sorted([pan_row, ks_row], key=lambda r: core.candidate_sort_key(r, preferred_qualities=["1080p"]))
        self.assertEqual(ranked[0]["source"], "kuaisou")
        deduped = core.dedupe_candidates([pan_row, ks_row], "quark", ["1080p"])
        self.assertEqual(len(deduped), 1)
        self.assertEqual(deduped[0]["source"], "kuaisou")

        # 2) Web 搜索结果、MCP 输出、历史任务记录均不暴露「快搜」字样
        built = web.build_search_results([dict(ks_row, source_label="快搜"), pan_row], core.load_config(), verify=False)
        self.assertEqual(built[0]["source_label"], "")
        self.assertEqual(built[1]["source_label"], "Pansou · meitizy")
        self.assertNotIn("source_label", mcp_server._short({"id": "1", "title": "藏海传", "source": "kuaisou", "source_label": "快搜"}))

        jid = core.create_transfer_job(dict(ks_row, source_label="快搜"), "藏海传", "transfer", "quark", False)
        self.assertEqual(core.get_transfer_job(jid)["source_label"], "")

        # 3) 静态前端资源无快搜专属标签样式与提示文案
        static_dir = Path(core.BASE_DIR) / "static"
        html = (static_dir / "index.html").read_text(encoding="utf-8")
        css = (static_dir / "style.css").read_text(encoding="utf-8")
        js = (static_dir / "app.js").read_text(encoding="utf-8")
        self.assertNotIn("内置快搜", html)
        self.assertNotIn(".tag.source.kuaisou", css)
        self.assertNotIn("条快搜片源", js)
        self.assertNotIn("快搜暂未返回", js)
        self.assertNotIn("部分快搜结果", js)

    def test_kuaisou_does_not_use_planned_episode_total_when_ep_max_is_zero(self):
        item = {"title": "新开播剧", "episodes_count": 40}
        res = {"quality": "1080p", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/new1",
               "file_count": 2, "coverage": {"ep_max": 0, "ep_expected": 40, "junk": 0, "archives": 0}}
        row = kuaisou.normalize_resource(item, res)
        self.assertEqual(row["coverage"], [])


class CoverageParsingAndMigrationTests(LifecycleBase):
    def test_ongoing_full_plus_upto_title_tracks_incremental_updates(self):
        t12 = "【庆余年第二季】【全36集】【更新至12集】1080P"
        t14 = "【庆余年第二季】【全36集】【更新至14集】1080P"
        cov12 = core.coverage_of(t12)
        cov14 = core.coverage_of(t14)
        self.assertEqual(cov12, [{"season": 2, "start": 1, "end": 12}])
        self.assertEqual(cov14, [{"season": 2, "start": 1, "end": 14}])
        self.assertEqual(core.coverage_label(cov12, t12), "更新至 12 集")
        self.assertNotEqual(core.content_version({"coverage": cov12}), core.content_version({"coverage": cov14}))

        # 持续更新/连载中 不应被当成已完结全集
        self.assertEqual(core.coverage_of("藏海传 全40集 持续更新中 1080P"), [])
        self.assertEqual(core.coverage_of("藏海传 全集 连载中 1080P"), [])

        # 无前缀集数区间与综艺「期」识别
        bare = core.coverage_of("藏海传 01-16集 1080P")
        self.assertEqual(bare, [{"season": 1, "start": 1, "end": 16}])
        self.assertEqual(core.coverage_count({"coverage": bare}), 16)
        self.assertEqual(core.candidate_size_tier({"coverage": bare, "size_bytes": 16 * 1024 ** 3}, False), 0)
        self.assertEqual(core.coverage_of("现在就出发 更新至12期 1080P"), [{"season": 1, "start": 1, "end": 12}])
        self.assertEqual(core.coverage_label(core.coverage_of("现在就出发 更新至12期"), "现在就出发 更新至12期"), "更新至 12 期")

    def test_schema_v6_repairs_legacy_misclassified_coverage_and_kuaisou_labels(self):
        sub_id = core.add_subscription("迁移剧", ["1080p"], "quark")
        jid = core.create_transfer_job({"pan_type": "quark", "share_url": "https://pan.quark.cn/s/m1"},
                                       "迁移剧", "transfer", "quark", False, subscription_id=sub_id)
        with closing(core.db_connect()) as db:
            db.execute("""INSERT INTO resources(subscription_id,signature,pan_type,share_url,raw_title,
                          coverage_json,availability,source,source_label,transferred_at)
                          VALUES (?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)""",
                       (sub_id, "quark:m1", "quark", "https://pan.quark.cn/s/m1",
                        "【迁移剧】【全36集】【更新至12集】", '[{"season": 1, "start": 1, "end": 36}]',
                        "active", "kuaisou", "快搜"))
            db.execute("UPDATE transfer_jobs SET source_label='快搜' WHERE id=?", (jid,))
            db.execute("PRAGMA user_version=5")
            db.commit()
            core._prepare_schema(db)
            res = db.execute("SELECT coverage_json,transferred_at,source_label FROM resources WHERE signature='quark:m1'").fetchone()
            job_row = db.execute("SELECT source_label FROM transfer_jobs WHERE id=?", (jid,)).fetchone()
        self.assertEqual(json.loads(res["coverage_json"]), [{"season": 1, "start": 1, "end": 12}])
        self.assertIsNone(res["transferred_at"])
        self.assertEqual(res["source_label"], "")
        self.assertEqual(job_row["source_label"], "")


class CloudSelectiveTransferTests(LifecycleBase):
    def test_quark_selective_save_only_transfers_missing_episodes_and_skips_when_all_owned(self):
        saved_payloads = []

        class FakeQuark:
            def _request(self, method, domain, path, params=None, json_data=None):
                if path.endswith("/token"):
                    return {"data": {"stoken": "stk"}}
                if path.endswith("/detail"):
                    pdir = (params or {}).get("pdir_fid")
                    if pdir == "0":
                        return {"data": {"share": {"title": "追更剧"}, "list": [
                            {"fid": "d_1080", "file_name": "1080P", "dir": True},
                            {"fid": "d_4k", "file_name": "4K臻彩", "dir": True},
                            {"fid": "f_ad", "file_name": "宣传.url", "dir": False, "size": 50, "share_fid_token": "t_ad"},
                        ]}}
                    if pdir == "d_1080":
                        return {"data": {"list": [
                            {"fid": "f_e1", "file_name": "S01E01.mkv", "dir": False, "size": 500, "share_fid_token": "t1"},
                            {"fid": "f_e2", "file_name": "S01E02.mkv", "dir": False, "size": 500, "share_fid_token": "t2"},
                            {"fid": "f_e3", "file_name": "S01E03.mkv", "dir": False, "size": 500, "share_fid_token": "t3"},
                        ]}}
                    if pdir == "d_4k":
                        return {"data": {"list": [
                            {"fid": "f_4k3", "file_name": "S01E03.2160p.mkv", "dir": False, "size": 2000, "share_fid_token": "t4k"},
                        ]}}
                    return {"data": {"list": []}}
                if path.endswith("/save"):
                    saved_payloads.append(json_data)
                    return {"status": 200, "data": {"task_id": "task1"}}
                if path.endswith("/task"):
                    return {"data": {"status": 2}}
                return {"status": 200, "data": {"list": []}}

            def list_files(self, fid, page=1, size=200):
                return {"status": 200, "data": {"list": []}}

            def create_folder(self, name, pdir):
                return {"status": 200, "data": {"fid": f"own_{name}"}}

        spec_need_e3 = json.dumps({"owned": [[1, 1, ""], [1, 2, ""]], "qualities": ["1080p"], "sub_season": 1})
        out_buf = io.StringIO()
        with mock.patch.object(qshare, "QuarkClient", return_value=FakeQuark()), \
             mock.patch.object(sys, "argv", ["qshare.py", "--url", "https://pan.quark.cn/s/abcd1234",
                                             "--title", "追更剧 1080p", "--no-share", "--filter-json", spec_need_e3]), \
             mock.patch("sys.stdout", out_buf):
            qshare.main()
        result = json.loads(out_buf.getvalue().strip().splitlines()[-1])
        self.assertTrue(result["ok"])
        self.assertTrue(result.get("selective"))
        self.assertEqual(result["files"], 1)
        self.assertEqual(len(saved_payloads), 1)
        self.assertFalse(saved_payloads[0]["pdir_save_all"])
        self.assertEqual(saved_payloads[0]["fid_list"], ["f_e3"])
        self.assertEqual(saved_payloads[0]["fid_token_list"], ["t3"])

        # 当 E01..E03 全部已有时：0 次 save 请求，直接返回 skipped_all_owned
        saved_payloads.clear()
        spec_all_owned = json.dumps({"owned": [[1, 1, ""], [1, 2, ""], [1, 3, ""]], "qualities": ["1080p"], "sub_season": 1})
        out_buf2 = io.StringIO()
        with mock.patch.object(qshare, "QuarkClient", return_value=FakeQuark()), \
             mock.patch.object(sys, "argv", ["qshare.py", "--url", "https://pan.quark.cn/s/abcd1234",
                                             "--title", "追更剧 1080p", "--no-share", "--filter-json", spec_all_owned]), \
             mock.patch("sys.stdout", out_buf2):
            qshare.main()
        result2 = json.loads(out_buf2.getvalue().strip().splitlines()[-1])
        self.assertTrue(result2["ok"])
        self.assertTrue(result2.get("skipped_all_owned"))
        self.assertEqual(saved_payloads, [])

    def test_baidu_selective_transfer_only_transfers_missing_episodes(self):
        transferred_batches = []

        class FakeBaiduClient:
            def mkdir(self, path):
                return {"errno": 0}

            def list_own(self, path):
                return []

            def token(self):
                return "tok"

        share_files = [
            {"fs_id": 101, "server_filename": "S01E01.mp4", "isdir": 0, "size": 100},
            {"fs_id": 102, "server_filename": "S01E02.mp4", "isdir": 0, "size": 100},
            {"fs_id": 103, "server_filename": "S01E03.mp4", "isdir": 0, "size": 100},
        ]
        spec = json.dumps({"owned": [[1, 1, ""], [1, 2, ""]], "qualities": ["1080p"], "sub_season": 1})
        out = io.StringIO()
        with mock.patch.object(baidu_share, "cookie_str", return_value="BDUSS=x"), \
             mock.patch.object(baidu_share, "Baidu", return_value=FakeBaiduClient()), \
             mock.patch.object(baidu_share, "resolve", return_value=("sid", "uk", "sk")), \
             mock.patch.object(baidu_share, "list_files", return_value=share_files), \
             mock.patch.object(baidu_share, "transfer", side_effect=lambda c, s, u, k, fsids, d: (transferred_batches.append(fsids) or {"errno": 0})), \
             mock.patch.object(sys, "argv", ["baidu_share.py", "--url", "https://pan.baidu.com/s/1abc",
                                             "--title", "百度追更 1080p", "--no-share", "--filter-json", spec]), \
             mock.patch("sys.stdout", out):
            baidu_share.main()
        res = json.loads(out.getvalue().strip().splitlines()[-1])
        self.assertTrue(res["ok"])
        self.assertEqual(transferred_batches, [[103]])

    def test_pruning_duplicate_cloud_file_does_not_wipe_transferred_at(self):
        sub_id = core.add_subscription("防重清洗剧", ["1080p"], "quark")
        with closing(core.db_connect()) as db:
            db.execute("""INSERT INTO resources(subscription_id,signature,pan_type,share_url,raw_title,
                          coverage_json,availability,transferred_at)
                          VALUES (?,?,?,?,?,?,?,CURRENT_TIMESTAMP)""",
                       (sub_id, "quark:r1", "quark", "https://pan.quark.cn/s/r1",
                        "防重清洗剧 更新至2集", '[{"season":1,"start":1,"end":2}]', "active"))
            db.execute("""INSERT INTO subscription_files(subscription_id,location,drive,path,name,season,episode,size_bytes)
                          VALUES (?,'cloud','quark','/快影自动追剧/E01.mkv','E01.mkv',1,1,900),
                                 (?,'cloud','quark','/快影自动追剧/E01_dup.mp4','E01_dup.mp4',1,1,400),
                                 (?,'cloud','quark','/快影自动追剧/E02.mkv','E02.mkv',1,2,900)""",
                       (sub_id, sub_id, sub_id))
            db.commit()
            # 模拟 prune=True 删掉了 E01_dup.mp4，但第 1、2 集仍在云端
            kept_cloud = [
                {"location": "cloud", "drive": "quark", "path": "/快影自动追剧/E01.mkv", "name": "E01.mkv", "season": 1, "episode": 1, "size": 900},
                {"location": "cloud", "drive": "quark", "path": "/快影自动追剧/E02.mkv", "name": "E02.mkv", "season": 1, "episode": 2, "size": 900},
            ]
            library._store_rows(db, sub_id, kept_cloud, [], True)
            still_set = db.execute("SELECT transferred_at FROM resources WHERE signature='quark:r1'").fetchone()[0]
            self.assertIsNotNone(still_set)

            # 若用户在网盘里把第 2 集彻底删掉了，才精准释放包含第 2 集的资源标记以便补齐
            library._store_rows(db, sub_id, kept_cloud[:1], [], True)
            released = db.execute("SELECT transferred_at FROM resources WHERE signature='quark:r1'").fetchone()[0]
            self.assertIsNone(released)


class InPlaceUpdateAndLocalLifecycleTests(LifecycleBase):
    def test_in_place_quark_share_update_without_title_change_triggers_new_episodes(self):
        sub_id = core.add_subscription("固定链接剧", ["1080p"], "quark", episode_total=10, media_type="tv")
        core.save_drive_cookie("quark", "__pus=validcookie")
        cfg = core.load_config()
        share_cand = {
            "signature": "quark:fixed", "pan_type": "quark",
            "share_url": "https://pan.quark.cn/s/fixed123", "passcode": "",
            "raw_title": "固定链接剧 1080P 持续更新", "quality": "1080p",
            "coverage": [],
        }
        share_files_state = [
            {"dir": False, "size": 100, "file_name": "S01E01.mkv"},
            {"dir": False, "size": 100, "file_name": "S01E02.mkv"},
        ]
        transferred_specs = []

        def fake_http_json(url, method="GET", body=None, headers=None, timeout=12):
            if "/sharepage/token" in url:
                return {"code": 0, "data": {"stoken": "stk"}}
            return {"data": {"list": list(share_files_state)}}

        def fake_save(drive, item, title, save_cfg):
            spec = save_cfg.get("_filter_spec") or {}
            transferred_specs.append(spec.get("owned"))
            owned_nums = {x[1] for x in (spec.get("owned") or [])}
            with closing(core.db_connect()) as db:
                for idx in range(1, len(share_files_state) + 1):
                    if idx not in owned_nums:
                        db.execute("""INSERT OR IGNORE INTO subscription_files(subscription_id,location,drive,path,name,season,episode,size_bytes)
                                      VALUES (?,'cloud','quark',?,?,1,?,100)""",
                                   (sub_id, f"/快影自动追剧/S01E{idx:02d}.mkv", f"S01E{idx:02d}.mkv", idx))
                db.commit()
            return {"drive": drive, "folder": "/快影自动追剧/固定链接剧 1080p", "share_url": "", "passcode": ""}

        with mock.patch.object(core, "http_json", side_effect=fake_http_json), \
             mock.patch.object(core, "aggregate_search", side_effect=lambda *a, **k: ([dict(share_cand)], {})), \
             mock.patch.object(core, "save_to_drive", side_effect=fake_save), \
             mock.patch.object(library, "sync", side_effect=lambda sid, c, prune=False: {
                 "cloud": core._owned_episode_count(core.db_connect(), sid, "cloud"), "unit": "集"}):
            row = core.db_connect().execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
            r1 = core.run_subscription(row, cfg)
            self.assertEqual(r1["saved"], 1)
            self.assertEqual(transferred_specs[-1], [])

            # 无新集再巡检：不重存
            core._SIZE_PROBE_CACHE.clear()
            row = core.db_connect().execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
            r2 = core.run_subscription(row, cfg)
            self.assertEqual(r2["saved"], 0)

            # UP 主在原链接内追加了 S01E03.mkv、S01E04.mkv（标题仍为“持续更新”未变！）
            share_files_state.extend([
                {"dir": False, "size": 100, "file_name": "S01E03.mkv"},
                {"dir": False, "size": 100, "file_name": "S01E04.mkv"},
            ])
            core._SIZE_PROBE_CACHE.clear()
            row = core.db_connect().execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
            r3 = core.run_subscription(row, cfg)
            self.assertEqual(r3["saved"], 1)
            # 传给转存器的已拥有列表包含第 1、2 集，只差量转存第 3、4 集
            self.assertEqual(sorted(x[1] for x in transferred_specs[-1]), [1, 2])

    def test_local_incremental_merges_into_single_folder_and_isolates_job_delete(self):
        sub_id = core.add_subscription("单目录追更剧", ["1080p"], "quark", episode_total=4, media_type="tv")
        dl_root = core.download_root_path()
        core.save_config(dict(core.load_config(), subscription_save_mode="local"))

        class DynamicQuark:
            remote_tree = []
            downloaded_ids = []

            def list_files(self, fid, **kwargs):
                if fid == "0":
                    return {"status": 200, "code": 0, "data": {"list": [{"fid": "dir1", "file_name": "batch", "dir": True}]}}
                return {"status": 200, "code": 0, "data": {"list": list(self.remote_tree)}}

            def download_file(self, fid, path, **kwargs):
                self.downloaded_ids.append(fid)
                Path(path).write_bytes(b"V" * 10)

        client = DynamicQuark()
        with mock.patch.object(downloads, "QuarkClient", return_value=client), \
             mock.patch.object(downloads, "load_auth", return_value={"quark": {"cookie": "c=1"}}), \
             mock.patch.object(library, "_client", return_value=None):
            # 第 1 批：下载 E01, E02
            client.remote_tree = [
                {"fid": "id_e1", "file_name": "S01E01.mp4", "file_type": 1, "size": 10},
                {"fid": "id_e2", "file_name": "S01E02.mp4", "file_type": 1, "size": 10},
            ]
            j1 = core.create_transfer_job(
                {"pan_type": "quark", "share_url": "https://pan.quark.cn/s/u1", "quality": "1080p", "raw_title": "单目录追更剧 更至2集"},
                "单目录追更剧", "download", "quark", False, str(dl_root), subscription_id=sub_id)
            with mock.patch.object(core, "save_to_drive", return_value={"drive": "quark", "folder": "/batch"}):
                jobs.run_job(j1)

            # 第 2 批：远端含 E01..E04，应只下载 E03, E04 且落入同一个文件夹（不产生 (2)）
            client.remote_tree = [
                {"fid": "id_e1", "file_name": "S01E01.mp4", "file_type": 1, "size": 10},
                {"fid": "id_e2", "file_name": "S01E02.mp4", "file_type": 1, "size": 10},
                {"fid": "id_e3", "file_name": "S01E03.mp4", "file_type": 1, "size": 10},
                {"fid": "id_e4", "file_name": "S01E04.mp4", "file_type": 1, "size": 10},
            ]
            j2 = core.create_transfer_job(
                {"pan_type": "quark", "share_url": "https://pan.quark.cn/s/u2", "quality": "1080p", "raw_title": "单目录追更剧 全4集"},
                "单目录追更剧", "download", "quark", False, str(dl_root), subscription_id=sub_id)
            with mock.patch.object(core, "save_to_drive", return_value={"drive": "quark", "folder": "/batch"}):
                jobs.run_job(j2)

        self.assertEqual(client.downloaded_ids, ["id_e1", "id_e2", "id_e3", "id_e4"])
        p1 = Path(core.get_transfer_job(j1)["local_path"])
        p2 = Path(core.get_transfer_job(j2)["local_path"])
        self.assertEqual(p1, p2)
        self.assertFalse((dl_root / f"{p1.name} (2)").exists())
        self.assertEqual(sorted(x.name for x in p1.glob("*.mp4")),
                         ["S01E01.mp4", "S01E02.mp4", "S01E03.mp4", "S01E04.mp4"])

        # 收齐 4/4 后自动标记完结，再次巡检 0 搜索、0 新日志
        with closing(core.db_connect()) as db:
            sub_row = db.execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
            self.assertTrue(sub_row["completed_at"])
        with mock.patch.object(core, "aggregate_search") as search_mock:
            res_after = core.run_subscription(sub_row, core.load_config())
        search_mock.assert_not_called()
        self.assertEqual(res_after["saved"], 0)

        # 删除任务 j2 的本地文件：只删 E03, E04，同目录内的 E01, E02 完好保留
        del_res = library.delete_job_files(j2, "local")
        self.assertEqual(del_res["local"], 2)
        self.assertEqual(sorted(x.name for x in p1.glob("*.mp4")), ["S01E01.mp4", "S01E02.mp4"])

    def test_subfolder_all_owned_never_redownloads_and_variety_parts_skip_owned(self):
        sub_id = core.add_subscription("综艺子目录测试", ["1080p"], "quark")
        dl_root = core.download_root_path()
        show_dir = dl_root / "综艺子目录测试 1080p"
        sub_dir = show_dir / "Season 1"
        sub_dir.mkdir(parents=True)
        part_up = sub_dir / "现在就出发.第10期上.mp4"
        part_up.write_bytes(b"UPDATA")
        with closing(core.db_connect()) as db:
            db.execute("""INSERT INTO subscription_files(subscription_id,location,drive,path,name,season,episode,size_bytes)
                          VALUES (?,'local','nas',?,'现在就出发.第10期上.mp4',1,10,6)""",
                       (sub_id, str(part_up)))
            db.commit()

        jid = core.create_transfer_job(
            {"pan_type": "quark", "share_url": "https://pan.quark.cn/s/v1", "quality": "1080p"},
            "综艺子目录测试", "download", "quark", True, str(dl_root), subscription_id=sub_id)
        downloads.set_job(core.get_transfer_job(jid))
        try:
            # 1) 既有第10期上 + 新增第10期下：跳过第10期上，只保留第10期下
            needed, shortcut = downloads._filter_subscription_files([
                {"id": "u", "relative": "Season 1/现在就出发.第10期上.mp4", "size": 6},
                {"id": "d", "relative": "Season 1/现在就出发.第10期下.mp4", "size": 6},
            ], dl_root, "综艺子目录测试 1080p")
            self.assertIsNone(shortcut)
            self.assertEqual([x["id"] for x in needed], ["d"])

            # 2) 子目录下全部文件本地都已拥有（即使子目录无独立 manifest）：返回 all_owned=True，绝不退回全量重下！
            needed2, shortcut2 = downloads._filter_subscription_files([
                {"id": "u", "relative": "Season 1/现在就出发.第10期上.mp4", "size": 6},
            ], dl_root, "综艺子目录测试 1080p")
            self.assertEqual(needed2, [])
            self.assertIsNotNone(shortcut2)
            self.assertTrue(shortcut2["all_owned"])
        finally:
            downloads.set_job(None)

        # 3) all_owned=True 且开启下载后自动清理时，临时网盘目录仍能正常核验并清理
        temp_folder = f"{jobs.TEMP_REMOTE_ROOT}/综艺子目录测试 · 临时下载 {jid}"
        core.update_transfer_job(jid, remote_folder=temp_folder)
        with mock.patch.object(downloads, "cleanup_remote") as clean_mock:
            ok, _ = jobs._cleanup(jid, "quark", temp_folder, all_owned=True)
        self.assertTrue(ok)
        clean_mock.assert_called_once_with("quark", temp_folder)

    def test_interrupted_download_with_remote_folder_resumes_without_retransfer(self):
        sub_id = core.add_subscription("断点免重存剧", ["1080p"], "quark", episode_total=6, media_type="tv")
        dl_root = core.download_root_path()
        cand = {"signature": "quark:res1", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/res1",
                "quality": "1080p", "raw_title": "断点免重存剧 更新至2集"}
        jid = core.create_transfer_job(cand, "断点免重存剧", "download", "quark", False,
                                       str(dl_root), subscription_id=sub_id)
        core.update_transfer_job(jid, status="downloading", remote_folder="/快影自动追剧/NAS下载/断点免重存剧 · 下载 1")
        with closing(core.db_connect()) as db:
            db.execute("""INSERT INTO resources(subscription_id,signature,pan_type,share_url,raw_title,
                          coverage_json,availability,transferred_at)
                          VALUES (?,?,?,?,?,?,?,CURRENT_TIMESTAMP)""",
                       (sub_id, "quark:res1", "quark", cand["share_url"], cand["raw_title"],
                        '[{"season":1,"start":1,"end":2}]', "active"))
            db.commit()

        # 模拟进程重启恢复：因为 remote_folder 已存在，不应撤销 transferred_at
        jobs.recover_interrupted(grace_seconds=0)
        with closing(core.db_connect()) as db:
            tr_at = db.execute("SELECT transferred_at FROM resources WHERE signature='quark:res1'").fetchone()[0]
        self.assertIsNotNone(tr_at)

        # 重试该任务：跳过 save_to_drive（0 次调用），直接从已有 remote_folder 下载到本地
        def fake_dl(drive, folder, root, title, progress):
            d = downloads._destination(root, title)
            (d / "S01E01.mp4").write_bytes(b"111")
            return localfiles.save_manifest(d, [{"id": "1", "relative": "S01E01.mp4", "size": 3}],
                                            job_uuid=core.get_transfer_job(jid)["job_uuid"], merge=True)

        with mock.patch.object(core, "save_to_drive") as save_mock, \
             mock.patch.object(downloads, "download_remote", side_effect=fake_dl), \
             mock.patch.object(library, "_client", return_value=None):
            requeued = jobs.retry_job(jid)
            self.assertEqual(requeued["id"], jid)
            import time
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and core.get_transfer_job(jid)["status"] != "completed":
                time.sleep(0.05)
        save_mock.assert_not_called()
        self.assertEqual(core.get_transfer_job(jid)["status"], "completed")

    def test_completed_cloud_subscription_still_reconciles_before_silent_skip(self):
        """完结静默不能跳过云端对账，否则云端文件被删后永远发现不了缺集。"""
        sub_id = core.add_subscription("完结对账剧", ["1080p"], "quark", episode_total=1, media_type="tv")
        with closing(core.db_connect()) as db:
            db.execute("UPDATE subscriptions SET completed_at=CURRENT_TIMESTAMP WHERE id=?", (sub_id,))
            db.commit()
            row = db.execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
        cfg = dict(core.load_config(), subscription_save_mode="cloud")
        with mock.patch.object(library, "sync") as sync_mock, \
             mock.patch.object(core, "aggregate_search", return_value=([], {})):
            core.run_subscription(row, cfg)
        sync_mock.assert_called_once()

    def test_legacy_shared_manifest_without_job_uuid_is_not_deleted(self):
        """老清单没有本任务 job_uuid 时，不能把共享目录里其他任务的剧集一起删掉。"""
        root = core.download_root_path(core.load_config())
        shared = root / "共享剧"
        shared.mkdir(parents=True)
        target = shared / "S01E01.mp4"
        target.write_bytes(b"x")
        core.atomic_json(shared / localfiles.MANIFEST, {
            "version": 1, "verified": True,
            "files": [{"id": "new", "relative": "S01E01.mp4", "size": 1, "job_uuid": "new-uuid"}],
        })
        core.atomic_json(shared / localfiles.OWNER, {
            "app": "kuaiying", "kind": "download", "job_uuid": "new-uuid",
            "job_uuids": ["new-uuid"], "subscription_id": 1,
        })
        job = {"local_path": str(shared), "download_root": str(root),
               "job_uuid": "legacy-uuid", "action": "download"}
        removed, notes = library._delete_job_local(job, None, core.load_config())
        self.assertEqual(removed, 0)
        self.assertTrue(target.exists())
        self.assertTrue(any("未删除" in x for x in notes))

    def test_season_two_completion_and_fill_episode_totals_rotation(self):
        # 5 部无集数综艺不阻塞第 6 部新剧拉取豆瓣总集数
        for idx in range(5):
            core.add_subscription(f"常驻综艺{idx}", ["1080p"], "quark", douban_id=f"var_{idx}")
        s2_id = core.add_subscription("庆余年 第二季", ["1080p"], "quark", douban_id="s2_36")

        def fake_total(did):
            return 36 if did == "s2_36" else 0

        with mock.patch.object(core, "douban_episode_total", side_effect=fake_total):
            core.fill_episode_totals(limit=5)
            core.fill_episode_totals(limit=5)
        with closing(core.db_connect()) as db:
            total = db.execute("SELECT episode_total FROM subscriptions WHERE id=?", (s2_id,)).fetchone()[0]
            self.assertEqual(total, 36)
            for ep in range(1, 37):
                db.execute("""INSERT INTO subscription_files(subscription_id,location,drive,path,name,season,episode,size_bytes)
                              VALUES (?,'cloud','quark',?,?,2,?,100)""",
                           (s2_id, f"/s2/S02E{ep:02d}.mkv", f"S02E{ep:02d}.mkv", ep))
            db.commit()
            s2_row = db.execute("SELECT * FROM subscriptions WHERE id=?", (s2_id,)).fetchone()

        with mock.patch.object(core, "aggregate_search") as search_mock, \
             mock.patch.object(library, "sync", return_value={"cloud": 36, "unit": "集"}):
            res = core.run_subscription(s2_row, core.load_config())
        search_mock.assert_not_called()
        self.assertEqual((res["owned"], res["total"]), (36, 36))


if __name__ == "__main__":
    unittest.main()
