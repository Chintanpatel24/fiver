"""Public tunnel helpers for `fiver --online`.

Tries multiple providers and only returns a link after confirming it actually
reaches the local fiver server from the public internet:

1. Cloudflare Quick Tunnel (official ``cloudflared`` binary, auto-downloaded).
2. Tunnelmole via ``npx`` (``*.tunnelmole.net`` HTTPS URL, if Node.js exists).
3. serveo.net (SSH remote forward, gives ``*.serveousercontent.com`` HTTPS URL).
4. Pinggy (SSH remote forward, gives ``*.free.pinggy.net`` / ``*.run.pinggy-free.link``).

Cloudflare quick tunnels sometimes announce a URL whose DNS is not created
(``NXDOMAIN`` even at Cloudflare's authoritative nameservers) or is blocked by
the network/mobile carrier. Verifying each URL and falling back automatically
prevents showing a dead "DNS could not be found" link.
"""

from __future__ import annotations

import collections
import os
import platform
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Callable, Optional

_TUNNEL_URL_RE = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")
_SERVEO_URL_RE = re.compile(
    r"https://[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*\.serveousercontent\.com"
)
_TUNNELMOLE_URL_RE = re.compile(
    r"https://[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*\.tunnelmole\.net"
)
_PINGGY_URL_RE = re.compile(
    r"https://[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*\."
    r"(?:run\.pinggy-free\.link|free\.pinggy\.net)"
)
_RELEASE_BASE = "https://github.com/cloudflare/cloudflared/releases/latest/download"


class TunnelError(RuntimeError):
    """Raised when no working public tunnel could be started."""


def _bin_dir() -> Path:
    return Path.home() / ".fiver" / "bin"


def _platform_asset() -> Optional[str]:
    """Return the cloudflared release asset name for this system."""
    system = platform.system().lower()
    machine = platform.machine().lower()

    if system == "linux":
        mapping = {
            "x86_64": "cloudflared-linux-amd64",
            "amd64": "cloudflared-linux-amd64",
            "aarch64": "cloudflared-linux-arm64",
            "arm64": "cloudflared-linux-arm64",
            "armv7l": "cloudflared-linux-arm",
            "armv6l": "cloudflared-linux-arm",
            "arm": "cloudflared-linux-arm",
            "i386": "cloudflared-linux-386",
            "i686": "cloudflared-linux-386",
        }
        return mapping.get(machine)
    if system == "darwin":
        mapping = {
            "x86_64": "cloudflared-darwin-amd64.tgz",
            "amd64": "cloudflared-darwin-amd64.tgz",
            "arm64": "cloudflared-darwin-arm64.tgz",
            "aarch64": "cloudflared-darwin-arm64.tgz",
        }
        return mapping.get(machine)
    if system == "windows":
        mapping = {
            "x86_64": "cloudflared-windows-amd64.exe",
            "amd64": "cloudflared-windows-amd64.exe",
            "aarch64": "cloudflared-windows-arm64.exe",
            "arm64": "cloudflared-windows-arm64.exe",
            "i386": "cloudflared-windows-386.exe",
            "i686": "cloudflared-windows-386.exe",
        }
        return mapping.get(machine)
    return None


def find_cloudflared() -> Optional[str]:
    """Locate cloudflared in PATH or in fiver's local bin directory."""
    found = shutil.which("cloudflared")
    if found:
        return found
    local = _bin_dir() / ("cloudflared.exe" if os.name == "nt" else "cloudflared")
    if local.is_file():
        if os.name != "nt" and not os.access(local, os.X_OK):
            try:
                local.chmod(0o755)
            except OSError:
                return None
        if os.access(local, os.X_OK) or os.name == "nt":
            return str(local)
    return None


def _download_file(url: str, dest: Path, progress: Optional[Callable[[str], None]] = None) -> None:
    if progress:
        progress(f"Downloading cloudflared from {url} ...")
    req = urllib.request.Request(url, headers={"User-Agent": "fiver/2.0"})
    with urllib.request.urlopen(req, timeout=90) as resp, open(dest, "wb") as out:
        shutil.copyfileobj(resp, out, length=1024 * 256)


