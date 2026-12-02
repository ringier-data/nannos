"""Every agent-common module that opens MCP client sessions installs the lenient parse hooks.

Without them a tool with a non-object output schema / structured content (spec-invalid
but seen in the wild) fails on every call; see ``ringier_a2a_sdk.utils.mcp_compat``.
Each module is imported in a fresh interpreter, so one module's install cannot mask
another's missing call.
"""

from __future__ import annotations

import subprocess
import sys

import pytest

_CHECK = (
    "import {module}\n"
    "from ringier_a2a_sdk.utils.mcp_compat import is_mcp_compat_installed\n"
    "raise SystemExit(0 if is_mcp_compat_installed() else 1)\n"
)


@pytest.mark.parametrize(
    "module",
    [
        "agent_common.core.tool_catalogue",
        "agent_common.core.catalogue_ingest",
        "agent_common.agents.dynamic_agent",
    ],
)
def test_importing_the_module_installs_mcp_compat(module: str):
    done = subprocess.run(
        [sys.executable, "-c", _CHECK.format(module=module)], check=False, capture_output=True, timeout=120
    )
    assert done.returncode == 0, done.stderr.decode()[-2000:]
