"""Real subprocess checks: host credential canaries must not reach tools."""
import asyncio
import json
import os
import shlex
import subprocess
import sys

from agents.mcp_client import McpConnection
from agents.tools import _run_shell_async


def test_native_shell_does_not_inherit_host_credentials(monkeypatch):
    monkeypatch.setenv('AUDIT_HOST_SECRET_CANARY', 'synthetic-host-secret')
    argv = [sys.executable, '-c',
        "import os; print('LEAK' if 'AUDIT_HOST_SECRET_CANARY' in os.environ else 'CLEAN')"]
    command = subprocess.list2cmdline(argv) if os.name == 'nt' else shlex.join(argv)
    result = asyncio.run(_run_shell_async({'command': command, 'timeout': 30000}))
    assert result.exit_code == 0
    assert str(result).strip() == 'CLEAN'


def test_mcp_inherits_runtime_paths_and_only_explicit_configuration(monkeypatch, tmp_path):
    monkeypatch.setenv('AUDIT_HOST_SECRET_CANARY', 'synthetic-host-secret')
    output = tmp_path / 'child-state.json'
    script = (
        "import os,json,pathlib,time; "
        "pathlib.Path(os.environ['AUDIT_RESULT_PATH']).write_text(json.dumps({"
        "'leaked':'AUDIT_HOST_SECRET_CANARY' in os.environ,"
        "'explicit':os.environ.get('AUDIT_EXPLICIT'), 'path':bool(os.environ.get('PATH'))}));"
        "time.sleep(30)"
    )

    async def scenario():
        conn = McpConnection('canary', sys.executable, ['-c', script], env={
            'AUDIT_RESULT_PATH': str(output), 'AUDIT_EXPLICIT': 'configured'})
        await conn.connect()
        proc = conn._process
        try:
            for _ in range(300):
                if output.exists():
                    break
                await asyncio.sleep(0.1)
            assert output.exists(), 'MCP child did not start'
            assert json.loads(output.read_text()) == {
                'leaked': False, 'explicit': 'configured', 'path': True}
        finally:
            conn.close()
            await asyncio.wait_for(proc.wait(), 10)

    asyncio.run(scenario())
