"""Build runner for build-local: one build at a time, FIFO queue.

Per build (BUILD_PLUGIN_API.md, POST /builds):
  1. fetch the branch into <state>/checkouts/<forge_kind>/<owner>/<repo>
     (shallow, credentials per command through GIT_CONFIG_* env: never in
     .git/config, the remote URL, argv or the log),
  2. run each chosen platform's recipe (`bash .monkeytester/build-<p>.sh`) in its
     own process group with MT_PLATFORM / MT_OUTPUT / MT_BRANCH / MT_CASES /
     MT_REQUEST_ID, under a per-platform timeout,
  3. upload through the viewer's submit.py (`--no-wait`): built apps, and the
     error + log of the platforms that failed.

Builds are kept in <state>/builds.json; a build that was queued or running when
the plugin stopped is marked failed ("interrupted") at the next start. Each
build's files live in <state>/out/<build_ref>/ (build.log, <platform>-build.log,
the app files, submit.py); only the newest KEEP_OUT builds keep them.

This file: the queue, the worker thread, builds.json and the build sequence.
The steps live in build_steps.py (fetch, upload), process_group.py (running
a step in its own process group) and build_env.py (child environments,
timeouts); state_files.py has the JSON and path helpers. Every name those
modules used to define here is re-exported.

Standard library only.
"""
from __future__ import annotations

import collections
import json
import re
import secrets
import shutil
import threading
import time
from pathlib import Path

from build_env import (DEFAULT_TIMEOUT, ERROR_LINE_RE, ERROR_STRIP_RE, GIT_PROTOCOLS,  # noqa: F401 - re-exported
                       MAX_ERROR_CHARS, MAX_ERROR_LINES, PRIVATE_ENV, _seconds, build_error_message, child_env,
                       git_env, git_protocols, platform_timeout)
from build_steps import FETCH_TIMEOUT, SUBMIT_WAIT, UPLOAD_TIMEOUT, BuildStepsMixin  # noqa: F401 - re-exported
from process_group import Cancelled, ProcessGroupMixin, Stopping  # noqa: F401 - re-exported
from sources import PLATFORMS, RECIPES
from state_files import contained, read_json, write_private_json  # noqa: F401 - re-exported

MAX_BUILDS = 500          # records kept in builds.json
KEEP_OUT = 50             # builds whose out dir (logs, apps) is kept
KILL_GRACE = 10.0         # SIGTERM -> SIGKILL
APP_NAMES = {"android": "app.apk", "ios": "app.ipa"}
JOB_NAMES = {"android": "Android", "ios": "iOS", "upload": "Upload"}
BUILD_REF_RE = re.compile(r"^br_[0-9a-f]{16}$")


