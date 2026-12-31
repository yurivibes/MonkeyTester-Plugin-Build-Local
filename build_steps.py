"""The fetch and upload steps of a build (runner.py):

  _fetch   the branch into <state>/checkouts/<forge_kind>/<owner>/<repo>
           (shallow; credentials per command through GIT_CONFIG_* env, never
           in .git/config, the remote URL, argv or the log),
  _upload  through the viewer's submit.py (`--no-wait`): built apps, and the
           error + log of the platforms that failed.

BuildStepsMixin needs, on the class it is mixed into: dir (state dir),
load_config(), and _check() / _run() (ProcessGroupMixin).

Standard library only.
"""
from __future__ import annotations

import sys
import urllib.error
import urllib.parse
import urllib.request

import sources
from build_env import child_env, git_env, git_protocols
from state_files import contained

FETCH_TIMEOUT = 1800
UPLOAD_TIMEOUT = 1800
SUBMIT_WAIT = 3600        # submit.py --timeout (unused with --no-wait, kept for older viewers)


class BuildStepsMixin:
    def _fetch(self, rec, logf, note):
        """(checkout path, None) or (None, error message)."""
        cfg = self.load_config()
        kind = rec.get("forge_kind") or cfg.get("forge_kind")
        source = sources.get(kind)
        if source is None or not cfg.get("token"):
            return None, "build-local is not configured (no code host token)"
        if kind != cfg.get("forge_kind"):
            return None, f"the code host changed from {kind} to {cfg.get('forge_kind')}"
        owner, name = rec["repo"].split("/", 1)
        branch = rec["branch"]
        if not isinstance(branch, str) or not branch or branch.startswith("-") or ".." in branch:
            return None, "invalid branch name"
        try:
            checkout = contained(self.dir / "checkouts", kind, owner, name)
        except ValueError:
            return None, "invalid repo name"
        url = source.clone_url(cfg, rec["repo"])
        protocols = git_protocols(source)
        if urllib.parse.urlsplit(url).scheme not in protocols:
            return None, "the clone URL uses a transport build-local does not allow"
        env = git_env(source.git_auth_config(cfg, rec["repo"]), protocols)
        steps = []
        if not (checkout / ".git").is_dir():
            checkout.mkdir(parents=True, exist_ok=True)
            steps += [["git", "init", "-q"], ["git", "remote", "add", "--", "origin", url]]
        else:
            steps.append(["git", "remote", "set-url", "--", "origin", url])
        # `--` ends the options: a request value can never become a git option.
        steps += [["git", "fetch", "--depth", "1", "--", "origin", f"refs/heads/{branch}"],
                  ["git", "checkout", "--force", "FETCH_HEAD", "--"],
                  ["git", "clean", "-ffdx"]]
        for argv in steps:
            self._check()
            rc, outcome = self._git(argv, checkout, env, logf)
            if outcome == "exited" and rc != 0 and argv[1:3] == ["remote", "set-url"]:
                # A checkout whose first fetch stopped between `git init` and
                # `git remote add` has no origin; set-url can't fix that, add it.
                rc, outcome = self._git(["git", "remote", "add", "--", "origin", url], checkout, env, logf)
            if outcome == "timeout":
                return None, f"`git {argv[1]}` timed out after {FETCH_TIMEOUT} s"
            if rc != 0:
                return None, f"`git {argv[1]}` exited with status {rc} (see the log)"
        if (checkout / ".gitmodules").is_file():
            argv = ["git", "submodule", "update", "--init", "--recursive", "--depth", "1"]
            rc, outcome = self._git(argv, checkout, env, logf)
            if rc != 0 or outcome != "exited":
                return None, f"`git submodule update` failed (status {rc})"
        return checkout, None

    def _git(self, argv, cwd, env, logf):
        logf.write(f"$ {' '.join(argv)}\n".encode())
        logf.flush()
        return self._run(argv, cwd, env, [logf], FETCH_TIMEOUT)

    def _upload(self, rec, checkout, out, built, failed, logf, note):
        """(ok, error): download the viewer's submit.py and run it with --no-wait."""
        cfg = self.load_config()
        viewer = (cfg.get("viewer_url") or "").rstrip("/")
        if not viewer:
            return False, "no viewer_url configured"
        submit = out / "submit.py"
        note(f"Upload: GET {viewer}/ci/submit.py")
        try:
            sources.require_http(viewer)
            with urllib.request.urlopen(f"{viewer}/ci/submit.py", timeout=30) as resp:  # nosec B310 - http(s) checked
                submit.write_bytes(resp.read())
        except sources.SourceError as e:
            note(f"Upload: viewer_url: {e}")
            return False, f"viewer_url: {e}"
        except (urllib.error.URLError, OSError) as e:
            msg = f"could not download submit.py from the viewer: {getattr(e, 'reason', e)}"
            note(f"Upload: {msg}")
            return False, msg
        argv = [sys.executable, str(submit), "--url", viewer, "--no-wait"]
        for p, app in built.items():
            argv += [f"--{p}-app", str(app)]
        # Request- and log-derived values ride as --flag=value, so a value
        # starting with "-" (an error line) can't be taken for another option.
        for p, (msg, plog) in failed.items():
            argv += [f"--{p}-build-error={msg}", f"--{p}-build-log", str(plog)]
        argv += ["--tests-dir", "mt-tests", f"--branch={rec['branch']}", f"--repo={rec['repo']}",
                 f"--cases={','.join(rec.get('cases') or [])}", f"--build-request={rec['request_id']}",
                 "--timeout", str(SUBMIT_WAIT)]
        note("Upload: python3 submit.py " + " ".join(argv[3:]))
        rc, outcome = self._run(argv, checkout, child_env(), [logf], UPLOAD_TIMEOUT)
        if outcome == "timeout":
            return False, f"submit.py timed out after {UPLOAD_TIMEOUT} s"
        if rc != 0:
            note(f"Upload: submit.py exited with status {rc}")
            return False, f"the viewer refused the upload (submit.py exited with status {rc})"
        return True, None
