"""Runtime capabilities describe supported routes without granting access.

Every data endpoint must still authenticate and authorize its actual target.
"""
from __future__ import annotations


def runtime_capabilities(*, hosted: bool, managed: bool, demo: bool, principal=None) -> dict:
    authenticated = bool(principal)
    admin = bool((principal or {}).get('admin'))
    host_runtime = not managed and not demo and (not hosted or admin)
    mode = ('public-demo' if demo else 'managed' if managed else
            'hosted-admin' if hosted and admin else 'hosted-member' if hosted else 'local')
    # 工作区账号有自己的资料库（本人文档）和只读连接器目录（Linger 的资料库、
    # 连接器两个板块对每个账号都开放）；宿主共享历史、附件、活动仍不开放。
    account_library = managed and authenticated and not demo
    return {
        'version': 1,
        'mode': mode,
        'work': {'read': True, 'write': not demo},
        'documents': {'read': (not managed and not demo) or account_library,
                      'write': (not managed and not demo) or account_library,
                      'scope': 'principal-org-space' if authenticated else 'local'},
        'shared_chat': host_runtime,
        'personal_chat': bool(managed and authenticated and not demo),
        'attachments': host_runtime,
        'activity': host_runtime,
        'connectors': host_runtime or account_library,
        'local_skill_tools': host_runtime,
        'scoped_skills': not demo,
        'identity': None if demo or not principal else {
            'subject': principal.get('subject', ''),
            'tenant': principal.get('tenant', principal.get('tenant_id', '')),
            'org_ids': list(principal.get('org_ids') or []),
        },
    }
