"""Web-based screen mirroring server (no APK / no install required).

The phone only needs a browser:

1. Scan the QR code shown by the desktop (contains a one-time pairing code).
2. The page asks for screen + camera permission.
3. The phone pairs with the desktop and streams screen frames from a
   background Web Worker (PWA / service worker) — nothing to install.

Frames are posted to the local fiver server and shown in the desktop viewer
as an MJPEG stream.
"""

from __future__ import annotations

import base64
import hmac
import io
import json
import os
import secrets
import ssl
import subprocess
import threading
import time
import urllib.parse
import webbrowser
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn
from typing import Optional

from .tunnel import TunnelError, start_public_tunnel, stop_process


def ensure_ssl_certs() -> Optional[tuple[str, str]]:
    """Generate self-signed SSL certificate for local HTTPS streaming.

    Browsers only expose ``getUserMedia`` / ``getDisplayMedia`` (camera and
    screen capture) in a secure context, so HTTPS is required when the phone
    opens the laptop's LAN address.
    """
    cert_dir = os.path.expanduser("~/.fiver/certs")
    os.makedirs(cert_dir, exist_ok=True)
    cert_path = os.path.join(cert_dir, "cert.pem")
    key_path = os.path.join(cert_dir, "key.pem")

    if not os.path.exists(cert_path) or not os.path.exists(key_path):
        try:
            subprocess.run(
                [
                    "openssl", "req", "-x509", "-newkey", "rsa:2048",
                    "-keyout", key_path, "-out", cert_path,
                    "-days", "365", "-nodes", "-subj", "/CN=fiver.local",
                ],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10
            )
        except Exception:
            return None

    if os.path.exists(cert_path) and os.path.exists(key_path):
        return cert_path, key_path
    return None


def generate_ascii_qr(url: str) -> str:
    """Generate a scannable ASCII QR code + link presentation for terminal display."""
    try:
        import qrcode
        qr = qrcode.QRCode(
            version=1,
            error_correction=qrcode.constants.ERROR_CORRECT_L,
            box_size=1,
            border=1,
        )
        qr.add_data(url)
        qr.make(fit=True)

        f = io.StringIO()
        qr.print_ascii(out=f, invert=True)
        qr_str = f.getvalue()

        return f"""
WIRELESS PAIRING (No app install required)
Scan this QR code with your phone camera or open the link below:

{qr_str}
Link: {url}
"""
    except Exception:
        width = max(len(url) + 6, 44)
        border = "=" * width
        padding = " " * ((width - len(url) - 4) // 2)

        return f"""
+{border}+
|{' ' * width}|
|  WIRELESS PAIRING (No app install required)              |
|{' ' * width}|
|  Open this link on your phone's browser:                 |
|{padding}   {url}  {padding}|
|{' ' * width}|
+{border}+
"""


def generate_qr_svg(url: str) -> bytes:
    """Generate a QR code as SVG bytes (for the desktop viewer / browser)."""
    try:
        import qrcode
    except Exception as exc:
        raise RuntimeError("qrcode package is required to render QR codes") from exc
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=1,
        border=2,
    )
    qr.add_data(url)
    qr.make(fit=True)
    matrix = qr.get_matrix()
    cells = len(matrix)
    scale = 8
    dim = cells * scale
    rects: list[str] = []
    for y, row in enumerate(matrix):
        for x, filled in enumerate(row):
            if filled:
                rects.append(
                    f'<rect x="{x * scale}" y="{y * scale}" width="{scale}" height="{scale}"/>'
                )
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {dim} {dim}" '
        f'width="{dim}" height="{dim}" shape-rendering="crispEdges">'
        f'<rect width="100%" height="100%" fill="#ffffff"/>'
        f'<g fill="#000000">{"".join(rects)}</g></svg>'
    )
    return svg.encode("utf-8")


# Manifest for PWA installation on phone (optional — page works without it)
MANIFEST_JSON = json.dumps({
    "name": "Fiver Screen Mirror",
    "short_name": "Fiver",
    "start_url": "/",
    "display": "standalone",
    "background_color": "#000000",
    "theme_color": "#000000",
    "description": "Pair and share your screen with Fiver Desktop over local Wi-Fi",
})


# Service worker — keeps the web app alive/cacheable as an installable PWA.
SW_JS = """
const CACHE = 'fiver-shell-v2';

self.addEventListener('install', (event) => {
    self.skipWaiting();
});

self.addEventListener('activate', (event) => {
    event.waitUntil(self.clients.claim());
});

self.addEventListener('fetch', (event) => {
    const req = event.request;
    if (req.method !== 'GET') return;
    const url = new URL(req.url);
    if (url.pathname.startsWith('/api/') || url.pathname === '/stream.mjpeg') return;
    event.respondWith(
        fetch(req).catch(() => caches.match(req))
    );
});
"""

# Background web worker: drives capture ticks and uploads JPEG frames off the
# main thread, so streaming keeps running while the page is backgrounded.
BG_WORKER_JS = """
let timer = null;

self.onmessage = (event) => {
    const msg = event.data || {};
    if (msg.type === 'start') {
        if (timer) clearInterval(timer);
        const interval = Math.max(40, msg.interval || 80);
        timer = setInterval(() => self.postMessage({ type: 'tick' }), interval);
    } else if (msg.type === 'stop') {
        if (timer) clearInterval(timer);
        timer = null;
    } else if (msg.type === 'frame') {
        fetch(msg.url, {
            method: 'POST',
            headers: {
                'Content-Type': 'image/jpeg',
                'X-Fiver-Pair': msg.token || '',
                'X-Fiver-Device': msg.deviceId || ''
            },
            body: msg.buffer
        }).then((res) => {
            self.postMessage({ type: 'sent', ok: res.ok, status: res.status });
        }).catch(() => {
            self.postMessage({ type: 'sent', ok: false });
        });
    }
};
"""


