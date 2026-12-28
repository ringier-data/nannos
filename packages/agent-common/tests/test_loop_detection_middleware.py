"""Unit tests for LoopDetectionMiddleware.

Tests cover:
- Sliding window tracking of tool calls
- Tool signature computation with argument hashing
- Loop detection with configurable max_repeats and window_size
- Interrupt mechanism when loop detected
- Tool call history state management and pruning
- Pattern detection scenarios (same tool, different tools, mixed patterns)
"""

from unittest.mock import MagicMock

import pytest

from agent_common.middleware.loop_detection_middleware import RepeatedToolCallMiddleware


@pytest.fixture
def middleware():
    """Create middleware instance with default settings."""
    # Import here to avoid circular import

    return RepeatedToolCallMiddleware(max_repeats=3, window_size=10)


@pytest.fixture
def mock_request():
    """Create a mock tool call request."""
    request = MagicMock()
    request.tool_call = {"name": "test_tool", "args": {"param": "value"}}
    request.runtime = MagicMock()
    request.runtime.state = {}
    return request


class TestToolSignatureComputation:
    """Test tool signature hashing."""

    def test_hash_args_with_identical_args(self):
        """Test tool signature computation with identical arguments."""

        middleware = RepeatedToolCallMiddleware(max_repeats=3, window_size=10)
        args1 = {"param1": "value1", "param2": "value2"}
        args2 = {"param1": "value1", "param2": "value2"}

        hash1 = middleware._hash_args(args1)
        hash2 = middleware._hash_args(args2)

        assert hash1 == hash2
        assert len(hash1) == 16  # 16-char hash

    def test_hash_args_with_different_args(self):
        """Test tool signature computation with different arguments."""

        middleware = RepeatedToolCallMiddleware(max_repeats=3, window_size=10)
        args1 = {"param1": "value1"}
        args2 = {"param1": "value2"}

        hash1 = middleware._hash_args(args1)
        hash2 = middleware._hash_args(args2)

        assert hash1 != hash2

    def test_hash_args_order_independent(self):
        """Test that argument order doesn't affect hash."""
        middleware = RepeatedToolCallMiddleware(max_repeats=3, window_size=10)
        args1 = {"a": 1, "b": 2, "c": 3}
        args2 = {"c": 3, "a": 1, "b": 2}

        hash1 = middleware._hash_args(args1)
        hash2 = middleware._hash_args(args2)

        assert hash1 == hash2

    def test_hash_args_with_non_serializable_args(self):
        """Test fallback for non-serializable arguments."""

        middleware = RepeatedToolCallMiddleware(max_repeats=3, window_size=10)

        class NonSerializable:
            pass

        args = {"obj": NonSerializable()}
        hash_result = middleware._hash_args(args)

        assert isinstance(hash_result, str)
        assert len(hash_result) == 16


class TestLoopDetection:
    """Test loop detection logic."""

    def test_check_for_loop_below_threshold(self, middleware):
        """Test that no loop is detected below max_repeats threshold."""
        history = ["hash1", "hash1"]

        is_loop, count, loop_type = middleware._check_for_loop("tool_a", "hash1", history)

        assert is_loop is False
        assert count == 0  # No loop detected, count is 0

    def test_check_for_loop_at_threshold(self, middleware):
        """Test that loop is detected when max_repeats threshold is hit."""
        # History has 3 instances of hash1, current call makes it 4 (exceeds threshold of 3)
        history = ["hash1", "hash1", "hash1"]

        is_loop, count, loop_type = middleware._check_for_loop("tool_a", "hash1", history)

        assert is_loop is True
        assert count == 4

    def test_check_for_loop_above_threshold(self, middleware):
        """Test detection when exceeding threshold."""
        # History has 5 instances of hash1, current call makes it 6 (exceeds threshold of 3)
        history = ["hash1"] * 5

        is_loop, count, loop_type = middleware._check_for_loop("tool_a", "hash1", history)

        assert is_loop is True
        assert count == 6

    def test_check_for_loop_different_tool_same_args(self, middleware):
        """Test that different tools don't interfere."""
        # History contains only tool_a calls (tool_b is tracked separately)
        # 2 instances of hash1 in tool_a history + 1 current = 3 (but count is 0 when no loop)
        history = ["hash1", "hash1"]

        is_loop, count, loop_type = middleware._check_for_loop("tool_a", "hash1", history)

        assert is_loop is False
        assert count == 0  # No loop detected

    def test_check_for_loop_same_tool_different_args(self, middleware):
        """Test that different arguments don't count as loop."""
        # History for tool_a, but only hash1 calls matter (hash2 is different)
        # 2 instances of hash1 + 1 current = 3 (but count is 0 when no loop)
        history = ["hash1", "hash2", "hash1"]

        is_loop, count, loop_type = middleware._check_for_loop("tool_a", "hash1", history)

        assert is_loop is False
        assert count == 0  # No loop detected


