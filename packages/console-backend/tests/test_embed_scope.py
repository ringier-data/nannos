"""Embed scope (ADR-0006): the token's azp binding — made at connect and stamped on the
socket session — decides the execute-only target and the conversation scope. The client's
own claims are never trusted for either."""

import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from console_backend.models.socket_session import SocketSession
from console_backend.services.embed_binding_service import EmbedBindingService

NOW = datetime(2026, 9, 8, 12, 0, tzinfo=timezone.utc)


def _session(bound: int | None) -> SocketSession:
    return SocketSession(
        socket_id="socket:s1",
        user_id="user-1",
        http_session_id="h1",
        embedded_sub_agent_id=bound,
    )


def test_apply_embed_scope_bound_connection_overrides_client_claim():
    import app as app_module

    metadata = {
        "executeOnlySubAgentId": 99,
        "subAgentId": 98,
        "pageContext": {"campaignId": 1},
    }
    assert app_module._apply_embed_scope(metadata, _session(20)) == 20
    assert metadata["executeOnlySubAgentId"] == 20
    assert "subAgentId" not in metadata
    assert metadata["pageContext"] == {"campaignId": 1}  # everything else untouched


def test_apply_embed_scope_unbound_connection_drops_client_claim():
    import app as app_module

    metadata = {"executeOnlySubAgentId": 99, "subAgentId": 98}
    assert app_module._apply_embed_scope(metadata, _session(None)) is None
    assert "executeOnlySubAgentId" not in metadata and "subAgentId" not in metadata


def _embed_service(bound_client_ids: dict[str, int], bind_result) -> EmbedBindingService:
    """A real service — so the socket path runs the real candidate logic — whose binding
    table lookup answers from *bound_client_ids*."""
    service = EmbedBindingService(
        sub_agent_service=MagicMock(),
        user_service=MagicMock(),
        session_factory=MagicMock(),
        client=MagicMock(),
        repository=MagicMock(),
    )
    service.sub_agent_id_for_azp = AsyncMock(side_effect=lambda azp, db=None: bound_client_ids.get(azp))
    service.bind_connection = bind_result
    return service


def _token_path_mocks(
    *,
    azp: str | None,
    bind_result,
    existing_user=True,
    aud: str | list[str] | None = None,
    bound_client_ids: dict[str, int] | None = None,
    scope: str | None = None,
):
    claims = {"sub": "sub-1", "email": "e@x", "exp": time.time() + 600}
    if scope is not None:
        claims["scope"] = scope
    if azp is not None:
        claims["azp"] = azp
    if aud is not None:
        claims["aud"] = aud
    validator = MagicMock()
    validator.validate = AsyncMock(return_value=claims)

    db = MagicMock()
    db.commit = AsyncMock()
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=db)
    cm.__aexit__ = AsyncMock(return_value=False)
    factory = MagicMock(return_value=cm)

    user = SimpleNamespace(id="user-1")
    sio = MagicMock()
    sio.app_instance.state.user_service.get_user_by_sub = AsyncMock(
        return_value=user if existing_user else None
    )
    sio.app_instance.state.user_service.upsert_user = AsyncMock(return_value=user)
    sio.app_instance.state.embed_binding_service = _embed_service(
        bound_client_ids if bound_client_ids is not None else {"nannos-embedded": 20}, bind_result
    )
    sio.app_instance.state.session_service.create_session = AsyncMock(
        return_value="stored-1"
    )
    return validator, factory, db, user, sio


@pytest.mark.asyncio
async def test_token_path_binds_azp_and_activates_user():
    import app as app_module

    from console_backend.config import config

    bind = AsyncMock(return_value=20)
    validator, factory, db, user, sio = _token_path_mocks(
        azp="nannos-embedded", aud=[config.oidc.client_id], bind_result=bind  # a host client's token names the console
    )
    with (
        patch(
            "console_backend.utils.jwt_validators.get_jwt_validator",
            return_value=validator,
        ),
        patch("app.get_async_session_factory", return_value=factory),
        patch("app.sio", sio),
    ):
        result = await app_module._resolve_socket_user_via_token("a.jwt")

    assert result == app_module._SocketTokenAuth(
        http_session_id="stored-1", embedded_sub_agent_id=20
    )
    bind.assert_awaited_once()
    assert bind.await_args.kwargs == {"user": user, "azp": "nannos-embedded"}
    db.commit.assert_awaited()  # the activation row must land


