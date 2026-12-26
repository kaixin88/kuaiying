"""1.0.66：文件名里带 ".." 时 safe_filename 必须保住真正的扩展名。

线上案例：《云初令》转存目录里的 `01.4K.SDR.60fps..mkv` / `12...` / `13...`，
旧逻辑先 replace("..", "·") 再取 suffix，落盘成 `01.4K.SDR.60fps·mkv`，
Path.suffix 变成 ".60fps·mkv"，不在 MEDIA_EXTS 里 → 本地扫描数不到、播放器也不认。
"""
from __future__ import annotations

import gc
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import core
import library
import maintenance


class SafeFilenameExtensionTests(unittest.TestCase):
    def test_double_dot_keeps_media_extension(self):
        name = core.safe_filename("01.4K.SDR.60fps..mkv")
        self.assertEqual(name, "01.4K.SDR.60fps.mkv")
        self.assertEqual(Path(name).suffix.lower(), ".mkv")
        self.assertIn(Path(name).suffix.lower(), maintenance.MEDIA_EXTS)

    def test_double_dot_inside_stem_still_replaced(self):
        self.assertEqual(core.safe_filename("a..b.mkv"), "a·b.mkv")
        self.assertEqual(core.safe_filename("x..y.mp4"), "x·y.mp4")

    def test_long_name_truncation_keeps_extension(self):
        name = core.safe_filename("剧" * 200 + ".mkv")
        self.assertLessEqual(len(name), 120)
        self.assertTrue(name.endswith(".mkv"))

    def test_illegal_chars_and_empty_still_fallback(self):
        self.assertEqual(core.safe_filename(" .. "), "未命名")
        self.assertEqual(core.safe_filename("a/b:c*d.mp4"), "a b c d.mp4")


class LocalScanDottedNameTests(unittest.TestCase):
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
        self.sub_id = core.add_subscription("云初令", ["1080p"], "quark")

    def tearDown(self):
        for key, value in self.old.items():
            setattr(core, key, value)
        gc.collect()
        self.temp.cleanup()

    def test_scan_local_counts_double_dot_episode(self):
        folder = core.download_root_path(self.cfg) / "云初令"
        folder.mkdir(parents=True)
        (folder / core.safe_filename("01.4K.SDR.60fps..mkv")).write_bytes(b"x")
        (folder / core.safe_filename("12.4K.SDR.60fps..mkv")).write_bytes(b"y")
        (folder / "02.4K.SDR.60fps.mp4").write_bytes(b"z")
        with closing(core.db_connect()) as db:
            sub = dict(db.execute("SELECT * FROM subscriptions WHERE id=?", (self.sub_id,)).fetchone())
        rows = library._scan_local(sub, self.cfg)
        eps = sorted(int(x.get("episode") or 0) for x in rows)
        self.assertEqual(eps, [1, 2, 12])


if __name__ == "__main__":
    unittest.main()