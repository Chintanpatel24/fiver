import http.client
import importlib.util
import json
import unittest
from unittest import mock

HAS_QRCODE = importlib.util.find_spec("qrcode") is not None

from fiver.web_mirror import (
    MirrorHandler,
    WebMirrorServer,
    generate_ascii_qr,
    generate_qr_svg,
)


class TestWebMirror(unittest.TestCase):
    def setUp(self):
        self.server = WebMirrorServer(
            host="127.0.0.1",
            port=0,
            pair_token="testtoken",
            admin_token="admintoken",
            use_ssl=False,
        )
        self.base = self.server.start()
        self.port = self.server.port

    def tearDown(self):
        self.server.stop()

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, dict(resp.getheaders()), data
        finally:
            conn.close()

    def test_phone_page_uses_browser_permissions_not_apk(self):
        status, _headers, data = self.request("GET", "/")
        self.assertEqual(status, 200)
        html = data.decode("utf-8")
        self.assertNotIn("DOWNLOAD", html)
        self.assertNotIn("/download/companion.apk", html)
        self.assertIn("getDisplayMedia", html)
        self.assertIn("getUserMedia", html)
        self.assertIn("/api/pair", html)
        self.assertIn("PAIR", html)

    def test_pairing_requires_correct_token(self):
        body = json.dumps({"token": "wrong", "camera": True})
        status, _headers, _data = self.request(
            "POST", "/api/pair", body=body,
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 403)
        self.assertFalse(MirrorHandler.paired)

        body = json.dumps({"token": "testtoken", "camera": True})
        status, _headers, data = self.request(
            "POST", "/api/pair", body=body,
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(data)["ok"])
        self.assertTrue(MirrorHandler.paired)
        self.assertTrue(MirrorHandler.camera)

    def test_frame_requires_pair_token_and_marks_streaming(self):
        frame = b"\xff\xd8fakejpeg"
        status, _headers, _data = self.request(
            "POST", "/api/frame", body=frame,
            headers={"Content-Type": "image/jpeg", "X-Fiver-Pair": "wrong"},
        )
        self.assertEqual(status, 403)
        self.assertIsNone(MirrorHandler.latest_frame)

        status, _headers, data = self.request(
            "POST", "/api/frame", body=frame,
            headers={"Content-Type": "image/jpeg", "X-Fiver-Pair": "testtoken"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(MirrorHandler.latest_frame, frame)
        self.assertTrue(MirrorHandler.accepted)
        self.assertEqual(MirrorHandler.frames, 1)

        status, _headers, data = self.request("GET", "/api/status")
        self.assertEqual(status, 200)
        info = json.loads(data)
        self.assertTrue(info["paired"])
        self.assertTrue(info["accepted"])
        self.assertEqual(info["frames"], 1)

    def test_stop_resets_streaming_state(self):
        self.request("POST", "/api/frame?pair=testtoken", body=b"\xff\xd8x",
                     headers={"Content-Type": "image/jpeg"})
        self.assertTrue(MirrorHandler.accepted)

        status, _headers, _data = self.request("POST", "/api/stop?pair=testtoken")
        self.assertEqual(status, 200)
        self.assertFalse(MirrorHandler.accepted)
        self.assertFalse(MirrorHandler.paired)
        self.assertTrue(MirrorHandler.declined)
        self.assertIsNone(MirrorHandler.latest_frame)

    def test_service_worker_and_bg_worker_are_served(self):
        status, headers, data = self.request("GET", "/sw.js")
        self.assertEqual(status, 200)
        self.assertIn("javascript", headers.get("Content-Type", ""))
        self.assertIn(b"skipWaiting", data)

        status, headers, data = self.request("GET", "/bg-worker.js")
        self.assertEqual(status, 200)
        self.assertIn("javascript", headers.get("Content-Type", ""))
        self.assertIn(b"X-Fiver-Pair", data)
        self.assertIn(b"X-Fiver-Device", data)

        phone_page = self.request("GET", "/")[2]
        self.assertIn(b"X-Fiver-Device", phone_page)
        self.assertIn(b"deviceId", phone_page)

    def test_multiple_devices_tracked_independently(self):
        def pair(name):
            body = json.dumps({"token": "testtoken", "name": name, "camera": False})
            status, _h, data = self.request(
                "POST", "/api/pair", body=body,
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(status, 200)
            return json.loads(data)["deviceId"]

        dev_a = pair("Android A")
        dev_b = pair("Android B")
        self.assertNotEqual(dev_a, dev_b)

        for did, frame in ((dev_a, b"\xff\xd8a"), (dev_b, b"\xff\xd8b")):
            status, _h, _d = self.request(
                "POST", "/api/frame", body=frame,
                headers={
                    "Content-Type": "image/jpeg",
                    "X-Fiver-Pair": "testtoken",
                    "X-Fiver-Device": did,
                },
            )
            self.assertEqual(status, 200)

        status, _h, data = self.request("GET", "/api/devices?admin=admintoken")
        self.assertEqual(status, 200)
        info = json.loads(data)
        self.assertEqual(info["count"], 2)
        self.assertEqual(sorted(d["name"] for d in info["devices"]),
                         ["Android A", "Android B"])
        self.assertEqual({d["id"] for d in info["devices"]}, {dev_a, dev_b})

        status, _h, _data = self.request("GET", "/api/devices")
        self.assertEqual(status, 403)

        self.request("POST", f"/api/stop?pair=testtoken&device={dev_a}")
        status, _h, data = self.request("GET", "/api/devices?admin=admintoken")
        info = json.loads(data)
        self.assertEqual(info["count"], 1)
        self.assertEqual(info["devices"][0]["id"], dev_b)

    def test_phone_url_contains_pair_token(self):
        self.assertTrue(self.base.startswith("http://"))
        local = self.server.phone_url("192.168.1.50")
        self.assertEqual(local, f"http://192.168.1.50:{self.port}?pair=testtoken")
        public = self.server.phone_url("https://abc.trycloudflare.com")
        self.assertEqual(public, "https://abc.trycloudflare.com?pair=testtoken")

    def test_qr_text_mentions_no_install(self):
        text = generate_ascii_qr("https://example.test/?pair=abc")
        self.assertIn("https://example.test/?pair=abc", text)
        self.assertIn("No app install required", text)

    @unittest.skipUnless(HAS_QRCODE, "qrcode package not installed")
    def test_qr_svg_and_desktop_viewer_include_pairing_ui(self):
        url = self.server.phone_url("https://abc.trycloudflare.com")
        status, headers, data = self.request("GET", "/qr")
        self.assertEqual(status, 200)
        self.assertIn("image/svg+xml", headers.get("Content-Type", ""))
        self.assertIn(b"<svg", data)
        self.assertIn(b"<rect", data)
        self.assertIn(url, self.server.phone_url("https://abc.trycloudflare.com"))

        status, _headers, _data = self.request("GET", "/desktop")
        self.assertEqual(status, 403)

        status, _headers, data = self.request("GET", "/desktop?admin=admintoken")
        self.assertEqual(status, 200)
        html = data.decode("utf-8")
        self.assertIn('src="/qr"', html)
        self.assertIn("/api/devices", html)
        self.assertIn("/stream/", html)

    @unittest.skipUnless(HAS_QRCODE, "qrcode package not installed")
    def test_generate_qr_svg(self):
        svg = generate_qr_svg("https://example.test/?pair=abc")
        self.assertTrue(svg.startswith(b"<svg"))
        self.assertIn(b"</svg>", svg)

    def test_cloudflare_tunnel_helper_sets_public_url(self):
        class FakeProc:
            def __init__(self):
                self.stopped = False
            def terminate(self):
                self.stopped = True
            def kill(self):
                self.stopped = True

        fake = FakeProc()
        with mock.patch(
            "fiver.web_mirror.start_public_tunnel",
            return_value=(fake, "https://abc.trycloudflare.com", "Cloudflare"),
        ) as patched:
            url = self.server.start_cloudflare_tunnel()
        self.assertEqual(url, "https://abc.trycloudflare.com")
        self.assertEqual(self.server.public_url, url)
        self.assertEqual(self.server.tunnel_provider, "Cloudflare")
        self.assertEqual(self.server.tunnel_error, "")
        self.assertTrue(patched.called)
        self.assertIs(self.server.tunnel_proc, fake)


if __name__ == "__main__":
    unittest.main()
