"""The orchestrator URL test: parsed scheme, exact host and port, no userinfo (utils/orchestrator_url)."""

from unittest.mock import patch

import httpx
import pytest

from console_backend.utils import orchestrator_url as ou

REMOTE = "orchestrator.example.com"


def _remote(monkeypatch):
    monkeypatch.setattr(ou.config.orchestrator, "base_domain", REMOTE)
    monkeypatch.setattr(ou.config.orchestrator, "environment", "prod")


def _local(monkeypatch):
    monkeypatch.setattr(ou.config.orchestrator, "base_domain", "localhost:10001")
    monkeypatch.setattr(ou.config.orchestrator, "environment", "local")


@pytest.mark.parametrize(
    "url",
    [
        "https://orchestrator.example.com",
        "https://orchestrator.example.com/",
        "https://orchestrator.example.com/.well-known/agent-card.json",
        "https://orchestrator.example.com:443/a2a",
        "https://ORCHESTRATOR.Example.COM/x",
        httpx.URL("https://orchestrator.example.com/x"),
    ],
)
def test_the_configured_orchestrator_matches(monkeypatch, url):
    _remote(monkeypatch)
    assert ou.is_orchestrator_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://orchestrator.example.com.attacker.tld/",  # suffix: the prefix test passed this
        "https://orchestrator.example.com@attacker.tld/",  # userinfo: the prefix test passed this
        "https://user:pass@orchestrator.example.com/",  # userinfo on the right host
        "https://orchestrator.example.com:8443/",
        "https://orchestrator.example.com:80/",
        "http://orchestrator.example.com/",
        "https://orchestrator.example.com./",  # a trailing dot is another host name
        "https://orchéstrator.example.com/",  # IDN look-alike
        "https://xn--orchstrator-feb.example.com/",
        "https://evil.example.com/orchestrator.example.com",
        "https://0.0.0.0:443/",  # local hosts only for a local orchestrator
        "https://localhost/",
        "orchestrator.example.com",
        "",
        "not a url at all ::",
    ],
)
def test_anything_else_does_not(monkeypatch, url):
    _remote(monkeypatch)
    assert not ou.is_orchestrator_url(url)


@pytest.mark.parametrize("url", ["http://localhost:10001/x", "http://127.0.0.1:10001", "http://0.0.0.0:10001/a2a"])
def test_a_local_orchestrator_matches_its_local_hosts_on_its_port(monkeypatch, url):
    _local(monkeypatch)
    assert ou.is_orchestrator_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "http://0.0.0.0:9999/",
        "http://localhost:10002/",
        "http://localhost.attacker.tld:10001/",
        "http://localhost:10001@attacker.tld/",
        "https://localhost:10001/",
        "http://10.0.0.5:10001/",
    ],
)
def test_the_local_allowance_is_strict(monkeypatch, url):
    _local(monkeypatch)
    assert not ou.is_orchestrator_url(url)


def test_no_configured_orchestrator_matches_nothing(monkeypatch):
    monkeypatch.setattr(ou.config.orchestrator, "base_domain", "")
    assert ou.orchestrator_url() == ""
    assert not ou.is_orchestrator_url("https://orchestrator.example.com/")


def test_the_url_is_the_one_the_frontend_config_serves(monkeypatch):
    from console_backend.config import FrontendConfig

    for domain in (REMOTE, "localhost:10001"):
        monkeypatch.setattr(ou.config.orchestrator, "base_domain", domain)
        served = FrontendConfig().build_response(oidc_issuer="", orchestrator_base_domain=domain)["orchestratorUrl"]
        assert ou.orchestrator_url() == served


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url", ["https://orchestrator.example.com.attacker.tld/x", "https://orchestrator.example.com@attacker.tld/x"]
)
async def test_the_auth_flow_never_sends_the_users_token_to_a_look_alike(monkeypatch, url):
    from console_backend.middleware.orchestrator_auth import OrchestratorAuth

    _remote(monkeypatch)
    auth = OrchestratorAuth(
        user_token="user-token",
        session_id="s",
        session_service=None,
        oauth_service=None,
        cookie_cache=None,
    )
    with patch.object(auth, "_apply_auth_headers") as apply:
        flow = auth.async_auth_flow(httpx.Request("GET", url))
        request = await flow.__anext__()
    apply.assert_not_called()
    assert "authorization" not in request.headers and "cookie" not in request.headers
