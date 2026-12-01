"""ToolRef: the stored (server, tool) identity of a gateway tool (ADR-0018, Contract 1)."""

import pytest

from ringier_a2a_sdk.tools import (
    LiteLLMServerNames,
    ToolRef,
    default_litellm_server_name,
    entry_matches,
    is_tool_key,
    normalize_tool_entry,
    sanitize_tool_name,
    split_prefixed_name,
)


class TestToolRef:
    def test_key_round_trips(self):
        ref = ToolRef("alloy-riad", "getCampaignById")
        assert ref.key == "alloy-riad/getCampaignById"
        assert ToolRef.parse(ref.key) == ref

    def test_parse_splits_on_first_slash_only(self):
        # Server slugs never contain "/"; anything after the first one is the tool.
        assert ToolRef.parse("srv/a/b") == ToolRef("srv", "a/b")

    @pytest.mark.parametrize("bad", ["", "no-slash", "/tool", "server/"])
    def test_parse_rejects_non_keys(self, bad):
        with pytest.raises(ValueError):
            ToolRef.parse(bad)
        assert ToolRef.try_parse(bad) is None

    def test_slugs_with_dashes_and_underscores(self):
        ref = ToolRef.parse("slack-ringier_data/slack_send_message")
        assert ref.server == "slack-ringier_data"
        assert ref.tool == "slack_send_message"

    def test_model_name_is_todays_gatana_name(self):
        assert ToolRef("github", "get_me").model_name() == "github_get_me"
        # Dotted upstream names are folded exactly as the catalogue folds them at ingest.
        dotted = ToolRef("authrion-atp-v1", "okrs.v1.search_okrs")
        assert dotted.model_name() == sanitize_tool_name("authrion-atp-v1_okrs.v1.search_okrs")
        assert dotted.model_name() == "authrion-atp-v1_okrs_v1_search_okrs"

    def test_match_key_folds_only_the_tool(self):
        assert ToolRef("srv", "okrs.v1.x").match_key == "srv/okrs_v1_x"

    def test_frozen_and_hashable(self):
        assert {ToolRef("a", "b"), ToolRef("a", "b")} == {ToolRef("a", "b")}


class TestEntries:
    def test_is_tool_key(self):
        assert is_tool_key("github/get_me")
        assert not is_tool_key("console_create_skill")

    def test_normalize_is_idempotent(self):
        for entry in ["srv/okrs.v1.x", "console_create_skill", "a.b"]:
            once = normalize_tool_entry(entry)
            assert normalize_tool_entry(once) == once

    def test_key_entry_matches_upstream_and_folded_forms(self):
        assert entry_matches("srv/okrs_v1_x", key="srv/okrs.v1.x", model_name="srv_okrs_v1_x")
        assert entry_matches("srv/okrs.v1.x", key="srv/okrs.v1.x", model_name="srv_okrs_v1_x")

    def test_key_entry_never_matches_by_model_name(self):
        # "github/get_me" must not select a direct server's tool that happens to be
        # exposed as github_get_me.
        assert not entry_matches("github/get_me", key="other/github_get_me", model_name="github_get_me")

    def test_console_name_matches_itself(self):
        assert entry_matches("console_create_skill", key="console_create_skill", model_name="console_create_skill")

    def test_legacy_name_still_selects_its_tool(self):
        # A name the migration could not split keeps meaning what it meant.
        assert entry_matches("github_get_me", key="github/get_me", model_name="github_get_me")
        assert not entry_matches("github_get_you", key="github/get_me", model_name="github_get_me")


class TestSplitPrefixedName:
    def test_longest_slug_wins(self):
        slugs = ["alloy", "alloy-riad", "alloy-riad-stg"]
        assert split_prefixed_name("alloy-riad-stg_getHealth", slugs) == ToolRef("alloy-riad-stg", "getHealth")
        assert split_prefixed_name("alloy-riad_getHealth", slugs) == ToolRef("alloy-riad", "getHealth")
        assert split_prefixed_name("alloy_getHealth", slugs) == ToolRef("alloy", "getHealth")

    def test_underscore_in_slug(self):
        assert split_prefixed_name("slack_ringier_send", ["slack", "slack_ringier"]) == ToolRef("slack_ringier", "send")

    def test_unknown_prefix(self):
        assert split_prefixed_name("mystery_tool", ["github"]) is None
        # The slug alone, with nothing after it, is not a tool.
        assert split_prefixed_name("github_", ["github"]) is None


class TestLiteLLMServerNames:
    def test_dash_folds_to_underscore_and_back(self):
        names = LiteLLMServerNames(["alloy-riad-stg", "github"])
        assert names.litellm_name("alloy-riad-stg") == "alloy_riad_stg"
        assert names.server("alloy_riad_stg") == "alloy-riad-stg"
        assert names.server("github") == "github"
        assert names.server("unknown") is None
        assert names.credential_header("alloy-riad-stg") == "x-mcp-alloy_riad_stg-authorization"

    def test_unknown_slug_gets_the_default(self):
        assert LiteLLMServerNames([]).litellm_name("a-b") == default_litellm_server_name("a-b") == "a_b"

    def test_collision_needs_an_explicit_name(self):
        with pytest.raises(ValueError, match="both map"):
            LiteLLMServerNames(["a-b", "a_b"])
        names = LiteLLMServerNames(["a-b", "a_b"], overrides={"a-b": "a_dash_b"})
        assert (names.server("a_dash_b"), names.server("a_b")) == ("a-b", "a_b")

    def test_override_may_not_contain_a_dash(self):
        with pytest.raises(ValueError, match="may not contain"):
            LiteLLMServerNames(["x"], overrides={"x": "x-y"})
