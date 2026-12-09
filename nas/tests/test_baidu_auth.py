from __future__ import annotations

import base64
import json
import unittest
from unittest import mock

import baidu_auth
import rsa


class FakeResponse:
    def __init__(self, text="", content=b"", headers=None):
        self.text = text
        self.content = content
        self.headers = headers or {}


class FakeSession:
    def __init__(self, routes):
        self.routes = routes
        self.posts = []

    def get(self, url, params=None, timeout=None):
        for key, value in self.routes.items():
            if key in url:
                return value(params) if callable(value) else value
        raise AssertionError("unexpected GET " + url)

    def post(self, url, data=None, timeout=None, headers=None):
        self.posts.append((url, data))
        for key, value in self.routes.items():
            if key in url:
                return value(data) if callable(value) else value
        raise AssertionError("unexpected POST " + url)


PUB_B64 = ("MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDIWJ6eeOAJ7oZ0XoZ9smw2D24knYM7PWlRDNQbMwuAyDAD"
           "/eM0vnxVdfFXApdiNPM3gu8GyuECBuMvWJ9gxXlD2sGHtq9CZaB9J8DZsIo3c8uw6xzvkhtqs23A6M33qIeIID"
           "Oi8mJTD9Kx4/E81hDVs6BqPkccjaVRIO/mjgwWkQIDAQAB")
PEM_TEXT = "-----BEGIN PUBLIC KEY-----\n" + PUB_B64 + "\n-----END PUBLIC KEY-----\n"

GETAPI = ('bd__cbs__abc({"errInfo":{"no":"0"},"data":{"rememberedUserName":"",'
          '"codeString":"","token":"tok123"}})')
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


class LoginCertTests(unittest.TestCase):
    def test_cert_returns_pem_key_and_usable_public_key(self):
        session = FakeSession({
            "v2/api/?getapi": FakeResponse(GETAPI),
            "v2/getpublickey": FakeResponse(GETPUBKEY),
        })
        token, pem, key = baidu_auth._login_cert(session, 1700000000000, "GID-1")
        self.assertEqual((token, key), ("tok123", "2fyxFD8qrFG0khwB1w6JUHhuRfzn5fyl"))
        pubkey = rsa.PublicKey.load_pkcs1_openssl_pem(pem.encode())
        cipher = base64.b64encode(rsa.encrypt(b"password", pubkey)).decode()
        self.assertEqual(len(cipher), 172)  # 1024 位 PKCS#1 v1.5 的 base64 长度

    def test_missing_pubkey_raises_readable_error(self):
        session = FakeSession({
            "v2/api/?getapi": FakeResponse(GETAPI),
            "v2/getpublickey": FakeResponse("{'errno':'0','pubkey':'','key':''}"),
        })
        with self.assertRaises(RuntimeError) as ctx:
            baidu_auth._login_cert(session, 1, "G")
        self.assertIn("公钥", str(ctx.exception))


class LoginFormTests(unittest.TestCase):
    def test_form_carries_new_encryption_fields(self):
        form = baidu_auth._login_form("user", "tok", "rsakey-value", "cipher", 1700000000000)
        self.assertEqual(form["crypttype"], "12")
        self.assertEqual(form["rsakey"], "rsakey-value")
        self.assertEqual(form["password"], "cipher")
        self.assertEqual(form["id"], "user")
        self.assertEqual(form["token"], "tok")
        self.assertNotIn("servertime", form)


if __name__ == "__main__":
    unittest.main()
