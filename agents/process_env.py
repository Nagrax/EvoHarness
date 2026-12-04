"""Minimal inherited environment for native tools and MCP subprocesses.

Explicit MCP configuration is a deployment trust boundary. Host credentials are
never inherited implicitly; this does not isolate the host filesystem.
"""
from __future__ import annotations

import os
from collections.abc import Mapping

_INHERITED = frozenset({
    'PATH', 'PATHEXT', 'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'SYSTEMDRIVE',
    'TEMP', 'TMP', 'TMPDIR', 'HOME', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA',
    'PROGRAMFILES', 'PROGRAMFILES(X86)', 'PROGRAMDATA',
    'LANG', 'LC_ALL', 'LC_CTYPE', 'TERM', 'TZ',
    'PYTHONIOENCODING', 'PYTHONUTF8', 'PYTHONDONTWRITEBYTECODE',
})


def child_environment(explicit: Mapping[str, str] | None = None) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key.upper() in _INHERITED}
    if explicit:
        env.update(explicit)
    return env
