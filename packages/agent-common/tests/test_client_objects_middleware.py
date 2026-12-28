"""Tests for the shared <client_objects> rendering and where it goes.

The page context (`<current_page>` then `<client_objects>`, one flagged human message) is
saved into the conversation when a user's message starts a turn, and only when it
changed. It never moves afterwards: the history only grows at its end, so the prompt
cache stays valid and a model that binds thinking signatures to what precedes them (Claude
Opus 5.6) accepts every later request of the turn.
"""

from unittest.mock import patch

from agent_common.middleware.client_objects_middleware import (
    ClientObjectsMiddleware,
    embedded_context_update,
    render_client_objects_block,
    render_current_page_block,
)
from agent_common.middleware.utils import (
    EMBEDDED_CONTEXT_KEY,
    NO_PAGE_CONTEXT,
    append_to_system_message,
    embedded_context_message,
    is_embedded_context,
    is_user_message,
    summarization_cutoff,
)
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

MANIFEST = [{"type": "form", "id": "f1", "scope": "page", "fields": ["name"]}]
PAGE = {"key": "/campaigns/7", "title": "Campaign 7", "view": {"tab": "targetings"}}


def _call(call_id: str) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": "t", "args": {}, "id": call_id}])


def _saved(update):
    [message] = update["messages"]
    return message


class TestEmbeddedContextMessage:
    def test_a_turn_starting_message_gets_it_saved_after_it(self):
        message = embedded_context_message([HumanMessage(content="hello")], "BLOCK")
        assert isinstance(message, HumanMessage) and message.content == "BLOCK"
        assert message.additional_kwargs[EMBEDDED_CONTEXT_KEY] is True
        assert is_embedded_context(message) and not is_user_message(message)

    def test_mid_turn_nothing_is_saved(self):
        """A resume (an approval, a client action's result) continues the turn: what
        changed on screen reaches the model in that action's result, not a new block."""
        msgs = [HumanMessage(content="save it"), _call("c1"), ToolMessage(content="r", tool_call_id="c1")]
        assert embedded_context_message(msgs, "BLOCK") is None

    def test_an_unchanged_page_is_not_saved_again(self):
        first = embedded_context_message([HumanMessage(content="turn 1")], "PAGE A")
        msgs = [HumanMessage(content="turn 1"), first, AIMessage(content="answer"), HumanMessage(content="turn 2")]
        assert embedded_context_message(msgs, "PAGE A") is None

    def test_a_changed_page_is_saved_with_the_next_turn(self):
        first = embedded_context_message([HumanMessage(content="turn 1")], "PAGE A")
        msgs = [HumanMessage(content="turn 1"), first, AIMessage(content="answer"), HumanMessage(content="turn 2")]
        assert embedded_context_message(msgs, "PAGE B").content == "PAGE B"

    def test_no_user_message_saves_nothing(self):
        assert embedded_context_message([], "BLOCK") is None
        assert embedded_context_message([SystemMessage(content="sys")], "BLOCK") is None

    def test_a_turn_only_ever_grows_at_its_end(self):
        """The Opus 5.6 failure: step 2's reply was signed with the page block in one place,
        and step 3 sent it somewhere else. Saved once, every step's request starts with the
        previous one, byte for byte."""
        h = HumanMessage(content="q")
        ctx = embedded_context_message([h], "PAGE")
        step1 = [h, ctx]
        step2 = [*step1, _call("c1"), ToolMessage(content="r1", tool_call_id="c1")]
        step3 = [*step2, _call("c2"), ToolMessage(content="r2", tool_call_id="c2")]
        assert embedded_context_message(step2, "PAGE") is None
        assert embedded_context_message(step3, "PAGE") is None
        assert step3[: len(step2)] == step2 and step2[: len(step1)] == step1


