"""The Nannos ``need-credentials`` contract and its provider adapters (ADR-0018, Contract 2)."""

import json

import httpx
import pytest

from ringier_a2a_sdk.auth.need_credentials import (
    HOLDER_GATEWAY,
    HOLDER_NANNOS,
    LiteLLMNeedCredentialsConfig,
    NeedCredentials,
    NeedCredentialsError,
    NeedCredentialsReason,
    detect_need_credentials,
    from_access_token_conflict,
)
from ringier_a2a_sdk.auth.need_credentials.gatana import annotate

GATANA = {
    "errorCode": "need-credentials",
    "authorizeUrl": "https://gw.example/authorize?x=1",
    "message": "This tool requires secondary authorization. You must tell the end-user to visit the URL.",
}
LITELLM_TEXT = "Error: upstream authentication required (HTTP 401)"


class ToolException(Exception):
    """Stand-in for langchain's ToolException: an exception whose str() is the tool's text."""


def _retry_wrapped(inner: str) -> str:
    return f"Tool 'github_get_me' failed after 1 attempt with ToolException: {inner}. Please try again."


@pytest.fixture(autouse=True)
def _console_env(monkeypatch):
    monkeypatch.setenv("CONSOLE_FRONTEND_URL", "https://console.example/")
    monkeypatch.delenv("NEED_CREDENTIALS_CONNECT_URL_TEMPLATE", raising=False)
    monkeypatch.delenv("TOOL_GATEWAYS", raising=False)


# --------------------------------------------------------------------------- model


class TestModel:
    @pytest.mark.parametrize(
        ("reason", "expected"),
        [
            (NeedCredentialsReason.NOT_CONNECTED, "Connect your github account to continue."),
            (
                NeedCredentialsReason.EXPIRED,
                "The connection to your github account has expired. Reconnect it to continue.",
            ),
            (
                NeedCredentialsReason.REJECTED,
                "The connection to your github account was refused by the service. Reconnect it to continue.",
            ),
        ],
    )
    def test_user_message_is_worded_for_the_reason(self, reason, expected):
        nc = NeedCredentials(server="github", reason=reason, holder=HOLDER_NANNOS)
        assert nc.user_message() == expected

    def test_explicit_message_wins(self):
        nc = NeedCredentials(server="github", reason="expired", holder="nannos", message="Sign in again.")
        assert nc.user_message() == "Sign in again."

    def test_without_a_server_the_text_still_reads(self):
        nc = NeedCredentials(server="", reason="not_connected", holder="nannos")
        assert nc.user_message() == "Connect your account to continue."

    def test_error_text_round_trips(self):
        nc = NeedCredentials(
            server="github", tool="get_me", reason="expired", holder="nannos", connect_url="https://c/x"
        )
        assert detect_need_credentials(nc.to_error_text()) == nc

    def test_error_carries_the_model_through_str(self):
        nc = NeedCredentials(server="github", reason="not_connected", holder="nannos")
        err = NeedCredentialsError(nc)
        assert err.need_credentials is nc
        assert detect_need_credentials(err) == nc
        # Flattened by a retry middleware and read back.
        assert detect_need_credentials(_retry_wrapped(str(err)), is_error=True) == nc

    def test_reason_must_be_one_of_the_contract(self):
        with pytest.raises(ValueError):
            NeedCredentials(server="s", reason="bogus", holder="nannos")


# --------------------------------------------------------------------------- gatana