# HTML template for the phone (Matte Black Theme, browser-only pairing)
PHONE_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
    <meta name="theme-color" content="#000000">
    <link rel="manifest" href="/manifest.json">
    <title>Fiver Wireless Pair</title>
    <style>
        * { box-sizing: border-box; margin: 0; padding: 0; }
        html, body { width: 100%; min-height: 100%; }
        body {
            font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
            background: #000000;
            color: #ffffff;
            display: flex;
            flex-direction: column;
            align-items: center;
            justify-content: center;
            padding: 20px;
            text-align: center;
            user-select: none;
            -webkit-user-select: none;
        }
        .card {
            background: #0a0a0a;
            border: 1px solid #222222;
            padding: 24px 20px;
            max-width: 400px;
            width: 100%;
        }
        h1 { font-size: 18px; margin-bottom: 10px; letter-spacing: 1px; }
        .sub { font-size: 13px; color: #888888; line-height: 1.5; margin-bottom: 18px; }
        .steps { text-align: left; margin-bottom: 18px; border: 1px solid #1c1c1c; }
        .step {
            display: flex; align-items: center; gap: 10px;
            padding: 10px 12px; font-size: 12px; color: #777777;
            border-bottom: 1px solid #1c1c1c;
        }
        .step:last-child { border-bottom: none; }
        .step .dot {
            width: 8px; height: 8px; background: #333333; display: inline-block;
            flex: 0 0 auto;
        }
        .step.ok { color: #ffffff; }
        .step.ok .dot { background: #4ade80; }
        .step.bad { color: #f87171; }
        .step.bad .dot { background: #f87171; }
        .step.active { color: #ffffff; }
        .step.active .dot { background: #ffffff; }
        button {
            width: 100%;
            padding: 15px;
            background: #ffffff;
            color: #000000;
            border: 1px solid #333333;
            font-family: inherit;
            font-size: 14px;
            font-weight: bold;
            cursor: pointer;
            text-transform: uppercase;
            letter-spacing: 0.5px;
        }
        button:disabled { opacity: 0.4; cursor: default; }
        #stopBtn { background: #dc2626; color: #ffffff; display: none; margin-top: 10px; }
        #preview {
            width: 100%; max-height: 110px; object-fit: cover;
            margin-top: 14px; border: 1px solid #222222; display: none;
            background: #050505;
        }
        .status {
            margin-top: 14px; font-size: 12px; color: #888888;
            line-height: 1.5; min-height: 18px; word-break: break-word;
        }
        .server-url { margin-top: 14px; font-size: 11px; color: #444444; word-break: break-all; }
        video.hidden { display: none; }
    </style>
</head>
<body>
    <div class="card">
        <h1>FIVER WIRELESS PAIR</h1>
        <p class="sub">No app download needed. Allow camera and screen access to pair this phone with the desktop.</p>

        <div class="steps">
            <div class="step" id="stepCamera"><span class="dot"></span><span>Camera permission</span></div>
            <div class="step" id="stepScreen"><span class="dot"></span><span>Screen sharing permission</span></div>
            <div class="step" id="stepPair"><span class="dot"></span><span>Pair with desktop</span></div>
        </div>

        <button id="startBtn">TAP TO SHARE SCREEN</button>
        <button id="stopBtn">STOP SHARING</button>
        <video id="preview" autoplay muted playsinline></video>
        <div class="status" id="status">Tap anywhere to start sharing your screen.</div>
        <div class="server-url">Server: {{LOCAL_SERVER_URL}}</div>
    </div>

    <video id="screenVideo" class="hidden" autoplay muted playsinline></video>
    <canvas id="captureCanvas" class="hidden"></canvas>

    <script>
    (function () {
        'use strict';

        const params = new URLSearchParams(window.location.search);
        const PAIR_TOKEN = params.get('pair') || '';
        const startBtn = document.getElementById('startBtn');
        const stopBtn = document.getElementById('stopBtn');
        const statusEl = document.getElementById('status');
        const preview = document.getElementById('preview');
        const screenVideo = document.getElementById('screenVideo');
        const canvas = document.getElementById('captureCanvas');
        const ctx = canvas.getContext('2d', { alpha: false });

        const stepCamera = document.getElementById('stepCamera');
        const stepScreen = document.getElementById('stepScreen');
        const stepPair = document.getElementById('stepPair');

        let screenStream = null;
        let cameraStream = null;
        let worker = null;
        let fallbackTimer = null;
        let active = false;
        let inFlight = 0;
        let encoding = false;
        let pairingInProgress = false;
        let sentFrames = 0;
        let wakeLock = null;
        let DEVICE_ID = '';
        const MAX_WIDTH = 640;
        const FRAME_INTERVAL_MS = 80;
        // Public tunnels add latency; allow a few frames in flight at once so
        // uploads pipeline instead of capping the frame rate to one per RTT.
        const MAX_IN_FLIGHT = 6;

        function deviceLabel() {
            const ua = navigator.userAgent || '';
            if (/Android/i.test(ua)) return 'Android device';
            if (/iPhone|iPad|iPod/i.test(ua)) return 'iOS device';
            if (/Windows/i.test(ua)) return 'Windows PC';
            if (/Macintosh|Mac OS/i.test(ua)) return 'Mac';
            if (/Linux/i.test(ua)) return 'Linux device';
            return 'Browser device';
        }

        function setStatus(text) { statusEl.textContent = text; }
        function setStep(el, state, text) {
            el.className = 'step' + (state ? ' ' + state : '');
            if (text) el.lastElementChild.textContent = text;
        }

        if ('serviceWorker' in navigator) {
            navigator.serviceWorker.register('/sw.js').catch(function () {});
        }

        if (!window.isSecureContext) {
            setStatus('This page must be opened over HTTPS for camera and screen access.');
        }

        async function acquireWakeLock() {
            try {
                if ('wakeLock' in navigator) {
                    wakeLock = await navigator.wakeLock.request('screen');
                }
            } catch (e) { /* optional */ }
        }

        document.addEventListener('visibilitychange', function () {
            if (document.visibilityState === 'visible' && active) acquireWakeLock();
        });

        function updateStats() {
            if (!active) return;
            const cam = cameraStream ? 'on' : 'off';
            setStatus('Paired. Streaming live (camera ' + cam + ', frames: ' + sentFrames + ').');
        }

        function frameDone(ok) {
            if (inFlight > 0) inFlight--;
            if (ok && active) {
                sentFrames++;
                updateStats();
            }
        }

        function sendFrame(blob) {
            blob.arrayBuffer().then(function (buffer) {
                if (!active) { frameDone(false); return; }
                if (worker) {
                    worker.postMessage({
                        type: 'frame',
                        url: '/api/frame',
                        token: PAIR_TOKEN,
                        deviceId: DEVICE_ID,
                        buffer: buffer
                    }, [buffer]);
                } else {
                    fetch('/api/frame', {
                        method: 'POST',
                        headers: {
                            'Content-Type': 'image/jpeg',
                            'X-Fiver-Pair': PAIR_TOKEN,
                            'X-Fiver-Device': DEVICE_ID
                        },
                        body: buffer
                    }).then(function (res) {
                        frameDone(res.ok);
                    }).catch(function () { frameDone(false); });
                }
            }).catch(function () { frameDone(false); });
        }

        function captureFrame() {
            if (!active || encoding || inFlight >= MAX_IN_FLIGHT ||
                !screenVideo || screenVideo.readyState < 2) return;
            const vw = screenVideo.videoWidth;
            const vh = screenVideo.videoHeight;
            if (!vw || !vh) return;
            const scale = Math.min(1, MAX_WIDTH / vw);
            const w = Math.max(1, Math.round(vw * scale));
            const h = Math.max(1, Math.round(vh * scale));
            if (canvas.width !== w || canvas.height !== h) {
                canvas.width = w;
                canvas.height = h;
            }
            encoding = true;
            inFlight++;
            try {
                ctx.drawImage(screenVideo, 0, 0, w, h);
            } catch (e) {
                encoding = false;
                frameDone(false);
                return;
            }
            canvas.toBlob(function (blob) {
                encoding = false;
                if (!blob || !active) { frameDone(false); return; }
                sendFrame(blob);
            }, 'image/jpeg', 0.55);
        }

        function startBackgroundWorker() {
            if (!window.Worker) return null;
            try {
                const w = new Worker('/bg-worker.js');
                w.onmessage = function (ev) {
                    const msg = ev.data || {};
                    if (msg.type === 'tick') {
                        captureFrame();
                    } else if (msg.type === 'sent') {
                        frameDone(!!msg.ok);
                    }
                };
                w.onerror = function () {
                    worker = null;
                    if (active && !fallbackTimer) {
                        fallbackTimer = setInterval(captureFrame, FRAME_INTERVAL_MS);
                    }
                };
                w.postMessage({ type: 'start', interval: FRAME_INTERVAL_MS });
                return w;
            } catch (e) {
                return null;
            }
        }

        function waitForVideo() {
            return new Promise(function (resolve) {
                if (screenVideo.videoWidth > 0 && screenVideo.videoHeight > 0) return resolve();
                const started = Date.now();
                const timer = setInterval(function () {
                    if ((screenVideo.videoWidth > 0 && screenVideo.videoHeight > 0) || Date.now() - started > 6000) {
                        clearInterval(timer);
                        resolve();
                    }
                }, 50);
            });
        }

        function stopTracks(stream) {
            if (!stream) return;
            try { stream.getTracks().forEach(function (t) { t.stop(); }); } catch (e) {}
        }

        function resetUi(message) {
            pairingInProgress = false;
            startBtn.disabled = false;
            startBtn.style.display = 'block';
            stopBtn.style.display = 'none';
            preview.style.display = 'none';
            screenVideo.srcObject = null;
            setStatus(message || 'Stopped.');
        }

        async function stopSharing(notifyServer) {
            const wasActive = active;
            active = false;
            inFlight = 0;
            encoding = false;
            if (worker) {
                try { worker.postMessage({ type: 'stop' }); } catch (e) {}
            }
            if (fallbackTimer) { clearInterval(fallbackTimer); fallbackTimer = null; }
            stopTracks(screenStream); screenStream = null;
            stopTracks(cameraStream); cameraStream = null;
            if (wakeLock) { try { wakeLock.release(); } catch (e) {} wakeLock = null; }
            if (notifyServer && wasActive) {
                fetch('/api/stop?pair=' + encodeURIComponent(PAIR_TOKEN) +
                    '&device=' + encodeURIComponent(DEVICE_ID), {
                    method: 'POST'
                }).catch(function () {});
            }
            DEVICE_ID = '';
            resetUi('Screen sharing stopped.');
            setStep(stepScreen, '', 'Screen sharing permission');
            setStep(stepPair, '', 'Pair with desktop');
        }

        function requestCameraOptional() {
            if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
                setStep(stepCamera, 'bad', 'Camera not available (optional)');
                return;
            }
            navigator.mediaDevices.getUserMedia({
                video: { facingMode: 'user' },
                audio: false
            }).then(function (camStream) {
                if (!active) {
                    stopTracks(camStream);
                    return;
                }
                cameraStream = camStream;
                preview.srcObject = camStream;
                preview.style.display = 'block';
                preview.play().catch(function () {});
                setStep(stepCamera, 'ok', 'Camera access allowed');
                updateStats();
                fetch('/api/pair', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        token: PAIR_TOKEN,
                        camera: true,
                        deviceId: DEVICE_ID,
                        name: deviceLabel()
                    })
                }).catch(function () {});
            }).catch(function () {
                if (active) setStep(stepCamera, 'bad', 'Camera not available (optional)');
            });
        }

        function failPairing(message, step, stepEl, stepText) {
            stopTracks(screenStream); screenStream = null;
            stopTracks(cameraStream); cameraStream = null;
            preview.srcObject = null; preview.style.display = 'none';
            pairingInProgress = false;
            startBtn.disabled = false;
            if (stepEl) setStep(stepEl, step, stepText);
            setStatus(message);
        }

        async function beginPairing(fromAuto) {
            if (active || pairingInProgress) return;
            pairingInProgress = true;
            startBtn.disabled = true;
            setStatus('Requesting screen permission...');

            // Call getDisplayMedia synchronously inside the click handler so the
            // browser keeps the user gesture requirement satisfied.
            if (!navigator.mediaDevices || !navigator.mediaDevices.getDisplayMedia) {
                pairingInProgress = false;
                startBtn.disabled = false;
                setStep(stepScreen, 'bad', 'Screen capture not supported by this browser');
                setStatus('Open this link in Chrome on Android over HTTPS. Screen capture is unavailable here.');
                return;
            }
            let screenPromise;
            try {
                screenPromise = navigator.mediaDevices.getDisplayMedia({ video: true, audio: false });
            } catch (e) {
                pairingInProgress = false;
                if (fromAuto) {
                    startBtn.disabled = false;
                    setStatus('Tap anywhere to start sharing your screen.');
                    return;
                }
                startBtn.disabled = false;
                setStep(stepScreen, 'bad', 'Screen permission failed');
                setStatus('Could not start screen capture: ' + (e && e.message ? e.message : 'unknown error'));
                return;
            }

            let stream;
            try {
                stream = await screenPromise;
            } catch (e) {
                pairingInProgress = false;
                startBtn.disabled = false;
                if (fromAuto && e && e.name === 'NotAllowedError') {
                    setStatus('Tap anywhere to start sharing your screen.');
                    return;
                }
                if (e && e.name === 'NotAllowedError' && e.message && e.message.toLowerCase().indexOf('gesture') >= 0) {
                    setStatus('Tap anywhere to start sharing your screen.');
                    return;
                }
                setStep(stepScreen, 'bad', 'Screen permission denied');
                setStatus('Screen access is required to mirror. Please allow it and try again.');
                return;
            }
            screenStream = stream;
            setStep(stepScreen, 'ok', 'Screen sharing allowed');

            // Pair immediately so streaming starts as soon as screen is granted.
            setStatus('Pairing with desktop...');
            let pairRes;
            try {
                pairRes = await fetch('/api/pair', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        token: PAIR_TOKEN,
                        camera: false,
                        name: deviceLabel()
                    })
                });
            } catch (e) {
                failPairing('Could not reach the desktop server.', 'bad', stepPair, 'Pairing failed');
                return;
            }

            if (!pairRes.ok) {
                failPairing(
                    'This QR code is invalid or expired. Rescan the QR code from the desktop.',
                    'bad', stepPair, 'Pairing code rejected'
                );
                return;
            }
            try {
                const pairData = await pairRes.json();
                if (pairData && pairData.deviceId) DEVICE_ID = pairData.deviceId;
            } catch (e) {}
            setStep(stepPair, 'ok', 'Paired with desktop');

            screenVideo.srcObject = stream;
            screenVideo.play().catch(function () {});
            const track = stream.getVideoTracks()[0];
            if (track) {
                track.addEventListener('ended', function () { stopSharing(true); });
            }

            await waitForVideo();
            if (!screenVideo.videoWidth || !screenVideo.videoHeight) {
                await stopSharing(true);
                startBtn.disabled = false;
                pairingInProgress = false;
                setStatus('Screen stream did not start. Please try again.');
                return;
            }

            active = true;
            pairingInProgress = false;
            sentFrames = 0;
            startBtn.style.display = 'none';
            stopBtn.style.display = 'block';
            inFlight = 0;
            encoding = false;
            worker = startBackgroundWorker();
            if (!worker) {
                fallbackTimer = setInterval(captureFrame, FRAME_INTERVAL_MS);
            }
            acquireWakeLock();
            updateStats();
            // Ask for camera in the background (optional, never blocks streaming).
            requestCameraOptional();
        }

        startBtn.addEventListener('click', function (ev) {
            if (ev) ev.stopPropagation();
            beginPairing(false);
        });
        stopBtn.addEventListener('click', function (ev) {
            if (ev) ev.stopPropagation();
            stopSharing(true);
        });
        document.addEventListener('click', function () {
            if (!active && !pairingInProgress) beginPairing(false);
        });
        // Try to start immediately; if the browser requires a tap, the click
        // listener above starts sharing on the first tap anywhere on screen.
        setTimeout(function () {
            if (!active && !pairingInProgress) beginPairing(true);
        }, 300);
        window.addEventListener('pagehide', function () {
            if (active) {
                navigator.sendBeacon('/api/stop?pair=' + encodeURIComponent(PAIR_TOKEN) +
                    '&device=' + encodeURIComponent(DEVICE_ID));
            }
        });

        fetch('/api/status').then(function (res) { return res.json(); }).then(function (st) {
            if (st && st.paired) setStatus('Already paired. Tap the button to share this screen.');
        }).catch(function () {});
    })();
    </script>
</body>
</html>
"""

# HTML template for the Desktop viewer (Matte Black Theme, No Blur, No Emojis)
DESKTOP_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Fiver — Connected Devices</title>
    <style>
        * { box-sizing: border-box; margin: 0; padding: 0; }
        body {
            background: #000000;
            color: #ffffff;
            font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
            min-height: 100vh;
            display: flex;
            flex-direction: column;
            align-items: center;
            padding: 16px;
            overflow-x: hidden;
        }
        header {
            background: #0a0a0a;
            padding: 10px 20px;
            border: 1px solid #222222;
            font-size: 13px;
            color: #ffffff;
            letter-spacing: 1px;
            margin-bottom: 16px;
            text-align: center;
            width: 100%;
            max-width: 1200px;
        }
        #qrWrap {
            background: #0a0a0a;
            border: 1px solid #222222;
            padding: 20px;
            text-align: center;
            margin-top: 4vh;
        }
        #qrWrap img {
            width: min(64vw, 320px);
            height: auto;
            background: #ffffff;
            padding: 10px;
            display: block;
            margin: 0 auto 12px;
        }
        #qrLabel {
            font-size: 12px;
            color: #aaaaaa;
            letter-spacing: 0.5px;
            line-height: 1.6;
            max-width: 340px;
            word-break: break-word;
        }
        #grid {
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(300px, 1fr));
            gap: 12px;
            width: 100%;
            max-width: 1400px;
        }
        .device {
            background: #0a0a0a;
            border: 1px solid #222222;
        }
        .device-head {
            display: flex;
            justify-content: space-between;
            gap: 8px;
            padding: 8px 12px;
            border-bottom: 1px solid #1c1c1c;
            font-size: 12px;
            color: #ffffff;
        }
        .device-meta { color: #777777; font-size: 11px; white-space: nowrap; }
        .device img {
            width: 100%;
            display: block;
            background: #050505;
            min-height: 140px;
            max-height: 62vh;
            object-fit: contain;
        }
        .device-wait {
            padding: 28px 12px;
            text-align: center;
            color: #666666;
            font-size: 12px;
        }
        #pairStatus {
            margin-top: 14px;
            font-size: 12px;
            color: #777777;
            letter-spacing: 0.5px;
            text-align: center;
            padding: 0 12px;
        }
    </style>
</head>
<body>
    <header>[FIVER DASHBOARD] Connected Devices <span id="count">(0)</span></header>
    <div id="qrWrap">
        <img id="qrImg" src="/qr" alt="Pairing QR code">
        <div id="qrLabel">Scan this QR with any phone camera.<br>Allow screen access — it appears here automatically for all connected devices.</div>
    </div>
    <div id="grid"></div>
    <div id="pairStatus">Connecting to local server...</div>
    <script>
    (function () {
        const ADMIN = new URLSearchParams(window.location.search).get('admin') || '';
        const authQuery = ADMIN ? ('admin=' + encodeURIComponent(ADMIN)) : '';
        function apiUrl(path) {
            if (!authQuery) return path;
            return path + (path.indexOf('?') >= 0 ? '&' : '?') + authQuery;
        }
        function streamUrl(id) {
            let q = 't=' + Date.now();
            if (ADMIN) q += '&admin=' + encodeURIComponent(ADMIN);
            return '/stream/' + encodeURIComponent(id) + '.mjpeg?' + q;
        }
        const el = document.getElementById('pairStatus');
        const qrWrap = document.getElementById('qrWrap');
        const grid = document.getElementById('grid');
        const count = document.getElementById('count');
        const cards = new Map();

        function createCard(d) {
            const wrap = document.createElement('div');
            wrap.className = 'device';
            const head = document.createElement('div');
            head.className = 'device-head';
            const name = document.createElement('span');
            name.className = 'device-name';
            const meta = document.createElement('span');
            meta.className = 'device-meta';
            head.appendChild(name);
            head.appendChild(meta);
            const wait = document.createElement('div');
            wait.className = 'device-wait';
            wait.textContent = 'Waiting for screen frames...';
            const img = document.createElement('img');
            img.alt = 'Live screen stream';
            img.style.display = 'none';
            img.addEventListener('load', function () {
                img.style.display = 'block';
                wait.style.display = 'none';
            });
            img.addEventListener('error', function () {
                img.style.display = 'none';
                wait.style.display = 'block';
                wait.textContent = 'Reconnecting stream...';
                setTimeout(function () {
                    img.src = streamUrl(d.id);
                }, 1200);
            });
            img.src = streamUrl(d.id);
            wrap.appendChild(head);
            wrap.appendChild(wait);
            wrap.appendChild(img);
            grid.appendChild(wrap);
            cards.set(d.id, { wrap: wrap, name: name, meta: meta, img: img, wait: wait });
        }

        function updateCard(entry, d) {
            entry.name.textContent = (d.name || 'Device') + ' · ' + d.id;
            const state = d.frames > 0 ? (d.frames + ' frames') : (d.paired ? 'paired' : 'connecting');
            entry.meta.textContent = state + ' · cam ' + (d.camera ? 'on' : 'off');
        }

        function poll() {
            fetch(apiUrl('/api/devices')).then(function (r) { return r.json(); }).then(function (data) {
                const devices = (data && data.devices) || [];
                const activeIds = new Set();
                devices.forEach(function (d) {
                    activeIds.add(d.id);
                    if (!cards.has(d.id)) createCard(d);
                    updateCard(cards.get(d.id), d);
                });
                Array.from(cards.keys()).forEach(function (id) {
                    if (!activeIds.has(id)) {
                        const entry = cards.get(id);
                        try { entry.img.src = ''; } catch (e) {}
                        entry.wrap.remove();
                        cards.delete(id);
                    }
                });
                count.textContent = '(' + devices.length + ')';
                qrWrap.style.display = devices.length ? 'none' : 'block';
                if (!devices.length) {
                    el.textContent = 'Waiting for devices to scan the QR and share their screen...';
                } else {
                    el.textContent = devices.length + ' device(s) connected. Share link can be opened by anyone to add their screen.';
                }
            }).catch(function () {
                el.textContent = 'Reconnecting to local server...';
            }).finally(function () {
                setTimeout(poll, 1000);
            });
        }
        poll();
    })();
    </script>
</body>
</html>
"""


class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class MirrorHandler(BaseHTTPRequestHandler):
    # Multi-device state: device_id -> device dict
    devices: dict[str, dict] = {}
    frame_event = threading.Event()
    frame_cond = threading.Condition()
    frame_seq = 0

    # Legacy single-device view kept in sync for compatibility/tests
    latest_frame: Optional[bytes] = None
    accepted = False
    paired = False
    declined = False
    requested = True
    apk_path = None
    pair_token = ""
    admin_token = ""
    phone_url = ""
    camera = False
    frames = 0
    last_frame_at = 0.0

    # ── state helpers ─────────────────────────────────────────

    @classmethod
    def _reset_state(cls, pair_token: str = "", admin_token: str = "") -> None:
        with cls.frame_cond:
            cls.devices = {}
            cls.latest_frame = None
            cls.accepted = False
            cls.paired = False
            cls.declined = False
            cls.camera = False
            cls.frames = 0
            cls.last_frame_at = 0.0
            cls.frame_seq += 1
            cls.frame_event.clear()
            cls.frame_cond.notify_all()
        cls.requested = True
        cls.pair_token = pair_token
        cls.admin_token = admin_token
        cls.phone_url = ""

    @classmethod
    def _create_device_locked(
        cls,
        did: str,
        name: str = "",
        camera: bool = False,
        paired: bool = True,
    ) -> dict:
        dev = {
            "id": did,
            "name": name or ("Device " + did),
            "paired": paired,
            "accepted": False,
            "declined": False,
            "camera": bool(camera),
            "frames": 0,
            "latest_frame": None,
            "seq": 0,
            "last_frame_at": 0.0,
            "connected_at": time.time(),
        }
        cls.devices[did] = dev
        return dev

    @classmethod
    def _sync_legacy_locked(cls, dev: dict) -> None:
        cls.latest_frame = dev["latest_frame"]
        cls.accepted = dev["accepted"]
        cls.paired = dev["paired"]
        cls.declined = dev["declined"]
        cls.camera = dev["camera"]
        cls.frames = dev["frames"]
        cls.last_frame_at = dev["last_frame_at"]

    @classmethod
    def _resolve_device_locked(cls, did: str = "") -> dict:
        if did:
            if did not in cls.devices:
                cls._create_device_locked(did, paired=True)
            return cls.devices[did]
        if "default" in cls.devices:
            return cls.devices["default"]
        if cls.devices:
            return list(cls.devices.values())[-1]
        return cls._create_device_locked("default", paired=True)

    @staticmethod
    def _public_device(dev: dict) -> dict:
        return {
            "id": dev["id"],
            "name": dev["name"],
            "paired": dev["paired"],
            "accepted": dev["accepted"],
            "camera": dev["camera"],
            "frames": dev["frames"],
            "lastFrameAt": dev["last_frame_at"],
            "connectedAt": dev["connected_at"],
        }

    @classmethod
    def _active_devices_locked(cls) -> list[dict]:
        devs = [
            d for d in cls.devices.values()
            if (d["paired"] or d["accepted"]) and not d["declined"]
        ]
        devs.sort(key=lambda d: d["connected_at"])
        return devs

    # ── request helpers ───────────────────────────────────────

    def log_message(self, format, *args):
        pass  # Suppress HTTP server stdout logs

    def _query(self) -> dict[str, list[str]]:
        return urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)

    def _token_from_request(self) -> str:
        header_token = self.headers.get("X-Fiver-Pair", "")
        if header_token:
            return header_token
        vals = self._query().get("pair", [])
        return vals[0] if vals else ""

    def _device_from_request(self) -> str:
        header_device = self.headers.get("X-Fiver-Device", "")
        if header_device:
            return header_device
        vals = self._query().get("device", [])
        return vals[0] if vals else ""

    def _admin_from_request(self) -> str:
        header_token = self.headers.get("X-Fiver-Admin", "")
        if header_token:
            return header_token
        vals = self._query().get("admin", [])
        if vals:
            return vals[0]
        cookie = self.headers.get("Cookie", "")
        for part in cookie.split(";"):
            if "=" in part:
                key, value = part.strip().split("=", 1)
                if key == "fiver_admin":
                    return value
        return ""

    def _token_ok(self, supplied: str) -> bool:
        expected = MirrorHandler.pair_token
        if not expected:
            return True
        if not supplied:
            return False
        return hmac.compare_digest(str(supplied), str(expected))

    def _admin_ok(self) -> bool:
        expected = MirrorHandler.admin_token
        if not expected:
            return True
        supplied = self._admin_from_request()
        return bool(supplied) and hmac.compare_digest(str(supplied), str(expected))

    def _send_json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self, max_bytes: int = 20 * 1024 * 1024) -> bytes:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0:
            return b""
        return self.rfile.read(min(length, max_bytes))

    def _send_bytes(
        self,
        data: bytes,
        content_type: str,
        no_store: bool = False,
        extra_headers: Optional[dict[str, str]] = None,
        status: int = 200,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        if no_store:
            self.send_header("Cache-Control", "no-store")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)

    # ── GET ───────────────────────────────────────────────────

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html"):
            host = self.headers.get("Host", "localhost")
            proto = "https" if isinstance(self.connection, ssl.SSLSocket) else "http"
            html = PHONE_HTML.replace("{{LOCAL_SERVER_URL}}", f"{proto}://{host}")
            self._send_bytes(html.encode("utf-8"), "text/html; charset=utf-8", no_store=True)
        elif path == "/manifest.json":
            self._send_bytes(MANIFEST_JSON.encode("utf-8"), "application/json", no_store=False)
        elif path == "/sw.js":
            self._send_bytes(
                SW_JS.encode("utf-8"),
                "application/javascript; charset=utf-8",
                extra_headers={"Service-Worker-Allowed": "/"},
            )
        elif path == "/bg-worker.js":
            self._send_bytes(
                BG_WORKER_JS.encode("utf-8"),
                "application/javascript; charset=utf-8",
            )
        elif path == "/api/status":
            with MirrorHandler.frame_cond:
                all_devs = list(MirrorHandler.devices.values())
                active = MirrorHandler._active_devices_locked()
                paired = any(d["paired"] for d in active)
                accepted = any(d["accepted"] for d in active)
                declined = (not active) and any(d["declined"] for d in all_devs)
                camera = any(d["camera"] for d in active)
                frames = sum(d["frames"] for d in all_devs)
                device_count = len(active)
            self._send_json({
                "request": MirrorHandler.requested,
                "paired": paired,
                "accepted": accepted,
                "declined": declined,
                "camera": camera,
                "frames": frames,
                "deviceCount": device_count,
            })
        elif path == "/api/devices":
            if not self._admin_ok():
                self._send_json({"ok": False, "error": "admin auth required"}, status=403)
                return
            with MirrorHandler.frame_cond:
                active = MirrorHandler._active_devices_locked()
                payload = {
                    "ok": True,
                    "count": len(active),
                    "devices": [MirrorHandler._public_device(d) for d in active],
                }
            self._send_json(payload)
        elif path == "/qr":
            qr_url = MirrorHandler.phone_url
            if not qr_url:
                host = self.headers.get("Host", "localhost")
                proto = "https" if isinstance(self.connection, ssl.SSLSocket) else "http"
                qr_url = f"{proto}://{host}/?pair={MirrorHandler.pair_token}"
            try:
                svg = generate_qr_svg(qr_url)
            except Exception as exc:
                self.send_error(503, str(exc))
                return
            self._send_bytes(svg, "image/svg+xml", no_store=True)
        elif path == "/download/companion.apk":
            # Legacy endpoint: companion APK is no longer needed by the QR flow.
            if MirrorHandler.apk_path and os.path.exists(MirrorHandler.apk_path):
                with open(MirrorHandler.apk_path, "rb") as f:
                    apk_data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.android.package-archive")
                self.send_header("Content-Disposition", 'attachment; filename="companion.apk"')
                self.send_header("Content-Length", str(len(apk_data)))
                self.end_headers()
                self.wfile.write(apk_data)
            else:
                self.send_error(404)
        elif path == "/desktop":
            if not self._admin_ok():
                self._send_bytes(
                    b"403 Forbidden: open the desktop link shown in the fiver terminal (includes ?admin=...).",
                    "text/plain; charset=utf-8",
                    no_store=True,
                    status=403,
                )
                return
            extra = {}
            if MirrorHandler.admin_token:
                extra["Set-Cookie"] = f"fiver_admin={MirrorHandler.admin_token}; Path=/; SameSite=Lax"
            self._send_bytes(
                DESKTOP_HTML.encode("utf-8"),
                "text/html; charset=utf-8",
                no_store=True,
                extra_headers=extra,
            )
        elif path == "/stream.mjpeg":
            self._serve_mjpeg(None)
        elif path.startswith("/stream/") and path.endswith(".mjpeg"):
            did = urllib.parse.unquote(path[len("/stream/"):-len(".mjpeg")])
            self._serve_mjpeg(did)
        else:
            self.send_error(404)

    def _serve_mjpeg(self, device_id: Optional[str]) -> None:
        if not self._admin_ok():
            self.send_error(403, "admin auth required")
            return
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-cache, no-store, private")
        self.send_header("Pragma", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        resolved = device_id or ""
        last_seq = 0
        try:
            while True:
                with MirrorHandler.frame_cond:
                    if not resolved:
                        active = MirrorHandler._active_devices_locked()
                        if active:
                            resolved = active[-1]["id"]
                            last_seq = 0
                    dev = MirrorHandler.devices.get(resolved) if resolved else None
                    if dev is None:
                        MirrorHandler.frame_cond.wait(timeout=1.0)
                        continue
                    if dev["seq"] == last_seq:
                        MirrorHandler.frame_cond.wait(timeout=1.0)
                    dev = MirrorHandler.devices.get(resolved)
                    if dev is None:
                        continue
                    seq = dev["seq"]
                    frame = dev["latest_frame"]
                if frame and seq != last_seq:
                    last_seq = seq
                    part = (
                        b"--frame\r\n"
                        b"Content-Type: image/jpeg\r\n"
                        b"Content-Length: " + str(len(frame)).encode("ascii") + b"\r\n\r\n"
                        + frame + b"\r\n"
                    )
                    self.wfile.write(part)
                    self.wfile.flush()
        except (ConnectionResetError, BrokenPipeError, OSError):
            pass

    # ── POST ──────────────────────────────────────────────────

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/pair":
            body = self._read_body(max_bytes=64 * 1024)
            token = self._token_from_request()
            camera = False
            requested_device = ""
            name = ""
            try:
                data = json.loads(body.decode("utf-8")) if body else {}
                if isinstance(data, dict):
                    token = str(data.get("token", token) or "")
                    camera = bool(data.get("camera", False))
                    requested_device = str(data.get("deviceId", "") or "")
                    name = str(data.get("name", "") or "").strip()[:60]
            except (ValueError, UnicodeDecodeError):
                self._send_json({"ok": False, "error": "invalid json"}, status=400)
                return
            if not self._token_ok(token):
                self._send_json({"ok": False, "error": "invalid pair token"}, status=403)
                return
            with MirrorHandler.frame_cond:
                if requested_device and requested_device in MirrorHandler.devices:
                    dev = MirrorHandler.devices[requested_device]
                    dev["paired"] = True
                    dev["declined"] = False
                    dev["camera"] = camera
                    if name:
                        dev["name"] = name
                else:
                    did = requested_device or secrets.token_hex(3)
                    while did in MirrorHandler.devices:
                        did = secrets.token_hex(3)
                    dev = MirrorHandler._create_device_locked(
                        did, name=name, camera=camera, paired=True
                    )
                MirrorHandler._sync_legacy_locked(dev)
                payload = {
                    "ok": True,
                    "paired": True,
                    "deviceId": dev["id"],
                    "name": dev["name"],
                }
            self._send_json(payload)

        elif path == "/api/frame":
            if not self._token_ok(self._token_from_request()):
                self._send_json({"ok": False, "error": "not paired"}, status=403)
                return
            content_type = self.headers.get("Content-Type", "")
            frame: Optional[bytes] = None
            if "image/jpeg" in content_type:
                frame = self._read_body()
            else:
                raw = self._read_body()
                try:
                    body = raw.decode("utf-8")
                    if "," in body:
                        body = body.split(",", 1)[1]
                    frame = base64.b64decode(body)
                except Exception:
                    self._send_json({"ok": False, "error": "invalid frame"}, status=400)
                    return
            if not frame:
                self._send_json({"ok": False, "error": "empty frame"}, status=400)
                return
            did = self._device_from_request()
            now = time.time()
            with MirrorHandler.frame_cond:
                dev = MirrorHandler._resolve_device_locked(did)
                dev["latest_frame"] = frame
                dev["seq"] += 1
                dev["accepted"] = True
                dev["paired"] = True
                dev["declined"] = False
                dev["frames"] += 1
                dev["last_frame_at"] = now
                MirrorHandler.frame_seq += 1
                MirrorHandler.frame_event.set()
                MirrorHandler._sync_legacy_locked(dev)
                MirrorHandler.frame_cond.notify_all()
                frames = dev["frames"]
                dev_id = dev["id"]
            self._send_json({"ok": True, "frames": frames, "deviceId": dev_id})

        elif path in ("/api/stop", "/api/decline"):
            if not self._token_ok(self._token_from_request()):
                self._send_json({"ok": False, "error": "not paired"}, status=403)
                return
            did = self._device_from_request()
            with MirrorHandler.frame_cond:
                if did:
                    targets = [MirrorHandler.devices[did]] if did in MirrorHandler.devices else []
                else:
                    targets = list(MirrorHandler.devices.values())
                for dev in targets:
                    dev["declined"] = True
                    dev["accepted"] = False
                    dev["paired"] = False
                    dev["latest_frame"] = None
                    dev["seq"] += 1
                if targets:
                    MirrorHandler._sync_legacy_locked(targets[0])
                MirrorHandler.frame_cond.notify_all()
            self._send_json({"ok": True})

        else:
            self.send_error(404)


class WebMirrorServer:
    def __init__(
        self,
        host: str = "0.0.0.0",
        port: int = 8080,
        pair_token: str = "",
        admin_token: str = "",
        use_ssl: bool = True,
    ):
        self.host = host
        self.port = port
        self.server: Optional[ThreadedHTTPServer] = None
        self.thread: Optional[threading.Thread] = None
        self.tunnel_proc: Optional[subprocess.Popen] = None
        self.public_url: Optional[str] = None
        self.desktop_opened = False
        self.is_ssl = False
        self.use_ssl = use_ssl
        self.pair_token = pair_token or secrets.token_hex(4)
        self.admin_token = admin_token or secrets.token_hex(8)
        self.tunnel_error = ""
        self.tunnel_provider = ""

    def set_apk(self, path: str):
        MirrorHandler.apk_path = path

    def phone_url(self, host_or_base: str = "") -> str:
        """Build the public/phone share URL with the pairing token embedded."""
        base = host_or_base.strip()
        if base and base.startswith(("http://", "https://")):
            base = base.rstrip("/")
        else:
            host = base or "127.0.0.1"
            proto = "https" if self.is_ssl else "http"
            base = f"{proto}://{host}:{self.port}"
        sep = "&" if "?" in base else "?"
        url = f"{base}{sep}pair={self.pair_token}"
        MirrorHandler.phone_url = url
        return url

    def share_url(self, host_or_base: str = "") -> str:
        return self.phone_url(host_or_base)

    def desktop_url(self, host: str = "localhost") -> str:
        proto = "https" if self.is_ssl else "http"
        admin = urllib.parse.quote(self.admin_token, safe="")
        return f"{proto}://{host}:{self.port}/desktop?admin={admin}"

    def start(self) -> str:
        MirrorHandler._reset_state(self.pair_token, self.admin_token)

        # Dynamically find open port if 8080 is occupied
        self.server = None
        for p in range(self.port, self.port + 20):
            try:
                self.server = ThreadedHTTPServer((self.host, p), MirrorHandler)
                self.port = self.server.server_port
                break
            except OSError:
                continue

        if not self.server:
            self.server = ThreadedHTTPServer((self.host, 0), MirrorHandler)
            self.port = self.server.server_port

        # Enable SSL if certificates are available
        self.is_ssl = False
        if self.use_ssl:
            certs = ensure_ssl_certs()
            if certs:
                try:
                    cert_path, key_path = certs
                    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                    ctx.load_cert_chain(certfile=cert_path, keyfile=key_path)
                    self.server.socket = ctx.wrap_socket(self.server.socket, server_side=True)
                    self.is_ssl = True
                except Exception:
                    self.is_ssl = False

        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        proto = "https" if self.is_ssl else "http"
        return f"{proto}://{self.host}:{self.port}"

    def start_cloudflare_tunnel(
        self,
        timeout: float = 35.0,
        progress=None,
    ) -> Optional[str]:
        """Start a public HTTPS tunnel and return its verified URL.

        Tries Cloudflare Quick Tunnel first, then localhost.run and serveo.net
        if Cloudflare's URL is not reachable (for example DNS failures).
        Returns ``None`` on failure and stores the reason in ``tunnel_error``.
        """
        target_scheme = "https" if self.is_ssl else "http"
        try:
            proc, url, provider = start_public_tunnel(
                self.port,
                scheme=target_scheme,
                timeout=timeout,
                allow_ssh=not self.is_ssl,
                progress=progress,
            )
        except TunnelError as exc:
            self.tunnel_error = str(exc)
            return None
        except Exception as exc:
            self.tunnel_error = str(exc)
            return None
        self.tunnel_proc = proc
        self.public_url = url
        self.tunnel_provider = provider
        self.tunnel_error = ""
        return url

    def stop(self):
        """Clean shutdown of HTTP server and Cloudflare Tunnel process."""
        if self.tunnel_proc:
            try:
                stop_process(self.tunnel_proc)
            except Exception:
                pass
            self.tunnel_proc = None
        if self.server:
            try:
                self.server.shutdown()
                self.server.server_close()
            except Exception:
                pass
            self.server = None

    def open_desktop_viewer(self, local_ip: str = "", prefer_local: bool = True):
        if self.desktop_opened:
            return
        self.desktop_opened = True
        url = self.desktop_url("localhost")
        try:
            webbrowser.open(url)
        except Exception:
            pass
