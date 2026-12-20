"""Explicit controls for offline peers, never a production allowlist or launcher."""

import os
import sys
from pathlib import Path
from unittest.mock import patch

from agy_provider.process import spawn


_ROOT = Path(__file__).resolve().parent
_FIXTURES = {_ROOT / "fake_cli.py", _ROOT / "fake_tool_cli.py"}
_CONTROLS = ("AGY_TEST_LOG", "AGY_SCENARIO_FILE", "AGY_TEST_TOOL_IMAGE", "FAKE_CLI_RESUME_MODE",
             "AGY_TEST_TOOL_ROUNDS", "AGY_TEST_REPEAT_REMOVED_TOOL")


def fake_cli_controls():
    async def launch(argv, cwd=None, *, env=None):
        if (len(argv) >= 2 and argv[0] == sys.executable
                and Path(argv[1]).resolve() in _FIXTURES):
            # Only test-defined scenario selection and log locations. All
            # other inputs still come from the production allowlist.
            env = {**(env or {}), **{key: os.environ[key] for key in _CONTROLS
                                    if key in os.environ}}
        return await spawn(argv, cwd, env=env)

    return patch("agy_provider.transport.spawn", new=launch)