class TestToolCallHistoryManagement:
    """Test tool call history state management.

    NOTE: These tests are disabled because they test awrap_tool_call which
    doesn't exist in this middleware. This middleware uses aafter_model hook.
    TODO: Rewrite these to test aafter_model behavior.
    """

    pass


class TestInterruptMechanism:
    """Test interrupt mechanism when loop detected."""

    @pytest.mark.asyncio
    async def test_interrupt_triggered_on_loop(self, middleware, mock_request):
        """Test that interrupt is triggered when loop is detected."""
        # Pre-fill history to trigger loop
        hash_val = middleware._hash_args({"param": "value"})
        mock_request.runtime.state = {"tool_call_history": [hash_val for _ in range(3)]}

        # Note: interrupt() is called from langgraph in actual code
        # We can't easily test this without full integration
        # This test documents that loop detection occurs at the right threshold
        is_loop, count, loop_type = middleware._check_for_loop(
            "test_tool", hash_val, mock_request.runtime.state["tool_call_history"]
        )

        assert is_loop is True
        assert count >= middleware.max_repeats

    # NOTE: test_no_interrupt_below_threshold removed as it tests awrap_tool_call which doesn't exist


class TestPatternDetection:
    """Test various loop pattern detection scenarios."""

    @pytest.mark.asyncio
    async def test_same_tool_repeated_pattern(self, middleware, mock_request):
        """Test detection of same tool being called repeatedly."""
        # Fill history with same tool/args
        same_hash = middleware._hash_args({"param": "value"})
        mock_request.runtime.state = {"tool_call_history": [same_hash for _ in range(3)]}

        is_loop, count, loop_type = middleware._check_for_loop(
            "test_tool", same_hash, mock_request.runtime.state["tool_call_history"]
        )

        assert is_loop is True
        assert count == 4

    def test_alternating_tool_pattern(self, middleware):
        """Test detection of alternating tool calls."""
        hash_a = middleware._hash_args({"a": 1})
        hash_b = middleware._hash_args({"b": 2})

        history = [hash_a, hash_b, hash_a, hash_b, hash_a]

        # Check tool_a pattern
        is_loop, count, loop_type = middleware._check_for_loop("tool_a", hash_a, history)
        assert is_loop is True
        assert count == 4

    def test_mixed_tool_pattern(self, middleware):
        """Test detection of complex patterns with multiple tools."""
        hash_a = middleware._hash_args({"a": 1})
        hash_b = middleware._hash_args({"b": 2})
        hash_c = middleware._hash_args({"c": 3})

        history = [hash_a, hash_b, hash_c, hash_a, hash_a]

        is_loop, count, loop_type = middleware._check_for_loop("tool_a", hash_a, history)
        assert is_loop is True
        assert count == 4

    def test_no_loop_with_different_tools(self, middleware):
        """Test that different tools don't trigger loop detection."""
        history = ["hash_a", "hash_b", "hash_c", "hash_d"]

        is_loop, count, loop_type = middleware._check_for_loop("tool_a", "hash_a", history)
        assert is_loop is False
        assert count == 0  # No loop detected


