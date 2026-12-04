"""A valid starter target must not fail because staging adds a long filename."""
from pathlib import Path

from evoharness.organization.access import ensure_delivery_skill


def test_starter_staging_fits_near_path_limit(tmp_path, monkeypatch):
    employee = 'ai-' + 'a' * 32
    space = 'space-' + 'b' * 32
    monkeypatch.setenv('EVOHARNESS_SKILLS_ROOT', str(tmp_path))
    target = tmp_path / f'delivery-{employee}-{space}' / 'SKILL.md'
    path_limit = len(str(target)) + 12
    original = Path.open

    def constrained_open(path, *args, **kwargs):
        if len(str(path)) > path_limit:
            raise OSError('staging exceeds filesystem path limit')
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', constrained_open)
    ensure_delivery_skill(employee, space)
    assert 'name: delivery-review' in target.read_text(encoding='utf-8')
    assert list(target.parent.iterdir()) == [target]