class TestGatana:
    def test_whole_json(self):
        nc = detect_need_credentials(json.dumps(GATANA), tool="github_get_me")
        assert nc == NeedCredentials(
            server="",
            tool="github_get_me",
            reason="not_connected",
            connect_url=GATANA["authorizeUrl"],
            holder=HOLDER_GATEWAY,
            message=GATANA["message"],
        )

    def test_parsed_dict(self):
        nc = detect_need_credentials(dict(GATANA), tool="t")
        assert nc is not None and nc.connect_url == GATANA["authorizeUrl"] and nc.holder == "gateway"

    def test_embedded_in_retry_wrapper(self):
        nc = detect_need_credentials(_retry_wrapped(json.dumps(GATANA)))
        assert nc is not None
        assert nc.connect_url == GATANA["authorizeUrl"]
        assert nc.message == GATANA["message"]

    def test_embedded_message_is_unescaped(self):
        payload = dict(GATANA, message='Say "hi"\nthen go')
        nc = detect_need_credentials(_retry_wrapped(json.dumps(payload)))
        assert nc is not None and nc.message == 'Say "hi"\nthen go'

    def test_content_blocks(self):
        nc = detect_need_credentials([{"type": "text", "text": json.dumps(GATANA)}])
        assert nc is not None and nc.connect_url == GATANA["authorizeUrl"]

    def test_exception(self):
        nc = detect_need_credentials(ToolException(json.dumps(GATANA)))
        assert nc is not None and nc.holder == "gateway"

    def test_stamped_tool_and_service_beat_the_callers_names(self):
        stamped = dict(GATANA, tool="github_get_me", service="github")
        nc = detect_need_credentials(json.dumps(stamped), tool="eval")
        assert (nc.server, nc.tool) == ("github", "github_get_me")
        nc = detect_need_credentials(_retry_wrapped(json.dumps(stamped)), tool="eval")
        assert (nc.server, nc.tool) == ("github", "github_get_me")

    def test_callers_names_fill_the_gap(self):
        nc = detect_need_credentials(json.dumps(GATANA), server="github", tool="get_me")
        assert (nc.server, nc.tool) == ("github", "get_me")

    def test_missing_fields_stay_empty(self):
        nc = detect_need_credentials('{"errorCode": "need-credentials"}')
        assert (nc.message, nc.connect_url) == (None, None)
        nc = detect_need_credentials('failed: {"errorCode": "need-credentials"} retry')
        assert (nc.message, nc.connect_url) == (None, None)
        assert nc.user_message() == "Connect your account to continue."

    def test_payload_reason_is_honoured(self):
        nc = detect_need_credentials(json.dumps(dict(GATANA, reason="expired")))
        assert nc.reason is NeedCredentialsReason.EXPIRED
        nc = detect_need_credentials(json.dumps(dict(GATANA, reason="something-else")))
        assert nc.reason is NeedCredentialsReason.NOT_CONNECTED

    @pytest.mark.parametrize(
        "text",
        [
            "Our runbook: when you see need-credentials, ask the user to sign in.",
            '{"errorCode": "not-found", "message": "need-credentials is not a thing here"}',
            '{"items": [{"title": "errorCode need-credentials docs"}]}',
            # Escaped inside another JSON string: the field is data, not this call's answer.
            json.dumps({"body": json.dumps(GATANA)}),
            "",
        ],
    )
    def test_prose_and_data_mentioning_it_do_not_match(self, text):
        assert detect_need_credentials(text, is_error=True) is None

    def test_nested_object_does_not_match(self):
        assert detect_need_credentials({"result": dict(GATANA)}) is None

    def test_annotate_stamps_a_whole_payload_only(self):
        stamped = json.loads(annotate(json.dumps(GATANA), tool="get_me", server="github"))
        assert (stamped["tool"], stamped["service"]) == ("get_me", "github")
        # Existing stamps are kept.
        kept = json.loads(annotate(json.dumps(dict(GATANA, tool="inner")), tool="outer", server=None))
        assert kept["tool"] == "inner" and "service" not in kept
        assert annotate(_retry_wrapped(json.dumps(GATANA)), tool="t", server="s") is None
        assert annotate("boom", tool="t", server="s") is None


# --------------------------------------------------------------------------- litellm