@pytest.mark.asyncio
async def test_token_path_binds_a_broker_minted_token_by_its_audience():
    """A token the broker minted for a host carries console-backend's own client as azp
    and, in aud, the host's client id together with the console's own (so it passes the
    plain audience rule), marked by the nannos-embed-host scope. The host id is what the
    binding is keyed by, and the socket is an embed route."""
    import app as app_module
    from console_backend.config import config

    bind = AsyncMock(return_value=21)
    validator, factory, db, user, sio = _token_path_mocks(
        azp=config.oidc.client_id,
        aud=["cockpit-embed", config.oidc.client_id, "account"],
        scope="nannos-embed-host profile email",
        bind_result=bind,
        bound_client_ids={"cockpit-embed": 21},
    )
    with (
        patch(
            "console_backend.utils.jwt_validators.get_jwt_validator",
            return_value=validator,
        ),
        patch("app.get_async_session_factory", return_value=factory),
        patch("app.sio", sio),
    ):
        result = await app_module._resolve_socket_user_via_token("a.jwt")

    assert result == app_module._SocketTokenAuth(http_session_id="stored-1", embedded_sub_agent_id=21)
    assert bind.await_args.kwargs == {"user": user, "azp": "cockpit-embed"}
    db.commit.assert_awaited()


@pytest.mark.asyncio
async def test_token_path_ignores_aud_on_a_token_another_client_minted():
    """Only console-backend can mint a token whose azp is its own client; a token of any
    other client is bound by its azp alone, whatever its aud says."""
    import app as app_module

    from console_backend.config import config

    bind = AsyncMock(return_value=21)
    validator, factory, db, _, sio = _token_path_mocks(
        azp="slack-client",
        aud=["cockpit-embed", config.oidc.client_id],  # meant for this backend, so it connects
        bind_result=bind,
        bound_client_ids={"cockpit-embed": 21},
    )
    with (
        patch(
            "console_backend.utils.jwt_validators.get_jwt_validator",
            return_value=validator,
        ),
        patch("app.get_async_session_factory", return_value=factory),
        patch("app.sio", sio),
    ):
        result = await app_module._resolve_socket_user_via_token("a.jwt")

    assert result is not None and result.embedded_sub_agent_id is None
    bind.assert_not_awaited()


@pytest.mark.asyncio
async def test_token_path_unbound_azp_connects_unbound():
    import app as app_module

    from console_backend.config import config

    bind = AsyncMock(return_value=None)
    validator, factory, db, _, sio = _token_path_mocks(
        azp="agent-console", aud=[config.oidc.client_id], bind_result=bind
    )
    with (
        patch(
            "console_backend.utils.jwt_validators.get_jwt_validator",
            return_value=validator,
        ),
        patch("app.get_async_session_factory", return_value=factory),
        patch("app.sio", sio),
    ):
        result = await app_module._resolve_socket_user_via_token("a.jwt")

    assert result == app_module._SocketTokenAuth(
        http_session_id="stored-1", embedded_sub_agent_id=None
    )
    db.commit.assert_not_awaited()  # nothing to persist for an existing, unbound user


@pytest.mark.asyncio
async def test_token_path_binding_failure_does_not_reject_the_login():
    import app as app_module

    from console_backend.config import config

    bind = AsyncMock(side_effect=RuntimeError("db hiccup"))
    validator, factory, _, _, sio = _token_path_mocks(
        azp="nannos-embedded", aud=[config.oidc.client_id], bind_result=bind
    )
    with (
        patch(
            "console_backend.utils.jwt_validators.get_jwt_validator",
            return_value=validator,
        ),
        patch("app.get_async_session_factory", return_value=factory),
        patch("app.sio", sio),
    ):
        result = await app_module._resolve_socket_user_via_token("a.jwt")

    assert result is not None and result.embedded_sub_agent_id is None
    sio.app_instance.state.session_service.create_session.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["enforce", "report"])
