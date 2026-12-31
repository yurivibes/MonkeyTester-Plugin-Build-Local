"""Code host access for build-local (BUILD_PLUGIN_API.md).

One module per code host kind (`gitea`, `github`). Every module offers the
same functions. All but write_tests are READ-ONLY (a read-only token is enough
to list and build); write_tests needs a token that can push a branch and open
a pull request:

  KIND, LABEL, DEFAULT_URL
  normalize_url(url)                  -> the stored forge_url (raises SourceError)
  check_token(forge_url, token)       -> the token's user login
  check_repo(cfg, repo, branch)       -> contract GET /repos/<o>/<r> body
  list_branches(cfg, repo)            -> contract GET /repos/<o>/<r>/branches body
  list_cases(cfg, repo, ref, devices=True)
                                      -> contract GET /repos/<o>/<r>/cases body;
                                         devices=False skips reading the cases'
                                         INSTRUCTION.txt (no `devices` key)
  clone_url(cfg, repo)                -> the git URL to fetch from
  git_auth_config(cfg, repo)          -> [(git config key, value)] carrying the token,
                                         passed per command via GIT_CONFIG_* env,
                                         never written to .git/config or the URL
  write_tests(cfg, repo, req)         -> contract POST /repos/<o>/<r>/tests body
                                         ({ok, branch, pr_url, pr_number}); `req`
                                         is the request already checked by
                                         build_plugin.check_write_tests
  CLONE_URL_OVERRIDE                  -> tests only: "file:///.../{owner}/{name}.git"

`cfg` is the plugin's config dict ({"forge_url", "token", ...}).
Standard library only.
"""
from __future__ import annotations

import base64
import binascii
import re
import threading
import urllib.parse
import urllib.request
import time
from concurrent.futures import ThreadPoolExecutor

PLATFORMS = ("android", "ios")
RECIPES = {"android": ".monkeytester/build-android.sh", "ios": ".monkeytester/build-ios.sh"}
CASES_DIR = "mt-tests"


