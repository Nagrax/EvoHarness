"""Supervision must validate the held lease before polling or normal shutdown."""
from test_ops_supervisor import env, _supervisor
from test_supervisor_lease_renewal import Child
import threading


def test_lost_lease_at_entry_cannot_be_reported_as_normal_shutdown(env, monkeypatch):
    child = Child()
    supervisor = _supervisor(env, spawner=lambda *args: child, drain=lambda *args, **kwargs: {})
    supervisor.start(preflight_report={'ok': True})
    monkeypatch.setattr(supervisor.guard, 'renew', lambda: False)
    result = supervisor.supervise(should_continue=lambda: False)
    assert not result['ok'] and result['reason_code'] == 'single_active_lost'
    assert child.terminated and not supervisor.guard.holder


def test_supervision_checks_lease_before_first_policy_callback(env, monkeypatch):
    child = Child()
    supervisor = _supervisor(env, spawner=lambda *args: child, drain=lambda *args, **kwargs: {})
    supervisor.start(preflight_report={'ok': True})
    calls = []
    monkeypatch.setattr(supervisor.guard, 'renew', lambda: calls.append('renew') or True)
    def stop_after_check():
        assert calls, 'supervision must not start on an unchecked lease'
        return False
    result = supervisor.supervise(should_continue=stop_after_check)
    assert result['ok'] and child.terminated and not supervisor.guard.holder


def test_lease_lost_during_stop_callback_takes_priority_over_clean_exit(env, monkeypatch):
    child = Child()
    supervisor = _supervisor(env, spawner=lambda *args: child, drain=lambda *args, **kwargs: {})
    supervisor.start(preflight_report={'ok': True})
    failed = threading.Event()
    calls = []
    def renew():
        calls.append(True)
        if len(calls) == 1:
            return True
        failed.set()
        return False
    monkeypatch.setattr(supervisor.guard, 'renew', renew)
    def stop_after_failed_renewal():
        assert failed.wait(5)
        return False
    result = supervisor.supervise(should_continue=stop_after_failed_renewal)
    assert not result['ok'] and result['reason_code'] == 'single_active_lost'
    assert child.terminated and not supervisor.guard.holder
