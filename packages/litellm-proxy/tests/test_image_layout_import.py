"""custom_logger imports the SDK modules copied next to it, whatever the pod's PYTHONPATH.

The image copies ``nannos_model_capabilities.py`` and ``nannos_span_filter.py`` into
/etc/litellm beside custom_logger.py and sets ``PYTHONPATH=/etc/litellm``. LiteLLM loads the
callback by file path, which does not put that directory on ``sys.path`` — and in prod the
OpenTelemetry Python auto-instrumentation webhook replaced the pod's PYTHONPATH with its own
directories, so the unguarded import failed and the proxy would not start.

Run in a fresh interpreter: the in-process suite registers the module in ``sys.modules``,
which would hide exactly this failure.
"""

import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

_PKG = Path(__file__).resolve().parent.parent
_SDK = _PKG.parent / "ringier-a2a-sdk" / "ringier_a2a_sdk"


def test_custom_logger_loads_by_path_with_a_foreign_pythonpath(tmp_path):
    # The image layout: custom_logger and its SDK siblings in one directory.
    etc = tmp_path / "etc-litellm"
    etc.mkdir()
    shutil.copy(_PKG / "custom_logger.py", etc / "custom_logger.py")
    shutil.copy(_SDK / "model_capabilities.py", etc / "nannos_model_capabilities.py")
    shutil.copy(_SDK / "telemetry" / "span_filter.py", etc / "nannos_span_filter.py")

    # A stand-in for litellm's CustomLogger base class, on the only PYTHONPATH entry.
    stub = tmp_path / "stub" / "litellm" / "integrations"
    stub.mkdir(parents=True)
    (stub.parent / "__init__.py").write_text("")
    (stub / "__init__.py").write_text("")
    (stub / "custom_logger.py").write_text("class CustomLogger:\n    pass\n")

    # How LiteLLM's get_instance_fn loads a `module.attr` callback: by file path.
    code = textwrap.dedent(
        f"""
        import importlib.util
        spec = importlib.util.spec_from_file_location("custom_logger", {str(etc / "custom_logger.py")!r})
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        print("loaded", module.proxy_handler_instance.__class__.__name__)
        """
    )
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["PYTHONPATH"] = str(tmp_path / "stub")  # what a webhook leaves: not the callback's directory
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60
    )

    assert result.returncode == 0, result.stderr[-2000:]
    assert "loaded" in result.stdout


def _load_hook_by_path(tmp_path, *, wrapper_present: bool) -> subprocess.CompletedProcess:
    """Load nannos_mcp_auth the way LiteLLM loads `general_settings.custom_auth`: by file path,
    without registering the module in sys.modules (a dataclass with string annotations fails there)."""
    etc = tmp_path / "etc-litellm"
    etc.mkdir()
    shutil.copy(_PKG / "nannos_mcp_auth.py", etc / "nannos_mcp_auth.py")

    stub = tmp_path / "stub" / "litellm" / "proxy" / "auth"
    stub.mkdir(parents=True)
    for pkg in (stub.parent.parent, stub.parent, stub):
        (pkg / "__init__.py").write_text("")
    (stub.parent / "_types.py").write_text(
        "class _M:\n"
        "    def __init__(self, **kw): self.__dict__.update(kw)\n"
        "class UserAPIKeyAuth(_M): pass\n"
        "class LiteLLM_ObjectPermissionTable(_M): pass\n"
        "class LitellmUserRoles:\n    INTERNAL_USER = 'internal_user'\n"
        "class ProxyException(Exception): pass\n"
    )
    (stub / "user_api_key_auth.py").write_text(
        "enterprise_custom_auth = object()\n" if wrapper_present else "enterprise_custom_auth = None\n"
    )

    code = textwrap.dedent(
        f"""
        import importlib.util
        spec = importlib.util.spec_from_file_location("nannos_mcp_auth", {str(etc / "nannos_mcp_auth.py")!r})
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        print("loaded", module.user_api_key_auth.__name__)
        """
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("NANNOS_MCP_")}
    env["PYTHONPATH"] = str(tmp_path / "stub")
    env["NANNOS_MCP_JWT_ISSUER"] = "https://idp.test/realms/main"
    env["NANNOS_MCP_JWT_AUDIENCE"] = "nannos-llm-gateway"
    return subprocess.run(
        [sys.executable, "-c", code], check=False, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60
    )


def test_mcp_auth_hook_loads_by_path(tmp_path):
    result = _load_hook_by_path(tmp_path, wrapper_present=True)
    assert result.returncode == 0, result.stderr[-2000:]
    assert "loaded user_api_key_auth" in result.stdout


def test_mcp_auth_hook_refuses_to_load_where_none_would_not_fall_through(tmp_path):
    # Without LiteLLM's custom-auth wrapper, returning None would reject every LiteLLM key.
    result = _load_hook_by_path(tmp_path, wrapper_present=False)
    assert result.returncode != 0
    assert "custom-auth wrapper" in result.stderr