class TestEdgeCases:
    """Test edge cases for loop detection."""

    def test_empty_tool_call_history(self, middleware):
        """Test behavior with empty history."""
        is_loop, count, loop_type = middleware._check_for_loop("tool_a", "hash1", [])

        assert is_loop is False
        assert count == 0  # No loop detected

    def test_single_tool_call(self, middleware):
        """Test that single tool call doesn't trigger detection."""
        history = ["hash1"]

        is_loop, count, loop_type = middleware._check_for_loop("tool_a", "hash1", history)

        assert is_loop is False
        assert count == 0  # No loop detected

    def test_exact_threshold_boundary(self, middleware):
        """Test behavior at exact max_repeats threshold."""
        history = ["hash1"] * 3

        is_loop, count, loop_type = middleware._check_for_loop("tool_a", "hash1", history)

        assert is_loop is True
        assert count == 4

    def test_just_below_threshold(self):
        """Test behavior just below threshold."""

        middleware = RepeatedToolCallMiddleware(max_repeats=5, window_size=10)

        history = ["hash1"] * 4

        is_loop, count, loop_type = middleware._check_for_loop("tool_a", "hash1", history)

        assert is_loop is False
        assert count == 0  # No loop detected (5 repeats < 5 threshold)

    def test_custom_configuration(self):
        """Test middleware with custom configuration."""

        middleware = RepeatedToolCallMiddleware(max_repeats=2, window_size=5)

        assert middleware.max_repeats == 2
        assert middleware.window_size == 5

        history = ["hash1", "hash1"]

        is_loop, count, loop_type = middleware._check_for_loop("tool_a", "hash1", history)

        assert is_loop is True
        assert count == 3


