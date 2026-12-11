"""Compatibility command for existing EvoHarness installations."""
from zale.__main__ import _load_runtime_environment, main

if __name__ == '__main__':
    _load_runtime_environment()
    raise SystemExit(main())