class TestLiteLLM:
    def test_error_result(self):
        nc = detect_need_credentials(LITELLM_TEXT, is_error=True, server="github", tool="get_me")
        assert nc == NeedCredentials(
            server="github",
            tool="get_me",
            reason="rejected",
            connect_url="https://console.example/api/v1/connections/github/authorize",
            holder=HOLDER_NANNOS,
        )

    def test_403_counts_too(self):
        nc = detect_need_credentials("Error: upstream authentication required (HTTP 403)", is_error=True, server="s")
        assert nc is not None and nc.reason is NeedCredentialsReason.REJECTED

    def test_exception_is_an_error(self):
        assert detect_need_credentials(ToolException(LITELLM_TEXT), server="github") is not None

    def test_retry_wrapped(self):
        assert detect_need_credentials(_retry_wrapped(LITELLM_TEXT), is_error=True, server="github") is not None

    @pytest.mark.parametrize(
        "text",
        [
            # A successful result quoting the phrase (a log search) is data.
            LITELLM_TEXT,
            '{"logs": ["Error: upstream authentication required (HTTP 401) at 10:02"]}',
        ],
    )
    def test_not_believed_on_a_successful_result(self, text):
        assert detect_need_credentials(text, server="github") is None
        assert detect_need_credentials(text, is_error=False, server="github") is None

    @pytest.mark.parametrize(
        "text",
        [
            "Error: upstream authentication required (HTTP 500)",
            "Error: Guardrail violation - authentication required",
            "Error: 401 Unauthorized",
        ],
    )
    def test_other_errors_do_not_match(self, text):
        assert detect_need_credentials(text, is_error=True, server="github") is None

    def test_gateway_holder_means_not_connected(self, monkeypatch):
        monkeypatch.setenv("TOOL_GATEWAYS", '[{"name": "litellm", "connections_holder": "gateway"}]')
        nc = detect_need_credentials(LITELLM_TEXT, is_error=True, server="github")
        assert (nc.holder, nc.reason) == ("gateway", NeedCredentialsReason.NOT_CONNECTED)

    def test_holder_is_overridden_per_server(self, monkeypatch):
        monkeypatch.setenv("TOOL_GATEWAYS", '[{"name": "litellm", "servers": {"github": "gateway"}}]')
        assert detect_need_credentials(LITELLM_TEXT, is_error=True, server="github").holder == "gateway"
        other = detect_need_credentials(LITELLM_TEXT, is_error=True, server="slack")
        assert (other.holder, other.reason) == ("nannos", NeedCredentialsReason.REJECTED)

    def test_litellm_not_listed_means_nannos(self, monkeypatch):
        monkeypatch.setenv("TOOL_GATEWAYS", "gatana,direct")
        assert detect_need_credentials(LITELLM_TEXT, is_error=True, server="s").holder == "nannos"

    def test_unreadable_gateway_list_falls_back_to_nannos(self, monkeypatch):
        monkeypatch.setenv("TOOL_GATEWAYS", '[{"name": "litellm", "connections_holder": "someone"}]')
        assert detect_need_credentials(LITELLM_TEXT, is_error=True, server="s").holder == "nannos"

    def test_template_override(self, monkeypatch):
        monkeypatch.setenv("NEED_CREDENTIALS_CONNECT_URL_TEMPLATE", "https://other.example/connect/{server}")
        nc = detect_need_credentials(LITELLM_TEXT, is_error=True, server="git hub")
        assert nc.connect_url == "https://other.example/connect/git%20hub"

    def test_no_url_without_a_console_url_or_a_server(self, monkeypatch):
        assert detect_need_credentials(LITELLM_TEXT, is_error=True).connect_url is None
        monkeypatch.delenv("CONSOLE_FRONTEND_URL")
        assert detect_need_credentials(LITELLM_TEXT, is_error=True, server="github").connect_url is None

    def test_broken_template_gives_no_url(self):
        cfg = LiteLLMNeedCredentialsConfig(console_url="https://c", connect_url_template="{nope}/x")
        assert cfg.connect_url("github") is None

    def test_explicit_config(self):
        cfg = LiteLLMNeedCredentialsConfig(holder="nannos", console_url="https://c.example")
        nc = detect_need_credentials(LITELLM_TEXT, is_error=True, server="s", litellm_config=cfg)
        assert nc.connect_url == "https://c.example/api/v1/connections/s/authorize"


# --------------------------------------------------------------------------- nannos


NANNOS_BODY = {
    "server": "github",
    "tool": "get_me",
    "reason": "expired",
    "connect_url": "https://console.example/api/v1/connections/github/authorize",
    "holder": "nannos",
}


def _response(status: int, body) -> httpx.Response:
    request = httpx.Request("POST", "https://console.example/api/v1/connections/github/access-token")
    content = body if isinstance(body, (bytes, str)) else json.dumps(body)
    return httpx.Response(status, request=request, content=content)


