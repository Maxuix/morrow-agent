"""Exercise CLI parsing and imports in clean processes."""

import json
import os
import subprocess
import sys

import pytest

_ENTRY = """
import atexit
import json
import sys

sys.argv[0] = "morrow"
atexit.register(lambda: print("LOADED=" + json.dumps(sorted(sys.modules)), file=sys.stderr))
from morrow.interfaces.cli import main
main()
"""

_HEAVY_MODULES = (
    "morrow.bootstrap",
    "morrow.adapters.state.journal",
    "morrow.application.orchestrator",
    "morrow.application.workflows",
    "morrow.interfaces.headless_cli",
    "morrow.interfaces.headless_diagnostics",
    "morrow.interfaces.terminal",
    "morrow.server",
    "mcp",
    "openai",
    "prompt_toolkit",
    "uvicorn",
)


@pytest.mark.parametrize(
    ("args", "completion", "expected"),
    [
        (("--help",), False, ("run", "workflow", "serve", "gui")),
        (("workflow", "run", "--help"), False, ("Usage:", "--help")),
        (("run", "--help"), False, ("--workspace", "--diagnostic-log")),
        (("serve", "--help"), False, ("--bind", "--port")),
        (("gui", "--help"), False, ("--no-browser", "--port")),
        ((), True, ("workspace", "workflow")),
        (("provider", "presets"), False, ("volcengine",)),
    ],
)
def test_cli_help_completion_and_presets_skip_runtime_imports(args, completion, expected):
    env = {**os.environ, "NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "100"}
    env.pop("_MORROW_COMPLETE", None)
    if completion:
        env.update(_MORROW_COMPLETE="complete_bash", COMP_WORDS="morrow work", COMP_CWORD="1")

    result = subprocess.run(
        [sys.executable, "-c", _ENTRY, *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert all(text in result.stdout for text in expected), result.stdout
    if completion:
        assert result.stdout.splitlines() == list(expected)
    marker, _, modules_json = result.stderr.strip().rpartition("LOADED=")
    assert marker == ""
    modules = json.loads(modules_json)
    loaded = {
        root
        for root in _HEAVY_MODULES
        if any(module == root or module.startswith(root + ".") for module in modules)
    }
    assert not loaded
