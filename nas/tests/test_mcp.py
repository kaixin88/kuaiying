import unittest

import mcp_server


class McpTests(unittest.TestCase):
    def test_initialize_and_tools(self):
        init = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                  "params": {"protocolVersion": "2024-11-05"}})
        self.assertEqual(init["result"]["serverInfo"]["name"], "kuaiying")
        tools = mcp_server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = [x["name"] for x in tools["result"]["tools"]]
        self.assertIn("search", names)
        self.assertIn("add_subscription", names)
        self.assertIn("download_resource", names)
        self.assertIn("get_settings", names)
        self.assertIn("update_settings", names)
        self.assertIn("list_storage", names)

    def test_unknown_method(self):
        response = mcp_server.handle({"jsonrpc": "2.0", "id": 3, "method": "unknown"})
        self.assertEqual(response["error"]["code"], -32601)

    def test_short_resource(self):
        item = mcp_server._short({"id": "x", "title": "t", "quality": "1080p",
                                   "pan": "quark", "share_url": "https://example.com",
                                   "size_bytes": 0, "unused": "drop"})
        self.assertEqual(item["id"], "x")
        self.assertNotIn("size_bytes", item)
        self.assertNotIn("unused", item)


if __name__ == "__main__":
    unittest.main()
