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
        # 资料库对邀请制工作区按部署方决定开放（server.workspace 的 LIBRARY_API
        # 白名单）；访问控制不变：user_docs._scope 卡组织/空间，_access 卡
        # owner-only（管理员也不互读）。声明必须与路由一致——能力测试会实启
        # 应用对拍（tests/test_capability_route_agreement.py）。
        'documents': {'read': not demo,
                      'write': not demo,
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
