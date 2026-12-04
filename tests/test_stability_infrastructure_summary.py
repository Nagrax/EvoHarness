"""Real producer summaries cannot hide unavailable runs as successful evidence."""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from eval import failure_stability as producer


@pytest.mark.parametrize('payload', [None, '{broken', '[]', '{}',
    json.dumps({'task_id': 'other', 'has_final_marker': False, 'timed_out': False,
                'error': '', 'tokens': {'input': 10, 'output': 1}}),
    json.dumps({'task_id': 'task', 'has_final_marker': False, 'timed_out': True,
                'error': 'watchdog', 'tokens': {'input': 10, 'output': 1}})])
def test_worker_missing_invalid_or_timed_out_output_is_infrastructure(tmp_path, monkeypatch, payload):
    def fake_run(command, **kwargs):
        assert Path(kwargs['env']['EVOHARNESS_BENCHMARK_SCRATCH']).is_relative_to(tmp_path)
        if payload is not None:
            Path(command[command.index('--out') + 1]).write_text(payload, encoding='utf-8')
        return SimpleNamespace(returncode=0, stderr=b'')
    monkeypatch.setattr(producer, 'run_worker_process', fake_run)
    result = producer.run_once({'task_id': 'task'}, tmp_path, 'run')
    assert result['infra'] is True
    assert result['error']


@pytest.mark.parametrize('option,value', [('--limit', '0'), ('--limit', '-1'),
                                         ('--repeats', '0'), ('--repeats', '-1')])
def test_replay_rejects_nonpositive_workload_before_loading_inputs(monkeypatch, option, value):
    monkeypatch.setattr(sys, 'argv', ['failure_stability.py', option, value])
    monkeypatch.setattr(producer, 'load_candidates', lambda *args: pytest.fail('invalid workload ran'))
    with pytest.raises(SystemExit) as exc:
        producer.main()
    assert exc.value.code == 2


def test_valid_worker_output_is_accepted_and_repeats_have_distinct_scratch(tmp_path, monkeypatch):
    scratches = []
    def fake_run(command, **kwargs):
        scratches.append(kwargs['env']['EVOHARNESS_BENCHMARK_SCRATCH'])
        Path(command[command.index('--out') + 1]).write_text(json.dumps({
            'task_id': 'task', 'has_final_marker': True, 'timed_out': False,
            'error': '', 'tokens': {'input': 10, 'output': 1}}), encoding='utf-8')
        return SimpleNamespace(returncode=0, stderr=b'')
    monkeypatch.setattr(producer, 'run_worker_process', fake_run)
    for tag in ('r0', 'r1'):
        assert producer.run_once({'task_id': 'task'}, tmp_path, tag)['infra'] is False
    assert scratches[0] != scratches[1]


def test_process_timeout_is_infrastructure(tmp_path, monkeypatch):
    def fake_run(command, **kwargs):
        raise producer.subprocess.TimeoutExpired(command, 900)
    monkeypatch.setattr(producer, 'run_worker_process', fake_run)
    result = producer.run_once({'task_id': 'task'}, tmp_path, 'run')
    assert result['infra'] is True and result['error'] == 'worker_process_timeout'


@pytest.mark.parametrize('timed_out', [False, True])
def test_owned_cleanup_keeps_actual_exit_and_task_outcome_separate(tmp_path, monkeypatch, timed_out):
    def fake_run(command, **kwargs):
        Path(command[command.index('--out') + 1]).write_text(json.dumps({
            'task_id': 'task', 'has_final_marker': not timed_out, 'timed_out': timed_out,
            'error': 'watchdog' if timed_out else '', 'tokens': {'input': 10, 'output': 1}}), encoding='utf-8')
        return SimpleNamespace(returncode=1, stderr=b'', committed_cleanup=True, cleanup_verified=True)
    monkeypatch.setattr(producer, 'run_worker_process', fake_run)
    result = producer.run_once({'task_id': 'task'}, tmp_path, 'run')
    assert result['exitCode'] == 1 and result['committedCleanup'] is True
    assert result['cleanupVerified'] is True
    assert result['infra'] is timed_out


def test_failure_replay_restores_canonical_attachment_identity(tmp_path, monkeypatch):
    predictions = tmp_path / 'predictions.jsonl'
    predictions.write_text(json.dumps({'task_id':'image-task','question':'old','has_final_marker':False})+'\n',encoding='utf-8')
    tasks = tmp_path / 'tasks.json'
    tasks.write_text(json.dumps([{'task_id':'image-task','Question':'canonical question','file_name':'image.png'}]),encoding='utf-8')
    monkeypatch.setattr(producer,'PRED_FULL',predictions)
    monkeypatch.setattr(producer,'GAIA_TASKS',tasks)
    monkeypatch.setattr(producer,'GAIA_FILES',tmp_path)
    with pytest.raises(ValueError,match='gaia_attachment_missing'):
        producer.load_candidates(1)
    (tmp_path/'image.png').write_bytes(b'canonical fixture')
    item=producer.load_candidates(1)[0]
    assert item['file_name']=='image.png' and item['Question']=='canonical question'


@pytest.mark.parametrize('failures', [0, 1, 3])
def test_producer_reports_actual_valid_repeats_and_infrastructure(tmp_path, monkeypatch, failures):
    output = tmp_path / 'result.json'
    monkeypatch.setattr(sys, 'argv', ['failure_stability.py', '--limit', '1', '--repeats', '3', '--out', str(output)])
    monkeypatch.setattr(producer, 'load_candidates', lambda *args: [{'task_id': 'synthetic', 'Question': 'Synthetic'}])
    outcomes = [{'infra': i < failures, 'error': 'watchdog' if i < failures else '',
                 'hasFinalMarker': False, 'tokens': 0 if i < failures else 10} for i in range(3)]
    monkeypatch.setattr(producer, 'run_once', lambda *args: outcomes.pop(0))
    result = producer.main()
    report = json.loads(output.read_text(encoding='utf-8'))
    assert report['ok'] is (failures == 0)
    assert result == (0 if failures == 0 else 1)
    assert report['infraBlocked'] == (1 if failures == 3 else 0)
    assert report['statusCounts']['infraBlocked'] == report['infraBlocked']
    assert 'infra_blocked' not in report['statusCounts']
    assert report['confidence'] == ('high' if failures == 0 else 'low')
    assert report['perTask'][0]['infraFailures'] == failures
    assert report['perTask'][0]['repeats'] == 3 - failures
    if failures == 3:
        assert report['failRateDistribution'] == {'min': None, 'median': None, 'max': None}