async def test_token_path_refuses_an_unbound_token_meant_for_another_audience(monkeypatch, mode):
    """Like every REST Bearer path: a token another client obtained for the user, bound to no
    embedded agent, is refused before a user row is written (report mode logs and connects)."""
    import app as app_module
    from console_backend.config import config

    monkeypatch.setattr(config.oidc, "bearer_audience_mode", mode)
    bind = AsyncMock(return_value=None)
    validator, factory, _, _, sio = _token_path_mocks(
        azp="orchestrator", aud=["orchestrator"], bind_result=bind, existing_user=False, bound_client_ids={}
    )
    with (
        patch("console_backend.utils.jwt_validators.get_jwt_validator", return_value=validator),
        patch("app.get_async_session_factory", return_value=factory),
        patch("app.sio", sio),
    ):
        result = await app_module._resolve_socket_user_via_token("a.jwt")

    if mode == "enforce":
        assert result is None
        sio.app_instance.state.user_service.upsert_user.assert_not_awaited()
    else:
        assert result is not None and result.embedded_sub_agent_id is None


@pytest.mark.asyncio
async def test_token_path_a_failed_binding_lookup_rolls_back_and_judges_by_audience():
    """The lookup runs on the session the user upsert uses: a failure is rolled back, and a
    token meant for this backend still connects (unbound)."""
    import app as app_module
    from console_backend.config import config

    validator, factory, db, _, sio = _token_path_mocks(
        azp="nannos-embedded", aud=[config.oidc.client_id], bind_result=AsyncMock(return_value=20)
    )
    db.rollback = AsyncMock()
    sio.app_instance.state.embed_binding_service.bound_sub_agent_for_claims = AsyncMock(side_effect=RuntimeError("sql"))
    with (
        patch("console_backend.utils.jwt_validators.get_jwt_validator", return_value=validator),
        patch("app.get_async_session_factory", return_value=factory),
        patch("app.sio", sio),
    ):
        result = await app_module._resolve_socket_user_via_token("a.jwt")

    db.rollback.assert_awaited_once()
    assert result is not None and result.embedded_sub_agent_id is None


@pytest.mark.asyncio
async def test_token_path_refuses_an_id_token():
    """An ID token (it travels in logout redirects) must never open a socket session."""
    import app as app_module
    from console_backend.config import config

    validator, factory, _, _, sio = _token_path_mocks(
        azp="agent-console", aud=[config.oidc.client_id], bind_result=AsyncMock(return_value=None)
    )
    validator.validate.return_value["typ"] = "ID"
    with (
        patch("console_backend.utils.jwt_validators.get_jwt_validator", return_value=validator),
        patch("app.get_async_session_factory", return_value=factory),
        patch("app.sio", sio),
    ):
        assert await app_module._resolve_socket_user_via_token("a.jwt") is None
    sio.app_instance.state.user_service.upsert_user.assert_not_awaited()


@pytest.mark.asyncio
async def test_token_path_a_binding_no_longer_admits_a_token_for_another_audience():
    """A host client's token that does not name the console is refused even when its client
    has an embed binding: the socket follows exactly the REST rule."""
    import app as app_module

    bind = AsyncMock(return_value=20)
    validator, factory, _, _, sio = _token_path_mocks(
        azp="nannos-embedded", aud=["some-host"], bind_result=bind, existing_user=False
    )
    with (
        patch("console_backend.utils.jwt_validators.get_jwt_validator", return_value=validator),
        patch("app.get_async_session_factory", return_value=factory),
        patch("app.sio", sio),
    ):
        assert await app_module._resolve_socket_user_via_token("a.jwt") is None
    sio.app_instance.state.user_service.upsert_user.assert_not_awaited()
    bind.assert_not_awaited()


@pytest.mark.asyncio
async def test_token_path_refuses_a_single_audience_host_token_in_enforce():
    """A host token minted before the dual-audience mint names only the host: refused on the
    socket like on REST, even though the host is bound."""
    import app as app_module
    from console_backend.config import config

    validator, factory, _, _, sio = _token_path_mocks(
        azp=config.oidc.client_id,
        aud=["cockpit-embed"],
        bind_result=AsyncMock(return_value=21),
        bound_client_ids={"cockpit-embed": 21},
        existing_user=False,
    )
    with (
        patch("console_backend.utils.jwt_validators.get_jwt_validator", return_value=validator),
        patch("app.get_async_session_factory", return_value=factory),
        patch("app.sio", sio),
        patch.object(config.oidc, "bearer_audience_mode", "enforce"),
    ):
        assert await app_module._resolve_socket_user_via_token("a.jwt") is None
    sio.app_instance.state.user_service.upsert_user.assert_not_awaited()


