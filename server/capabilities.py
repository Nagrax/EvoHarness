"""Runtime capabilities describe supported routes without granting access.

Every data endpoint must still authenticate and authorize its actual target.
"""
from __future__ import annotations


def runtime_capabilities(*, hosted: bool, managed: bool, demo: bool, principal=None) -> dict:
    authenticated = principal is not None
    admin = bool((principal or {}).get('admin'))
    host_runtime = not managed and not demo and (not hosted or admin)
    mode = ('public-demo' if demo else 'managed' if managed else
            'hosted-admin' if hosted and admin else 'hosted-member' if hosted else 'local')
    return {
        'version': 1,
        'mode': mode,
        'work': {'read': True, 'write': not demo},
        'documents': {'read': not managed and not demo,
                      'write': not managed and not demo,
                      'scope': 'principal-org-space' if authenticated else 'local'},
        'shared_chat': host_runtime,
        'personal_chat': bool(managed and authenticated and not demo),
        'attachments': host_runtime,
        'activity': host_runtime,
        'connectors': host_runtime,
        'local_skill_tools': host_runtime,
        'scoped_skills': not demo,
        'identity': None if demo or not principal else {
            'subject': principal.get('subject', ''),
            'tenant': principal.get('tenant', principal.get('tenant_id', '')),
            'org_ids': list(principal.get('org_ids') or []),
        },
    }