class TestForceStop:
    """Test force-stop behavior that ends the run once a tool keeps looping."""

    @pytest.mark.asyncio
    async def test_force_stop_strips_tool_calls_after_threshold(self):
        """After force_stop_after consecutive blocks, the run ends (no message rewrite)."""
        from langchain_core.messages import AIMessage

        middleware = RepeatedToolCallMiddleware(max_repeats=3, force_stop_after=2, window_size=20)

        # Simulate history where tool has been called 5 times with same args
        # (3 allowed + 2 blocked = exceeds force_stop_after=2)
        args_hash = middleware._hash_args({"path": "/file.txt"})
        tool_history = [args_hash] * 5

        ai_message = AIMessage(
            content="",
            id="msg-123",
            tool_calls=[{"name": "read_personal_file", "args": {"path": "/file.txt"}, "id": "tc-1"}],
        )

        state = {
            "messages": [ai_message],
            "tool_call_history": {"read_personal_file": tool_history},
        }

        result = await middleware.aafter_model(state, MagicMock())

        assert result is not None
        # Ends the run outright. Crucially it does NOT rewrite the AIMessage: doing so
        # orphans any tool result already emitted for the stripped call (issue #182).
        # The unanswered call is sealed with a result so it is not left dangling.
        assert result["jump_to"] == "end"
        assert [m.tool_call_id for m in result["messages"]] == ["tc-1"]
        assert result["messages"][0].status == "error"

    @pytest.mark.asyncio
    async def test_no_force_stop_below_threshold(self):
        """Below force_stop_after threshold, returns error ToolMessages (not force-stop)."""
        from langchain_core.messages import AIMessage

        middleware = RepeatedToolCallMiddleware(max_repeats=3, force_stop_after=3, window_size=20)

        # 4 calls = 1 block (just past max_repeats=3), not enough for force_stop_after=3
        args_hash = middleware._hash_args({"path": "/file.txt"})
        tool_history = [args_hash] * 3

        ai_message = AIMessage(
            content="",
            id="msg-456",
            tool_calls=[{"name": "read_personal_file", "args": {"path": "/file.txt"}, "id": "tc-2"}],
        )

        state = {
            "messages": [ai_message],
            "tool_call_history": {"read_personal_file": tool_history},
        }

        result = await middleware.aafter_model(state, MagicMock())

        assert result is not None
        # Should return error ToolMessage, NOT a modified AIMessage
        from langchain_core.messages import ToolMessage

        assert "messages" in result
        assert len(result["messages"]) == 1
        assert isinstance(result["messages"][0], ToolMessage)
        assert result["messages"][0].status == "error"

    @pytest.mark.asyncio
    async def test_force_stop_same_tool_with_equal_window_and_threshold(self):
        """Force-stop must trigger for same_tool even when window_size == max_tool_repeats.

        Regression test: previously, window trimming capped repeat_count at
        window_size+1, so force_stop_after could never be reached. The model
        would loop block→retry indefinitely, eventually returning a stale
        structured_response from a previous sub-agent.
        """
        from langchain_core.messages import AIMessage

        middleware = RepeatedToolCallMiddleware(
            max_repeats=5, max_tool_repeats=10, window_size=10, force_stop_after=3, dispatch_tools=set()
        )

        # Simulate: 10 allowed calls, then 3 consecutive blocks (calls 11, 12, 13).
        # On each block, aafter_model should grow the history (no window trim).
        # By the 3rd block, repeat_count should be 13 and force-stop fires.
        tool_history = [f"hash_{i}" for i in range(10)]  # 10 unique calls

        for block_round in range(3):
            ai_message = AIMessage(
                content="",
                id=f"msg-fs-{block_round}",
                tool_calls=[
                    {"name": "search", "args": {"q": f"query_{10 + block_round}"}, "id": f"tc-fs-{block_round}"}
                ],
            )
            state = {"messages": [ai_message], "tool_call_history": {"search": list(tool_history)}}
            result = await middleware.aafter_model(state, MagicMock())

            assert result is not None
            # Update tool_history with what middleware returned
            tool_history = result["tool_call_history"]["search"]

            if block_round < 2:
                # First 2 blocks: error ToolMessages (not force-stop yet)
                from langchain_core.messages import ToolMessage

                assert len(result["messages"]) == 1
                assert isinstance(result["messages"][0], ToolMessage)
            else:
                # 3rd block: force-stop — end the run; the blocked call is answered
                # (never left dangling) and no existing message is rewritten.
                assert result["jump_to"] == "end"
                assert len(result["messages"]) == 1
                assert result["messages"][0].tool_call_id == f"tc-fs-{block_round}"

    """Test dispatch_tools parameter for exempting dispatcher tools from max_tool_repeats."""

    def test_dispatch_tool_exempt_from_max_tool_repeats(self):
        """Dispatch tools should NOT be blocked by max_tool_repeats."""
        middleware = RepeatedToolCallMiddleware(
            max_repeats=5, max_tool_repeats=3, window_size=20, dispatch_tools={"task"}
        )

        # 5 calls with different args — exceeds max_tool_repeats=3 but should NOT trigger
        history = ["hash_a", "hash_b", "hash_c", "hash_d"]
        is_loop, count, loop_type = middleware._check_for_loop("task", "hash_e", history)

        assert is_loop is False

    def test_dispatch_tool_still_checked_for_same_args(self):
        """Dispatch tools should still be blocked by max_repeats (same args)."""
        middleware = RepeatedToolCallMiddleware(
            max_repeats=3, max_tool_repeats=5, window_size=20, dispatch_tools={"task"}
        )

        # 3 calls with identical args + 1 current = 4, exceeds max_repeats=3
        history = ["same_hash", "same_hash", "same_hash"]
        is_loop, count, loop_type = middleware._check_for_loop("task", "same_hash", history)

        assert is_loop is True
        assert loop_type == "same_args"
        assert count == 4

    def test_non_dispatch_tool_still_checked_for_max_tool_repeats(self):
        """Non-dispatch tools should still be blocked by max_tool_repeats."""
        middleware = RepeatedToolCallMiddleware(
            max_repeats=5, max_tool_repeats=3, window_size=20, dispatch_tools={"task"}
        )

        # 'other_tool' is NOT in dispatch_tools, so max_tool_repeats applies
        history = ["hash_a", "hash_b", "hash_c"]
        is_loop, count, loop_type = middleware._check_for_loop("other_tool", "hash_d", history)

        assert is_loop is True
        assert loop_type == "same_tool"
        assert count == 4

    def test_eval_exempt_from_max_tool_repeats_with_distinct_code(self):
        """The PTC code interpreter (`eval`) is a gateway tool: many *distinct*
        calls (different code) must NOT be blocked by max_tool_repeats — a normal
        multi-step PTC agent would otherwise be force-stopped mid-task."""
        middleware = RepeatedToolCallMiddleware(
            max_repeats=5, max_tool_repeats=10, window_size=10, dispatch_tools={"task", "eval"}
        )

        # 12 distinct eval calls — exceeds max_tool_repeats=10 but exempt.
        history = [f"hash{i}" for i in range(11)]
        is_loop, _count, _loop_type = middleware._check_for_loop("eval", "hash_new", history)

        assert is_loop is False

    def test_eval_still_blocked_on_identical_code(self):
        """`eval` remains subject to max_repeats: identical code repeated is a real
        loop (mode='call' → identical code yields identical result, no progress)."""
        middleware = RepeatedToolCallMiddleware(
            max_repeats=5, max_tool_repeats=10, window_size=20, dispatch_tools={"task", "eval"}
        )

        history = ["same"] * 5  # 5 identical + current = 6 > max_repeats=5
        is_loop, count, loop_type = middleware._check_for_loop("eval", "same", history)

        assert is_loop is True
        assert loop_type == "same_args"
        assert count == 6

    @pytest.mark.asyncio
    async def test_dispatch_tool_not_blocked_in_aafter_model(self):
        """Full integration: dispatch tool with many different-args calls is not blocked."""
        from langchain_core.messages import AIMessage

        middleware = RepeatedToolCallMiddleware(
            max_repeats=5, max_tool_repeats=3, window_size=20, dispatch_tools={"task"}
        )

        # Simulate 10 previous calls to 'task' with different args
        history = {
            "task": [f"hash_{i}" for i in range(10)],
        }

        ai_message = AIMessage(
            content="",
            id="msg-dispatch",
            tool_calls=[{"name": "task", "args": {"description": "new task", "subagent_type": "gp"}, "id": "tc-d1"}],
        )

        state = {"messages": [ai_message], "tool_call_history": history}
        result = await middleware.aafter_model(state, MagicMock())

        # Should only update history, no blocked calls
        assert result is not None
        assert "tool_call_history" in result
        # No error messages — just history update
        assert "messages" not in result

    def test_dispatch_tools_default_includes_task(self):
        """dispatch_tools defaults to {'task'}."""
        middleware = RepeatedToolCallMiddleware(max_repeats=3)
        assert middleware.dispatch_tools == {"task"}


