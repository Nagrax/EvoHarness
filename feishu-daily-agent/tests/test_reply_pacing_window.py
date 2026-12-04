"""Direct inbound replies use the approved channel hours, proactive notices do not."""
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
import json

from app.domain import outbox
from evoharness.outbox_pacing import admission


def test_incoming_reply_preserves_channel_window_without_disabling_limits(auto_mode):
    row = SimpleNamespace(tenant='default', kind='reply', target_type='message',
        payload_json=json.dumps({'auto': True, 'delivery_cause': 'incoming_reply'}))
    policy = outbox._reply_pacing(row)
    assert admission(now=datetime(2026, 12, 2, 16), policy=policy) == ''
    assert admission(now=datetime(2026, 12, 2, 16), policy=policy, sent_today=20) == 'cap'
    assert admission(now=datetime(2026, 12, 2, 16), policy=policy,
                     last_sent=datetime(2026, 12, 2, 15, 59)) == 'gap'


def test_proactive_notice_keeps_default_quiet_hours(auto_mode):
    row = SimpleNamespace(tenant='default', kind='notice', target_type='chat',
        payload_json=json.dumps({'auto': True, 'trigger': 'timer'}))
    assert admission(now=datetime(2026, 12, 2, 16), policy=outbox._reply_pacing(row)) == 'quiet'


def test_incoming_reply_respects_restricted_channel_hours(auto_mode, monkeypatch):
    monkeypatch.setattr(auto_mode, 'auto_reply_start_hour', 9)
    monkeypatch.setattr(auto_mode, 'auto_reply_end_hour', 18)
    row = SimpleNamespace(tenant='default', kind='reply', target_type='message',
        payload_json=json.dumps({'auto': True, 'delivery_cause': 'incoming_reply'}))
    policy = outbox._reply_pacing(row)
    assert admission(now=datetime(2026, 12, 2, 0), policy=policy) == 'quiet'
    assert admission(now=datetime(2026, 12, 2, 1), policy=policy) == ''


def test_explicit_all_scope_retains_common_quiet_window(auto_mode, monkeypatch):
    monkeypatch.setenv('EVOHARNESS_OUTBOX_SCOPE', 'all')
    row = SimpleNamespace(tenant='default', kind='reply', target_type='message',
        payload_json=json.dumps({'auto': True, 'delivery_cause': 'incoming_reply'}))
    assert admission(now=datetime(2026, 12, 2, 16), policy=outbox._reply_pacing(row)) == 'quiet'
