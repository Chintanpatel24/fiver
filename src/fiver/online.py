"""`fiver --online` — global QR pairing over a verified public tunnel.

Tries Cloudflare Quick Tunnel first and automatically falls back to other
HTTPS tunnels if that link is not reachable (e.g. DNS fails on the phone).

Shows two links:
  1. Desktop dashboard (local): shows all connected devices.
  2. Share link (verified public HTTPS): send to anyone; when they open it
     their screen is shared to the desktop dashboard automatically.
"""

from __future__ import annotations

import atexit
import signal
import socket
import sys
import time

from .web_mirror import (
    MirrorHandler,
    WebMirrorServer,
    generate_ascii_qr,
)


def local_lan_ip() -> str:
    """Best-effort detection of this machine's LAN IP."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:
            return "127.0.0.1"
    finally:
        try:
            s.close()
        except Exception:
            pass


def _device_snapshot() -> list[tuple[str, str, int, bool]]:
    with MirrorHandler.frame_cond:
        active = MirrorHandler._active_devices_locked()
        return [(d["id"], d["name"], d["frames"], bool(d["camera"])) for d in active]


def run_online(cfg, port: int = 8080) -> int:
    """Start local dashboard + public share tunnel, show QR, wait for devices."""
    print("[online] Starting local pairing server...", flush=True)
    server = WebMirrorServer(host="0.0.0.0", port=port, use_ssl=False)
    server.start()
    atexit.register(server.stop)

    def _handle_term(signum, frame):
        raise SystemExit(0)

    try:
        signal.signal(signal.SIGTERM, _handle_term)
    except Exception:
        pass

    print("[online] Creating verified public tunnel...", flush=True)
    public_url = server.start_cloudflare_tunnel(
        progress=lambda msg: print(f"[online] {msg}", flush=True)
    )

    local_ip = local_lan_ip()
    provider = ""
    if public_url:
        provider = server.tunnel_provider or "Cloudflare"
        share_url = server.share_url(public_url)
        print(f"[online] Public link ready via {provider}.", flush=True)
    else:
        err = server.tunnel_error or "unknown tunnel error"
        print(f"[online] Cloudflare tunnel failed: {err}", flush=True)
        print("[online] Falling back to local HTTPS (accept certificate warning on phone).", flush=True)
        pair_token = server.pair_token
        admin_token = server.admin_token
        bound_port = server.port
        server.stop()
        server = WebMirrorServer(
            host="0.0.0.0",
            port=bound_port,
            pair_token=pair_token,
            admin_token=admin_token,
            use_ssl=True,
        )
        server.start()
        share_url = server.share_url(local_ip)

    desktop_url = server.desktop_url("localhost")
    qr_box = generate_ascii_qr(share_url)

    print("", flush=True)
    print("=" * 68, flush=True)
    print("DESKTOP DASHBOARD (all connected devices):", flush=True)
    print(f"  {desktop_url}", flush=True)
    print("", flush=True)
    if provider:
        print(f"SHARE LINK via {provider} (send to anyone — their screen appears on the dashboard):", flush=True)
    else:
        print("SHARE LINK (local fallback — send to anyone on same Wi-Fi):", flush=True)
    print(f"  {share_url}", flush=True)
    print("=" * 68, flush=True)
    if provider == "Pinggy":
        print("[online] Note: Pinggy shows a one-time 'Enter site' page in browsers — tap it to continue.", flush=True)
    print(qr_box, flush=True)

    server.open_desktop_viewer(local_ip, prefer_local=True)
    print("[online] Desktop dashboard opened in your browser.", flush=True)
    print("[online] Anyone who opens the share link is added automatically.", flush=True)
    print("[online] Press Ctrl+C to stop.", flush=True)

    known: dict[str, dict] = {}
    try:
        while True:
            active = _device_snapshot()
            current_ids = {d[0] for d in active}
            for did, name, frames, camera in active:
                info = known.get(did)
                if info is None:
                    print(f"[online] Device connected: {name} ({did})", flush=True)
                    known[did] = {"name": name, "frames": frames}
                    if frames > 0:
                        cam = "on" if camera else "off"
                        print(f"[online] {name} is streaming live (camera {cam}).", flush=True)
                    continue
                if frames > 0 and info.get("frames", 0) == 0:
                    cam = "on" if camera else "off"
                    print(f"[online] {name} is streaming live (camera {cam}).", flush=True)
                info["frames"] = max(info.get("frames", 0), frames)
                info["name"] = name
            for gone_id in list(known.keys()):
                if gone_id not in current_ids:
                    print(f"[online] Device disconnected: {known[gone_id]['name']} ({gone_id})", flush=True)
                    del known[gone_id]
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\n[online] Stopping server and tunnel...", flush=True)
    finally:
        try:
            atexit.unregister(server.stop)
        except Exception:
            pass
        server.stop()
    return 0
