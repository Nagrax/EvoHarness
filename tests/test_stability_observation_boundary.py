"""Experimental observations cannot silently become trusted repair work."""
import copy
import json
import os

import pytest

from eval import loop, loop_source_health as health


def observation(*, confidence='high', repeats=3, error=None):
    outcome = {'infra': False, 'error': '', 'exitCode': 0,
               'committedCleanup': False, 'cleanupVerified': True}
    outcomes = [copy.deepcopy(outcome) for _ in range(repeats)]
    if error:
        outcomes.append({**outcome, 'infra': True, 'error': error})
    return {'ok': not error, 'confidence': confidence, 'tasks': 1, 'model': 'observed-route',
            'repeats': len(outcomes), 'infraBlocked': 0,
            'statusCounts': {'stable': 1},
            'perTask': [{'taskId': 'case-a', 'status': 'stable',
                         'confidence': confidence, 'repeats': repeats,
                         'failRate': 1.0, 'infraFailures': int(bool(error)),
                         'errors': [error] if error else [], 'runOutcomes': outcomes}]}


def save(runs, name, data, stamp):
    path = runs / name
    path.write_text(json.dumps(data), encoding='utf-8')
    os.utime(path, (stamp, stamp))
    return path


def prepare_predictions(runs):
    directory = runs / 'gaia'
    directory.mkdir()
    (directory / 'summary.json').write_text(
        json.dumps({'planned': 1, 'correct': 0}), encoding='utf-8')
    (directory / 'predictions.jsonl').write_text(json.dumps(
        {'task_id': 'case-a', 'has_final_marker': False, 'timed_out': False}),
        encoding='utf-8')


def repair_findings(findings):
    return [f for f in findings if f['source'] == 'benchmarkFailures'
            and not f.get('informational')]


def test_latest_batch_uses_time_instead_of_filename(tmp_path, monkeypatch):
    save(tmp_path, 'failure-stability-9.json', observation(), 100)
    newest = save(tmp_path, 'failure-stability-20261204.json', observation(), 200)
    monkeypatch.setattr(loop, 'RUNS', tmp_path)
    assert loop._latest_stability_artifact() == newest


@pytest.mark.parametrize('data', [
    observation(confidence='low', repeats=1),
    observation(confidence='low', repeats=1,
                error='watchdog: task exceeded 420s, abandoned'),
    {**observation(), 'ok': False},
])
def test_finalizer_rejects_unqualified_observations(tmp_path, monkeypatch, data):
    prepare_predictions(tmp_path)
    save(tmp_path, 'failure-stability-9.json', data, 200)
    monkeypatch.setattr(loop, 'RUNS', tmp_path)
    findings, runs = [], {}
    loop._collect_stability(findings, runs)
    loop._finalize_round(findings, runs, state=None)
    assert not repair_findings(findings)
    assert runs['failureStability']['ok'] is False


def test_qualified_stable_failure_still_creates_repair_work(tmp_path, monkeypatch):
    prepare_predictions(tmp_path)
    save(tmp_path, 'failure-stability-9.json', observation(), 200)
    monkeypatch.setattr(loop, 'RUNS', tmp_path)
    findings, runs = [], {}
    loop._collect_stability(findings, runs)
    loop._finalize_round(findings, runs, state=None)
    assert repair_findings(findings)[0]['detail']['sampleTaskIds'] == ['case-a']
    assert repair_findings(findings)[0]['detail']['stabilityModel'] == 'observed-route'


def test_finalizer_keeps_the_collected_batch(tmp_path, monkeypatch):
    prepare_predictions(tmp_path)
    save(tmp_path, 'failure-stability-1.json', observation(), 100)
    monkeypatch.setattr(loop, 'RUNS', tmp_path)
    findings, runs = [], {}
    loop._collect_stability(findings, runs)
    other = observation()
    other['perTask'][0]['taskId'] = 'other-case'
    save(tmp_path, 'failure-stability-9.json', other, 200)
    loop._finalize_round(findings, runs, state=None)
    assert repair_findings(findings)[0]['detail']['sampleTaskIds'] == ['case-a']


