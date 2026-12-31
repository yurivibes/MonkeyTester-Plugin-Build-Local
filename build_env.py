"""The environment and limits of a build's child processes (runner.py):
the plugin's secrets kept out of every child, git restricted to safe
transports with credentials passed per command, the per-platform timeout and
the error summary taken from a failed build's log.

Standard library only.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

DEFAULT_TIMEOUT = 3600    # per platform, seconds (BUILD_LOCAL_TIMEOUT_<PLATFORM>)
MAX_ERROR_LINES = 5
MAX_ERROR_CHARS = 1500
# Never handed to a build script or git.
PRIVATE_ENV = ("PLUGIN_TOKEN", "BUILD_LOCAL_IMPORT")
# Transports git may use for the fetch and for submodules (GIT_ALLOW_PROTOCOL):
# never ext:: (runs a command), file:// or other local paths. Tests that fetch
# file:// fixtures add "file" through a source's CLONE_URL_OVERRIDE.
GIT_PROTOCOLS = ("http", "https", "ssh")

ERROR_LINE_RE = re.compile(r"(^|: )error: ")
ERROR_STRIP_RE = re.compile(r"^([^:]*: )?error: ")


def platform_timeout(platform, env=None):
    """Seconds a platform's recipe may run: BUILD_LOCAL_TIMEOUT_<PLATFORM>, default 3600."""
    env = os.environ if env is None else env
    raw = (env.get(f"BUILD_LOCAL_TIMEOUT_{platform.upper()}") or "").strip()
    try:
        value = float(raw) if raw else DEFAULT_TIMEOUT
    except ValueError:
        value = DEFAULT_TIMEOUT
    return value if value > 0 else DEFAULT_TIMEOUT


def _seconds(value):
    return str(int(value)) if float(value).is_integer() else f"{value:g}"


def build_error_message(log_path):
    """The log's last distinct `error:` lines, as the old CI template's
    "Collect the iOS build error" step did (grep '(^|: )error: ' | sed strip |
    awk dedupe): up to 5 lines joined with spaces, at most 1500 chars. "" when
    the log has none."""
    try:
        text = Path(log_path).read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return ""
    seen, lines = set(), []
    for line in text.splitlines():
        line = line.rstrip("\r")
        if not ERROR_LINE_RE.search(line):
            continue
        msg = ERROR_STRIP_RE.sub("", line, count=1)
        if msg in seen:
            continue
        seen.add(msg)
        lines.append(msg)
    return " ".join(lines[-MAX_ERROR_LINES:])[:MAX_ERROR_CHARS]


def child_env(extra=None):
    """The plugin's environment without its own secrets (PRIVATE_ENV and any
    GIT_CONFIG_* the plugin itself was started with), plus `extra`."""
    env = {k: v for k, v in os.environ.items()
           if k not in PRIVATE_ENV and not k.startswith("GIT_CONFIG_")}
    env.update(extra or {})
    return env


def git_env(auth_pairs, protocols=GIT_PROTOCOLS):
    """Environment for a git command: the credentials as GIT_CONFIG_* entries
    (git >= 2.31), credential helpers off, never a prompt, only `protocols` as
    transports (also for submodules), no `ext::`/local transports."""
    pairs = [("credential.helper", ""), ("protocol.allow", "never")]
    pairs += [(f"protocol.{p}.allow", "always") for p in protocols]
    pairs += list(auth_pairs)
    env = child_env({"GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_COUNT": str(len(pairs)),
                     "GIT_ALLOW_PROTOCOL": ":".join(protocols), "GIT_PROTOCOL_FROM_USER": "0"})
    for i, (key, value) in enumerate(pairs):
        env[f"GIT_CONFIG_KEY_{i}"] = key
        env[f"GIT_CONFIG_VALUE_{i}"] = value
    return env


def git_protocols(source):
    """Allowed transports for a source: GIT_PROTOCOLS, plus file for the tests'
    CLONE_URL_OVERRIDE fixtures (never set in production)."""
    if getattr(source, "CLONE_URL_OVERRIDE", None):
        return GIT_PROTOCOLS + ("file",)
    return GIT_PROTOCOLS