class TestTheNewestPageTheModelSees:
    """Review round 1: compare against the page the model can still see, not merely the
    newest block in state."""

    def test_a_block_summarized_away_is_saved_again(self):
        """deepagents' summarization keeps state and sends ``messages[cutoff:]``: a block
        before the cutoff is not in the request, so the unchanged page is saved again."""
        first = HumanMessage(content="turn 1", id="h1")
        page = embedded_context_message([first], "PAGE A")
        msgs = [first, page, AIMessage(content="done", id="a1"), HumanMessage(content="turn 2", id="h2")]
        event = {"cutoff_index": 2, "cutoff_message_id": "a1"}
        assert embedded_context_message(msgs, "PAGE A", cutoff=summarization_cutoff(msgs, event)).content == "PAGE A"
        assert embedded_context_message(msgs, "PAGE A") is None  # still visible: not saved again

    def test_the_cutoff_follows_its_message_id(self):
        msgs = [HumanMessage(content="a", id="x"), HumanMessage(content="b", id="y")]
        assert summarization_cutoff(msgs, {"cutoff_index": 5, "cutoff_message_id": "y"}) == 1
        assert summarization_cutoff(msgs, {"cutoff_index": 1, "cutoff_message_id": "gone"}) == 1
        assert summarization_cutoff(msgs, None) == 0

    def test_a_page_landed_on_since_forces_a_save_of_an_unchanged_block(self):
        """The model navigated to B mid-turn (told to act on B); the user went back to A,
        unchanged: A is saved again, so B no longer reads as the screen."""
        first = HumanMessage(content="turn 1")
        page = embedded_context_message([first], "PAGE A")
        nav = AIMessage(content="", tool_calls=[{"name": "client_action", "args": {}, "id": "n1"}])
        landed = ToolMessage(
            content="Navigation done", tool_call_id="n1", name="client_action", artifact={"objects": []}
        )
        msgs = [first, page, nav, landed, AIMessage(content="on B"), HumanMessage(content="turn 2")]
        assert embedded_context_message(msgs, "PAGE A").content == "PAGE A"

    def test_an_apply_result_does_not_force_a_save(self):
        first = HumanMessage(content="turn 1")
        page = embedded_context_message([first], "PAGE A")
        apply = AIMessage(content="", tool_calls=[{"name": "client_action", "args": {}, "id": "p1"}])
        result = ToolMessage(content="applied", tool_call_id="p1", name="client_action")
        msgs = [first, page, apply, result, AIMessage(content="filled"), HumanMessage(content="turn 2")]
        assert embedded_context_message(msgs, "PAGE A") is None

    def test_context_going_empty_after_a_page_saves_the_no_page_marker_once(self):
        """The dock opened on the main chat page sends no page: the last page must not
        read as the screen the user is on."""
        first = HumanMessage(content="turn 1")
        page = embedded_context_message([first], "PAGE A")
        msgs = [first, page, AIMessage(content="ok"), HumanMessage(content="turn 2")]
        marker = embedded_context_message(msgs, "")
        assert marker.content == NO_PAGE_CONTEXT
        later = [*msgs, marker, AIMessage(content="ok"), HumanMessage(content="turn 3")]
        assert embedded_context_message(later, "") is None

    def test_a_page_landed_on_after_the_no_page_marker_saves_it_again(self):
        """Round 2: on the marker, the agent navigated to Q (told to act on Q); back on a
        page without context, the marker is saved again so Q does not read as current."""
        first = HumanMessage(content="turn 1")
        page = embedded_context_message([first], "PAGE P")
        msgs = [first, page, AIMessage(content="ok"), HumanMessage(content="turn 2")]
        marker = embedded_context_message(msgs, "")
        nav = AIMessage(content="", tool_calls=[{"name": "client_action", "args": {}, "id": "n1"}])
        landed = ToolMessage(content="landed", tool_call_id="n1", name="client_action", artifact={"objects": []})
        later = [*msgs, marker, nav, landed, AIMessage(content="on Q"), HumanMessage(content="turn 3")]
        assert embedded_context_message(later, "").content == NO_PAGE_CONTEXT

    def test_context_going_empty_after_a_summarized_page_saves_the_marker(self):
        """Round 2: the page block is behind the summarization cutoff; the summary may still
        describe it as the screen, so going empty saves the marker."""
        first = HumanMessage(content="turn 1", id="h1")
        page = embedded_context_message([first], "PAGE P")
        msgs = [first, page, AIMessage(content="ok", id="a1"), HumanMessage(content="turn 2", id="h2")]
        assert embedded_context_message(msgs, "", cutoff=2).content == NO_PAGE_CONTEXT

    def test_no_page_ever_saves_nothing(self):
        assert embedded_context_message([HumanMessage(content="hi")], "") is None


