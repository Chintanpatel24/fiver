# Android setup for fiver

## Why USB debugging is required

Stock Android blocks apps and desktops from capturing the screen and injecting
touches unless:

- USB debugging / wireless debugging is enabled and the computer is trusted, or
- A phone app is granted MediaProjection (screen capture) by the user.

fiver uses the official **adb + scrcpy** path. That needs debugging enabled
once. After you tap Allow, daily use is just `fiver --start`.

## Steps

1. Settings -> About phone  
2. Tap **Build number** seven times  
3. Developer options -> enable **USB debugging**  
4. `fiver --start`  
5. Unlock phone, plug a data USB cable, tap **Allow**

## Brand notes

### Xiaomi / Redmi / POCO
Also enable **USB debugging (Security settings)** or input may not work.

### Samsung
Accept the RSA fingerprint dialog. Revoke authorizations if stuck.

### Oppo / Realme / OnePlus / Vivo
Enable any extra “USB debugging security” toggles. Keep the screen unlocked
for the first session.

## Wireless

```text
fiver --online        # global QR over verified public tunnel (easiest, no install)
fiver --setup-wifi    # local Wi-Fi setup / ADB or browser pairing
```

For `--online`, fiver prints two links:

- **Desktop dashboard** (local): shows all connected devices in a grid and the
  QR code until someone connects.
- **Share link** (verified public HTTPS tunnel, also shown as QR): send it to
  anyone; when they open it in a browser and allow screen sharing, their
  screen appears on the dashboard automatically. Multiple devices can connect
  at once. If Cloudflare's quick-tunnel DNS is unavailable, fiver automatically
  uses a verified Tunnelmole / serveo.net / Pinggy link instead.

Press Ctrl+C in the terminal to stop.

Then unplug if phone and PC share Wi-Fi or a VPN.

### Browser pairing (no USB debugging, no app install)

If ADB is not available, `fiver --setup-wifi` offers a QR code instead:

1. Scan the QR code with the phone camera.
2. Open the link in Chrome (HTTPS; accept the local certificate warning if asked).
3. Allow **camera** and **screen** access.
4. Tap **Pair & Share Screen** — the browser pairs with the desktop and streams
   frames from a background worker (PWA/service worker), no APK needed.
5. Keep the page open while streaming; tap **Stop Sharing** to end the session.
