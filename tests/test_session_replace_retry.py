"""Transient Windows readers must not discard an otherwise complete snapshot."""
from pathlib import Path

import pytest

from agents import session


@pytest.mark.parametrize('binary', [False, True])
def test_snapshot_retries_replace_and_keeps_the_same_complete_temp(tmp_path, monkeypatch, binary):
    target = tmp_path / 'state.json'
    target.write_text('previous', encoding='utf-8')
    original = session.os.replace
    calls = []

    def temporarily_locked(source, destination):
        calls.append(Path(source))
        assert target.read_text(encoding='utf-8') == 'previous'
        assert Path(source).read_bytes() == b'complete'
        if len(calls) < 3:
            raise PermissionError('transient reader')
        return original(source, destination)

    monkeypatch.setattr(session.os, 'replace', temporarily_locked)
    monkeypatch.setattr(session.time, 'sleep', lambda _: None)
    writer = session.atomic_write_bytes if binary else session.atomic_write_text
    writer(target, b'complete' if binary else 'complete')
    assert len(calls) == 3 and len(set(calls)) == 1
    assert target.read_bytes() == b'complete'
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.parametrize('binary', [False, True])
def test_snapshot_persistent_lock_preserves_previous_and_cleans_temp(tmp_path, monkeypatch, binary):
    target = tmp_path / 'state.json'
    target.write_bytes(b'previous')
    calls = []

    def locked(source, destination):
        calls.append(source)
        raise PermissionError('persistent reader')

    monkeypatch.setattr(session.os, 'replace', locked)
    monkeypatch.setattr(session.time, 'sleep', lambda _: None)
    writer = session.atomic_write_bytes if binary else session.atomic_write_text
    with pytest.raises(PermissionError, match='persistent reader'):
        writer(target, b'complete' if binary else 'complete')
    assert len(calls) == 5
    assert target.read_bytes() == b'previous'
    assert list(tmp_path.iterdir()) == [target]