class TestClientObjectsMiddleware:
    def _before_agent(self, messages, manifest=MANIFEST, page=None):
        with (
            patch(
                "agent_common.middleware.client_objects_middleware._client_objects_from_config",
                return_value=manifest,
            ),
            patch(
                "agent_common.middleware.client_objects_middleware._page_context_from_config",
                return_value=page,
            ),
        ):
            return ClientObjectsMiddleware().before_agent({"messages": messages}, runtime=None)

    def test_saves_the_manifest_when_a_turn_starts(self):
        message = _saved(self._before_agent([HumanMessage(content="do it")]))
        assert "<client_objects>" in message.content
        assert message.additional_kwargs[EMBEDDED_CONTEXT_KEY] is True

    def test_no_manifest_and_no_page_saves_nothing(self):
        assert self._before_agent([HumanMessage(content="do it")], manifest=None) is None

    def test_reads_the_summarization_cutoff_from_state(self):
        first = HumanMessage(content="turn 1", id="h1")
        saved = _saved(self._before_agent([first]))
        msgs = [first, saved, AIMessage(content="done", id="a1"), HumanMessage(content="turn 2", id="h2")]
        with (
            patch(
                "agent_common.middleware.client_objects_middleware._client_objects_from_config",
                return_value=MANIFEST,
            ),
            patch(
                "agent_common.middleware.client_objects_middleware._page_context_from_config",
                return_value=None,
            ),
        ):
            update = ClientObjectsMiddleware().before_agent(
                {"messages": msgs, "_summarization_event": {"cutoff_index": 2, "cutoff_message_id": "a1"}}, None
            )
        assert _saved(update).content == saved.content

    def test_a_resumed_turn_saves_nothing(self):
        msgs = [HumanMessage(content="do it"), _call("c1"), ToolMessage(content="r", tool_call_id="c1")]
        assert self._before_agent(msgs) is None

    def test_has_no_model_call_hook(self):
        """Nothing is added per call any more: the request is the saved conversation."""
        assert "wrap_model_call" not in ClientObjectsMiddleware.__dict__
        assert "awrap_model_call" not in ClientObjectsMiddleware.__dict__


def test_a_resume_renders_nothing():
    msgs = [HumanMessage(content="do it"), _call("c1"), ToolMessage(content="r", tool_call_id="c1")]
    with patch(
        "agent_common.middleware.client_objects_middleware.render_client_objects_block",
        side_effect=AssertionError("rendered on a resume"),
    ):
        assert embedded_context_update(msgs, PAGE, MANIFEST) is None


def test_embedded_context_update_renders_page_before_manifest():
    message = _saved(embedded_context_update([HumanMessage(content="what is here?")], PAGE, MANIFEST))
    assert message.content.index("<current_page>") < message.content.index("<client_objects>")
    assert embedded_context_update([HumanMessage(content="hi")], None, None) is None


class TestCurrentPage:
    def test_renders_all_declared_fields(self):
        block = render_current_page_block(
            {
                "key": "/campaigns/7",
                "title": "Campaign 7 – Targetings",
                "breadcrumbs": ["Campaigns", "Campaign 7", "Targetings"],
                "entity": {"type": "Campaign", "id": "7", "name": "Summer"},
                "view": {"tab": "targetings", "status": "active"},
                "visible": ["Geo CH", "Age 18-35"],
            }
        )
        assert block.startswith("<current_page>")
        assert "- path: /campaigns/7" in block
        assert "- title: Campaign 7 – Targetings" in block
        assert "- breadcrumbs: Campaigns > Campaign 7 > Targetings" in block
        assert "- on-screen entity: Campaign id=7 name='Summer'" in block
        assert '"tab": "targetings"' in block
        assert "- visible items: Geo CH, Age 18-35" in block

    def test_key_is_required_and_dict_shape_enforced(self):
        assert render_current_page_block(None) is None
        assert render_current_page_block({}) is None
        assert render_current_page_block({"title": "no key"}) is None
        assert render_current_page_block(["not", "a", "dict"]) is None
        # Key alone is enough.
        assert "- path: /home" in render_current_page_block({"key": "/home"})

    def test_incomplete_entity_and_empty_collections_are_skipped(self):
        block = render_current_page_block(
            {"key": "/x", "entity": {"type": "Campaign"}, "view": {}, "visible": [], "breadcrumbs": []}
        )
        assert "entity" not in block
        assert "view state" not in block
        assert "visible items" not in block
        assert "breadcrumbs" not in block

    def test_page_context_alone_is_saved(self):
        with (
            patch(
                "agent_common.middleware.client_objects_middleware._client_objects_from_config",
                return_value=None,
            ),
            patch(
                "agent_common.middleware.client_objects_middleware._page_context_from_config",
                return_value=PAGE,
            ),
        ):
            update = ClientObjectsMiddleware().before_agent({"messages": [HumanMessage(content="hi")]}, None)
        content = _saved(update).content
        assert "<current_page>" in content and "<client_objects>" not in content


