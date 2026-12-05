"""Shared test fixtures for agent-runner."""

import pytest


@pytest.fixture(autouse=True)
def _console_bearer_passthrough(request, monkeypatch):
    """Calls to the console exchange the caller's token for the console's audience
    (``AgentRunner._console_bearer``), which needs an OIDC client. Tests get a marked token
    back (``console:<token>``), so a console call that skips the exchange shows up as the raw
    token; ``test_console_bearer`` runs the real exchange."""
    if request.node.get_closest_marker("real_console_bearer"):
        return
    from agent.core import AgentRunner

    async def passthrough(self, user_access_token: str) -> str:
        return f"console:{user_access_token}"

    monkeypatch.setattr(AgentRunner, "_console_bearer", passthrough)


def pytest_configure(config):
    config.addinivalue_line("markers", "real_console_bearer: run AgentRunner._console_bearer unstubbed")
