"""Small file helpers shared by the build runner and the config store:
private (0600) atomic JSON writes, tolerant JSON reads and path containment.

Standard library only.
"""
from __future__ import annotations

import json
import os
import secrets
from pathlib import Path


def write_private_json(path, data):
    """Write JSON readable only by this user (0600), atomically."""
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json(path, default):
    try:
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, type(default)) else default
    except (OSError, ValueError):
        return default


def contained(root, *parts):
    """root/parts, resolved, or ValueError when it would leave root ("..",
    absolute parts, NUL, symlinks pointing outside)."""
    for part in parts:
        if not isinstance(part, str) or not part or "\x00" in part or part in (".", "..") \
                or "/" in part or "\\" in part:
            raise ValueError(f"unsafe path part {part!r}")
    base = os.path.realpath(root)
    path = os.path.realpath(os.path.join(base, *parts))
    if os.path.commonpath([base, path]) != base:
        raise ValueError("path leaves its root")
    return Path(path)