class TestRenderAndSystemHelper:
    def test_render_returns_none_for_empty(self):
        assert render_client_objects_block(None) is None
        assert render_client_objects_block([]) is None

    def test_renders_actions_compactly_with_guidance(self):
        block = render_client_objects_block(
            [
                {
                    "type": "Watch",
                    "id": "w1",
                    "scope": "page",
                    "actions": [
                        {"name": "edit", "label": "Edit"},
                        {
                            "name": "run_check",
                            "label": "Run check",
                            "description": "dry-run the condition",
                            "params": [{"name": "mode", "type": "string", "enum": ["fast", "full"]}],
                        },
                        {"label": "nameless is skipped"},
                    ],
                }
            ]
        )
        assert (
            "actions: edit ('Edit'); run_check ('Run check'): dry-run the condition [args: mode (one of: fast|full)]"
            in block
        )
        assert "nameless" not in block
        assert "kind='invoke'" in block
        assert "invoke it before apply" in block
        assert "which button to click" in block

    def test_object_without_actions_renders_no_actions_line(self):
        block = render_client_objects_block([{"type": "S", "id": "1", "scope": "page", "actions": []}])
        assert "actions:" not in block

    def test_view_object_with_nothing_to_fill_or_click_is_marked_read_only(self):
        # A system agent's detail page for a user who cannot edit it: the host registers
        # the object with no fields and no actions, and the model must not read that as
        # an invitation to update it through a server tool instead.
        block = render_client_objects_block(
            [
                {"type": "SubAgent", "id": "6", "scope": "view", "label": "task-scheduler", "actions": []},
                {"type": "Page", "id": "/app/subagents/6", "scope": "view", "actions": [{"name": "refresh"}]},
            ]
        )
        assert "type=SubAgent id=6 scope=view label='task-scheduler'\n  read-only here" in block
        assert "type=Page id=/app/subagents/6 scope=view\n  actions: refresh" in block
        assert "read-only here" not in block.split("type=Page id=")[1]
        assert "do not propose the server write" in block

    def test_a_form_with_unsaved_edits_is_marked_and_not_refreshed_over(self):
        # The agent paused a job, refreshed over the name the user had typed and called
        # the job by that unsaved name: it only knew its own fills.
        block = render_client_objects_block(
            [{"type": "ExistingScheduledJob", "id": "1", "scope": "update", "unsaved": True}]
        )
        assert "type=ExistingScheduledJob id=1 scope=update unsaved" in block
        assert "no object here is marked `unsaved`" in block
        assert "describe the saved state, not the form's values" in block

    def test_an_action_that_requires_approval_is_marked(self):
        block = render_client_objects_block(
            [
                {
                    "type": "GatewayModel",
                    "id": "m",
                    "scope": "update",
                    "actions": [{"name": "set_tier_default", "label": "Default low tier", "requiresApproval": True}],
                }
            ]
        )
        assert "set_tier_default ('Default low tier') [requires approval]" in block

    def test_append_to_system_message_from_none(self):
        out = append_to_system_message(None, "X")
        assert out.content_blocks == [{"type": "text", "text": "X"}]


