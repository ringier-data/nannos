"""The voice agent's MCP client installs the lenient parse hooks on import.

Without them a tool with a non-object output schema / structured content (spec-invalid
but seen in the wild) fails on every call; see ``ringier_a2a_sdk.utils.mcp_compat``.
Imported in a fresh interpreter so nothing else in the test session can mask a
missing call.
"""

from __future__ import annotations

import subprocess
import sys

_CHECK = (
    "import voice_agent.agent\n"
    "from ringier_a2a_sdk.utils.mcp_compat import is_mcp_compat_installed\n"
    "raise SystemExit(0 if is_mcp_compat_installed() else 1)\n"
)


def test_importing_the_agent_installs_mcp_compat():
    done = subprocess.run([sys.executable, "-c", _CHECK], check=False, capture_output=True, timeout=120)
    assert done.returncode == 0, done.stderr.decode()[-2000:]
