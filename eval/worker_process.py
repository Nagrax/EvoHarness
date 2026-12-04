"""Bounded ownership of one isolated Python evaluation worker."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

OWNED_CLEANUP_EXIT_CODE = 0xE701


class WorkerCleanupError(RuntimeError):
    pass


class _WindowsJob:
    def __init__(self):
        class BasicLimit(ctypes.Structure):
            _fields_ = [("process_time", ctypes.c_longlong), ("job_time", ctypes.c_longlong),
                        ("flags", wintypes.DWORD), ("min_ws", ctypes.c_size_t),
                        ("max_ws", ctypes.c_size_t), ("active_limit", wintypes.DWORD),
                        ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD),
                        ("scheduling", wintypes.DWORD)]

        class Io(ctypes.Structure):
            _fields_ = [(name, ctypes.c_ulonglong) for name in
                        ("reads", "writes", "other", "read_bytes", "write_bytes", "other_bytes")]

        class ExtendedLimit(ctypes.Structure):
            _fields_ = [("basic", BasicLimit), ("io", Io), ("process_memory", ctypes.c_size_t),
                        ("job_memory", ctypes.c_size_t), ("peak_process", ctypes.c_size_t),
                        ("peak_job", ctypes.c_size_t)]

        class Accounting(ctypes.Structure):
            _fields_ = [(name, ctypes.c_longlong) for name in
                        ("user", "kernel", "period_user", "period_kernel")] + [
                (name, wintypes.DWORD) for name in ("faults", "total", "active", "terminated")]

        self.accounting = Accounting
        self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        signatures = {
            "CreateJobObjectW": ([ctypes.c_void_p, wintypes.LPCWSTR], wintypes.HANDLE),
            "SetInformationJobObject": ([wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD], wintypes.BOOL),
            "AssignProcessToJobObject": ([wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL),
            "TerminateJobObject": ([wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
            "QueryInformationJobObject": ([wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                           wintypes.DWORD, ctypes.c_void_p], wintypes.BOOL),
            "CloseHandle": ([wintypes.HANDLE], wintypes.BOOL),
            "OpenProcess": ([wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
            "WaitForSingleObject": ([wintypes.HANDLE, wintypes.DWORD], wintypes.DWORD),
        }
        for name, (args, result) in signatures.items():
            function = getattr(self.api, name)
            function.argtypes, function.restype = args, result
        # No inheritable security attributes: only this owner holds the Job.
        self.handle = self.api.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = ExtendedLimit()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self.api.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            error = ctypes.WinError(ctypes.get_last_error())
            self.close()
            raise error

    def attach(self, process):
        if not self.api.AssignProcessToJobObject(self.handle, wintypes.HANDLE(int(process._handle))):
            raise ctypes.WinError(ctypes.get_last_error())

    def stop(self):
        handles = []
        try:
            # Accounting can reach zero while process termination is still
            # completing. Hold identity-bound handles and wait for signaling.
            capacity = 64
            while True:
                buffer = ctypes.create_string_buffer(8 + capacity * ctypes.sizeof(ctypes.c_size_t))
                if self.api.QueryInformationJobObject(self.handle, 3, buffer, len(buffer), None):
                    count = wintypes.DWORD.from_buffer(buffer, 4).value
                    pids = (ctypes.c_size_t * count).from_buffer(buffer, 8)
                    break
                if ctypes.get_last_error() != 234 or capacity >= 16384:
                    raise WorkerCleanupError("worker_job_process_list_failed")
                capacity *= 2
            for pid in pids:
                handle = self.api.OpenProcess(0x100000, False, pid)
                if handle:
                    handles.append(handle)
                elif ctypes.get_last_error() != 87:  # Already exited is safe.
                    raise WorkerCleanupError("worker_process_handle_failed")
            if not self.api.TerminateJobObject(self.handle, OWNED_CLEANUP_EXIT_CODE):
                raise WorkerCleanupError("worker_job_termination_failed")
            deadline = time.monotonic() + 10
            for handle in handles:
                remaining = max(0, int((deadline - time.monotonic()) * 1000))
                if self.api.WaitForSingleObject(handle, remaining) != 0:
                    raise WorkerCleanupError("worker_process_still_active")
            while time.monotonic() < deadline:
                state = self.accounting()
                if not self.api.QueryInformationJobObject(self.handle, 1, ctypes.byref(state), ctypes.sizeof(state), None):
                    raise WorkerCleanupError("worker_job_query_failed")
                if state.active == 0:
                    return
                time.sleep(0.05)
            raise WorkerCleanupError("worker_job_still_active")
        finally:
            for handle in handles:
                self.api.CloseHandle(handle)

    def close(self):
        if self.handle:
            self.api.CloseHandle(self.handle)
            self.handle = None


def _ps_group_members_alive(pgid):
    try:
        result = subprocess.run(['ps', '-A', '-o', 'pgid=', '-o', 'stat='],
                                capture_output=True, text=True, timeout=2, check=True)
        return any(int(parts[0]) == pgid and not parts[1].startswith('Z')
                   for line in result.stdout.splitlines() if len(parts := line.split()) >= 2)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise WorkerCleanupError('worker_group_query_failed') from exc


def _group_members_alive(pgid):
    proc = Path('/proc')
    if not proc.is_dir():
        return _ps_group_members_alive(pgid)
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            # comm can contain spaces and parentheses; fields after its last
            # closing parenthesis start with state, ppid and process group.
            fields = (entry / 'stat').read_text(errors='replace').rsplit(')', 1)[1].split()
            if int(fields[2]) == pgid and fields[0] != 'Z':
                return True
        except (FileNotFoundError, ProcessLookupError, IndexError):
            continue
        except PermissionError:
            return _ps_group_members_alive(pgid)
        except (OSError, ValueError) as exc:
            raise WorkerCleanupError('worker_group_query_failed') from exc
    return False


def _wait_posix_group(pgid, timeout=10):
    deadline = time.monotonic() + timeout
    while _group_members_alive(pgid):
        if time.monotonic() >= deadline:
            raise WorkerCleanupError('worker_group_still_active')
        time.sleep(0.01)


class _Owner:
    def __init__(self):
        self.job = _WindowsJob() if os.name == "nt" else None

    def attach(self, process):
        if self.job:
            self.job.attach(process)

    def stop(self, process):
        if self.job:
            self.job.stop()
        else:
            # Existing POSIX process-group boundary; separate child sessions
            # are not claimed to be covered by a Windows-style Job guarantee.
            import signal
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired as exc:
            raise WorkerCleanupError("worker_process_still_active") from exc
        if not self.job:
            # killpg delivery is asynchronous, even when the parent was
            # already reaped. Do not return while group members can run.
            _wait_posix_group(process.pid)

    def close(self):
        if self.job:
            self.job.close()


def valid_worker_record(record, task_id):
    return (isinstance(record, dict) and str(record.get("task_id")) == str(task_id)
            and type(record.get("has_final_marker")) is bool
            and type(record.get("timed_out")) is bool
            and isinstance(record.get("error"), str)
            and isinstance(record.get("tokens"), dict)
            and all(type(record["tokens"].get(key)) is int and record["tokens"][key] >= 0
                    for key in ("input", "output")))


def run_worker_process(command, *, cwd, env, out_path: Path, task_id, timeout=900):
    """Wait for natural exit or a committed result, then reclaim this owner.

    The bootstrap cannot run the worker until ownership is attached. Logs use
    files so a descendant retaining stdout cannot block communicate().
    """
    if command[1] != "-m":
        raise ValueError("evaluation_worker_requires_python_module")
    bootstrap = ("import json,runpy,sys; spec=json.loads(sys.stdin.readline()); "
                 "sys.argv=spec; runpy.run_module(spec[0],run_name='__main__',alter_sys=True)")
    owner = _Owner()
    process = None
    committed = False
    try:
        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            process = subprocess.Popen(
                [command[0], "-c", bootstrap], cwd=cwd, env=env, stdin=subprocess.PIPE,
                stdout=stdout, stderr=stderr, start_new_session=os.name != "nt",
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0)
            owner.attach(process)
            process.stdin.write((json.dumps(command[2:]) + "\n").encode("utf-8"))
            process.stdin.close()
            deadline = time.monotonic() + timeout
            while process.poll() is None:
                try:
                    record = json.loads(out_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    record = None
                if valid_worker_record(record, task_id):
                    try:
                        process.wait(timeout=0.25)
                    except subprocess.TimeoutExpired:
                        committed = True
                    break
                if time.monotonic() >= deadline:
                    raise subprocess.TimeoutExpired(command, timeout)
                time.sleep(0.05)
            # Even a naturally exited worker may have left children in its Job.
            owner.stop(process)
            stdout.seek(0)
            stderr.seek(0)
            result = subprocess.CompletedProcess(command, process.returncode, stdout.read(), stderr.read())
            # The worker can exit naturally between the grace period and
            # cleanup. Its own nonzero exit must never receive this exemption.
            cleanup_exit = OWNED_CLEANUP_EXIT_CODE if os.name == "nt" else -9
            result.committed_cleanup = committed and process.returncode == cleanup_exit
            result.cleanup_verified = owner.job is not None
            return result
    finally:
        try:
            if process is not None and process.poll() is None:
                # Assignment failure leaves the bootstrap waiting at stdin;
                # it has not run the model or launched any tools.
                if process.stdin and not process.stdin.closed:
                    process.stdin.close()
                owner.stop(process)
        finally:
            owner.close()