def _conv(conversation_id: str, metadata: dict) -> SimpleNamespace:
    return SimpleNamespace(
        conversation_id=conversation_id,
        user_id="user-1",
        started_at=NOW,
        last_message_at=NOW,
        status="active",
        metadata=metadata,
        title=conversation_id,
        agent_url=None,
        sub_agent_config_hash=None,
    )


async def _list_conversations(bound: int | None, query_param: str | None):
    from console_backend.routers import conversation_router as cr

    conversations = [
        _conv("mine", {"embedded_sub_agent_id": "20"}),
        _conv("console", {}),
        _conv("other-app", {"embedded_sub_agent_id": "7"}),
    ]
    request = MagicMock()
    request.app.state.conversation_service.get_conversations_by_user_id = AsyncMock(
        return_value=conversations
    )
    request.app.state.embed_binding_service.sub_agent_id_for_token_claims = AsyncMock(
        return_value=bound
    )
    with patch.object(
        cr, "get_token_claims_from_request", AsyncMock(return_value={"azp": "some-client"})
    ):
        out = await cr.get_conversations_by_user(
            request,
            user_id=None,
            limit=20,
            sub_agent_config_hash=None,
            exclude_playground=False,
            embedded_sub_agent_id=query_param,
            search=None,
            user=SimpleNamespace(id="user-1"),
        )
    return [c["conversation_id"] for c in out["conversations"]]


@pytest.mark.asyncio
async def test_conversation_list_scope_comes_from_the_bound_token():
    # A bound token sees only its own app's conversations, whatever the query string claims.
    assert await _list_conversations(bound=20, query_param="7") == ["mine"]
    assert await _list_conversations(bound=20, query_param=None) == ["mine"]


@pytest.mark.asyncio
async def test_conversation_list_unbound_token_keeps_the_query_parameter():
    assert await _list_conversations(bound=None, query_param="7") == ["other-app"]
    assert await _list_conversations(bound=None, query_param=None) == [
        "mine",
        "console",
        "other-app",
    ]


# --------------------------------------------------- the handshake's agent label


def _label_mocks(binding, sub_agent=None):
    db = MagicMock()
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=db)
    cm.__aexit__ = AsyncMock(return_value=False)
    factory = MagicMock(return_value=cm)
    sio = MagicMock()
    sio.app_instance.state.embed_binding_service.get_binding = AsyncMock(
        return_value=binding
    )
    sio.app_instance.state.sub_agent_service.get_sub_agent_by_id = AsyncMock(
        return_value=sub_agent
    )
    return factory, sio


async def _label_for(session, binding, sub_agent=None):
    import app as app_module

    factory, sio = _label_mocks(binding, sub_agent)
    with (
        patch("app.get_async_session_factory", return_value=factory),
        patch("app.sio", sio),
    ):
        return await app_module._embedded_agent_info(session)


@pytest.mark.asyncio
async def test_handshake_names_the_bound_agent_as_its_host_published_it():
    """The A2A card in the same handshake names the ORCHESTRATOR; a host page must not
    label its assistant with that, and must not have to guess from its own origin."""
    binding = SimpleNamespace(
        revision="abc123def4567890",
        agent=SimpleNamespace(
            name="Alloy AI Assistant",
            description="Helps with campaigns.",
            organization="Ringier Advertising",
        ),
    )
    assert await _label_for(_session(20), binding) == {
        "subAgentId": "20",
        "name": "Alloy AI Assistant",
        "description": "Helps with campaigns.",
        "organization": "Ringier Advertising",
        "revision": "abc123def4567890",
    }


@pytest.mark.asyncio
async def test_handshake_omits_the_label_for_console_and_unbound_connections():
    assert await _label_for(_session(None), None) is None


@pytest.mark.asyncio
async def test_handshake_falls_back_to_the_row_name_before_the_first_sync():
    """Bound but never synced (an unreachable host): the derived row name is
    hyphenated, but it still beats labelling the page 'Orchestrator Agent'."""
    binding = SimpleNamespace(revision=None, agent=None)
    row = SimpleNamespace(name="Alloy-AI-Assistant")
    assert await _label_for(_session(20), binding, row) == {
        "subAgentId": "20",
        "name": "Alloy-AI-Assistant",
    }