class TestErrorMessages:
    """Test that error messages are actionable and distinct per loop type."""

    def test_same_args_error_message(self):
        """same_args error should tell model not to retry with same arguments."""
        middleware = RepeatedToolCallMiddleware(max_repeats=3)
        info = {
            "tool_call": {"id": "tc-1"},
            "tool_name": "read_file",
            "loop_type": "same_args",
            "description": "Tool 'read_file' called 4 times with identical arguments",
            "repeat_count": 4,
        }
        msg = middleware._build_error_message(info)
        assert "same arguments" in msg.lower()
        assert "BLOCKED" in msg
        assert "respond to the user" in msg

    def test_same_tool_error_message(self):
        """same_tool error should tell model to stop and respond."""
        middleware = RepeatedToolCallMiddleware(max_repeats=3, max_tool_repeats=5)
        info = {
            "tool_call": {"id": "tc-2"},
            "tool_name": "search",
            "loop_type": "same_tool",
            "description": "Tool 'search' called 6 times (with 5 different argument sets)",
            "repeat_count": 6,
        }
        msg = middleware._build_error_message(info)
        assert "many times" in msg.lower()
        assert "BLOCKED" in msg
        assert "respond to the user" in msg


class TestAlreadyAnsweredToolCalls:
    """Regression tests for issue #182 — stopping a tool must not orphan its output.

    ``after_model`` hooks run innermost-first, so a tool call can already have a result
    by the time this hook runs: the HITL middleware answers a rejected call while
    keeping the call, and the model node emits an AIMessage together with its
    ToolMessage for structured-output responses. Answering such a call again, or
    removing the call the result belongs to, leaves the conversation with a tool result
    that matches no tool call — a hard 400 on every later turn.
    """

    @pytest.mark.asyncio
    async def test_force_stop_never_rewrites_messages(self):
        from langchain_core.messages import AIMessage, ToolMessage

        middleware = RepeatedToolCallMiddleware(max_repeats=3, force_stop_after=2, window_size=20)

        args_hash = middleware._hash_args({"path": "/file.txt"})
        ai_message = AIMessage(
            content="",
            id="msg-789",
            tool_calls=[{"name": "read_personal_file", "args": {"path": "/file.txt"}, "id": "tc-9"}],
        )
        rejection = ToolMessage(
            content="User rejected the tool call.",
            tool_call_id="tc-9",
            name="read_personal_file",
            status="error",
        )

        state = {
            "messages": [ai_message, rejection],
            "tool_call_history": {"read_personal_file": [args_hash] * 5},
        }

        result = await middleware.aafter_model(state, MagicMock())

        assert result is not None
        # The run still stops — but by jumping to END, not by stripping the tool call
        # that ``rejection`` answers, and without answering it a second time.
        assert result["jump_to"] == "end"
        assert "messages" not in result

    @pytest.mark.asyncio
    async def test_no_duplicate_blocked_result_for_answered_call(self):
        from langchain_core.messages import AIMessage, ToolMessage

        middleware = RepeatedToolCallMiddleware(max_repeats=3, force_stop_after=99, window_size=20)

        args_hash = middleware._hash_args({"path": "/file.txt"})
        ai_message = AIMessage(
            content="",
            id="msg-790",
            tool_calls=[{"name": "read_personal_file", "args": {"path": "/file.txt"}, "id": "tc-10"}],
        )
        tool_message = ToolMessage(content="file contents", tool_call_id="tc-10", name="read_personal_file")

        state = {
            "messages": [ai_message, tool_message],
            "tool_call_history": {"read_personal_file": [args_hash] * 3},
        }

        result = await middleware.aafter_model(state, MagicMock())

        assert result is not None
        assert "messages" not in result

    @pytest.mark.asyncio
    async def test_blocked_result_still_emitted_for_unanswered_call(self):
        """The fix must not disarm blocking for calls that have not run yet."""
        from langchain_core.messages import AIMessage, ToolMessage

        middleware = RepeatedToolCallMiddleware(max_repeats=3, force_stop_after=99, window_size=20)

        args_hash = middleware._hash_args({"path": "/file.txt"})
        ai_message = AIMessage(
            content="",
            id="msg-791",
            tool_calls=[{"name": "read_personal_file", "args": {"path": "/file.txt"}, "id": "tc-11"}],
        )

        state = {
            "messages": [ai_message],
            "tool_call_history": {"read_personal_file": [args_hash] * 3},
        }

        result = await middleware.aafter_model(state, MagicMock())

        assert result is not None
        assert len(result["messages"]) == 1
        assert isinstance(result["messages"][0], ToolMessage)
        assert result["messages"][0].tool_call_id == "tc-11"
        assert result["messages"][0].status == "error"

    @pytest.mark.asyncio
    async def test_hook_can_jump_to_end(self):
        """The graph only honours ``jump_to`` when the hook declares it."""
        from langchain.agents.factory import _get_can_jump_to

        assert "end" in _get_can_jump_to(RepeatedToolCallMiddleware(), "after_model")


