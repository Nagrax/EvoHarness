"""A committed worker result must not leave tool processes running."""
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest
from eval import worker_process as runner


def alive(pid):
    if os.name == "nt":
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        api.OpenProcess.restype = wintypes.HANDLE
        api.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        api.WaitForSingleObject.restype = wintypes.DWORD
        api.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = api.OpenProcess(0x1000 | 0x100000, False, pid)
        if not handle:
            return False
        try:
            return api.WaitForSingleObject(handle, 0) == 258
        finally:
            api.CloseHandle(handle)
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists() and stat.read_text().split()[2] == "Z":
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def fixture_worker(tmp_path):
    source = tmp_path / "owned_worker_fixture.py"
    source.write_text('''
import json,os,subprocess,sys,time
from pathlib import Path
output,pids,behavior=sys.argv[1:]
child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'])
Path(pids).write_text(json.dumps([os.getpid(),child.pid]))
if behavior=='nonzero': raise SystemExit(7)
if behavior!='no-output':
 record={'task_id':'fixture','has_final_marker':behavior=='success','timed_out':behavior=='watchdog',
         'error':'watchdog' if behavior=='watchdog' else '', 'tokens':{'input':10,'output':1}}
 Path(output).write_text(json.dumps(record))
if behavior=='late-nonzero':
 time.sleep(0.30)
 raise SystemExit(7)
time.sleep(60)
''', encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(tmp_path)}
    output, pids = tmp_path / "out.json", tmp_path / "pids.json"
    return [sys.executable, "-m", "owned_worker_fixture", str(output), str(pids)], env, output, pids


@pytest.mark.parametrize("behavior", ["success", "watchdog", "nonzero", "no-output"])
def test_committed_result_exit_and_timeout_reclaim_worker_children(tmp_path, behavior):
    command, env, output, pids = fixture_worker(tmp_path)
    started = time.monotonic()
    if behavior == "no-output":
        with pytest.raises(subprocess.TimeoutExpired):
            runner.run_worker_process(command + [behavior], cwd=tmp_path, env=env,
                                      out_path=output, task_id="fixture", timeout=3)
    else:
        result = runner.run_worker_process(command + [behavior], cwd=tmp_path, env=env,
                                           out_path=output, task_id="fixture", timeout=10)
        assert result.committed_cleanup is (behavior != "nonzero")
        if behavior == "nonzero":
            assert result.returncode == 7
        else:
            assert json.loads(output.read_text())["timed_out"] is (behavior == "watchdog")
        if os.name == "nt":
            assert result.cleanup_verified is True
    assert time.monotonic() - started < 15
    owned_pids = json.loads(pids.read_text())
    assert all(not alive(pid) for pid in owned_pids), f"owned process still alive: {owned_pids}"


def test_assignment_failure_cannot_start_worker_tools(tmp_path, monkeypatch):
    command, env, output, pids = fixture_worker(tmp_path)
    def reject_assignment(self, process):
        raise OSError("synthetic assignment rejected")
    monkeypatch.setattr(runner._Owner, "attach", reject_assignment)
    with pytest.raises(OSError, match="synthetic assignment rejected"):
        runner.run_worker_process(command + ["success"], cwd=tmp_path, env=env,
                                  out_path=output, task_id="fixture", timeout=5)
    assert not pids.exists() and not output.exists()


def test_natural_nonzero_after_commit_is_not_credited_as_owned_cleanup(tmp_path, monkeypatch):
    command, env, output, pids = fixture_worker(tmp_path)
    real_stop = runner._Owner.stop
    def delayed_stop(self, process):
        time.sleep(0.5)
        return real_stop(self, process)
    monkeypatch.setattr(runner._Owner, "stop", delayed_stop)
    result = runner.run_worker_process(command + ["late-nonzero"], cwd=tmp_path, env=env,
                                       out_path=output, task_id="fixture", timeout=10)
    assert result.returncode == 7
    assert result.committed_cleanup is False
    assert all(not alive(pid) for pid in json.loads(pids.read_text()))


def test_posix_owner_waits_until_group_members_are_stopped(monkeypatch):
    import signal
    observed = []
    states = iter([True, True, False])
    def group_alive(pgid):
        observed.append(pgid)
        return next(states)
    monkeypatch.setattr(runner, '_group_members_alive', group_alive)
    monkeypatch.setattr(runner.os, 'killpg', lambda *args: None, raising=False)
    monkeypatch.setattr(signal, 'SIGKILL', 9, raising=False)
    monkeypatch.setattr(runner.time, 'sleep', lambda _: None)
    class Process:
        pid = 987654
        def wait(self, timeout):
            assert timeout == 10
    owner = runner._Owner.__new__(runner._Owner)
    owner.job = None
    owner.stop(Process())
    assert observed == [987654, 987654, 987654]


def test_posix_group_that_stays_alive_is_a_cleanup_error(monkeypatch):
    monkeypatch.setattr(runner, '_group_members_alive', lambda _: True)
    with pytest.raises(runner.WorkerCleanupError):
        runner._wait_posix_group(987654, timeout=0)