@pytest.mark.asyncio
async def test_handshake_label_failure_never_breaks_the_handshake():
    import app as app_module

    factory, sio = _label_mocks(None)
    sio.app_instance.state.embed_binding_service.get_binding = AsyncMock(
        side_effect=RuntimeError("database is down")
    )
    with (
        patch("app.get_async_session_factory", return_value=factory),
        patch("app.sio", sio),
    ):
        assert await app_module._embedded_agent_info(_session(20)) is None


# -- a host token without a resolved binding is refused (never connected unbound)


async def _host_socket(*, bound_client_ids, bind_result, lookup_error=False, existing_user=True):
    import app as app_module
    from console_backend.config import config

    validator, factory, db, _, sio = _token_path_mocks(
        azp=config.oidc.client_id,
        aud=["cockpit-embed", config.oidc.client_id],
        scope="nannos-embed-host profile",
        bind_result=bind_result,
        bound_client_ids=bound_client_ids,
        existing_user=existing_user,
    )
    db.rollback = AsyncMock()
    if lookup_error:
        sio.app_instance.state.embed_binding_service.sub_agent_id_for_azp = AsyncMock(side_effect=RuntimeError("db"))
    with (
        patch("console_backend.utils.jwt_validators.get_jwt_validator", return_value=validator),
        patch("app.get_async_session_factory", return_value=factory),
        patch("app.sio", sio),
    ):
        result = await app_module._resolve_socket_user_via_token("a.jwt")
    return result, sio


@pytest.mark.asyncio
async def test_a_host_token_whose_host_is_not_bound_is_refused():
    result, sio = await _host_socket(bound_client_ids={}, bind_result=AsyncMock(), existing_user=False)
    assert result is None
    sio.app_instance.state.user_service.upsert_user.assert_not_awaited()  # refused before any write
    sio.app_instance.state.session_service.create_session.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_host_token_whose_binding_lookup_fails_is_refused():
    result, sio = await _host_socket(
        bound_client_ids={"cockpit-embed": 21}, bind_result=AsyncMock(return_value=21), lookup_error=True
    )
    assert result is None
    sio.app_instance.state.session_service.create_session.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("bind_result", [AsyncMock(return_value=None), AsyncMock(side_effect=RuntimeError("bind"))])
async def test_a_host_token_that_cannot_be_bound_is_refused(bind_result):
    result, sio = await _host_socket(bound_client_ids={"cockpit-embed": 21}, bind_result=bind_result)
    assert result is None
    sio.app_instance.state.session_service.create_session.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_unmarked_token_without_a_binding_still_connects_unbound():
    """Only the marker confines: an ordinary token keeps the previous fail-open behaviour."""
    import app as app_module
    from console_backend.config import config

    validator, factory, _, _, sio = _token_path_mocks(
        azp="slack-client", aud=config.oidc.client_id, bind_result=AsyncMock(), bound_client_ids={}
    )
    with (
        patch("console_backend.utils.jwt_validators.get_jwt_validator", return_value=validator),
        patch("app.get_async_session_factory", return_value=factory),
        patch("app.sio", sio),
    ):
        result = await app_module._resolve_socket_user_via_token("a.jwt")
    assert result == app_module._SocketTokenAuth(http_session_id="stored-1", embedded_sub_agent_id=None)


@pytest.mark.asyncio
async def test_the_list_scopes_a_host_token_by_the_binding_resolved_at_authentication():
    """No second lookup that could differ (a binding deleted in between would unscope it)."""
    from console_backend.routers import conversation_router as cr

    conversations = [_conv("mine", {"embedded_sub_agent_id": "20"}), _conv("console", {})]
    request = MagicMock()
    request.state.embed_bound_sub_agent_id = 20
    request.app.state.conversation_service.get_conversations_by_user_id = AsyncMock(return_value=conversations)
    second = AsyncMock(return_value=None)
    request.app.state.embed_binding_service.sub_agent_id_for_token_claims = second
    out = await cr.get_conversations_by_user(
        request,
        user_id=None,
        limit=20,
        sub_agent_config_hash=None,
        exclude_playground=False,
        embedded_sub_agent_id=None,
        search=None,
        user=SimpleNamespace(id="user-1"),
    )
    assert [c["conversation_id"] for c in out["conversations"]] == ["mine"]
    second.assert_not_awaited()
