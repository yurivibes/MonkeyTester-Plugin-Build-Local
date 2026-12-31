"""build-local: plugin identity, the JSON error type and logging shared by
build_plugin.py and its helper modules (validation.py, config_store.py,
host.py).

Standard library only.
"""
from __future__ import annotations

import sys
import time

from sources import SourceError

PLUGIN_NAME = "build-local"
PLUGIN_VERSION = "0.1.0"
CONTRACT = "monkeytester-build-plugin"
CONTRACT_VERSION = 1
CAPABILITIES = ["logs", "cancel", "write_tests"]
DEFAULT_KIND = "gitea"

STATUS_FOR_CODE = {
    "bad_request": 400, "unauthorized": 401, "not_found": 404, "not_configured": 409,
    "forge_refused": 400, "forge_unreachable": 502, "internal": 500, "too_large": 413,
    "forbidden": 403, "unknown_branch": 404, "unknown_case": 404, "case_exists": 409, "file_exists": 409,
}


class PluginError(Exception):
    def __init__(self, message, code="bad_request", status=None, forge_status=None):
        super().__init__(message)
        self.code = code
        self.status = status or STATUS_FOR_CODE.get(code, 400)
        self.forge_status = forge_status


def log(message):
    print(f"{PLUGIN_NAME}: {message}", file=sys.stderr, flush=True)


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def source_call(fn, *args):
    """Run a source call, turning its SourceError into a PluginError."""
    try:
        return fn(*args)
    except SourceError as e:
        raise PluginError(str(e), e.code, e.status, e.forge_status) from None
