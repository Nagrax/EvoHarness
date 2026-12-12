from types import SimpleNamespace

from zale.api import REASON_LABELS, WorkApi
from zale.work.stage import stage_bucket, task_stage
from zale.work.state import TRANSITIONS


EXPECTED = {'needs_confirmation': ('awaiting_me', 'awaiting_clarification'),
            'open': ('pending', 'ready_to_execute'),
            'ready': ('pending', 'ready_to_execute'),
            'queued': ('in_progress', 'run_queued'),
            'running': ('in_progress', 'executing'),
            'verifying': ('in_progress', 'verifying'),
            'waiting_acceptance': ('awaiting_me', 'awaiting_acceptance'),
            'in_review': ('awaiting_me', 'awaiting_acceptance_review'),
            'rework': ('in_progress', 'rework'),
            'failed': ('awaiting_me', 'failed_needs_decision'),
            'paused': ('in_progress', 'paused'),
            'waiting_authorization': ('awaiting_me', 'waiting_authorization'),
            'waiting_dependency': ('in_progress', 'waiting_dependency'),
            'waiting_budget': ('in_progress', 'waiting_budget'),
            'waiting_resource': ('in_progress', 'waiting_resource'),
            'waiting_external': ('in_progress', 'waiting_external'),
            'done': ('delivered', 'delivered'),
            'cancelled': ('cancelled', 'cancelled')}


def test_stage_contract():
    assert set(EXPECTED) == set(TRANSITIONS)
    for status, (bucket, code) in EXPECTED.items():
        task = SimpleNamespace(status=status)
        assert stage_bucket(task_stage(task)) == bucket
        assert WorkApi.display(task) == dict(bucket=bucket, reason_code=code, label=REASON_LABELS[code])
    assert task_stage(SimpleNamespace(status="paused")) != "idle"


def test_receipt_precedes_dryrun(monkeypatch):
    api = WorkApi.__new__(WorkApi)
    task = SimpleNamespace(status="running", id=9)
    monkeypatch.setattr(api, "_latest_run_is_dryrun", lambda *a: True)
    monkeypatch.setattr(api, "_has_unknown_receipt", lambda *a: True)
    assert api._display(None, task)["reason_code"] == "receipt_unknown"
    monkeypatch.setattr(api, "_has_unknown_receipt", lambda *a: False)
    assert api._display(None, task)["reason_code"] == "dryrun_not_live"