def test_replaced_collected_artifact_is_not_trusted(tmp_path, monkeypatch):
    prepare_predictions(tmp_path)
    path = save(tmp_path, 'failure-stability-9.json', observation(), 100)
    monkeypatch.setattr(loop, 'RUNS', tmp_path)
    findings, runs = [], {}
    loop._collect_stability(findings, runs)
    changed = observation()
    changed['model'] = 'different-route'
    path.write_text(json.dumps(changed), encoding='utf-8')
    loop._finalize_round(findings, runs, state=None)
    assert not repair_findings(findings)


@pytest.mark.parametrize(('error', 'expected_exit'), [
    ('watchdog: task exceeded 420s, abandoned', 0),
    ('watchdog: task exceeded 1800s, abandoned', 0),
    ('worker_cleanup_failed', 1),
    ('invalid_worker_output', 1),
    ('provider_auth_failed', 1),
])
def test_health_separates_budget_from_integrity_failures(
        tmp_path, monkeypatch, error, expected_exit):
    runs = tmp_path / 'eval' / 'runs'
    runs.mkdir(parents=True)
    backlog = tmp_path / 'backlog.json'
    backlog.write_text('{"rounds": []}', encoding='utf-8')
    import time
    save(runs, 'failure-stability-current.json',
         observation(confidence='low', repeats=1, error=error), time.time())
    monkeypatch.setattr(health, 'REPO', tmp_path)
    monkeypatch.setattr(health, 'BACKLOG', backlog)
    monkeypatch.setattr(health, 'SCRIPT_MAP', {})
    monkeypatch.setattr(health, 'check_script', lambda _: (True, 'ok'))
    with (tmp_path / 'stdout.txt').open('w', encoding='utf-8') as sink:
        with monkeypatch.context() as context:
            context.setattr(health.sys, 'stdout', sink)
            code = health.main()
    report = json.loads((runs / 'loop-source-health.json').read_text(encoding='utf-8'))
    assert code == expected_exit
    check = report['artifactChecks'][0]
    assert check['learningEligible'] is False
    assert check['releaseBlocking'] is bool(expected_exit)


@pytest.mark.parametrize('change', ['missing_cleanup', 'natural_failure', 'missing_outcome',
                                   'corrupt_outcome'])
def test_budget_warning_requires_intact_worker_receipts(change):
    from eval.stability_artifacts import assess_observation
    data = observation(confidence='low', repeats=1,
                       error='watchdog: task exceeded 420s, abandoned')
    fault = data['perTask'][0]['runOutcomes'][-1]
    if change == 'missing_cleanup':
        fault.pop('cleanupVerified')
    elif change == 'natural_failure':
        fault['exitCode'] = 7
    elif change == 'missing_outcome':
        data['perTask'][0]['runOutcomes'].pop()
    else:
        data['perTask'][0]['runOutcomes'][-1] = 'corrupt'
    result = assess_observation(data)
    assert result['releaseBlocking'] is True
    assert result['learningEligible'] is False


def test_low_confidence_is_observational_without_authorizing_learning():
    from eval.stability_artifacts import assess_observation
    result = assess_observation(observation(confidence='low', repeats=1))
    assert result['releaseBlocking'] is False
    assert result['learningEligible'] is False


def test_invalid_artifact_cannot_crash_or_bypass_learning_guard(tmp_path, monkeypatch):
    prepare_predictions(tmp_path)
    save(tmp_path, 'failure-stability-9.json', [], 200)
    monkeypatch.setattr(loop, 'RUNS', tmp_path)
    findings, runs = [], {}
    loop._collect_stability(findings, runs)
    loop._finalize_round(findings, runs, state=None)
    assert not repair_findings(findings)
    assert runs['failureStability']['releaseBlocking'] is True
