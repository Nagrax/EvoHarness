"""A transient sharing violation must not rewrite the complete temporary file."""
import json
from pathlib import Path

import pytest
from agents import skill_tiers


@pytest.mark.parametrize('writer', ['_write_tiers_atomic', '_atomic_write_text'])
def test_replace_retry_keeps_one_completed_temporary_file(tmp_path, monkeypatch, writer):
    path = tmp_path / 'tiers.json'
    real_write = Path.write_text
    real_replace = skill_tiers.os.replace
    writes, calls = [], []
    monkeypatch.setattr(skill_tiers, 'skill_state_read_only', lambda: False)
    monkeypatch.setattr(skill_tiers.time, 'sleep', lambda _: None)

    def write(target, *args, **kwargs):
        writes.append(target)
        return real_write(target, *args, **kwargs)

    def replace(source, target):
        calls.append(source)
        if len(calls) <= 3:
            raise PermissionError('transient sharing violation')
        return real_replace(source, target)

    monkeypatch.setattr(Path, 'write_text', write)
    monkeypatch.setattr(skill_tiers.os, 'replace', replace)
    payload = {'version': 1, 'tiers': {'skill': 'experimental'}}
    value = payload if writer == '_write_tiers_atomic' else json.dumps(payload)
    getattr(skill_tiers, writer)(path, value)
    assert len(writes) == 1
    assert len(set(calls)) == 1
    assert json.loads(path.read_text(encoding='utf-8')) == payload
    assert not list(tmp_path.glob('*.tmp'))


@pytest.mark.parametrize('writer', ['_write_tiers_atomic', '_atomic_write_text'])
def test_permanent_replace_failure_preserves_previous_state(tmp_path, monkeypatch, writer):
    path = tmp_path / 'tiers.json'
    previous = {'version': 1, 'tiers': {'old': 'core'}}
    path.write_text(json.dumps(previous), encoding='utf-8')
    calls = []
    monkeypatch.setattr(skill_tiers, 'skill_state_read_only', lambda: False)
    monkeypatch.setattr(skill_tiers.time, 'sleep', lambda _: None)

    def reject(source, target):
        calls.append(source)
        raise PermissionError('persistent sharing violation')

    monkeypatch.setattr(skill_tiers.os, 'replace', reject)
    payload = {'version': 1, 'tiers': {'new': 'experimental'}}
    value = payload if writer == '_write_tiers_atomic' else json.dumps(payload)
    with pytest.raises(PermissionError):
        getattr(skill_tiers, writer)(path, value)
    assert 1 < len(calls) <= 20
    assert json.loads(path.read_text(encoding='utf-8')) == previous
    assert not list(tmp_path.glob('*.tmp'))


@pytest.mark.parametrize('writer', ['_write_tiers_atomic', '_atomic_write_text'])
def test_initial_temporary_write_can_retry_transient_lock(tmp_path, monkeypatch, writer):
    path = tmp_path / 'tiers.json'
    real_write = Path.write_text
    calls = []
    monkeypatch.setattr(skill_tiers, 'skill_state_read_only', lambda: False)
    monkeypatch.setattr(skill_tiers.time, 'sleep', lambda _: None)
    def write(target, *args, **kwargs):
        calls.append(target)
        if len(calls) == 1:
            raise PermissionError('temporary creation lock')
        return real_write(target, *args, **kwargs)
    monkeypatch.setattr(Path, 'write_text', write)
    payload = {'version': 1, 'tiers': {'skill': 'experimental'}}
    value = payload if writer == '_write_tiers_atomic' else json.dumps(payload)
    getattr(skill_tiers, writer)(path, value)
    assert len(calls) == 2
    assert json.loads(path.read_text(encoding='utf-8')) == payload
    assert not list(tmp_path.glob('*.tmp'))
