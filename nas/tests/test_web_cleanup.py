from __future__ import annotations

import gc
import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

import core
import web
from test_web_jobs import TempCore


class CleanupRouteTests(unittest.TestCase):
    """设置页「清理」四个按钮打的就是这几个接口，路径和入参不能错。"""

    def setUp(self):
        self.temp = TempCore()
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
        gc.collect()
        self.temp.close()

    def request(self, path, method="GET", body=None):
        headers = {"Authorization": "Bearer " + self.key}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=10) as response:
            return response.status, json.loads(response.read())

    def test_task_cleanup_needs_confirm(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.request("/api/cleanup/tasks", "POST", {"keep_days": 0})
        self.assertEqual(ctx.exception.code, 400)
        _, data = self.request("/api/cleanup/tasks", "POST", {"keep_days": 0, "confirm": True})
        self.assertTrue(data["ok"])
        self.assertEqual(data["result"]["deleted"], 0)

    def test_residue_scan_and_clean(self):
        _, data = self.request("/api/cleanup/residue/scan", "POST", {})
        self.assertTrue(data["ok"])
        for key in ("orphans", "finished_jobs", "temp_dir_count", "db_bytes"):
            self.assertIn(key, data["scan"])
        _, data = self.request("/api/cleanup/residue", "POST", {"confirm": True})
        self.assertTrue(data["ok"])
        self.assertIn("freed_bytes", data["result"])

    def test_reset_requires_phrase_then_clears(self):
        core.add_subscription("测试剧", [])
        with self.assertRaises(urllib.error.HTTPError):
            self.request("/api/cleanup/reset", "POST", {"phrase": "清掉", "confirm": True})
        self.assertEqual(len(core.list_subscriptions()), 1)
        _, data = self.request("/api/cleanup/reset", "POST", {"phrase": "清空", "confirm": True})
        self.assertTrue(data["ok"])
        self.assertEqual(data["result"]["subscriptions"], 1)
        self.assertEqual(core.list_subscriptions(), [])
        self.assertTrue(core.load_auth() or core.load_config())


if __name__ == "__main__":
    unittest.main()
