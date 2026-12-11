"""Read legacy configuration and state without moving or duplicating user data."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Mapping


def env_get(name: str, default=None, *, env: Mapping[str, str] | None = None):
    """Explicit ZALE values, including empty values, win over legacy aliases."""
    values = os.environ if env is None else env
    if name in values:
        return values[name]
    legacy = name.replace('ZALE_', 'EVOHARNESS_')
    return values.get(legacy, default)


def state_root(base: str | Path) -> Path:
    """New installs use .zale; existing installs keep their original state root.

    Never create a directory or copy a vault as a side effect of resolving it.
    Operators can move the complete old root while all processes are stopped.
    """
    base = Path(base)
    current, legacy = base / '.zale', base / '.evoharness'
    return legacy if legacy.exists() and not current.exists() else current