class Runner(BuildStepsMixin, ProcessGroupMixin):
    def __init__(self, directory, load_config, platforms, log=None):
        self.dir = Path(directory)
        self.path = self.dir / "builds.json"
        self.load_config = load_config
        self.platforms = list(platforms)
        self.log = log or (lambda msg: None)
        self.kill_grace = KILL_GRACE
        self.keep_out = KEEP_OUT
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.builds = read_json(self.path, {})
        self.queue = collections.deque()
        self.running = None
        self.proc = None
        self.cancel_event = threading.Event()
        self.stopping = False
        self.thread = None
        self._mark_interrupted()

    # ─── store ───

    def _save(self):
        if len(self.builds) > MAX_BUILDS:
            keep = sorted(self.builds, key=lambda r: self.builds[r].get("created") or 0, reverse=True)[:MAX_BUILDS]
            self.builds = {r: self.builds[r] for r in keep}
        write_private_json(self.path, self.builds)

    def out_dir(self, ref):
        if not BUILD_REF_RE.match(ref or ""):
            raise ValueError("not a build_ref")
        return contained(self.dir / "out", ref)

    def log_path(self, ref):
        return self.out_dir(ref) / "build.log"

    def _mark_interrupted(self):
        changed = False
        for ref, rec in self.builds.items():
            if not isinstance(rec, dict) or rec.get("state") == "completed":
                continue
            rec.update(state="completed", conclusion="failure", finished=time.time(),
                       error="interrupted: build-local stopped before this build finished")
            for job in (rec.get("jobs") or {}).values():
                if job.get("status") != "completed":
                    job.update(status="completed", conclusion="failure")
            self._append_log(ref, "==> interrupted: build-local stopped before this build finished\n")
            changed = True
        if changed:
            self._save()

    # ─── public API ───

    def start(self):
        self.thread = threading.Thread(target=self._worker, name="build-local-runner", daemon=True)
        self.thread.start()

    def stop(self, timeout=15):
        """Stop the worker; a running build's process group is killed and the
        build stays unfinished (the next start marks it interrupted)."""
        with self.lock:
            self.stopping = True
            self.cond.notify_all()
            proc = self.proc
        self.cancel_event.set()
        if proc is not None:
            self._kill_group(proc)
        if self.thread:
            self.thread.join(timeout)

    def submit(self, repo, branch, platforms, cases, request_id, forge_kind):
        with self.lock:
            ref = "br_" + secrets.token_hex(8)
            while ref in self.builds:
                ref = "br_" + secrets.token_hex(8)
            jobs = {p: {"status": "queued", "conclusion": None} for p in platforms}
            jobs["upload"] = {"status": "queued", "conclusion": None}
            self.builds[ref] = {
                "repo": repo, "branch": branch, "platforms": list(platforms), "cases": list(cases),
                "request_id": request_id, "forge_kind": forge_kind, "created": time.time(),
                "state": "queued", "conclusion": None, "error": None, "jobs": jobs,
            }
            self.queue.append(ref)
            self._save()
            self.cond.notify_all()
        return ref

    def get(self, ref):
        if not BUILD_REF_RE.match(ref or ""):
            return None
        with self.lock:
            rec = self.builds.get(ref)
            return json.loads(json.dumps(rec)) if isinstance(rec, dict) else None

    def body(self, ref):
        """Contract GET /builds/<ref> body, or None."""
        rec = self.get(ref)
        if rec is None:
            return None
        jobs = rec.get("jobs") or {}
        order = [p for p in PLATFORMS if p in jobs] + ["upload"]
        return {
            "state": rec.get("state") or "pending",
            "conclusion": rec.get("conclusion") if rec.get("state") == "completed" else None,
            "url": "",
            "jobs": [{"name": JOB_NAMES[k], "status": jobs.get(k, {}).get("status") or "queued",
                      "conclusion": jobs.get(k, {}).get("conclusion"), "url": ""} for k in order],
            "error": rec.get("error"),
        }

    def queue_info(self):
        with self.lock:
            return {"running": self.running, "waiting": len(self.queue)}

    def cancel(self, ref):
        """Cancel a queued or running build. Returns its body, or None."""
        proc = None
        with self.lock:
            rec = self.builds.get(ref) if BUILD_REF_RE.match(ref or "") else None
            if rec is None:
                return None
            if ref in self.queue:
                self.queue.remove(ref)
                self._finish_cancelled(rec)
                self._append_log(ref, "==> cancelled while queued\n")
                self._save()
                return self.body(ref)
            running = self.running == ref
            if running:
                self.cancel_event.set()
                proc = self.proc
        if running:
            if proc is not None:
                threading.Thread(target=self._kill_group, args=(proc,), daemon=True).start()
            deadline = time.monotonic() + self.kill_grace + 10
            while time.monotonic() < deadline:
                with self.lock:
                    if self.builds.get(ref, {}).get("state") == "completed":
                        break
                time.sleep(0.05)
        return self.body(ref)

    def read_log(self, ref, offset=0, limit=1024 * 1024):
        """(bytes from offset, total size, complete) or None for an unknown build."""
        rec = self.get(ref)
        if rec is None:
            return None
        path = self.log_path(ref)
        try:
            size = path.stat().st_size
            with open(path, "rb") as f:
                f.seek(min(offset, size))
                data = f.read(limit)
        except OSError:
            size, data = 0, b""
        return data, size, rec.get("state") == "completed"

    # ─── worker ───

    def _worker(self):
        while True:
            with self.lock:
                while not self.queue and not self.stopping:
                    self.cond.wait()
                if self.stopping:
                    return
                ref = self.queue.popleft()
                self.running = ref
                self.cancel_event.clear()
            try:
                self._execute(ref)
            except Stopping:
                return
            except Exception as e:  # noqa: BLE001 - a bug must not kill the worker
                self.log(f"build {ref}: internal error {type(e).__name__}: {e}")
                with self.lock:
                    rec = self.builds.get(ref)
                    if rec and rec.get("state") != "completed":
                        self._finish(rec, "failure", f"internal error: {type(e).__name__}")
                        self._save()
            finally:
                with self.lock:
                    self.running = None
                    self.proc = None
            try:
                self._prune_out()
            except OSError:
                pass

    def _update(self, ref, **fields):
        with self.lock:
            rec = self.builds[ref]
            rec.update(fields)
            self._save()
            return rec

    def _job(self, ref, key, status, conclusion=None):
        with self.lock:
            self.builds[ref]["jobs"][key] = {"status": status, "conclusion": conclusion}
            self._save()

    def _finish(self, rec, conclusion, error=None, job_conclusion="failure"):
        for job in rec["jobs"].values():
            if job.get("status") != "completed":
                job.update(status="completed", conclusion=job_conclusion)
        rec.update(state="completed", conclusion=conclusion, error=error, finished=time.time())

    def _finish_cancelled(self, rec):
        self._finish(rec, "cancelled", "cancelled", job_conclusion="cancelled")

    def _append_log(self, ref, text):
        try:
            path = self.log_path(ref)
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "ab") as f:
                f.write(text.encode())
        except (OSError, ValueError):
            pass

    def _execute(self, ref):
        rec = self.get(ref)
        out = self.out_dir(ref)
        out.mkdir(parents=True, exist_ok=True)
        self._update(ref, state="in_progress", started=time.time())
        with open(self.log_path(ref), "ab") as logf:
            def note(text):
                logf.write(f"==> [{time.strftime('%Y-%m-%d %H:%M:%S')}] {text}\n".encode())
                logf.flush()
            try:
                self._build(ref, rec, out, logf, note)
            except Cancelled:
                note("cancelled")
                with self.lock:
                    self._finish_cancelled(self.builds[ref])
                    self._save()

    def _build(self, ref, rec, out, logf, note):
        repo, branch = rec["repo"], rec["branch"]
        platforms = rec["platforms"]
        # 1. fetch
        note(f"fetch {repo} {branch}")
        self._check()
        checkout, error = self._fetch(rec, logf, note)
        if error:
            note(f"fetch failed: {error}")
            with self.lock:
                self._finish(self.builds[ref], "failure", f"fetch failed: {error}")
                self._save()
            return
        # 2. platforms
        built, failed = {}, {}
        for p in PLATFORMS:
            if p not in platforms:
                continue
            self._check()
            self._job(ref, p, "in_progress")
            app = out / APP_NAMES[p]
            plog = out / f"{p}-build.log"
            note(f"{JOB_NAMES[p]}: bash {RECIPES[p]} (MT_OUTPUT={app})")
            timeout = platform_timeout(p)
            env = child_env({"MT_PLATFORM": p, "MT_OUTPUT": str(app), "MT_BRANCH": branch,
                             "MT_CASES": ",".join(rec.get("cases") or []),
                             "MT_REQUEST_ID": rec["request_id"]})
            with open(plog, "ab") as pf:
                rc, outcome = self._run(["bash", RECIPES[p]], checkout, env, [logf, pf], timeout)
            if outcome == "timeout":
                msg = f"timed out after {_seconds(timeout)} s"
            elif rc == 0 and app.is_file() and app.stat().st_size > 0:
                msg = ""
            else:
                msg = build_error_message(plog)
                if not msg:
                    msg = (f"build script exited with status {rc}" if rc != 0
                           else "build script exited with status 0 but wrote no app at MT_OUTPUT")
            if msg:
                failed[p] = (msg, plog)
                note(f"{JOB_NAMES[p]}: failed: {msg}")
                self._job(ref, p, "completed", "failure")
            else:
                built[p] = app
                note(f"{JOB_NAMES[p]}: built {app.name} ({app.stat().st_size} bytes)")
                self._job(ref, p, "completed", "success")
        # 3. upload
        self._check()
        self._job(ref, "upload", "in_progress")
        ok, error = self._upload(rec, checkout, out, built, failed, logf, note)
        self._job(ref, "upload", "completed", "success" if ok else "failure")
        with self.lock:
            target = self.builds[ref]
            if not built:
                errors = "; ".join(f"{JOB_NAMES[p]}: {m}" for p, (m, _) in failed.items())
                self._finish(target, "failure", f"every platform failed to build ({errors})")
            elif not ok:
                self._finish(target, "failure", f"upload failed: {error}")
            else:
                self._finish(target, "success", None)
            self._save()
            note(f"done: {target['conclusion']}")

    def _prune_out(self):
        root = self.dir / "out"
        if not root.is_dir():
            return
        with self.lock:
            active = set(self.queue) | ({self.running} if self.running else set())
            created = {r: (self.builds.get(r) or {}).get("created") for r in self.builds}
        dirs = [d for d in root.iterdir() if d.is_dir() and d.name not in active]

        def key(d):
            return created.get(d.name) or d.stat().st_mtime
        dirs.sort(key=key, reverse=True)
        for d in dirs[self.keep_out:]:
            shutil.rmtree(d, ignore_errors=True)