class TestResponseToolsExempt:
    """The terminal response tools are never loop candidates (issue #182).

    ``FinalResponseSchema`` is how a turn delivers its answer — once per turn, and with
    byte-identical arguments whenever a sub-agent's output is passed through. Since
    ``tool_call_history`` is cumulative for the whole thread, tracking it makes a block
    inevitable on any long conversation.
    """

    @pytest.mark.asyncio
    async def test_final_response_schema_never_blocked(self):
        from langchain_core.messages import AIMessage

        middleware = RepeatedToolCallMiddleware(max_repeats=5, max_tool_repeats=10, window_size=10)

        args = {"task_state": "completed", "message": "", "include_subagent_output": True}
        args_hash = middleware._hash_args(args)
        ai_message = AIMessage(
            content="",
            id="msg-resp",
            tool_calls=[{"name": "FinalResponseSchema", "args": args, "id": "tc-resp"}],
        )

        # Far past both thresholds on the identical-args *and* per-tool counts.
        state = {
            "messages": [ai_message],
            "tool_call_history": {"FinalResponseSchema": [args_hash] * 40},
        }

        result = await middleware.aafter_model(state, MagicMock())

        # Not tracked at all: no block, no force-stop, no history growth for it.
        assert result is not None
        assert "messages" not in result
        assert "jump_to" not in result
        assert len(result["tool_call_history"]["FinalResponseSchema"]) == 40

    @pytest.mark.asyncio
    async def test_sub_agent_response_schema_also_exempt(self):
        from langchain_core.messages import AIMessage

        middleware = RepeatedToolCallMiddleware(max_repeats=1, window_size=10)

        args = {"task_state": "completed"}
        ai_message = AIMessage(
            content="",
            id="msg-resp2",
            tool_calls=[{"name": "SubAgentResponseSchema", "args": args, "id": "tc-resp2"}],
        )
        state = {
            "messages": [ai_message],
            "tool_call_history": {"SubAgentResponseSchema": [middleware._hash_args(args)] * 10},
        }

        result = await middleware.aafter_model(state, MagicMock())

        assert result is not None
        assert "messages" not in result
        assert "jump_to" not in result

    @pytest.mark.asyncio
    async def test_exemption_can_be_disabled(self):
        """Opt-out keeps the old behaviour for callers that want it."""
        from langchain_core.messages import AIMessage, ToolMessage

        middleware = RepeatedToolCallMiddleware(max_repeats=3, force_stop_after=99, response_tools=set())

        args = {"task_state": "completed"}
        ai_message = AIMessage(
            content="",
            id="msg-resp3",
            tool_calls=[{"name": "FinalResponseSchema", "args": args, "id": "tc-resp3"}],
        )
        state = {
            "messages": [ai_message],
            "tool_call_history": {"FinalResponseSchema": [middleware._hash_args(args)] * 5},
        }

        result = await middleware.aafter_model(state, MagicMock())

        assert result is not None
        assert isinstance(result["messages"][0], ToolMessage)

    def test_ordinary_tool_still_tracked(self):
        from agent_common.middleware.loop_detection_middleware import RESPONSE_TOOLS

        middleware = RepeatedToolCallMiddleware(max_repeats=3)

        assert middleware._matches_tool_filter({"name": "search", "args": {}, "id": "x"}) is True
        for name in RESPONSE_TOOLS:
            assert middleware._matches_tool_filter({"name": name, "args": {}, "id": "x"}) is False

    @pytest.mark.asyncio
    async def test_force_stop_seals_every_unanswered_call_on_the_turn(self):
        """No tool call may survive a force-stop unanswered — including untracked ones.

        ``all_tracked_blocked`` ignores calls this middleware doesn't track (an exempt
        response tool, or one filtered out by ``tool_name``), so force-stop can fire on a
        turn that also carries such a call. Leaving it unanswered puts a ``tool_use`` with
        no ``tool_result`` in the checkpoint — the mirror image of the orphaned result,
        and rejected just as hard on the next turn.
        """
        from langchain_core.messages import AIMessage, ToolMessage

        middleware = RepeatedToolCallMiddleware(tool_name="search", max_repeats=3, force_stop_after=2, window_size=20)

        args_hash = middleware._hash_args({"q": "x"})
        ai_message = AIMessage(
            content="",
            id="msg-mixed",
            tool_calls=[
                {"name": "search", "args": {"q": "x"}, "id": "tc-looping"},
                {"name": "read_file", "args": {"path": "/a"}, "id": "tc-untracked"},
            ],
        )

        state = {"messages": [ai_message], "tool_call_history": {"search": [args_hash] * 5}}

        result = await middleware.aafter_model(state, MagicMock())

        assert result is not None
        assert result["jump_to"] == "end"
        answered = {m.tool_call_id for m in result["messages"] if isinstance(m, ToolMessage)}
        assert answered == {"tc-looping", "tc-untracked"}
        # The untracked call did not loop — it simply never ran.
        untracked = next(m for m in result["messages"] if m.tool_call_id == "tc-untracked")
        assert "not executed" in untracked.content