class SourceError(Exception):
    """A request the plugin answers with {"error", "code"} and HTTP `status`.

    forge_status is the code host's HTTP status when it answered with an error.
    """

    def __init__(self, message, code="forge_refused", status=502, forge_status=None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status
        self.forge_status = forge_status


CASE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")


def cases_from_tree(entries):
    """Case names: mt-tests/<case>/INSTRUCTION.txt blobs in a git tree listing."""
    cases = set()
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        parts = (entry.get("path") or "").split("/")
        if len(parts) == 3 and parts[0] == CASES_DIR and parts[2] == "INSTRUCTION.txt" \
                and entry.get("type") == "blob" and CASE_RE.match(parts[1]):
            cases.add(parts[1])
    return sorted(cases)


# Header keys of INSTRUCTION.txt (MonkeyTester's test runner,
# _parse_instruction_header_keys). The header ends at the first line that is
# not blank, not a # comment and not `<known key>: value`.
INSTRUCTION_HEADER_KEYS = ("mode", "clear_data", "reinstall_app", "device")
DEVICE_FETCH_WORKERS = 8
_DEVICE_CACHE_MAX = 4096
_device_cache = {}          # blob sha -> [DEVICE values]; blobs are content-addressed
_device_cache_lock = threading.Lock()


def device_lines(content):
    """The raw values after `DEVICE:` in an INSTRUCTION.txt header, in file
    order, whitespace-trimmed. Not interpreted: the viewer parses them.

    Mirrors the runner's header parser: the key is case-insensitive and the
    header stops at the first line that isn't blank, a # comment or a known
    `KEY: value` line."""
    values = []
    for line in content.strip().split("\n"):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, sep, value = stripped.partition(":")
        key = key.strip().lower()
        if not sep or key not in INSTRUCTION_HEADER_KEYS:
            break
        if key == "device":
            values.append(value.strip())
    return values


def decode_text(raw):
    """File bytes -> text the way the runner reads them (UTF-8; bad bytes replaced)."""
    return raw.decode("utf-8", "replace")


def instruction_blobs(entries):
    """{case: blob sha} for mt-tests/<case>/INSTRUCTION.txt in a git tree listing."""
    blobs = {}
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        parts = (entry.get("path") or "").split("/")
        if len(parts) == 3 and parts[0] == CASES_DIR and parts[2] == "INSTRUCTION.txt" \
                and entry.get("type") == "blob" and CASE_RE.match(parts[1]) and entry.get("sha"):
            blobs[parts[1]] = entry["sha"]
    return blobs


def _cached_devices(sha):
    with _device_cache_lock:
        return _device_cache.get(sha)


def _cache_devices(sha, values):
    with _device_cache_lock:
        if len(_device_cache) >= _DEVICE_CACHE_MAX:
            _device_cache.clear()
        _device_cache[sha] = values


def case_devices(blobs, fetch_blob):
    """{case: [DEVICE values]} for {case: blob sha}, or None when any
    INSTRUCTION.txt couldn't be read (the response then leaves `devices` out,
    which the contract reads as "unknown").

    fetch_blob(sha) -> file bytes, or None on failure. Blobs not cached yet
    are fetched in parallel; results are cached by blob sha (a sha always
    names the same content, so a cached answer can't go stale)."""
    out, missing = {}, {}
    for case, sha in blobs.items():
        cached = _cached_devices(sha)
        if cached is not None:
            out[case] = list(cached)
        else:
            missing.setdefault(sha, []).append(case)

    def read(sha):
        try:
            raw = fetch_blob(sha)
        except SourceError:
            return sha, None
        return sha, None if raw is None else device_lines(decode_text(raw))

    if missing:
        workers = min(DEVICE_FETCH_WORKERS, len(missing))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for sha, values in pool.map(read, list(missing)):
                if values is None:
                    return None
                _cache_devices(sha, values)
                for case in missing[sha]:
                    out[case] = list(values)
    return dict(sorted(out.items()))


def decode_base64_content(payload):
    """File bytes from a contents/blobs API answer ({"content", "encoding":
    "base64"}), or None when it carries no base64 content."""
    if not isinstance(payload, dict) or payload.get("encoding") != "base64" \
            or not isinstance(payload.get("content"), str):
        return None
    try:
        return base64.b64decode(payload["content"])
    except (ValueError, binascii.Error):
        return None


def recipes_from_tree(entries):
    """{platform: bool}: which build scripts a git tree listing holds."""
    blobs = {e.get("path") for e in entries or [] if isinstance(e, dict) and e.get("type") == "blob"}
    return {p: RECIPES[p] in blobs for p in PLATFORMS}


def require_http(url):
    """`url` when it is http(s)://, else SourceError: urlopen must never open
    file:// or a custom scheme, even from a hand-edited config.json."""
    if not isinstance(url, str) or not url.lower().startswith(("http://", "https://")):
        raise SourceError("only http:// and https:// URLs are allowed", "bad_request", 400)
    return url


def _origin(url):
    parts = urllib.parse.urlsplit(url)
    scheme = parts.scheme.lower()
    try:
        port = parts.port
    except ValueError:
        port = None
    return scheme, (parts.hostname or "").lower(), port or {"http": 80, "https": 443}.get(scheme)


def same_origin(old, new):
    """True when `new` is on the same host as `old`: same scheme and port, or
    the same host upgraded from http to https."""
    o_scheme, o_host, o_port = _origin(old)
    n_scheme, n_host, n_port = _origin(new)
    if not o_host or o_host != n_host:
        return False
    return (o_scheme, o_port) == (n_scheme, n_port) or (o_scheme, n_scheme) == ("http", "https")


class _ForgeRedirect(urllib.request.HTTPRedirectHandler):
    """Redirects for code host API calls (the default handler forwards every
    header, Authorization included, to whatever host a 30x names, and replays
    a redirected POST as a GET):

    - only GET/HEAD follow a redirect; any other method gets the 30x answer
      itself, so a write is never silently turned into a read,
    - only to http(s)://,
    - the Authorization header is dropped when the redirect leaves the host
      the request was made to, so the token never reaches another server."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if req.get_method() not in ("GET", "HEAD"):
            return None
        if urllib.parse.urlsplit(newurl).scheme.lower() not in ("http", "https"):
            return None
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and not same_origin(req.full_url, new.full_url):
            new.remove_header("Authorization")
        return new


_FORGE_OPENER = urllib.request.build_opener(_ForgeRedirect)


def forge_urlopen(req, timeout):
    """urlopen for code host API calls: redirects as in _ForgeRedirect."""
    return _FORGE_OPENER.open(req, timeout=timeout)


def override_url(template, repo):
    """Tests only: CLONE_URL_OVERRIDE formatted for owner/name."""
    owner, name = repo.split("/", 1)
    return template.format(owner=owner, name=name, repo=repo)


# ─── POST /repos/<o>/<r>/tests (capability write_tests) ───

def record_branch(case, file, now=None):
    """The branch a recorded test is pushed to:
    mt-record/<case>-<file stem>-<yyyymmddHHMMSS> (UTC). Runs of dots in the
    stem are collapsed to one so the name is always a valid git ref."""
    stem = file[:-len(".txt")] if file.endswith(".txt") else file
    stem = re.sub(r"\.{2,}", ".", stem)
    stamp = time.strftime("%Y%m%d%H%M%S", time.gmtime(now))
    return f"mt-record/{case}-{stem}-{stamp}"


def test_files(req):
    """{repo path: text} a write_tests request commits: the test file, plus
    INSTRUCTION.txt for a new case."""
    folder = f"{CASES_DIR}/{req['case']}"
    files = {f"{folder}/{req['file']}": req["content"]}
    if req["new_case"]:
        files[f"{folder}/INSTRUCTION.txt"] = req["instruction"]
    return files


def check_test_paths(req, state):
    """The write_tests preconditions on `base`, shared by every source.

    state(path) -> "file", "dir" or None (missing); raises SourceError when the
    code host can't answer."""
    folder = f"{CASES_DIR}/{req['case']}"
    if req["new_case"]:
        if state(folder) is not None:
            raise SourceError(f"case {req['case']} already exists on {req['base']}", "case_exists", 409)
    elif state(f"{folder}/INSTRUCTION.txt") != "file":
        raise SourceError(f"no case {req['case']} on {req['base']} ({folder}/INSTRUCTION.txt missing)",
                          "unknown_case", 404)
    if not req["new_case"] and state(f"{folder}/{req['file']}") is not None:
        raise SourceError(f"{folder}/{req['file']} already exists on {req['base']}", "file_exists", 409)


def forbidden(label, what, status, message):
    """SourceError for a write the code host refused for lack of permission."""
    return SourceError(f"{what}: the {label} token can't write to this repo ({message})",
                       "forbidden", 403, status)


def get(kind):
    """The source module for a forge_kind, or None."""
    if kind == "gitea":
        from sources import gitea
        return gitea
    if kind == "github":
        from sources import github
        return github
    return None


KINDS = ("gitea", "github")
