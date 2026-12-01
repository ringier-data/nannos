"""What may be written where a tool is named (ADR-0018, migration 116)."""

import pytest

from console_backend.models.tool_entries import (
    ToolEntryError,
    check_tool_entries,
    check_tool_name,
    is_valid_tool_entry,
)


class TestValidEntries:
    @pytest.mark.parametrize("entry", ["github/get_me", "alloy-riad_stg/get.health", "console_create_skill", "scheduler_list_jobs"])
    def test_keys_and_console_names(self, entry):
        assert is_valid_tool_entry(entry)

    @pytest.mark.parametrize("entry", ["github_get_me", "", "  ", "/tool", "server/", None, 3])
    def test_anything_else(self, entry):
        assert not is_valid_tool_entry(entry)


class TestCheckEntries:
    def test_names_the_field_path_never_the_value(self):
        with pytest.raises(ToolEntryError) as exc:
            check_tool_entries(["github/get_me", "secret_looking_value"], field="mcp_tools")
        assert exc.value.loc == ("mcp_tools", 1)
        assert "secret_looking_value" not in str(exc.value)
        http = exc.value.to_http()
        assert http.status_code == 422
        assert http.detail[0]["loc"] == ["body", "mcp_tools", 1]
        assert "secret_looking_value" not in str(http.detail)

    def test_an_entry_already_stored_is_kept(self):
        # Migration 116 left unsplittable names as they were; a form re-sending the whole
        # list must not be refused for them.
        check_tool_entries(["legacy_name", "github/get_me"], field="mcp_tools", already_stored=["legacy_name"])

    def test_a_new_legacy_name_is_refused(self):
        with pytest.raises(ToolEntryError):
            check_tool_entries(["legacy_name", "other_legacy"], field="mcp_tools", already_stored=["legacy_name"])

    def test_none_passes(self):
        check_tool_entries(None, field="mcp_tools")
        check_tool_name(None, field="check_tool")

    def test_check_tool_kept_when_unchanged(self):
        check_tool_name("legacy_name", field="check_tool", already_stored="legacy_name")
        with pytest.raises(ToolEntryError) as exc:
            check_tool_name("other_legacy", field="check_tool", already_stored="legacy_name")
        assert exc.value.loc == ("check_tool",)
