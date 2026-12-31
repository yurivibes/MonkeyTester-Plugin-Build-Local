"""Process groups for the build runner (runner.py): each step (git, a build
script, submit.py) runs in its own session/process group, its output is
copied to the build's log files, and the whole group is ended on timeout,
cancel or plugin stop (SIGTERM, then SIGKILL after kill_grace seconds).

ProcessGroupMixin needs these attributes on the class it is mixed into:
lock (RLock), proc, stopping, cancel_event (threading.Event), kill_grace.

Standard library only.
"""
from __future__ import annotations

import os
import signal
import subprocess
import threading
import time

from build_env import _seconds


class Cancelled(Exception):
    pass


class Stopping(Exception):
    pass


class ProcessGroupMixin:
    def _check(self):
        if self.stopping:
            raise Stopping()
        if self.cancel_event.is_set():
            raise Cancelled()

    def _run(self, argv, cwd, env, sinks, timeout):
        """Run argv in its own process group, copying stdout+stderr to sinks.

        Returns (exit status or None, "exited" | "timeout"). Raises Cancelled /
        Stopping after killing the group when the build is cancelled or the
        plugin stops."""
        self._check()
        try:
            proc = subprocess.Popen(argv, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as e:
            for sink in sinks:
                sink.write(f"cannot start {argv[0]}: {e}\n".encode())
                sink.flush()
            return 127, "exited"
        with self.lock:
            self.proc = proc
        reader = threading.Thread(target=self._copy, args=(proc.stdout, sinks), daemon=True)
        reader.start()
        deadline = time.monotonic() + timeout
        outcome, rc = "exited", None
        try:
            while True:
                try:
                    rc = proc.wait(timeout=0.1)
                    break
                except subprocess.TimeoutExpired:
                    pass
                if self.stopping or self.cancel_event.is_set():
                    self._kill_group(proc)
                    outcome = "cancelled"
                    break
                if time.monotonic() > deadline:
                    self._kill_group(proc)
                    outcome = "timeout"
                    break
        finally:
            # Anything the script left running in its group ends with the step.
            self._signal_group(proc, signal.SIGKILL)
            reader.join(5)
            try:
                proc.stdout.close()
            except OSError:
                pass
            with self.lock:
                self.proc = None
        if outcome == "exited" and rc is not None and rc < 0 and (
                self.stopping or self.cancel_event.is_set()):
            # The kill from cancel()/stop() beat the wait loop: the process
            # died because we killed its group, not because the step ended.
            outcome = "cancelled"
        if outcome == "cancelled":
            self._check()
            raise Cancelled()
        if outcome == "timeout":
            for sink in sinks:
                sink.write(f"\n==> killed: timed out after {_seconds(timeout)} s\n".encode())
                sink.flush()
        return rc, outcome

    @staticmethod
    def _copy(stream, sinks):
        try:
            while True:
                chunk = os.read(stream.fileno(), 65536)
                if not chunk:
                    return
                for sink in sinks:
                    try:
                        sink.write(chunk)
                        sink.flush()
                    except (OSError, ValueError):
                        pass
        except (OSError, ValueError):
            return

    @staticmethod
    def _signal_group(proc, sig):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            pass

    def _kill_group(self, proc):
        """SIGTERM the process group, SIGKILL after kill_grace seconds."""
        self._signal_group(proc, signal.SIGTERM)
        try:
            proc.wait(timeout=self.kill_grace)
        except subprocess.TimeoutExpired:
            pass
        self._signal_group(proc, signal.SIGKILL)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