def ensure_cloudflared(progress: Optional[Callable[[str], None]] = None) -> str:
    """Return path to cloudflared, auto-downloading the official binary if needed."""
    existing = find_cloudflared()
    if existing:
        return existing

    asset = _platform_asset()
    if not asset:
        raise TunnelError(
            f"Unsupported platform for automatic cloudflared download: "
            f"{platform.system()} {platform.machine()}.\n"
            "Install cloudflared manually: https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/"
        )

    bin_dir = _bin_dir()
    bin_dir.mkdir(parents=True, exist_ok=True)
    url = f"{_RELEASE_BASE}/{asset}"
    is_windows = asset.endswith(".exe")
    exe = bin_dir / ("cloudflared.exe" if is_windows else "cloudflared")

    try:
        if asset.endswith(".tgz"):
            with tempfile.NamedTemporaryFile(delete=False, suffix=".tgz", dir=str(bin_dir)) as tf:
                tmp_path = Path(tf.name)
            try:
                _download_file(url, tmp_path, progress)
                with tarfile.open(tmp_path, "r:gz") as tar:
                    member = None
                    for m in tar.getmembers():
                        if m.isfile() and os.path.basename(m.name) == "cloudflared":
                            member = m
                            break
                    if member is None:
                        raise TunnelError("cloudflared archive did not contain the binary")
                    src = tar.extractfile(member)
                    if src is None:
                        raise TunnelError("could not extract cloudflared binary")
                    with open(exe, "wb") as out:
                        shutil.copyfileobj(src, out)
            finally:
                tmp_path.unlink(missing_ok=True)
        else:
            tmp = exe.with_suffix(exe.suffix + ".download")
            try:
                _download_file(url, tmp, progress)
                tmp.replace(exe)
            finally:
                tmp.unlink(missing_ok=True)
    except TunnelError:
        raise
    except Exception as exc:
        raise TunnelError(
            f"Failed to download cloudflared ({exc}).\n"
            "Install it manually and try again:\n"
            "  Arch/CachyOS:  sudo pacman -S cloudflared\n"
            "  Debian/Ubuntu: sudo apt install cloudflared\n"
            "  Fedora:        sudo dnf install cloudflared\n"
            "  macOS:         brew install cloudflared\n"
            "  Or download:   https://github.com/cloudflare/cloudflared/releases"
        ) from exc

    if os.name != "nt":
        exe.chmod(0o755)
    if not exe.is_file():
        raise TunnelError("cloudflared download did not produce a binary")
    return str(exe)


def stop_process(proc: subprocess.Popen) -> None:
    try:
        if os.name != "nt" and os.getpgid(proc.pid) == proc.pid:
            # The child was started in its own session (e.g. npx -> node).
            os.killpg(proc.pid, 15)
        else:
            proc.terminate()
    except Exception:
        pass
    try:
        proc.wait(timeout=3)
    except Exception:
        try:
            if os.name != "nt" and os.getpgid(proc.pid) == proc.pid:
                os.killpg(proc.pid, 9)
            else:
                proc.kill()
        except Exception:
            pass
    try:
        if proc.stdout:
            proc.stdout.close()
    except Exception:
        pass


def _start_and_capture_url(
    cmd: list[str],
    url_re: re.Pattern[str],
    timeout: float,
    label: str,
    new_session: bool = False,
) -> tuple[subprocess.Popen, str]:
    """Start *cmd*, read its combined output, and return once a URL appears."""
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            start_new_session=new_session,
        )
    except OSError as exc:
        raise TunnelError(f"{label}: {exc}") from exc

    url_holder: dict[str, Optional[str]] = {"url": None}
    lines: collections.deque[str] = collections.deque(maxlen=60)

    def _reader() -> None:
        try:
            if proc.stdout is None:
                return
            for raw in proc.stdout:
                line = raw.rstrip("\r\n")
                if line:
                    lines.append(line)
                match = url_re.search(line)
                if match and not url_holder["url"]:
                    url_holder["url"] = match.group(0)
        except Exception:
            pass

    reader = threading.Thread(target=_reader, daemon=True)
    reader.start()

    deadline = time.time() + timeout
    try:
        while time.time() < deadline:
            if url_holder["url"]:
                break
            if proc.poll() is not None:
                reader.join(timeout=0.5)
                break
            time.sleep(0.1)
    except BaseException:
        stop_process(proc)
        raise

    if url_holder["url"] and proc.poll() is None:
        return proc, url_holder["url"]

    stop_process(proc)
    detail = "\n".join(list(lines)[-12:]).strip()
    suffix = f"\n{detail}" if detail else ""
    raise TunnelError(f"{label}: could not obtain a public URL.{suffix}")


