"""Host tokens are recognised by the nannos-embed-host scope (utils/embed_host)."""

import pytest

from console_backend.config import config
from console_backend.utils.embed_host import SOCKET_ROUTE, host_token_allowed_on, is_embed_host_token


def _claims(**extra) -> dict:
    return {"azp": config.oidc.client_id, "aud": ["cockpit-embed", config.oidc.client_id], **extra}


@pytest.mark.parametrize(
    "scope",
    [
        "nannos-embed-host",
        "profile nannos-embed-host email",
        ["nannos-embed-host"],  # a list of scope values
        ["profile", "nannos-embed-host"],
        ("profile email", "nannos-embed-host"),
        {"nannos-embed-host": True},  # an unreadable shape fails closed: the marker only restricts
        42,
    ],
)
def test_the_marker_scope_issued_to_the_console_is_a_host_token(scope):
    assert is_embed_host_token(_claims(scope=scope))


@pytest.mark.parametrize(
    "claims",
    [
        {"scope": "profile email"},
        {"scope": "nannos-embed-host-x profile"},  # a whole scope, not a prefix
        {"scope": ["profile", "nannos-embed-host-x"]},
        {"scope": "NANNOS-EMBED-HOST"},  # exact value
        {"scope": "nannos-embed-host,profile"},  # not a separator
        {"scope": ""},
        {"scope": None},
        {},
        {"scope": "nannos-embed-host", "azp": "slack-client"},
        {"scope": "nannos-embed-host", "azp": None},
    ],
)
def test_anything_else_is_not(claims):
    assert not is_embed_host_token(_claims(**claims))
    assert not is_embed_host_token(None)


def test_a_host_token_is_allowed_on_the_socket_and_no_unlisted_route():
    host = _claims(scope="nannos-embed-host")
    assert host_token_allowed_on(host, SOCKET_ROUTE)
    assert host_token_allowed_on(host, "/api/v1/files/upload")
    assert not host_token_allowed_on(host, "/api/v1/sub-agents")
    assert not host_token_allowed_on(host, None)
    assert host_token_allowed_on(_claims(scope="profile"), "/api/v1/sub-agents")
