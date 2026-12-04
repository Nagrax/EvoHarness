"""Shared selection and trust boundaries for stability observations."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path


def order_artifacts(paths):
    """Use observation time, with a deterministic name tie-breaker."""
    return sorted(paths, key=lambda path: (path.stat().st_mtime_ns, path.name))


def assess_observation(data):
    result = {'artifactValid': False, 'learningEligible': False,
              'releaseBlocking': True, 'budgetLimited': False,
              'infraFailures': 0, 'infraBlocked': 0, 'reason': 'invalid_artifact'}
    if not isinstance(data, dict):
        return result
    tasks = data.get('perTask')
    if not isinstance(tasks, list) or not tasks or not all(isinstance(t, dict) for t in tasks):
        return result
    try:
        failures = [t.get('infraFailures', 0) for t in tasks]
        blocked = data.get('infraBlocked', 0)
        summary = data.get('statusCounts') or {}
        summary_blocked = summary.get('infraBlocked', 0) if isinstance(summary, dict) else 0
        repeats = [t.get('repeats', 0) for t in tasks]
        if any(type(n) is not int or n < 0 for n in [blocked, summary_blocked, *failures, *repeats]):
            return result
        blocked = max(blocked, summary_blocked,
                      sum(t.get('status') == 'infra_blocked' for t in tasks))
        ids = [t.get('taskId') for t in tasks]
        if any(not isinstance(i, str) or not i for i in ids) or len(set(ids)) != len(ids):
            return result
        if any(t.get('status') not in {'stable', 'flaky', 'disappeared', 'infra_blocked'}
               for t in tasks):
            return result
        if 'tasks' in data and data['tasks'] != len(tasks):
            return result
        result.update(artifactValid=True, infraFailures=sum(failures), infraBlocked=blocked)
        contaminated = (data.get('ok') is False or blocked > 0 or sum(failures) > 0
                        or any(t.get('errors') for t in tasks))
        # A completed, owned worker that reached its experimental budget is an
        # observation, not proof of a product regression. Other failures retain
        # the hard gate; missing cleanup/output evidence is never excused.
        faults = []
        complete_faults = True
        for task, count, repeated in zip(tasks, failures, repeats):
            outcomes = task.get('runOutcomes', [])
            if not isinstance(outcomes, list) or not all(isinstance(r, dict) for r in outcomes):
                return {**result, 'artifactValid': False, 'reason': 'invalid_outcomes'}
            if outcomes and (len(outcomes) != repeated + count
                             or any(type(r.get('infra')) is not bool
                                    or not isinstance(r.get('error'), str)
                                    or type(r.get('exitCode')) is not int
                                    or (not r['infra'] and (r.get('error') or
                                        (r['exitCode'] != 0 and not r.get('committedCleanup'))))
                                    for r in outcomes)):
                return {**result, 'artifactValid': False, 'reason': 'invalid_outcomes'}
            task_faults = [r for r in outcomes if r.get('infra') is True]
            if len(task_faults) != count:
                complete_faults = False
            faults.extend(task_faults)
        budget_only = contaminated and bool(faults) and complete_faults and all(
            re.fullmatch(r'watchdog: task exceeded [0-9]+s, abandoned', r.get('error', ''))
            and type(r.get('cleanupVerified')) is bool
            and type(r.get('exitCode')) is int
            and (r.get('exitCode') == 0 or r.get('committedCleanup') is True)
            for r in faults)
        if contaminated:
            result.update(releaseBlocking=not budget_only, budgetLimited=bool(budget_only),
                          reason='experimental_budget' if budget_only else 'infrastructure_failure')
            return result
        eligible = (data.get('confidence') == 'high'
                    and all(t.get('confidence') == 'high' and n >= 3
                            and not t.get('errors') for t, n in zip(tasks, repeats)))
        result.update(releaseBlocking=False, learningEligible=eligible,
                      reason='qualified' if eligible else 'insufficient_confidence')
        return result
    except (TypeError, ValueError):
        return result


def read_observation(path: Path):
    try:
        raw = path.read_bytes()
        data = json.loads(raw.decode('utf-8'))
    except (OSError, ValueError, UnicodeError):
        return {}, assess_observation(None), None
    return (data if isinstance(data, dict) else {}, assess_observation(data),
            hashlib.sha256(raw).hexdigest())
