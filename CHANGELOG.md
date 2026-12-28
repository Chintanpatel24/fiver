# Changelog

## Unreleased

- Added `fiver --online`: prints two links — a local desktop dashboard showing
  all connected devices, and a verified public HTTPS share link/QR anyone can
  open to share their screen automatically (no APK/app install, multi-device).
- Replaced APK download flow with browser pairing (camera + screen permission,
  background worker/service worker, pairing token).
- Robust tunnel handling: uses installed `cloudflared` or auto-downloads to
  `~/.fiver/bin/`, retries HTTP/2, verifies the public link is reachable, and
  falls back to Tunnelmole / serveo.net / Pinggy if Cloudflare quick-tunnel DNS
  fails (fixes phone "DNS could not be found"), then local HTTPS as last
  resort. Phone frame uploads are pipelined so higher-latency tunnels still
  stream smoothly.

## 2.0.0

- Python rewrite of fiver as a terminal CLI
- Flag-style commands: `fiver --start`, `fiver --stop`, `fiver --status`, ...
- Intelligent server loop with wireless handoff and reconnect backoff
- One-line installer (`install.sh`) via pipx or user venv
- Docs for Android setup and troubleshooting
- GitHub project under https://github.com/Chintanpatel24/fiver