def test_evaluate_program_call_skips_only_the_same_tool_cap():
    """A program's iteration over distinct items is not a loop; its identical re-issues are."""
    from agent_common.middleware.loop_detection_middleware import RepeatedToolCallMiddleware

    mw = RepeatedToolCallMiddleware(max_repeats=2, max_tool_repeats=3, window_size=10)
    history: list[str] = []
    for i in range(8):
        verdict = mw.evaluate("get", {"id": i}, history, program_call=True)
        assert not verdict.blocked
        history = verdict.history
    # The same 8 distinct calls at the model boundary trip the same-tool cap.
    assert mw.evaluate("get", {"id": 99}, history).blocked
    assert mw.evaluate("get", {"id": 99}, history).loop_type == "same_tool"
    # Identical arguments still bind for program calls, at the configured threshold.
    history = []
    for _ in range(2):
        history = mw.evaluate("get", {"id": 1}, history, program_call=True).history
    verdict = mw.evaluate("get", {"id": 1}, history, program_call=True)
    assert verdict.blocked and verdict.loop_type == "same_args"
    assert mw.blocked_message("get", verdict).startswith("BLOCKED: 'get' — Tool 'get' called 2 times with identical")


class TestClientActionPerKind:
    """``client_action`` is counted per ``kind``: fills are capped, page reads apart."""

    @pytest.mark.asyncio
    async def test_fills_with_changing_values_hit_the_same_tool_cap(self):
        from langchain_core.messages import AIMessage

        middleware = RepeatedToolCallMiddleware(max_repeats=3, max_tool_repeats=4, window_size=20)
        history: dict[str, list[str]] = {}
        blocked = None
        for i in range(6):
            call = {
                "name": "client_action",
                "args": {"kind": "apply", "target_type": "F", "target_id": "1", "values": {"n": i}},
                "id": f"tc-{i}",
            }
            result = await middleware.aafter_model(
                {"messages": [AIMessage(content="", tool_calls=[call])], "tool_call_history": history},
                MagicMock(),
            )
            history = result.get("tool_call_history", history)
            if result.get("messages"):
                blocked = i
                break
        assert blocked == 4, "the fifth distinct fill exceeds max_tool_repeats=4"
        assert "client_action[apply]" in history

    @pytest.mark.asyncio
    async def test_page_reads_do_not_count_toward_fills(self):
        from langchain_core.messages import AIMessage

        middleware = RepeatedToolCallMiddleware(max_repeats=3, max_tool_repeats=4, window_size=20)
        apply_hashes = [middleware._hash_args({"kind": "apply", "values": {"n": i}}) for i in range(3)]
        call = {"name": "client_action", "args": {"kind": "read_current_page"}, "id": "tc-r"}
        result = await middleware.aafter_model(
            {
                "messages": [AIMessage(content="", tool_calls=[call])],
                "tool_call_history": {"client_action[apply]": apply_hashes},
            },
            MagicMock(),
        )
        assert not result.get("messages")
        assert result["tool_call_history"]["client_action[read_current_page]"]

    @pytest.mark.asyncio
    async def test_a_blocked_fill_is_refused_again_in_the_next_turn(self):
        """The carry-over into the next turn uses the per-kind key the check reads."""
        from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

        middleware = RepeatedToolCallMiddleware(max_repeats=3, max_tool_repeats=10, window_size=20)
        args = {"kind": "apply", "target_type": "F", "target_id": "1", "values": {"n": 1}}
        blocked_call = {"name": "client_action", "args": args, "id": "tc-b"}
        previous_turn = [
            HumanMessage(content="fill it"),
            AIMessage(content="", tool_calls=[blocked_call]),
            ToolMessage(content="BLOCKED: 'client_action[apply]' — looped", tool_call_id="tc-b"),
            HumanMessage(content="try again"),
        ]
        last_turn = {"client_action[apply]": [middleware._hash_args(args)] * 4}
        carried = await middleware.abefore_agent(
            {"messages": previous_turn, "tool_call_history": last_turn}, MagicMock()
        )
        history = carried["tool_call_history"]
        assert "client_action[apply]" in history

        retry = {"name": "client_action", "args": args, "id": "tc-r"}
        result = await middleware.aafter_model(
            {"messages": [AIMessage(content="", tool_calls=[retry])], "tool_call_history": history}, MagicMock()
        )
        assert result.get("messages") or result.get("jump_to"), "the same fill is refused again"


def test_the_previous_turn_ends_at_the_users_message_not_the_saved_page_context():
    """A saved page block follows the user's message; turns are still split at what the
    user wrote, so the turn before keeps its calls."""
    from agent_common.middleware.loop_detection_middleware import _previous_turn
    from agent_common.middleware.utils import embedded_context_message
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

    first = HumanMessage(content="turn 1")
    page1 = embedded_context_message([first], "PAGE A")
    call = AIMessage(content="", tool_calls=[{"name": "t", "args": {}, "id": "c1"}])
    result = ToolMessage(content="r", tool_call_id="c1")
    second = HumanMessage(content="turn 2")
    page2 = embedded_context_message([first, page1, call, result, AIMessage(content="done"), second], "PAGE B")
    turn = _previous_turn([first, page1, call, result, AIMessage(content="done"), second, page2])
    assert call in turn and result in turn
