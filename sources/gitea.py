"""Gitea build-local source: token check, repo + default branch, branch exists,
branches with paging, cases and build scripts from the git tree. No Actions.
All read-only except write_tests (POST /repos/<o>/<r>/tests), which pushes one
commit on a new branch (POST .../contents, Gitea 1.20+) and opens a pull
request.

Gitea API: <url>/api/v1, header `Authorization: token <token>`.
git fetch: `<url>/<owner>/<repo>.git` with the same header, scoped to the
Gitea URL (http.<url>/.extraHeader) and passed per command.
Standard library only.
"""
from __future__ import annotations

import base64
import json
import urllib.error
import urllib.parse
import urllib.request

from sources import (PLATFORMS, RECIPES, SourceError, case_devices, cases_from_tree, check_test_paths,
                     decode_base64_content, forbidden, forge_urlopen, instruction_blobs, override_url,
                     recipes_from_tree, require_http, test_files)

KIND = "gitea"
LABEL = "Gitea"
DEFAULT_URL = ""  # the user enters the Gitea URL

BRANCH_PAGE = 50     # Gitea's default MAX_RESPONSE_ITEMS
BRANCH_MAX_PAGES = 100
TREE_PAGE = 1000     # Gitea caps per_page at [api] DEFAULT_GIT_TREES_PER_PAGE (1000)
TREE_MAX_PAGES = 50

# Tests only: a file:// URL template ({owner}, {name}, {repo}) used instead of
# the Gitea clone URL, so fixture repos can be fetched without a git server.
CLONE_URL_OVERRIDE = None


# ─── HTTP ───