class TestWhereItShows:
    """A tool result about one object shown on another page says so, next to the change."""

    JOB = '{"id": 1, "name": "Boss Email Alert", "console_path": "/app/scheduler/1"}'

    def test_a_job_changed_from_another_page_gets_the_note(self):
        from agent_common.middleware.client_objects_middleware import where_it_shows_note

        note = where_it_shows_note(self.JOB, {"key": "/app/subagents"})
        assert "[Shown on /app/scheduler/1 — the user is on /app/subagents.]" in note
        assert "offering to open it" in note

    def test_no_note_on_its_own_page_for_lists_or_without_a_page(self):
        from agent_common.middleware.client_objects_middleware import where_it_shows_note

        assert where_it_shows_note(self.JOB, {"key": "/app/scheduler/1#activity"}) is None
        listed = self.JOB + self.JOB.replace("/1", "/2")
        assert where_it_shows_note(listed, {"key": "/app/subagents"}) is None
        assert where_it_shows_note('{"id": 1}', {"key": "/app/subagents"}) is None
        assert where_it_shows_note(self.JOB, None) is None

    def test_on_its_own_page_behind_unsaved_edits_it_says_the_page_is_stale(self):
        from agent_common.middleware.client_objects_middleware import where_it_shows_note

        objects = [{"type": "ExistingScheduledJob", "id": "1", "scope": "update", "unsaved": True}]
        note = where_it_shows_note(self.JOB, {"key": "/app/scheduler/1"}, objects)
        assert "still shows the old state" in note
        assert where_it_shows_note(self.JOB, {"key": "/app/scheduler/1"}, [{"type": "X", "id": "1"}]) is None

    async def test_the_middleware_appends_it_to_a_server_tool_result(self):
        from types import SimpleNamespace

        from agent_common.middleware.client_objects_middleware import ClientObjectsMiddleware

        request = SimpleNamespace(tool_call={"name": "scheduler_pause_job", "args": {}, "id": "t1"})

        async def handler(_request):
            return ToolMessage(content=self.JOB, tool_call_id="t1", name="scheduler_pause_job")

        with patch(
            "agent_common.middleware.client_objects_middleware._page_context_from_config",
            return_value={"key": "/app/subagents"},
        ):
            result = await ClientObjectsMiddleware().awrap_tool_call(request, handler)
        assert result.content.startswith(self.JOB)
        assert "[Shown on /app/scheduler/1" in result.content

    async def test_an_mcp_result_in_content_blocks_gets_it_too(self):
        # MCP tools answer with ``[{"type": "text", "text": "<json>"}]``; serializing the
        # list escaped the inner quotes, so the path never matched.
        from types import SimpleNamespace

        from agent_common.middleware.client_objects_middleware import ClientObjectsMiddleware

        request = SimpleNamespace(tool_call={"name": "scheduler_pause_job", "args": {}, "id": "t1"})
        blocks = [{"type": "text", "text": self.JOB}]

        async def handler(_request):
            return ToolMessage(content=blocks, tool_call_id="t1", name="scheduler_pause_job")

        with patch(
            "agent_common.middleware.client_objects_middleware._page_context_from_config",
            return_value={"key": "/app/subagents"},
        ):
            result = await ClientObjectsMiddleware().awrap_tool_call(request, handler)
        assert result.content[0] == blocks[0]
        assert "[Shown on /app/scheduler/1" in result.content[-1]["text"]

    async def test_a_code_interpreter_command_result_gets_it_too(self):
        # ``eval`` answers with a Command carrying its ToolMessage; the note went missing
        # live because only bare ToolMessages were annotated.
        from types import SimpleNamespace

        from langgraph.types import Command

        from agent_common.middleware.client_objects_middleware import ClientObjectsMiddleware

        request = SimpleNamespace(tool_call={"name": "eval", "args": {}, "id": "t1"})

        async def handler(_request):
            return Command(update={"messages": [ToolMessage(content=self.JOB, tool_call_id="t1", name="eval")]})

        with patch(
            "agent_common.middleware.client_objects_middleware._page_context_from_config",
            return_value={"key": "/app/subagents"},
        ):
            result = await ClientObjectsMiddleware().awrap_tool_call(request, handler)
        [message] = result.update["messages"]
        assert "[Shown on /app/scheduler/1" in message.content
