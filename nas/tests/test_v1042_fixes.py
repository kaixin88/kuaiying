"""1.0.42 专项回归测试：
1. 同一部电视剧追剧合并为单条任务卡片展示，带『✓ 云端已完成』标志与云端/本地集数说明，杜绝衍生多条碎片任务与假云端任务。
2. 片源选择动态按缺集收益排序，识破虚标集数、剔除纯片头片尾杂项与未选 4K 子集，杜绝 1-7 + 12-15 中间漏 8-11。
3. 修复『网盘空间不足』误报、百度短链前导 1 / root=1 协议错误、夸克非会员大目录分批转存兜底，以及百度设为首选时的搜索优先排序。
4. 『清空全部记录』同步清空已授权网盘中快影目录内的全部内容（严格保护根目录与其它目录）。
5. 夸克/百度授权完成后自动转存对应测试文件且永久保留不删除。
6. 首次引导完成后搜索页上线测试提示弹窗、版本号同步与按需检查更新接口。
"""
from __future__ import annotations

import gc
import io
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.request
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import auth
import baidu_share
import core
import housekeeping
import jobs
import library
import mcp_server
import qshare
import web


class V1042FixesTests(unittest.TestCase):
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

    def test_single_unified_task_card_for_tv_subscription_with_cloud_done_badge(self):
        sub_id = core.add_subscription("测试长剧", ["1080p"], "quark", episode_total=15, media_type="tv")
        cfg = dict(core.load_config(), subscription_save_mode="local")
        core.save_config(cfg)
        dl_root = str(core.download_root_path(cfg))

        # 模拟后台为同一部电视剧提交了 3 个分段下载子任务
        j1 = core.create_transfer_job(
            {"pan_type": "quark", "share_url": "https://pan.quark.cn/s/seg1", "quality": "1080p",
             "raw_title": "测试长剧 01-07集"},
            "测试长剧", "download", "quark", False, dl_root, subscription_id=sub_id)
        j2 = core.create_transfer_job(
            {"pan_type": "quark", "share_url": "https://pan.quark.cn/s/seg2", "quality": "1080p",
             "raw_title": "测试长剧 08-11集"},
            "测试长剧", "download", "quark", False, dl_root, subscription_id=sub_id)
        j3 = core.create_transfer_job(
            {"pan_type": "quark", "share_url": "https://pan.quark.cn/s/seg3", "quality": "1080p",
             "raw_title": "测试长剧 12-15集"},
            "测试长剧", "download", "quark", False, dl_root, subscription_id=sub_id)
        core.update_transfer_job(j1, status="completed", progress=100,
                                 remote_folder="/快影自动追剧/NAS下载/测试长剧 1", local_path=dl_root + "/测试长剧")
        core.update_transfer_job(j2, status="downloading", progress=45, downloaded_bytes=450, total_bytes=1000,
                                 remote_folder="/快影自动追剧/NAS下载/测试长剧 2", message="正在下载 S01E09.mp4")
        core.update_transfer_job(j3, status="queued", progress=10,
                                 remote_folder="/快影自动追剧/NAS下载/测试长剧 3", message="转存完成 · 下载排队中")

        with closing(core.db_connect()) as db:
            for ep in range(1, 16):
                db.execute("""INSERT INTO subscription_files(subscription_id,location,drive,path,name,season,episode,size_bytes)
                              VALUES (?,'cloud','quark',?,?,1,?,100)""",
                           (sub_id, f"/快影自动追剧/S01E{ep:02d}.mp4", f"S01E{ep:02d}.mp4", ep))
            for ep in range(1, 8):
                db.execute("""INSERT INTO subscription_files(subscription_id,location,drive,path,name,season,episode,size_bytes)
                              VALUES (?,'local','nas',?,?,1,?,100)""",
                           (sub_id, f"{dl_root}/测试长剧/S01E{ep:02d}.mp4", f"S01E{ep:02d}.mp4", ep))
            db.commit()
            sub_row = dict(db.execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone())

        # 本地下载模式下，_ensure_auto_job 绝不再衍生第 4 条『网盘端已入库』transfer 任务
        library._ensure_auto_job(sub_row, cfg, 15)
        raw_count = core.db_connect().execute("SELECT COUNT(*) FROM transfer_jobs WHERE subscription_id=?", (sub_id,)).fetchone()[0]
        self.assertEqual(raw_count, 3)

        # 页面展示层将 3 个分段合并为唯一 1 条追剧任务卡，带云端已完成标志与清晰说明
        shown = core.list_display_jobs()
        self.assertEqual(len(shown), 1)
        card = shown[0]
        self.assertTrue(card["merged_subscription"])
        self.assertEqual(card["source_count"], 3)
        self.assertTrue(card["cloud_done"])
        self.assertIn("✓ 云端已完成", card["cloud_badge"])
        self.assertIn("15", card["cloud_badge"])
        self.assertEqual(len(card["sub_tasks"]), 3)
        joined_lines = "\n".join(card["summary_lines"])
        self.assertIn("云端已完成", joined_lines)
        self.assertIn("1-7", joined_lines)

    def test_fills_episodes_8_to_11_and_skips_opening_ending_extras(self):
        """复现用户真实痛点：候选含 1-7、纯片头片尾、虚标『更至15集』(实际仅12-15) 以及真实 8-11，
        必须剔除片头片尾并把 1-7、8-11、12-15 全部集齐，中间 8-11 绝不留白！
        """
        sub_id = core.add_subscription("迷雾剧场", ["1080p"], "quark", episode_total=15, media_type="tv")
        core.save_drive_cookie("quark", "__pus=valid")
        cfg = dict(core.load_config(), subscription_save_mode="local", verify_links=False)

        candidates = [
            {"signature": "quark:s1_7", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/s1_7",
             "raw_title": "迷雾剧场 1080P 更新至11集", "quality": "1080p",
             "coverage": [{"season": 1, "start": 1, "end": 11}]},
            {"signature": "quark:oped", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/oped",
             "raw_title": "迷雾剧场 1080P 纯享整理", "quality": "1080p",
             "coverage": []},
            {"signature": "quark:s12_15", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/s12_15",
             "raw_title": "迷雾剧场 1080P 全15集", "quality": "1080p",
             "coverage": [{"season": 1, "start": 1, "end": 15}]},
            {"signature": "quark:s8_11", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/s8_11",
             "raw_title": "迷雾剧场 1080P 第08-11集", "quality": "1080p",
             "coverage": [{"season": 1, "start": 8, "end": 11}]},
        ]

        # 模拟夸克远端真实目录：s1_7 里的 8-11 是 4K（用户未选 4K），oped 里只有片头和片尾，s12_15 实际只有 12-15
        share_trees = {
            "s1_7": ([{"dir": False, "size": 500, "file_name": f"S01E{n:02d}.1080p.mp4"} for n in range(1, 8)]
                     + [{"dir": False, "size": 2000, "file_name": f"S01E{n:02d}.2160p.4K.mkv"} for n in range(8, 12)]),
            "oped": [
                {"dir": False, "size": 80, "file_name": "迷雾剧场_片头.mp4"},
                {"dir": False, "size": 80, "file_name": "迷雾剧场_片尾.mp4"},
            ],
            "s12_15": [{"dir": False, "size": 500, "file_name": f"S01E{n:02d}.1080p.mp4"} for n in range(12, 16)],
            "s8_11": [{"dir": False, "size": 500, "file_name": f"S01E{n:02d}.1080p.mp4"} for n in range(8, 12)],
        }

        def fake_http_json(url, method="GET", body=None, headers=None, timeout=12):
            if "/sharepage/token" in url:
                return {"code": 0, "data": {"stoken": f"stk_{(body or {}).get('pwd_id')}"}}
            for sid, tree in share_trees.items():
                if f"pwd_id={sid}" in url:
                    return {"data": {"list": list(tree)}}
            return {"data": {"list": []}}

        submitted_sigs = []

        def fake_start_job(item, title, action, drive, cleanup, root, subscription_id=None):
            submitted_sigs.append(item["signature"])
            jid = core.create_transfer_job(item, title, action, drive, cleanup, root, subscription_id=subscription_id)
            return {"id": jid}

        # 同时验证『无片头片尾』正片标题绝不会被误判为花絮剔除
        self.assertFalse(core.is_extra_title("迷雾剧场 S01 1080P 无片头片尾纯净版 全15集"))
        self.assertTrue(core.is_extra_title("迷雾剧场 片头片尾合集"))

        row = core.db_connect().execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
        with mock.patch.object(core, "http_json", side_effect=fake_http_json), \
             mock.patch.object(core, "aggregate_search", side_effect=lambda *a, **k: ([dict(x) for x in candidates], {})), \
             mock.patch.object(jobs, "start_job", side_effect=fake_start_job):
            res = core.run_subscription(row, cfg)

        # 1.0.52：清晰度只是偏好——s1_7 里 1-7 是 1080p、8-11 是 4K，现在整包照收（不再剔除 4K），
        # 一轮就拿到 1-11；s8_11 的 1080p 8-11 已被覆盖不再重复转存，s12_15 补齐 12-15，共 2 次提交。
        self.assertEqual(res["saved"], 2)
        self.assertEqual(res.get("total"), 15)
        self.assertNotIn("quark:oped", submitted_sigs, "片头片尾分享绝不能被当成正片任务提交")
        self.assertEqual(set(submitted_sigs), {"quark:s1_7", "quark:s12_15"})

    def test_no_false_capacity_error_and_baidu_protocol_and_preferred_drive_sort(self):
        # 1) 夸克/百度正常任务响应里带 use_capacity / free_space / /api/quota 或 41023 单次文件数限制时，绝不能误报网盘容量不足
        quark_task_fail = '夸克转存任务失败：{"status":200,"code":41023,"data":{"status":3,"use_capacity":0,"save_as_sum_num":50}}'
        self.assertNotIn("容量不足", core.humanize_drive_error(quark_task_fail))
        baidu_other_fail = '{"errno":2,"free_space":375809638400,"request_id":123}'
        self.assertNotIn("容量不足", core.humanize_drive_error(baidu_other_fail))
        # 真正空间满时仍准确提示容量不足
        self.assertIn("容量不足", core.humanize_drive_error('百度转存失败（errno=-32，空间不足）'))
        self.assertIn("容量不足", core.humanize_drive_error('{"code":23018,"message":"capacity limit"}'))

        # 2) 百度短链 /s/19vWrCFOeXhG2LoagmZv-6w?pwd=s3ep 校验去除前导 1，且列根目录传 root=1 不传 dir=/
        surl, pwd = baidu_share.parse_share("https://pan.baidu.com/s/19vWrCFOeXhG2LoagmZv-6w?pwd=s3ep")
        self.assertEqual(pwd, "s3ep")
        page_surl, verify_surl = baidu_share._split_surl(surl)
        self.assertEqual(page_surl, "19vWrCFOeXhG2LoagmZv-6w")
        self.assertEqual(verify_surl, "9vWrCFOeXhG2LoagmZv-6w")

        called_reqs = []

        class MockBaidu:
            def req(self, path, params=None, data=None, timeout=45):
                called_reqs.append((path, dict(params or {}), dict(data or {})))
                return {"errno": 0, "list": [{"fs_id": 1, "server_filename": "README.md", "isdir": 0, "size": 12}]}

        mb = MockBaidu()
        rows = baidu_share.list_files(mb, "31814", "23584", "/", sekey="sk_decoded")
        self.assertEqual(len(rows), 1)
        self.assertEqual(called_reqs[0][1].get("root"), 1)
        self.assertNotIn("dir", called_reqs[0][1])
        self.assertEqual(called_reqs[0][1].get("sekey"), "sk_decoded")

        # 3) 百度设为首选 (target_drive='baidu') 时，搜索结果百度排在夸克前面
        q_item = {"signature": "quark:1", "pan_type": "quark", "share_url": "https://pan.quark.cn/s/1",
                  "raw_title": "热播剧 1080P 全10集", "quality": "1080p", "size_bytes": 5 * 1024 ** 3,
                  "coverage": [{"season": 1, "start": 1, "end": 10}], "source": "kuaisou"}
        b_item = {"signature": "baidu:1", "pan_type": "baidu", "share_url": "https://pan.baidu.com/s/1abc",
                  "raw_title": "热播剧 1080P 全10集", "quality": "1080p", "size_bytes": 0,
                  "coverage": [{"season": 1, "start": 1, "end": 10}], "source": "pansou:duoduo"}
        cfg_baidu_first = dict(core.load_config(), target_drive="baidu", qualities=["1080p"], verify_links=False)
        built = web.build_search_results(
            sorted([q_item, b_item], key=lambda x: core.candidate_sort_key(x, preferred_qualities=["1080p"], preferred_drive="baidu")),
            cfg_baidu_first, verify=False)
        self.assertEqual(built[0]["pan"], "baidu")

    def test_quark_whole_save_file_limit_falls_back_to_10_file_batches(self):
        saved_calls = []

        class NonVipQuark:
            def _request(self, method, domain, path, params=None, json_data=None):
                if path.endswith("/token"):
                    return {"data": {"stoken": "stk"}}
                if path.endswith("/detail"):
                    return {"data": {"share": {"title": "多集剧"}, "list": [
                        {"fid": f"f{i}", "file_name": f"E{i:02d}.mp4", "dir": False, "size": 100, "share_fid_token": f"t{i}"}
                        for i in range(1, 16)
                    ]}}
                if path.endswith("/save"):
                    saved_calls.append(json_data)
                    if json_data.get("pdir_save_all"):
                        raise RuntimeError('{"status":400,"code":41023,"message":"转存文件数超出限制"}')
                    return {"status": 200, "data": {"task_id": "t1"}}
                if path.endswith("/task"):
                    return {"data": {"status": 2}}
                return {"status": 200, "data": {"list": []}}

            def list_files(self, fid, page=1, size=200):
                return {"status": 200, "data": {"list": []}}

            def create_folder(self, name, pdir):
                return {"status": 200, "data": {"fid": f"dir_{name}"}}

        out = io.StringIO()
        with mock.patch.object(qshare, "QuarkClient", return_value=NonVipQuark()), \
             mock.patch.object(sys, "argv", ["qshare.py", "--url", "https://pan.quark.cn/s/8709a1ef96f4",
                                             "--title", "多集剧", "--no-share"]), \
             mock.patch("sys.stdout", out):
            qshare.main()
        res = json.loads(out.getvalue().strip().splitlines()[-1])
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["files"], 15)
        chunk_calls = [c for c in saved_calls if not c.get("pdir_save_all")]
        self.assertEqual([len(c["fid_list"]) for c in chunk_calls], [10, 5])

    def test_reset_clears_kuaiying_cloud_folders_safely_on_quark_and_baidu(self):
        core.save_drive_cookie("quark", "__pus=qcookie")
        core.save_drive_cookie("baidu", "BDUSS=bcookie")
        core.add_subscription("待清空剧", ["1080p"], "quark")

        deleted_quark_fids = []
        deleted_baidu_paths = []

        class FakeQ:
            def __init__(self, cookie=None, timeout=12.0):
                self.client = mock.MagicMock()

            def list_files(self, fid, page=1, size=200):
                if fid == "0":
                    return {"status": 200, "code": 0, "data": {"list": [
                        {"fid": "fid_ky", "file_name": "快影自动追剧", "file_type": 0},
                        {"fid": "fid_personal", "file_name": "个人家庭相册", "file_type": 0},
                    ]}}
                if fid == "fid_ky":
                    return {"status": 200, "code": 0, "data": {"list": [
                        {"fid": "sub_a", "file_name": "待清空剧 1080p", "file_type": 0},
                        {"fid": "sub_test", "file_name": "授权连通测试", "file_type": 0},
                    ]}}
                return {"status": 200, "code": 0, "data": {"list": []}}

            def delete_files(self, fids):
                deleted_quark_fids.extend(fids)
                return {"status": 200}

        class FakeB:
            def __init__(self, cookie=None):
                pass

            def token(self):
                return "bdstoken"

            def list_own(self, path):
                if path == "/快影自动追剧":
                    return [
                        {"server_filename": "待清空剧 1080p", "path": "/快影自动追剧/待清空剧 1080p", "isdir": 1},
                        {"server_filename": "授权连通测试", "path": "/快影自动追剧/授权连通测试", "isdir": 1},
                    ]
                return []

            def req(self, api_path, params=None, data=None):
                if api_path == "/api/filemanager" and (params or {}).get("opera") == "delete":
                    deleted_baidu_paths.extend(json.loads(data["filelist"]))
                return {"errno": 0}

        with mock.patch("drives.quark_cli.QuarkClient", FakeQ), \
             mock.patch("baidu_share.Baidu", FakeB):
            res = housekeeping.reset_records("清空", confirm=True, clear_cloud=True)

        self.assertEqual(res["subscriptions"], 1)
        self.assertEqual(res["cloud_deleted"], 4)
        self.assertEqual(deleted_quark_fids, ["sub_a", "sub_test"])
        self.assertNotIn("fid_personal", deleted_quark_fids, "严禁触碰快影目录以外的个人文件夹")
        self.assertNotIn("fid_ky", deleted_quark_fids, "清空目录内所有内容，不误删根或上级")
        self.assertEqual(deleted_baidu_paths, ["/快影自动追剧/待清空剧 1080p", "/快影自动追剧/授权连通测试"])
        self.assertTrue(auth.configured("quark") and auth.configured("baidu"))

    def test_auth_saves_permanent_test_file_for_quark_and_baidu(self):
        self.assertEqual(auth.AUTH_TEST_SHARES["quark"]["share_url"], "https://pan.quark.cn/s/8709a1ef96f4")
        self.assertEqual(auth.AUTH_TEST_SHARES["baidu"]["share_url"],
                         "https://pan.baidu.com/s/19vWrCFOeXhG2LoagmZv-6w?pwd=s3ep")
        self.assertEqual(auth.AUTH_TEST_SHARES["baidu"]["passcode"], "s3ep")

        core.save_drive_cookie("quark", "__pus=q1")
        core.save_drive_cookie("baidu", "BDUSS=b1")
        saved_calls = []

        def fake_save(drive, cand, title, cfg):
            saved_calls.append((drive, cand["share_url"], cand["passcode"], title))
            return {"drive": drive, "folder": f"/快影自动追剧/{title}"}

        with mock.patch.object(auth, "save_to_drive", side_effect=fake_save), \
             mock.patch("downloads.cleanup_remote") as cleanup_mock:
            r_q = auth.save_auth_test_file("quark")
            r_b = auth.save_auth_test_file("baidu")

        self.assertTrue(r_q["ok"] and r_b["ok"])
        cleanup_mock.assert_not_called()  # 百度和夸克的测试文件永久保留，不执行删除
        self.assertEqual(saved_calls, [
            ("quark", "https://pan.quark.cn/s/8709a1ef96f4", "", "授权连通测试"),
            ("baidu", "https://pan.baidu.com/s/19vWrCFOeXhG2LoagmZv-6w?pwd=s3ep", "s3ep", "授权连通测试"),
        ])
        # 不在任务列表里产生多余任务卡片
        self.assertEqual(core.list_transfer_jobs(), [])

    def test_reset_cloud_wipe_requires_explicit_flag(self):
        """默认「重置记录」只清本机记录，不碰网盘；云端清空必须显式传 clear_cloud=True。"""
        with mock.patch.object(housekeeping, "clear_cloud_save_roots") as cloud_mock:
            res = housekeeping.reset_records("清空", confirm=True)
            cloud_mock.assert_not_called()
            self.assertEqual(res["cloud_deleted"], 0)

    def test_auth_test_save_runs_only_once_per_drive(self):
        """授权连通测试文件每个网盘只写一次，重新授权不再往用户网盘重复转存。"""
        core.save_drive_cookie("quark", "__pus=q1")
        self.assertTrue(auth.configured("quark"))
        marker = auth._auth_test_marker("quark")
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("1", encoding="utf-8")
        with mock.patch.object(auth, "save_to_drive") as save_mock:
            self.assertFalse(auth.trigger_auth_test_save("quark"))
            save_mock.assert_not_called()

    def test_version_sync_update_check_route_and_beta_notice_markup(self):
        manifest = (Path(core.BASE_DIR).parent / "fnos" / "package" / "manifest").read_text(encoding="utf-8")
        m_ver = next(line.split("=", 1)[1].strip() for line in manifest.splitlines()
                     if line.strip().startswith("version"))
        self.assertEqual(core.VERSION, "1.0.60")
        self.assertEqual(mcp_server.VERSION, "1.0.60")
        self.assertEqual(m_ver, "1.0.60")

        html = (Path(core.BASE_DIR) / "static" / "index.html").read_text(encoding="utf-8")
        js = (Path(core.BASE_DIR) / "static" / "app.js").read_text(encoding="utf-8")
        self.assertIn('id="betaDialog"', html)
        self.assertIn("目前处于上线初期测试阶段", html)
        self.assertIn("每日更新", html)
        self.assertIn("github.com/kaixin88/kuaiying/issues", html)
        self.assertIn("showBetaNoticeOnce", js)

        server = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            key = web.ui_token()
            fake_release = json.dumps({
                "tag_name": "v1.0.61",
                "body": "每日更新修复体验问题",
                "html_url": "https://github.com/kaixin88/kuaiying/releases/tag/v1.0.61",
            }).encode("utf-8")

            class FakeResp:
                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

                def read(self):
                    return fake_release

            with mock.patch("urllib.request.urlopen", return_value=FakeResp()):
                info = web.check_app_update()
            self.assertTrue(info["ok"])
            self.assertTrue(info["has_update"])
            self.assertEqual(info["current_version"], "1.0.60")
            self.assertEqual(info["latest_version"], "1.0.61")
        finally:
            server.shutdown()
            server.server_close()
            t.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