def api(url, token, method, path, params=None, timeout=20, body=None):
    """Call the Gitea API. Returns (status, parsed JSON or None).

    body: sent as JSON when not None.

    Raises SourceError(forge_unreachable) when Gitea can't be reached. Never
    puts the token in a message.
    """
    full = f"{url}/api/v1{path}"
    if params:
        full += "?" + urllib.parse.urlencode(params)
    headers = {"Accept": "application/json", "Authorization": f"token {token}"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(require_http(full), data=data, headers=headers, method=method)
    try:
        with forge_urlopen(req, timeout) as resp:  # nosec B310 - require_http: http(s) only
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as e:
        with e:
            status, raw = e.code, e.read()
    except (urllib.error.URLError, OSError) as e:
        raise SourceError(f"Gitea unreachable at {url}: {getattr(e, 'reason', e)}",
                          "forge_unreachable", 502) from None
    try:
        payload = json.loads(raw.decode() or "null")
    except (ValueError, UnicodeDecodeError):
        payload = None
    return status, payload


def _message(status, payload):
    if isinstance(payload, dict) and payload.get("message"):
        return f"HTTP {status}: {payload['message']}"
    return f"HTTP {status}"


def refused(what, status, payload):
    """SourceError for a Gitea error answer: 4xx -> 400, 5xx -> 502."""
    return SourceError(f"{what}: {_message(status, payload)}", "forge_refused",
                       400 if status and 400 <= status < 500 else 502, status)


def _get(cfg, path, params=None):
    return api(cfg["forge_url"], cfg["token"], "GET", path, params=params)


def _repo_path(repo):
    owner, name = repo.split("/", 1)
    return f"/repos/{urllib.parse.quote(owner, safe='')}/{urllib.parse.quote(name, safe='')}"


def _ref(ref):
    return urllib.parse.quote(ref, safe="")


# ─── Config ───

def normalize_url(url):
    url = (url or "").strip().rstrip("/")
    if url.endswith("/api/v1"):
        url = url[: -len("/api/v1")]
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise SourceError("Gitea URL must look like http://host:3000", "bad_request", 400)
    return url


def check_token(forge_url, token):
    """The token's user login. Raises SourceError when Gitea refuses it."""
    status, payload = api(forge_url, token, "GET", "/user")
    if status in (401, 403):
        raise SourceError(f"Gitea rejected the token ({_message(status, payload)})", "forge_refused", 400, status)
    if status != 200 or not isinstance(payload, dict):
        raise refused("Checking the token failed", status, payload)
    return payload.get("login") or payload.get("username") or ""


# ─── git fetch ───

def clone_url(cfg, repo):
    if CLONE_URL_OVERRIDE:
        return override_url(CLONE_URL_OVERRIDE, repo)
    return f"{cfg['forge_url']}/{repo}.git"


def git_auth_config(cfg, repo):
    """The fetch credentials as per-command git config, scoped to the Gitea URL."""
    return [(f"http.{cfg['forge_url']}/.extraHeader", f"Authorization: token {cfg['token']}")]


# ─── Repos, branches, cases ───

def has_file(cfg, repo, path, ref=""):
    """True/False: does ref (default branch when empty) have the file? None
    when Gitea couldn't answer."""
    params = {"ref": ref} if ref else None
    try:
        status, payload = _get(cfg, f"{_repo_path(repo)}/contents/{path}", params)
    except SourceError:
        return None
    if status == 200:
        return not isinstance(payload, list)  # a list is a directory
    if status == 404:
        return False
    return None


def check_repo(cfg, repo, branch=""):
    """Contract GET /repos/<o>/<r>: {repo, ok, reason, default_branch, branch,
    recipes}. A missing build script does not make ok false."""
    out = {"repo": repo, "ok": False, "reason": "", "default_branch": "", "branch": branch,
           "recipes": {p: None for p in PLATFORMS}}
    try:
        status, payload = _get(cfg, _repo_path(repo))
    except SourceError as e:
        return {**out, "reason": str(e)}
    if status == 404:
        return {**out, "reason": "not found, or the token's user can't see it"}
    if status != 200 or not isinstance(payload, dict):
        return {**out, "reason": _message(status, payload)}
    out["default_branch"] = payload.get("default_branch") or ""
    if branch and branch != out["default_branch"]:
        try:
            b_status, b_payload = _get(cfg, f"{_repo_path(repo)}/branches/{_ref(branch)}")
        except SourceError as e:
            return {**out, "reason": str(e)}
        if b_status == 404:
            return {**out, "reason": f"branch {branch} not found"}
        if b_status != 200:
            return {**out, "reason": _message(b_status, b_payload)}
    out["branch"] = branch or out["default_branch"]
    out["recipes"] = {p: has_file(cfg, repo, RECIPES[p], out["branch"]) for p in PLATFORMS}
    return {**out, "ok": True}


def _default_branch(cfg, repo):
    status, info = _get(cfg, _repo_path(repo))
    if status == 404:
        raise SourceError(f"{repo} not found, or the token's user can't see it", "not_found", 404, 404)
    if status != 200 or not isinstance(info, dict):
        raise refused(f"Reading {repo} failed", status, info)
    return info.get("default_branch") or ""


def list_branches(cfg, repo):
    """{repo, default, branches}: every branch (paged), default first."""
    default = _default_branch(cfg, repo)
    names = []
    page_size = None
    for page in range(1, BRANCH_MAX_PAGES + 1):
        status, payload = _get(cfg, f"{_repo_path(repo)}/branches", {"page": page, "limit": BRANCH_PAGE})
        if status != 200 or not isinstance(payload, list):
            raise refused("Listing branches failed", status, payload)
        if not payload:
            break
        names += [b["name"] for b in payload if isinstance(b, dict) and b.get("name") and b["name"] not in names]
        # Gitea caps `limit` at its [api] MAX_RESPONSE_ITEMS, which may be
        # below BRANCH_PAGE: the first page's length is the real page size,
        # and only a page shorter than that is the last one.
        page_size = page_size or len(payload)
        if len(payload) < page_size:
            break
    names.sort(key=lambda n: (n != default, n.lower()))
    return {"repo": repo, "default": default, "branches": names}


def _read_blob(cfg, repo, sha):
    """A blob's bytes (GET /repos/{o}/{r}/git/blobs/{sha}), or None on failure."""
    status, payload = _get(cfg, f"{_repo_path(repo)}/git/blobs/{_ref(sha)}")
    if status != 200:
        return None
    return decode_base64_content(payload)


def list_cases(cfg, repo, ref, devices=True):
    """{repo, ref, cases, recipes[, devices]} for that branch. Unknown branch -> not_found.

    devices: {case: [raw DEVICE values]} from each case's INSTRUCTION.txt
    header, read in parallel as blobs named by the tree (cached by blob sha).
    Left out when devices=False or when a file couldn't be read."""
    entries = []
    for page in range(1, TREE_MAX_PAGES + 1):
        status, payload = _get(cfg, f"{_repo_path(repo)}/git/trees/{_ref(ref)}",
                               {"recursive": "true", "per_page": TREE_PAGE, "page": page})
        # Gitea answers an unknown ref with 400 "sha not found [<ref>]", an
        # unknown repo with 404.
        if status == 404 or (status == 400 and "not found" in _message(status, payload).lower()):
            raise SourceError(f"Branch {ref} not found in {repo}", "not_found", 404, status)
        if status != 200 or not isinstance(payload, dict):
            raise refused(f"Reading {ref} failed", status, payload)
        entries += payload.get("tree") or []
        if not payload.get("truncated"):
            break
    cases = cases_from_tree(entries)
    out = {"repo": repo, "ref": ref, "cases": cases, "recipes": recipes_from_tree(entries)}
    if devices:
        blobs = instruction_blobs(entries)
        found = case_devices({case: blobs[case] for case in cases if case in blobs},
                             lambda sha: _read_blob(cfg, repo, sha))
        if found is not None and set(found) == set(cases):
            out["devices"] = found
    return out


# ─── POST /repos/<o>/<r>/tests (capability write_tests) ───

def _path_state(cfg, repo, path, ref):
    """"file", "dir" or None (missing) for a path on ref (contents API)."""
    quoted = "/".join(_ref(p) for p in path.split("/"))
    status, payload = _get(cfg, f"{_repo_path(repo)}/contents/{quoted}", {"ref": ref})
    if status == 404:
        return None
    if status != 200:
        raise refused(f"Checking {path} failed", status, payload)
    if isinstance(payload, list):
        return "dir"
    return "file" if isinstance(payload, dict) and payload.get("type") == "file" else "dir"


def _write(cfg, what, path, body):
    """A write call: the answer on success; 401/403/404 -> forbidden (the repo
    is readable, so a refused write means the token lacks write rights)."""
    status, payload = api(cfg["forge_url"], cfg["token"], "POST", path, body=body)
    if status in (200, 201) and isinstance(payload, dict):
        return payload
    if status in (401, 403, 404):
        raise forbidden(LABEL, what, status, _message(status, payload))
    raise refused(what, status, payload)


def write_tests(cfg, repo, req):
    """Push the recorded test (and a new case's INSTRUCTION.txt) as ONE commit
    on a new branch from req["base"] and open a pull request into base.

    Unknown base -> unknown_branch; missing case -> unknown_case; existing
    case/file -> case_exists/file_exists; refused write -> forbidden."""
    base, branch = req["base"], req["branch"]
    status, payload = _get(cfg, f"{_repo_path(repo)}/branches/{_ref(base)}")
    if status == 404:
        raise SourceError(f"Branch {base} not found in {repo}", "unknown_branch", 404, 404)
    if status != 200:
        raise refused(f"Reading branch {base} failed", status, payload)
    check_test_paths(req, lambda path: _path_state(cfg, repo, path, base))
    files = [{"operation": "create", "path": path,
              "content": base64.b64encode(text.encode("utf-8")).decode()}
             for path, text in test_files(req).items()]
    _write(cfg, f"Creating branch {branch} failed", f"{_repo_path(repo)}/contents",
           {"branch": base, "new_branch": branch, "message": req["title"], "files": files})
    try:
        pr = _write(cfg, "Opening the pull request failed", f"{_repo_path(repo)}/pulls",
                    {"title": req["title"], "head": branch, "base": base, "body": req["body"]})
    except SourceError:
        # Best effort: don't leave a branch without a pull request behind.
        try:
            api(cfg["forge_url"], cfg["token"], "DELETE", f"{_repo_path(repo)}/branches/{_ref(branch)}")
        except SourceError:
            pass
        raise
    return {"ok": True, "branch": branch, "pr_url": pr.get("html_url") or "", "pr_number": pr.get("number")}
