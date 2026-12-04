"""Archived run files must not create current source coverage requirements."""
from eval import module_scan


def test_only_source_consumers_determine_coverage_gaps(tmp_path, monkeypatch):
    module = tmp_path / 'agents' / 'unused.py'
    module.parent.mkdir()
    module.write_text('value = 1\n', encoding='utf-8')
    for directory in ['eval/runs/run-1', 'scratch', 'data', '.evoharness', '.venv', 'node_modules']:
        path = tmp_path / directory / 'consumer.py'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('import agents.unused\n', encoding='utf-8')
    monkeypatch.setattr(module_scan, 'REPO', tmp_path)
    referenced = module_scan._imported_modules(tmp_path)
    assert 'unused' not in referenced
    assert module_scan.coverage_gaps([module], [], referenced) == []
    live = tmp_path / 'server' / 'consumer.py'
    live.parent.mkdir()
    live.write_text('import agents.unused\n', encoding='utf-8')
    referenced = module_scan._imported_modules(tmp_path)
    assert 'unused' in referenced
    assert [row['file'] for row in module_scan.coverage_gaps([module], [], referenced)] == ['agents/unused.py']
    live.write_text('import agents.current\n', encoding='utf-8')
    assert 'unused' not in module_scan._imported_modules(tmp_path)
    assert 'current' in module_scan._imported_modules(tmp_path)


def test_dependency_directories_are_pruned_before_descent(tmp_path, monkeypatch):
    import os

    (tmp_path / 'eval/runs/archive').mkdir(parents=True)
    (tmp_path / 'eval/live.py').write_text('import live_dependency\n', encoding='utf-8')
    traversed = []
    walk = os.walk

    def tracked_walk(root):
        for directory, children, names in walk(root):
            traversed.append(directory)
            yield directory, children, names

    monkeypatch.setattr(module_scan.os, 'walk', tracked_walk)
    assert 'live_dependency' in module_scan._imported_modules(tmp_path)
    assert all('archive' not in str(path) and not str(path).endswith('runs') for path in traversed)