def start_quick_tunnel(
    local_url: str,
    timeout: float = 35.0,
    no_tls_verify: bool = False,
    progress: Optional[Callable[[str], None]] = None,
    binary: Optional[str] = None,
) -> tuple[subprocess.Popen, str]:
    """Start a Cloudflare Quick Tunnel pointing at *local_url*."""
    exe = binary or ensure_cloudflared(progress)
    common = ["--no-autoupdate", "--url", local_url]
    if no_tls_verify:
        common.append("--no-tls-verify")
    attempts = [
        [exe, "tunnel", *common],
        [exe, "tunnel", "--protocol", "http2", *common],
    ]

    # Cap each attempt so fallback providers are not delayed too long when
    # cloudflared cannot create a tunnel at all.
    attempt_timeout = min(timeout, 18.0)
    errors: list[str] = []
    for cmd in attempts:
        try:
            return _start_and_capture_url(
                cmd, _TUNNEL_URL_RE, attempt_timeout, "Cloudflare"
            )
        except TunnelError as exc:
            errors.append(str(exc))
    raise TunnelError(errors[-1] if errors else "Cloudflare tunnel failed")


def _ssh_command(remote: str, local_port: int, ssh_binary: str) -> list[str]:
    return [
        ssh_binary,
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        # serveo/Pinggy use anonymous keyboard-interactive auth (empty
        # response) for free tunnels, so do not disable it with BatchMode.
        "-o", "PasswordAuthentication=no",
        "-o", "ConnectTimeout=10",
        "-o", "ExitOnForwardFailure=yes",
        "-o", "ServerAliveInterval=20",
        "-o", "ServerAliveCountMax=3",
        "-R", f"80:127.0.0.1:{local_port}",
        remote,
    ]


def start_serveo_tunnel(
    local_port: int,
    timeout: float = 30.0,
    ssh_binary: Optional[str] = None,
) -> tuple[subprocess.Popen, str]:
    """Start an anonymous SSH tunnel through serveo.net."""
    binary = ssh_binary or shutil.which("ssh")
    if not binary:
        raise TunnelError("serveo.net: ssh client not installed")
    cmd = _ssh_command("serveo.net", local_port, binary)
    return _start_and_capture_url(cmd, _SERVEO_URL_RE, timeout, "serveo.net")


def start_pinggy_tunnel(
    local_port: int,
    timeout: float = 30.0,
    ssh_binary: Optional[str] = None,
) -> tuple[subprocess.Popen, str]:
    """Start an anonymous Pinggy tunnel over SSH port 443."""
    binary = ssh_binary or shutil.which("ssh")
    if not binary:
        raise TunnelError("pinggy: ssh client not installed")
    cmd = [
        binary,
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "PasswordAuthentication=no",
        "-o", "ConnectTimeout=10",
        "-o", "ServerAliveInterval=20",
        "-o", "ServerAliveCountMax=3",
        "-p", "443",
        "-R", f"0:127.0.0.1:{local_port}",
        "a.pinggy.io",
    ]
    return _start_and_capture_url(cmd, _PINGGY_URL_RE, timeout, "pinggy")


def start_tunnelmole_tunnel(
    local_port: int,
    timeout: float = 40.0,
    npx_binary: Optional[str] = None,
) -> tuple[subprocess.Popen, str]:
    """Start a Tunnelmole tunnel through npx (requires Node.js)."""
    binary = npx_binary or shutil.which("npx")
    if not binary:
        raise TunnelError("tunnelmole: npx (Node.js) not installed")
    cmd = [binary, "-y", "tunnelmole", str(local_port)]
    return _start_and_capture_url(
        cmd,
        _TUNNELMOLE_URL_RE,
        timeout,
        "tunnelmole",
        new_session=True,
    )


