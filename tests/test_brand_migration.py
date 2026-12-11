"""Compatibility boundaries for upgrades that already contain data and secrets."""
import importlib
import os
from pathlib import Path
import subprocess
import sys

import pytest

from zale.compat import env_get, state_root
from zale.config import resolve_config


def test_environment_alias_is_read_at_call_time(monkeypatch):
    monkeypatch.delenv('ZALE_HOSTED_TOKEN', raising=False)
    monkeypatch.setenv('EVOHARNESS_HOSTED_TOKEN', 'legacy-secret')
    assert env_get('ZALE_HOSTED_TOKEN') == 'legacy-secret'
    monkeypatch.setenv('ZALE_HOSTED_TOKEN', '')
    assert env_get('ZALE_HOSTED_TOKEN') == ''
    monkeypatch.delenv('ZALE_HOSTED_TOKEN')
    monkeypatch.setenv('EVOHARNESS_HOSTED_TOKEN', 'rotated-secret')
    assert env_get('ZALE_HOSTED_TOKEN') == 'rotated-secret'
    assert 'ZALE_HOSTED_TOKEN' not in os.environ


def test_database_alias_obeys_explicit_precedence(tmp_path):
    legacy = {'EVOHARNESS_DATABASE_URL': 'sqlite:///old.db'}
    assert resolve_config(env=legacy, base_dir=tmp_path).database_url.endswith('/old.db')
    both = {**legacy, 'ZALE_DATABASE_URL': 'sqlite:///new.db'}
    assert resolve_config(env=both, base_dir=tmp_path).database_url.endswith('/new.db')
    assert resolve_config(db='sqlite:///arg.db', env=both, base_dir=tmp_path).database_url.endswith('/arg.db')
    with pytest.raises(ValueError, match='database_not_configured'):
        resolve_config(env={**legacy, 'ZALE_DATABASE_URL': ''}, base_dir=tmp_path)


def test_state_resolution_never_copies_or_creates_user_data(tmp_path):
    current, legacy = tmp_path / '.zale', tmp_path / '.evoharness'
    assert state_root(tmp_path) == current
    assert not current.exists()
    legacy.mkdir()
    vault = legacy / 'vault'
    vault.mkdir()
    marker = vault / 'sealed.bin'
    marker.write_bytes(b'existing-encrypted-state')
    assert state_root(tmp_path) == legacy
    assert marker.read_bytes() == b'existing-encrypted-state'
    assert not current.exists()
    current.mkdir()
    assert state_root(tmp_path) == current
    assert marker.read_bytes() == b'existing-encrypted-state'


def test_legacy_imports_share_models_and_governance_state():
    for module in ('models', 'organization.models', 'work.models', 'governance.budget_gateway', 'credentials.store'):
        assert importlib.import_module('evoharness.' + module) is importlib.import_module('zale.' + module)


@pytest.mark.parametrize('module', ['evoharness', 'zale'])
def test_old_and_new_cli_run_same_entry(module, tmp_path):
    env = dict(os.environ, ZALE_TEST_MODE='1', FEISHU_TEST_MODE='1')
    proc = subprocess.run([sys.executable, '-m', module, '--db', 'sqlite:///' + (tmp_path / 'org.db').as_posix(), 'init', '--json'], capture_output=True, text=True, env=env)
    assert proc.returncode == 0, proc.stderr
    import json
    assert json.loads(proc.stdout)['data']['org_id'] == 'org-demo'


@pytest.mark.parametrize('directory', ['.evoharness', '.zale'])
def test_both_config_names_keep_write_protection(tmp_path, monkeypatch, directory):
    from agents.tools import _same_file_as_protected_config, _protected_config_paths
    monkeypatch.chdir(tmp_path)
    target = tmp_path / directory / 'settings.json'
    target.parent.mkdir()
    target.write_text('{}', encoding='utf-8')
    assert target in _protected_config_paths()
    assert _same_file_as_protected_config(str(target))


def test_legacy_and_current_secret_assignments_are_redacted():
    from zale.redaction import redact
    for prefix in ('EVOHARNESS', 'ZALE'):
        assert 'migration-secret-value' not in redact(prefix + '_API_KEY=migration-secret-value')


def test_source_identity_covers_compatibility_entrypoints(tmp_path):
    from eval.digital_employee_gate import source_digest
    legacy = tmp_path / 'evoharness'
    legacy.mkdir()
    entry = legacy / '__init__.py'
    entry.write_text('VALUE = 1\n', encoding='utf-8')
    before = source_digest(tmp_path)
    entry.write_text('VALUE = 2\n', encoding='utf-8')
    after = source_digest(tmp_path)
    assert before['files'] == after['files'] == 1
    assert before['aggregate_sha256'] != after['aggregate_sha256']


def test_old_and_new_runtime_snapshots_are_not_source_consumers(tmp_path):
    from eval.module_scan import _imported_modules
    (tmp_path / 'consumer.py').write_text('import zale.api\n', encoding='utf-8')
    for directory in ('.zale', '.evoharness'):
        snapshot = tmp_path / directory
        snapshot.mkdir()
        (snapshot / 'downloaded.py').write_text('import unrelated_snapshot_dependency\n', encoding='utf-8')
    imports = _imported_modules(tmp_path)
    assert 'zale/api' in imports
    assert 'unrelated_snapshot_dependency' not in imports


def test_secret_scan_does_not_join_parser_code_across_lines():
    import re
    from eval.git_preflight import SECRET_PATTERNS, secret_labels
    code = 'if line.startswith("APIKEY="):\n    return line.split("=", 1)[1]\n'
    for pattern, label in SECRET_PATTERNS:
        if label == 'api_key assignment':
            assert label not in secret_labels(code, python_source=True)
            assert label not in secret_labels(repr(code), python_source=True)
            assignment = 'api' + '_key = ' + chr(34) + 'example-only-value-long' + chr(34)
            assert re.search(pattern, assignment) is not None
            assignment = 'ZALE_API_KEY =\n' + chr(34) + 'example-only-value-long' + chr(34)
            assert re.search(pattern, assignment) is not None
        elif label == 'password assignment':
            assignment = 'pass' + 'word = ' + chr(34) + 'example-only-password' + chr(34)
            assert re.search(pattern, assignment) is not None


def test_preflight_protects_both_runtime_names():
    import re
    from eval.git_preflight import SENSITIVE_PATH
    for directory in ('.zale', '.evoharness'):
        assert any(re.search(pattern, directory + '/vault/key') for pattern in SENSITIVE_PATH)


def test_legacy_release_gate_flag_is_still_enforced(monkeypatch):
    from agents.skill_search.certification import adopt_certified_candidate
    monkeypatch.delenv('ZALE_REQUIRE_RELEASE_GATE', raising=False)
    monkeypatch.setenv('EVOHARNESS_REQUIRE_RELEASE_GATE', '1')
    result = adopt_certified_candidate(certificate={'certificate_id':'migration-probe'})
    assert result['ok'] is False
    assert result['error'] == 'release_gate_required'


def test_secret_scan_still_detects_configuration_embedded_in_python_strings():
    from eval.git_preflight import secret_labels
    for name, label in [('API' + 'KEY', 'api_key assignment'), ('PASS' + 'WORD', 'password assignment')]:
        configuration = name + '=' + chr(34) + 'example-only-long-secret-value' + chr(34)
        source = 'configuration = ' + repr(configuration)
        assert label in secret_labels(source, python_source=True)
