"""What this host offers: the platforms it can build (detect_platforms) and
whether a listen address is loopback-only (bind_error refuses a LAN bind
without a pairing token).

Standard library only.
"""
from __future__ import annotations

import ipaddress
import os
import subprocess
import sys
from pathlib import Path

from plugin_core import log
from sources import PLATFORMS

LOOPBACK_NAMES = ("localhost", "localhost.", "ip6-localhost")


def is_loopback(host):
    """True when `host` (a PLUGIN_HOST value) only listens on this machine."""
    host = (host or "").strip().strip("[]").lower()
    if host in LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def bind_error(host, token):
    """The reason this bind is refused, or None. A non-loopback bind (LAN,
    0.0.0.0, ::) runs builds for anyone who can reach the port, so it needs a
    pairing token; loopback may run without one."""
    if (token or "").strip() or is_loopback(host):
        return None
    return (f"refusing to listen on {host or 'all interfaces'} without a pairing token: "
            "anyone on the network could run builds (code execution) on this host. "
            "Set PLUGIN_TOKEN to a long random secret (e.g. `python3 -c "
            "'import secrets; print(secrets.token_urlsafe(32))'`) in the service "
            "environment (launchd plist EnvironmentVariables / systemd Environment=) "
            "and enter the same token for the plugin in the viewer's Settings, or set "
            "PLUGIN_HOST=127.0.0.1 to listen on this machine only. See SECURITY.md.")


def detect_platforms(env=None, system=None, home=None, run=subprocess.run):
    """What this host can build: ios when `xcodebuild -version` works on macOS,
    android when an Android SDK exists. BUILD_LOCAL_PLATFORMS overrides."""
    env = os.environ if env is None else env
    override = (env.get("BUILD_LOCAL_PLATFORMS") or "").strip()
    if override:
        wanted = {p.strip().lower() for p in override.split(",") if p.strip()}
        unknown = sorted(wanted - set(PLATFORMS))
        if unknown:
            log(f"BUILD_LOCAL_PLATFORMS: ignoring unknown platform(s) {', '.join(unknown)}")
        return [p for p in PLATFORMS if p in wanted]
    system = sys.platform if system is None else system
    home = Path.home() if home is None else Path(home)
    found = []
    sdks = [env.get("ANDROID_HOME"), env.get("ANDROID_SDK_ROOT"),
            str(home / "Library" / "Android" / "sdk"), str(home / "Android" / "Sdk")]
    if any(s and Path(s).expanduser().is_dir() for s in sdks):
        found.append("android")
    if system == "darwin":
        try:
            if run(["xcodebuild", "-version"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   timeout=60).returncode == 0:
                found.append("ios")
        except (OSError, subprocess.SubprocessError):
            pass
    return [p for p in PLATFORMS if p in found]
