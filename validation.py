"""Request validation for build_plugin.py: allowlist checks for every value
that reaches git, the code host or submit.py (repo, branch, case, request id),
and the POST /repos/<o>/<r>/tests body (capability write_tests). Every check
raises PluginError (400, or 413 for an oversize field).

Standard library only.
"""
from __future__ import annotations

import re

import sources
from plugin_core import PluginError

# owner/repo; neither part may be only dots.
REPO_PART_RE = re.compile(r"^(?!\.+$)[A-Za-z0-9_.-]{1,100}$")
# Git refs: no spaces, control chars, "..", "//", leading "/", trailing "/" or ".".
BRANCH_RE = re.compile(r"^(?!.*\.\.)(?!/)(?!-)(?!.*//)(?!.*@\{)[^\s~^:?*\[\\\x00-\x1f\x7f]{1,250}(?<![/.])$")
CASE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")
# POST /repos/<o>/<r>/tests (capability write_tests)
TEST_CASE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
TEST_FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}\.txt$")
MAX_TEST_CONTENT = 256 * 1024     # bytes of UTF-8


def check_repo_name(owner, repo):
    if not (REPO_PART_RE.match(owner) and REPO_PART_RE.match(repo)):
        raise PluginError(f"{owner}/{repo!s} is not owner/repo")
    return f"{owner}/{repo}"


def check_branch(branch, what="branch"):
    if not isinstance(branch, str) or not BRANCH_RE.match(branch):
        raise PluginError(f"invalid {what} name")
    return branch


def _utf8_text(value, field, required=True, limit=None):
    """A request string checked to be UTF-8-encodable, non-empty when required
    and at most `limit` bytes."""
    if value is None and not required:
        return ""
    if not isinstance(value, str):
        raise PluginError(f"{field} must be a string")
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError:
        raise PluginError(f"{field} is not valid UTF-8") from None
    if required and not value.strip():
        raise PluginError(f"{field} must not be empty")
    if limit is not None and size > limit:
        raise PluginError(f"{field} is too large (max {limit} bytes)", "too_large")
    return value


def check_write_tests(data, now=None):
    """The checked POST /repos/<o>/<r>/tests request, plus the branch to push
    (`branch`). Never trusts the viewer: names, sizes and types are all checked
    here before the code host is contacted."""
    if not isinstance(data, dict):
        raise PluginError("expected a JSON object")
    base = check_branch(data.get("base"), "base branch")
    case = data.get("case")
    if not isinstance(case, str) or not TEST_CASE_RE.match(case):
        raise PluginError("case must match ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
    file = data.get("file")
    if not isinstance(file, str) or not TEST_FILE_RE.match(file):
        raise PluginError("file must match ^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}\\.txt$")
    if file.lower() == "instruction.txt":
        raise PluginError("file must not be INSTRUCTION.txt")
    new_case = data.get("new_case", False)
    if not isinstance(new_case, bool):
        raise PluginError("new_case must be true or false")
    content = _utf8_text(data.get("content"), "content", limit=MAX_TEST_CONTENT)
    instruction = ""
    if new_case:
        instruction = _utf8_text(data.get("instruction"), "instruction", limit=MAX_TEST_CONTENT)
    title = _utf8_text(data.get("title"), "title", required=False, limit=1024).strip()
    title = " ".join(title.split()) or f"Add recorded test {case}/{file}"
    body = _utf8_text(data.get("body"), "body", required=False, limit=65536)
    return {"base": base, "case": case, "new_case": new_case, "file": file, "content": content,
            "instruction": instruction, "title": title, "body": body,
            "branch": sources.record_branch(case, file, now)}
