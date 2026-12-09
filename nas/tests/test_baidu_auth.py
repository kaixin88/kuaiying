from __future__ import annotations

import unittest

import baidu_auth

PUB_B64 = ("MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDIWJ6eeOAJ7oZ0XoZ9smw2D24knYM7PWlRDNQbMwuAyDAD"
           "/eM0vnxVdfFXApdiNPM3gu8GyuECBuMvWJ9gxXlD2sGHtq9CZaB9J8DZsIo3c8uw6xzvkhtqs23A6M33qIeIID"
           "Oi8mJTD9Kx4/E81hDVs6BqPkccjaVRIO/mjgwWkQIDAQAB")
PEM_TEXT = "-----BEGIN PUBLIC KEY-----\n" + PUB_B64 + "\n-----END PUBLIC KEY-----\n"

# passport getpublickey 的真实形态：单引号 JSON + 字面 \n
GETPUBKEY = ("{\"errno\":'0',\"msg\":'',\"pubkey\":'" + PEM_TEXT.replace("\n", "\\n")
             + "',\"key\":'2fyxFD8qrFG0khwB1w6JUHhuRfzn5fyl',\"traceid\":\"\"}")


class LooseJsonTests(unittest.TestCase):
    def test_nested_escaped_json_survives(self):
        # 扫码 unicast 的真实形态：channel_v 是带转义的 JSON 字符串。
        text = ('({"errno":0,"channel_v":"{\\"status\\":0,\\"v\\":\\"BDUSScookie\\"}"})')
        outer = baidu_auth.jsonp(text)
        self.assertEqual(outer["errno"], 0)
        inner = baidu_auth._loose_json(outer["channel_v"])
        self.assertEqual(inner["status"], 0)
        self.assertEqual(inner["v"], "BDUSScookie")

    def test_single_quote_json_and_escaped_newlines(self):
        data = baidu_auth._loose_json(GETPUBKEY)
        self.assertEqual(data["key"], "2fyxFD8qrFG0khwB1w6JUHhuRfzn5fyl")
        self.assertIn("-----BEGIN PUBLIC KEY-----", data["pubkey"])
        self.assertIn("\n", data["pubkey"])  # 字面 \n 还原成真实换行

    def test_plain_jsonp_still_parses(self):
        self.assertEqual(baidu_auth._loose_json('({"errno":1})'), {"errno": 1})


if __name__ == "__main__":
    unittest.main()