class TestNannos:
    @pytest.mark.parametrize(
        "body",
        [NANNOS_BODY, {"detail": NANNOS_BODY}, {"need_credentials": NANNOS_BODY}],
    )
    def test_conflict_body_shapes(self, body):
        expected = NeedCredentials.model_validate(NANNOS_BODY)
        assert from_access_token_conflict(_response(409, body)) == expected
        assert from_access_token_conflict(body) == expected
        assert from_access_token_conflict(json.dumps(body)) == expected
        assert detect_need_credentials(_response(409, body)) == expected

    def test_http_status_error(self):
        response = _response(409, NANNOS_BODY)
        err = httpx.HTTPStatusError("409", request=response.request, response=response)
        assert detect_need_credentials(err).reason is NeedCredentialsReason.EXPIRED

    def test_callers_names_fill_the_gap(self):
        body = {k: v for k, v in NANNOS_BODY.items() if k != "tool"}
        nc = detect_need_credentials(_response(409, body), tool="get_me")
        assert nc.tool == "get_me"

    @pytest.mark.parametrize(
        ("status", "body"),
        [
            (200, NANNOS_BODY),
            (409, {"detail": "conflict"}),
            (409, b"not json"),
            (409, {"server": "github", "reason": "nope", "holder": "nannos"}),
            (401, {"detail": "unauthorized"}),
        ],
    )
    def test_other_responses_are_not_one(self, status, body):
        assert detect_need_credentials(_response(status, body)) is None

    def test_business_data_with_similar_keys_is_not_one(self):
        # Bare model keys in a tool result: only the envelope is recognised in results.
        assert detect_need_credentials(json.dumps(NANNOS_BODY), is_error=True) is None
        assert detect_need_credentials(dict(NANNOS_BODY), is_error=True) is None
        # An envelope whose content is not the model.
        assert detect_need_credentials('{"need_credentials": {"server": "x"}}', is_error=True) is None
        assert detect_need_credentials('{"need_credentials": true}', is_error=True) is None

    def test_envelope_dict(self):
        nc = detect_need_credentials({"need_credentials": NANNOS_BODY})
        assert nc is not None and nc.server == "github"


# --------------------------------------------------------------------------- entry point


class TestEntryPoint:
    def test_providers_restrict_adapters(self):
        assert detect_need_credentials(json.dumps(GATANA), providers=("litellm", "nannos")) is None
        assert detect_need_credentials(LITELLM_TEXT, is_error=True, server="s", providers=("gatana",)) is None
        nc = NeedCredentials(server="s", reason="expired", holder="nannos")
        assert detect_need_credentials(NeedCredentialsError(nc), providers=("gatana",)) is None

    def test_model_passes_through(self):
        nc = NeedCredentials(server="s", reason="expired", holder="nannos")
        assert detect_need_credentials(nc) is nc

    @pytest.mark.parametrize("value", [None, "", [], {}, 42, ValueError("boom"), "plain success"])
    def test_ordinary_values_are_not_one(self, value):
        assert detect_need_credentials(value) is None


# --------------------------------------------------------------------------- function runtime (behind LiteLLM)


class TestFunctionRuntimeMarkers:
    @pytest.mark.parametrize(
        ("code", "reason"),
        [("credentials-rejected", NeedCredentialsReason.REJECTED), ("credentials-missing", "not_connected")],
    )
    def test_marker_maps_to_reason(self, code, reason):
        text = json.dumps({"errorCode": code, "message": "Your login has expired. token=abc"})
        nc = detect_need_credentials(text, is_error=True, server="salesforce", tool="find_accounts")
        assert nc == NeedCredentials(
            server="salesforce",
            tool="find_accounts",
            reason=reason,
            connect_url="https://console.example/api/v1/connections/salesforce/authorize",
            holder=HOLDER_NANNOS,
        )
        # The tool's own message is never carried: the contract's text is Nannos's.
        assert "token" not in nc.user_message()

    def test_parsed_dict_embedded_and_exception(self):
        payload = {"errorCode": "credentials-rejected"}
        assert detect_need_credentials(payload, server="s").reason is NeedCredentialsReason.REJECTED
        assert detect_need_credentials(_retry_wrapped(json.dumps(payload)), server="s") is not None
        assert detect_need_credentials(ToolException(json.dumps(payload)), server="s") is not None
        assert detect_need_credentials([{"type": "text", "text": json.dumps(payload)}], server="s") is not None

    @pytest.mark.parametrize(
        "value",
        [
            "When the runtime says credentials-rejected, refresh and retry.",
            '{"errorCode": "credentials-expired"}',
            '{"note": "errorCode credentials-missing"}',
            json.dumps({"body": json.dumps({"errorCode": "credentials-missing"})}),
            {"errorCode": ["credentials-missing"]},
            {"result": {"errorCode": "credentials-missing"}},
        ],
    )
    def test_prose_and_data_do_not_match(self, value):
        assert detect_need_credentials(value, is_error=True, server="s") is None

    def test_restricted_to_the_litellm_path(self):
        payload = json.dumps({"errorCode": "credentials-missing"})
        assert detect_need_credentials(payload, providers=("gatana", "nannos")) is None
