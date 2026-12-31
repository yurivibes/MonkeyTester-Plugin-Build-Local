"""The plugin's own configuration (config.json, mode 0600): the code host
kind + URL + token + user and the viewer URL. The token is never returned
(public_config); the viewer URL must answer GET /health as a MonkeyTester
viewer (check_viewer).

Standard library only.
"""
from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import sources
from plugin_core import DEFAULT_KIND, PluginError, log, now_iso
from sources import SourceError
from state_files import read_json, write_private_json

VIEWER_SERVICE = "monkeytester"   # the viewer's GET /health "service"


class ConfigStore:
    """config.json: {forge_kind, forge_url, token, user, saved_at, viewer_url}."""

    FIELDS = ("forge_kind", "forge_url", "token", "user", "saved_at", "viewer_url")

    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.RLock()

    def load(self):
        cfg = {f: "" for f in self.FIELDS}
        cfg["forge_kind"] = DEFAULT_KIND
        stored = read_json(self.path, {})
        cfg.update({k: v for k, v in stored.items() if k in cfg and isinstance(v, str)})
        if cfg["forge_kind"] not in sources.KINDS:
            cfg["forge_kind"] = DEFAULT_KIND
        return cfg

    def save(self, cfg):
        with self.lock:
            write_private_json(self.path, {f: cfg.get(f) or "" for f in self.FIELDS})

    def bootstrap(self, env=None):
        """First start with no config.json: import the viewer's old
        gitea_config.json from $BUILD_LOCAL_IMPORT (url + token + user) as
        forge_kind gitea. The source file is never changed."""
        env = os.environ if env is None else env
        source = (env.get("BUILD_LOCAL_IMPORT") or "").strip()
        with self.lock:
            if self.path.exists() or not source:
                return False
            path = Path(source).expanduser()
            try:
                with open(path) as f:
                    stored = json.load(f)
            except (OSError, ValueError) as e:
                log(f"not importing {path}: {e.__class__.__name__}")
                return False
            if not isinstance(stored, dict):
                return False
            from sources import gitea
            cfg = self.load()
            cfg["forge_kind"] = "gitea"
            try:
                if isinstance(stored.get("url"), str) and stored["url"].strip():
                    cfg["forge_url"] = gitea.normalize_url(stored["url"])
            except SourceError:
                pass
            token = stored.get("token")
            if isinstance(token, str) and token.strip():
                cfg["token"] = token.strip()
                cfg["user"] = stored["user"] if isinstance(stored.get("user"), str) else ""
                cfg["saved_at"] = now_iso()
            if not cfg["forge_url"] and not cfg["token"]:
                return False
            self.save(cfg)
            what = " and ".join(k for k, ok in (("URL", cfg["forge_url"]), ("token", cfg["token"])) if ok)
            log(f"imported the Gitea {what} from {path}")
            return True


def public_config(cfg):
    token = cfg.get("token") or ""
    return {
        "forge_kind": cfg.get("forge_kind") or DEFAULT_KIND,
        "forge_url": cfg.get("forge_url") or "",
        "token": {"configured": bool(token), "last4": token[-4:] if len(token) >= 8 else "",
                  "saved_at": (cfg.get("saved_at") or "") if token else ""},
        "user": cfg.get("user") or "",
        "viewer_url": cfg.get("viewer_url") or "",
    }


def normalize_viewer_url(url):
    url = url.strip().rstrip("/")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise PluginError("viewer_url must look like http://host:8089")
    return url


def check_viewer(url, timeout=10):
    """Raise PluginError unless url answers GET /health as a MonkeyTester viewer."""
    try:
        sources.require_http(url)
    except SourceError as e:
        raise PluginError(f"viewer_url: {e}") from None
    try:
        with urllib.request.urlopen(f"{url}/health", timeout=timeout) as resp:  # nosec B310 - http(s) checked above
            payload = json.loads(resp.read().decode() or "null")
    except (urllib.error.URLError, OSError, ValueError, UnicodeDecodeError) as e:
        raise PluginError(f"viewer_url {url} did not answer GET /health: "
                          f"{getattr(e, 'reason', e.__class__.__name__)}") from None
    if not isinstance(payload, dict) or payload.get("service") != VIEWER_SERVICE:
        raise PluginError(f"viewer_url {url} is not a MonkeyTester viewer (GET /health)")
