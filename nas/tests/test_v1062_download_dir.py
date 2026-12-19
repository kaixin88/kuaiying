"""1.0.62 专项回归：下载目录权限引导与授权命令。

用户反馈「下载目录权限不好设置」：飞牛应用默认只能写自己的共享目录，
要换到 /vol2/影视 这类目录必须先授权。这组测试锁住：
1. `validate_download_root` 在飞牛环境给出可操作提示（引导去授权目录/授权命令），原生环境保持原文案；
2. `suggested_permission_command` 生成的授权命令包含目标路径、uid:gid、mkdir/chown/chmod，且带修改提示；
3. `probe_writable` 能区分不存在 / 不可写 / 可写；
4. `/api/storage` 返回 fnos 标记、授权命令样例、当前根与可写状态；
5. `/api/state` 的 `download_root_probe` 与 `download_root_uid/gid`；
6. 设置保存被拒绝时错误信息指向授权方式；
7. manifest 已开启「授权目录」（disable_authorization_path = false）且 resource 声明了用户授权 scope。
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import core
import web

REPO = Path(__file__).resolve().parents[2]


class CommandTests(unittest.TestCase):
    def test_command_contains_target_and_permissions(self):
        cmd = core.suggested_permission_command("/vol2/影视/快影下载", 999, 901)
        self.assertIn("TARGET='/vol2/影视/快影下载'", cmd)
        self.assertIn("sudo mkdir -p \"$TARGET\"", cmd)
        self.assertIn("sudo chown -R 999:901 \"$TARGET\"", cmd)
        self.assertIn("sudo chmod -R u+rwX,g+rwX \"$TARGET\"", cmd)
        self.assertIn("把下面第一行 TARGET 改成你想要的目录", cmd)
        self.assertIn("回到快影设置页", cmd)

    def test_command_with_single_quote_in_path_is_shell_safe(self):
        cmd = core.suggested_permission_command("/vol2/it's 影视", 1, 2)
        # 单引号必须被转义成 '\''，否则整段 shell 语法会被打断
        self.assertIn("TARGET='/vol2/it'\\''s 影视'", cmd)

    def test_default_command_has_placeholder_path(self):
        cmd = core.suggested_permission_command(None, 0, 0)
        self.assertIn("TARGET='/vol1/你的目录/快影下载'", cmd)

    def test_command_registers_directory_for_app_whitelist(self):
        cmd = core.suggested_permission_command("/vol1/1000/影视/快影下载", 999, 991)
        self.assertIn("allowed-download-bases.txt", cmd)
        self.assertIn("tee -a", cmd)


class UserAllowedBasesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.temp.name)
        self.old_data = core.DATA_DIR
        core.DATA_DIR = self.root / "data"
        core.DATA_DIR.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        core.DATA_DIR = self.old_data
        self.temp.cleanup()

    def test_registered_base_is_accepted(self):
        target = self.root / "影视" / "快影下载"
        target.mkdir(parents=True)
        (core.DATA_DIR / "allowed-download-bases.txt").write_text(
            f"# 用户授权目录\n{target}\n", encoding="utf-8")
        self.assertIn(target.resolve(), core.allowed_download_bases())
        self.assertEqual(core.validate_download_root(str(target)), str(target))

    def test_bad_lines_are_ignored(self):
        (core.DATA_DIR / "allowed-download-bases.txt").write_text(
            "/\nrelative/path\n/etc/../x\n", encoding="utf-8")
        bases = core.allowed_download_bases()
        self.assertNotIn(Path("/"), bases)
        self.assertNotIn(Path("relative/path"), bases)

    def test_unregistered_path_still_rejected(self):
        # 选一个肯定不在白名单里的路径（临时目录本身属于白名单，不能用它测「未登记」）
        outside = "C:\\Windows" if os.name == "nt" else "/etc"
        with self.assertRaises(ValueError):
            core.validate_download_root(outside)


class FnosHintTests(unittest.TestCase):
    def test_hint_reads_platform_env(self):
        with mock.patch.dict(os.environ, {"TRIM_SYS_VERSION": "1.2.1202",
                                          "TRIM_DATA_ACCESSIBLE_PATHS": "/vol1/1000/影视:/vol1/media",
                                          "TRIM_DATA_SHARE_PATHS": "/vol1/@appshare/KuaiyingAuto/downloads"}):
            hint = core.fnos_authorization_hint()
        self.assertTrue(hint["fnos"])
        self.assertEqual(hint["accessible_paths"], ["/vol1/1000/影视", "/vol1/media"])
        self.assertEqual(hint["share_paths"], ["/vol1/@appshare/KuaiyingAuto/downloads"])

    def test_non_fnos_env_is_detected(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("TRIM_")}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertFalse(core.fnos_authorization_hint()["fnos"])

    def test_validate_error_mentions_authorization_guide_on_fnos(self):
        with tempfile.TemporaryDirectory() as tmp:
            outside = Path(tmp) / "outside"
            with mock.patch.dict(os.environ, {"TRIM_SYS_VERSION": "1.2.1202"}), \
                 mock.patch.object(core, "allowed_download_bases", return_value=[Path(tmp) / "allow"]):
                with self.assertRaises(ValueError) as ctx:
                    core.validate_download_root(str(outside))
            msg = str(ctx.exception)
            self.assertIn("授权目录", msg)
            self.assertIn("授权命令", msg)

    def test_validate_error_keeps_plain_hint_off_fnos(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("TRIM_")}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(core, "allowed_download_bases", return_value=[Path(tmp) / "allow"]):
            with self.assertRaises(ValueError) as ctx:
                core.validate_download_root(str(Path(tmp) / "outside"))
        self.assertNotIn("应用中心", str(ctx.exception))
        self.assertIn("下载目录必须位于", str(ctx.exception))


class ProbeTests(unittest.TestCase):
    def test_probe_writable_true_for_real_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            info = core.probe_writable(Path(tmp))
        self.assertTrue(info["exists"])
        self.assertTrue(info["is_dir"])
        self.assertTrue(info["writable"])
        self.assertEqual(info["error"], "")

    def test_probe_reports_missing_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            info = core.probe_writable(Path(tmp) / "nope")
        self.assertFalse(info["exists"])
        self.assertFalse(info["writable"])
        self.assertEqual(info["error"], "目录不存在")

    def test_probe_reports_permission_denied(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("builtins.open", side_effect=PermissionError(13, "Permission denied")):
                info = core.probe_writable(Path(tmp))
        self.assertFalse(info["writable"])
        self.assertIn("没有写入权限", info["error"])


class PackageTests(unittest.TestCase):
    def test_manifest_enables_authorization_path_and_scope_declared(self):
        manifest = (REPO / "fnos" / "package" / "manifest").read_text(encoding="utf-8")
        self.assertIn("disable_authorization_path = false", manifest)
        self.assertNotIn("disable_authorization_path = true", manifest)
        resource = json.loads((REPO / "fnos" / "package" / "config" / "resource").read_text(encoding="utf-8"))
        self.assertIn("trim.file.userAccess", resource.get("api-scope", []))
        self.assertIn("trim.file.userAcl", resource.get("api-scope", []))
        # 共享目录声明不能丢
        self.assertTrue(any(s.get("name") == "KuaiyingAuto/downloads"
                            for s in resource["data-share"]["shares"]))


class ApiStorageTests(unittest.TestCase):
    """不起 HTTP 服务，直接调用 web 的两个聚合函数，避免与其它 web 测试的端口/环境互相干扰。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.temp.name)
        self.old = (core.HOME_DIR, core.CONFIG_FILE, core.DB_FILE, core.DATA_DIR)
        core.HOME_DIR = self.root
        core.CONFIG_FILE = self.root / "config.json"
        core.DB_FILE = self.root / "test.db"
        core.DATA_DIR = self.root / "data"
        core.save_config(dict(core.DEFAULT_CONFIG, download_root=str(self.root / "downloads"),
                              search_services=[], verify_links=False))

    def tearDown(self):
        core.HOME_DIR, core.CONFIG_FILE, core.DB_FILE, core.DATA_DIR = self.old
        self.temp.cleanup()

    def test_storage_overview_carries_permission_command(self):
        data = web.storage_overview()
        self.assertIn("permission_command", data)
        self.assertIn("permission_command_sample", data)
        self.assertIn("TARGET=", data["permission_command"])
        self.assertIn("uid", data)
        self.assertIn("gid", data)
        self.assertIn("fnos", data)
        self.assertIn("current_root", data)
        self.assertIn("roots", data)
        self.assertIn("allow_file", data)
        self.assertIn("allowed-download-bases.txt", data["permission_command"])

    def test_state_payload_probe_and_ids(self):
        state = web.state_payload()
        probe = state.get("download_root_probe") or {}
        self.assertTrue(probe.get("writable"))
        self.assertIn("download_root_uid", state)
        self.assertIn("download_root_gid", state)
        self.assertEqual(state.get("download_root_error"), "")

    def test_state_payload_shows_error_when_root_invalid(self):
        core.save_config({"download_root": "../../forbidden"})
        state = web.state_payload()
        self.assertTrue(state["download_root_error"])
        self.assertFalse(state["download_root_probe"]["writable"])


if __name__ == "__main__":
    unittest.main()