def _probe_status(url: str, timeout: float) -> bool:
    try:
        target = url.rstrip("/") + "/api/status"
        req = urllib.request.Request(target, headers={"User-Agent": "fiver/2.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                body = resp.read(65536)
                if b'"paired"' in body:
                    return True
    except Exception:
        pass
    return False


def public_url_reachable(url: str, timeout: float = 12.0) -> bool:
    """Return True once *url* serves fiver's /api/status from the public internet.

    Each probe runs in a daemon thread so a stuck DNS lookup cannot hang the
    whole startup while we are waiting to fall back to another provider.
    """
    deadline = time.time() + max(1.0, timeout)
    while True:
        remaining = deadline - time.time()
        if remaining <= 0:
            return False
        result = {"ok": False}

        def _run(probe_timeout: float = min(4.0, remaining)) -> None:
            result["ok"] = _probe_status(url, probe_timeout)

        thread = threading.Thread(target=_run, daemon=True)
        thread.start()
        thread.join(timeout=min(5.0, remaining))
        if result["ok"]:
            return True
        if time.time() >= deadline:
            return False
        time.sleep(min(0.75, max(0.0, deadline - time.time())))


def start_public_tunnel(
    local_port: int,
    scheme: str = "http",
    timeout: float = 35.0,
    allow_ssh: bool = True,
    progress: Optional[Callable[[str], None]] = None,
) -> tuple[subprocess.Popen, str, str]:
    """Try tunnel providers in order and return a verified (proc, url, provider)."""

    def note(msg: str) -> None:
        if progress:
            progress(msg)

    local_url = f"{scheme}://127.0.0.1:{local_port}"
    failures: list[str] = []

    # 1. Cloudflare Quick Tunnel (primary, requested provider)
    note("Trying Cloudflare Quick Tunnel...")
    try:
        proc, url = start_quick_tunnel(
            local_url,
            timeout=timeout,
            no_tls_verify=(scheme == "https"),
            progress=progress,
        )
        note("Verifying Cloudflare public link...")
        if public_url_reachable(url, timeout=10.0):
            return proc, url, "Cloudflare"
        stop_process(proc)
        failures.append(f"Cloudflare: link {url} is not resolvable/reachable")
        note("Cloudflare link is not reachable (DNS), trying fallback tunnel...")
    except Exception as exc:
        failures.append(f"Cloudflare: {exc}")
        note("Cloudflare tunnel failed, trying fallback tunnel...")

    # 2/3/4. Fallback tunnels only work cleanly when the local origin is HTTP.
    if allow_ssh:
        note("Trying Tunnelmole tunnel...")
        try:
            proc, url = start_tunnelmole_tunnel(
                local_port, timeout=max(25.0, min(timeout, 40.0))
            )
            note("Verifying Tunnelmole public link...")
            if public_url_reachable(url, timeout=10.0):
                return proc, url, "Tunnelmole"
            stop_process(proc)
            failures.append(f"Tunnelmole: link {url} is not reachable")
        except Exception as exc:
            failures.append(f"Tunnelmole: {exc}")
        note("Tunnelmole failed, trying serveo.net tunnel...")
        try:
            proc, url = start_serveo_tunnel(local_port, timeout=min(timeout, 25.0))
            note("Verifying serveo.net public link...")
            if public_url_reachable(url, timeout=10.0):
                return proc, url, "serveo.net"
            stop_process(proc)
            failures.append(f"serveo.net: link {url} is not reachable")
        except Exception as exc:
            failures.append(f"serveo.net: {exc}")
        note("serveo.net failed, trying Pinggy tunnel...")
        try:
            proc, url = start_pinggy_tunnel(local_port, timeout=min(timeout, 25.0))
            note("Verifying Pinggy public link...")
            if public_url_reachable(url, timeout=10.0):
                return proc, url, "Pinggy"
            stop_process(proc)
            failures.append(f"Pinggy: link {url} is not reachable")
        except Exception as exc:
            failures.append(f"Pinggy: {exc}")
    elif scheme == "https":
        failures.append("fallback tunnels skipped for local HTTPS origin")

    raise TunnelError(
        "Could not establish a reachable public tunnel.\n" + "\n".join(failures)
    )
