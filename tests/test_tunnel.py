import http.server
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from fiver.tunnel import (
    TunnelError,
    public_url_reachable,
    start_pinggy_tunnel,
    start_public_tunnel,
    start_quick_tunnel,
    start_serveo_tunnel,
    start_tunnelmole_tunnel,
)


class TestTunnel(unittest.TestCase):
    def test_start_quick_tunnel_parses_url_from_fake_binary(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "fake-cloudflared"
            script.write_text(
                "#!/bin/sh\n"
                "echo 'INF Requesting new quick Tunnel...' >&2\n"
                "echo 'INF |  https://fake-test.trycloudflare.com  |' >&2\n"
                "sleep 30\n"
            )
            script.chmod(0o755)
            proc, url = start_quick_tunnel(
                "http://localhost:8080",
                timeout=5.0,
                binary=str(script),
            )
            try:
                self.assertEqual(url, "https://fake-test.trycloudflare.com")
                self.assertIsNone(proc.poll())
            finally:
                proc.terminate()
                proc.wait(timeout=3)

    def test_start_quick_tunnel_raises_on_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "bad-cloudflared"
            script.write_text("#!/bin/sh\necho 'ERR failed' >&2\nexit 1\n")
            script.chmod(0o755)
            with self.assertRaises(TunnelError):
                start_quick_tunnel(
                    "http://localhost:8080",
                    timeout=3.0,
                    binary=str(script),
                )

    def test_fallback_tunnels_parse_fake_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            serveo = Path(tmp) / "fake-serveo"
            serveo.write_text(
                "#!/bin/sh\n"
                "echo 'Forwarding HTTP traffic from https://abc.serveousercontent.com'\n"
                "sleep 30\n"
            )
            serveo.chmod(0o755)
            proc, url = start_serveo_tunnel(
                8080, timeout=5.0, ssh_binary=str(serveo)
            )
            try:
                self.assertEqual(url, "https://abc.serveousercontent.com")
                self.assertIsNone(proc.poll())
            finally:
                proc.terminate()
                proc.wait(timeout=3)

            pinggy = Path(tmp) / "fake-pinggy"
            pinggy.write_text(
                "#!/bin/sh\n"
                "echo 'https://abc-1-2-3-4.free.pinggy.net'\n"
                "echo 'https://abc-1-2-3-4.run.pinggy-free.link'\n"
                "sleep 30\n"
            )
            pinggy.chmod(0o755)
            proc, url = start_pinggy_tunnel(
                8080, timeout=5.0, ssh_binary=str(pinggy)
            )
            try:
                self.assertIn(
                    url,
                    (
                        "https://abc-1-2-3-4.free.pinggy.net",
                        "https://abc-1-2-3-4.run.pinggy-free.link",
                    ),
                )
                self.assertIsNone(proc.poll())
            finally:
                proc.terminate()
                proc.wait(timeout=3)

            tmole = Path(tmp) / "fake-npx"
            tmole.write_text(
                "#!/bin/sh\n"
                "echo 'https://abc-ip-1-2-3-4.tunnelmole.net -> http://localhost:8080'\n"
                "sleep 30\n"
            )
            tmole.chmod(0o755)
            proc, url = start_tunnelmole_tunnel(
                8080, timeout=5.0, npx_binary=str(tmole)
            )
            try:
                self.assertEqual(url, "https://abc-ip-1-2-3-4.tunnelmole.net")
                self.assertIsNone(proc.poll())
            finally:
                proc.terminate()
                proc.wait(timeout=3)

    def test_public_tunnel_falls_back_to_serveo_when_cloudflare_unreachable(self):
        class FakeProc:
            def terminate(self):
                pass
            def kill(self):
                pass
            def wait(self, timeout=None):
                return 0
            stdout = None

        fake_proc = FakeProc()
        with mock.patch(
            "fiver.tunnel.start_quick_tunnel",
            side_effect=TunnelError("cloudflare dns failed"),
        ), mock.patch(
            "fiver.tunnel.start_tunnelmole_tunnel",
            side_effect=TunnelError("npm registry down"),
        ), mock.patch(
            "fiver.tunnel.start_serveo_tunnel",
            return_value=(fake_proc, "https://abc.serveousercontent.com"),
        ), mock.patch(
            "fiver.tunnel.public_url_reachable",
            return_value=True,
        ):
            proc, url, provider = start_public_tunnel(
                8080, scheme="http", timeout=2.0, allow_ssh=True
            )
        self.assertEqual(provider, "serveo.net")
        self.assertEqual(url, "https://abc.serveousercontent.com")
        self.assertIs(proc, fake_proc)

    def test_public_tunnel_falls_through_all_fallbacks(self):
        class FakeProc:
            def terminate(self):
                pass
            def kill(self):
                pass
            def wait(self, timeout=None):
                return 0
            stdout = None

        fake_proc = FakeProc()
        calls = []

        def fake_tmole(*a, **kw):
            calls.append("tmole")
            raise TunnelError("npx missing")

        def fake_serveo(*a, **kw):
            calls.append("serveo")
            raise TunnelError("serveo down")

        def fake_pinggy(*a, **kw):
            calls.append("pinggy")
            return fake_proc, "https://abc.run.pinggy-free.link"

        with mock.patch(
            "fiver.tunnel.start_quick_tunnel",
            side_effect=TunnelError("cloudflare dns failed"),
        ), mock.patch(
            "fiver.tunnel.start_tunnelmole_tunnel", side_effect=fake_tmole
        ), mock.patch(
            "fiver.tunnel.start_serveo_tunnel", side_effect=fake_serveo
        ), mock.patch(
            "fiver.tunnel.start_pinggy_tunnel", side_effect=fake_pinggy
        ), mock.patch(
            "fiver.tunnel.public_url_reachable", return_value=True
        ):
            proc, url, provider = start_public_tunnel(
                8080, scheme="http", timeout=2.0, allow_ssh=True
            )
        self.assertEqual(calls, ["tmole", "serveo", "pinggy"])
        self.assertEqual(provider, "Pinggy")
        self.assertEqual(url, "https://abc.run.pinggy-free.link")
        self.assertIs(proc, fake_proc)

    def test_public_url_reachable_checks_api_status_body(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_GET(self):
                body = b'{"paired": false}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{srv.server_port}"
            self.assertTrue(public_url_reachable(url, timeout=2.0))
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
