"""New tests for ChatOrchestratorUseCase tool-use path (PLAN-0067 W11-3 T-W11-3-02).

These tests verify the new W11-3 behaviours that were not covered by the migrated
test_chat_orchestrator_tool_loop.py:

- test_orchestrator_calls_tool_use_path_as_only_path
- test_orchestrator_tool_calls_emit_tool_call_events
- test_orchestrator_tool_results_injected_into_messages
- test_orchestrator_all_tools_failed_returns_early
- test_orchestrator_tool_result_content_capped_at_4000_chars

SSEEmitter tests:
- test_sse_thinking_event_has_stage
- test_sse_tool_call_event_has_label
- test_sse_tool_result_event_has_item_count
"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

pytestmark = pytest.mark.unit

_FAKE_UUID = "00000000-0000-0000-0000-000000000002"


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _make_llm_tool_response(text: str = "", tool_calls: list | None = None) -> MagicMock:
    resp = MagicMock()
    resp.text = text
    resp.tool_calls = tool_calls or []
    return resp


def _make_tool_use_block(name: str = "get_price_history", inp: dict | None = None) -> MagicMock:
    block = MagicMock()
    block.name = name
    block.input = inp or {"ticker": "AAPL"}
    block.tool_use_id = f"call_{name}"
    return block


def _make_pipeline(first_response: Any = None) -> MagicMock:
    """Build a minimal mock ChatPipeline."""
    pipeline = MagicMock()
    pipeline.validate_input = AsyncMock(return_value="test query")
    pipeline.check_cache = AsyncMock(return_value=None)
    pipeline.check_rate_limit = AsyncMock()
    pipeline.load_history = AsyncMock(return_value=[])
    pipeline.resolve_entities = AsyncMock(return_value=[])
    pipeline.build_prompt = MagicMock(return_value=("system prompt", [], "context"))
    pipeline.rerank_items = AsyncMock(return_value=[])
    pipeline.process_output = MagicMock(return_value=("Answer.", []))
    pipeline.persist_chat = AsyncMock(return_value=(_FAKE_UUID, _FAKE_UUID))
    pipeline.write_completion_cache = AsyncMock()

    default_resp = first_response or _make_llm_tool_response(text="Direct answer.")
    pipeline.llm_chain = MagicMock()
    pipeline.llm_chain.chat_with_tools = AsyncMock(return_value=default_resp)
    pipeline.llm_chain.last_provider_name = "deepinfra"
    pipeline.llm_chain._providers = []

    async def _stream_chat(messages: list, **kwargs: Any):
        yield "Streamed answer."

    pipeline.llm_chain.stream_chat = _stream_chat

    # Real SSEEmitter so we can verify actual event structure.
    from rag_chat.application.pipeline.sse_emitter import SSEEmitter

    pipeline.emitter = SSEEmitter()

    return pipeline


def _make_retrieved_item() -> MagicMock:
    item = MagicMock()
    item.item_type = MagicMock()
    item.item_type.value = "financial"
    item.item_id = "tool:test:AAPL"
    item.score = 0.9
    return item


def _make_executor(return_items: list) -> MagicMock:
    executor = MagicMock()
    registry = MagicMock()
    registry.to_system_prompt_section = MagicMock(return_value="## Tools\n- get_price_history")
    executor._registry = registry
    executor.execute_all = AsyncMock(return_value=return_items)
    return executor


def _make_factory(executor: MagicMock) -> MagicMock:
    factory = MagicMock()
    factory.for_request = MagicMock(return_value=executor)
    return factory


def _make_request() -> Any:
    from uuid import UUID

    from rag_chat.domain.entities.chat import ChatContext, ChatRequest

    return ChatRequest(
        message="What is AAPL price?",
        context=ChatContext(),
        tenant_id=UUID(_FAKE_UUID),
        user_id=UUID(_FAKE_UUID),
        thread_id=None,
    )


async def _collect(orch: Any, request: Any, uow: Any) -> list:
    events: list = []
    async for event in orch.execute_streaming(request, uow):
        events.append(event)
    return events


# ---------------------------------------------------------------------------
# T-W11-3-02 specified tests
# ---------------------------------------------------------------------------


class TestOrchestratorToolUsePath:
    def test_orchestrator_calls_tool_use_path_as_only_path(self) -> None:
        """execute_streaming → tool-use path always called (no classical path).

        Verifies: chat_with_tools is called on every request regardless of content.
        The thinking event is always emitted.
        """
        from rag_chat.application.use_cases.chat_orchestrator import ChatOrchestratorUseCase

        pipeline = _make_pipeline()
        orch = ChatOrchestratorUseCase(pipeline=pipeline)
        request = _make_request()

        events = asyncio.run(_collect(orch, request, MagicMock()))

        # chat_with_tools must always be called
        pipeline.llm_chain.chat_with_tools.assert_called_once()

        # Thinking event must always be emitted
        event_types = [e.get("event") for e in events]
        assert "thinking" in event_types

        # Stream must complete normally
        assert "done" in event_types

    def test_orchestrator_tool_calls_emit_tool_call_events(self) -> None:
        """When LLM response has tool_calls → 'tool_call' SSE events yielded.

        Verifies: one 'tool_call' event per tool_use block, emitted BEFORE execute_all.

        E-6: We use a two-call mock: first returns tool_calls, second returns a
        direct answer so the loop terminates after one tool round.
        """
        from rag_chat.application.use_cases.chat_orchestrator import ChatOrchestratorUseCase

        block = _make_tool_use_block("get_price_history")
        pipeline = _make_pipeline()

        # First LLM call: tool_calls; second call: direct answer (breaks loop).
        call_n = [0]

        async def _two_call(messages, tools=None, **kwargs):
            call_n[0] += 1
            if call_n[0] == 1:
                return _make_llm_tool_response(tool_calls=[block])
            return _make_llm_tool_response(text="AAPL is $150.", tool_calls=[])

        pipeline.llm_chain.chat_with_tools = _two_call

        item = _make_retrieved_item()
        executor = _make_executor([item])
        factory = _make_factory(executor)

        orch = ChatOrchestratorUseCase(pipeline=pipeline, tool_executor_factory=factory)
        events = asyncio.run(_collect(orch, _make_request(), MagicMock()))

        tool_call_events = [e for e in events if e.get("event") == "tool_call"]
        assert len(tool_call_events) == 1
        data = json.loads(tool_call_events[0]["data"])
        assert data["tool"] == "get_price_history"

    def test_orchestrator_tool_results_injected_into_messages(self) -> None:
        """After execute_all → tool_result turns injected into messages for next iteration.

        E-6: In the multi-turn loop, after tool execution the results are injected
        into messages. On the next iteration the LLM sees the context and can answer.
        Verifies: the second LLM call receives messages with system, user, assistant roles.
        """
        from rag_chat.application.use_cases.chat_orchestrator import ChatOrchestratorUseCase

        block = _make_tool_use_block("get_price_history")
        pipeline = _make_pipeline()

        captured_messages: list = []
        call_n = [0]

        async def _capture_and_answer(messages, tools=None, **kwargs):
            call_n[0] += 1
            captured_messages.clear()
            captured_messages.extend(messages)
            if call_n[0] == 1:
                return _make_llm_tool_response(tool_calls=[block])
            return _make_llm_tool_response(text="Answer based on data.", tool_calls=[])

        pipeline.llm_chain.chat_with_tools = _capture_and_answer

        item = _make_retrieved_item()
        executor = _make_executor([item])
        factory = _make_factory(executor)

        orch = ChatOrchestratorUseCase(pipeline=pipeline, tool_executor_factory=factory)
        asyncio.run(_collect(orch, _make_request(), MagicMock()))

        # After the first tool round, messages include system, user, assistant, and user (results).
        roles = [m.get("role") for m in captured_messages]
        assert "system" in roles
        assert "user" in roles
        assert "assistant" in roles

    def test_orchestrator_all_tools_failed_returns_early(self) -> None:
        """When all tool results are None → WORDED refusal emitted, second LLM turn NOT called.

        Verifies the all-tools-failed guard that prevents hallucination.

        2026-06-12 root-cause audit Theme E (fix #3): the guard now streams a
        worded "I couldn't find a match…" answer instead of an empty error body.
        """
        from rag_chat.application.use_cases.chat_orchestrator import ChatOrchestratorUseCase

        block = _make_tool_use_block("get_price_history")
        first_resp = _make_llm_tool_response(tool_calls=[block])
        pipeline = _make_pipeline(first_response=first_resp)

        second_turn_count = [0]

        async def _should_not_be_called(messages: list, **kwargs: Any):
            second_turn_count[0] += 1
            yield "Should not appear."

        pipeline.llm_chain.stream_chat = _should_not_be_called

        # All tools return None
        executor = _make_executor([None])
        factory = _make_factory(executor)

        orch = ChatOrchestratorUseCase(pipeline=pipeline, tool_executor_factory=factory)
        events = asyncio.run(_collect(orch, _make_request(), MagicMock()))

        # Second turn must NOT have been called
        assert second_turn_count[0] == 0

        # Worded body (final_answer) must be in stream; no empty error.
        final_events = [e for e in events if e.get("event") == "final_answer"]
        assert len(final_events) == 1
        assert "couldn't find a match" in json.loads(final_events[0]["data"])["text"]
        assert not any(e.get("event") == "error" for e in events)

    def test_orchestrator_tool_result_content_capped_at_4000_chars(self) -> None:
        """Large per-tool RAW row payload (> 4000 chars) must be capped.

        Verifies: _TOOL_RESULT_MAX_CHARS = 4000 cap is applied before injection
        into messages for the next LLM iteration.

        chat-citation-pipeline edit 3 (2026-08): each ``role="tool"`` message now
        carries ITS OWN result with explicit ``row 0:``/``row 1:`` prefixes (so the
        model sees each tool's 0-based rows) instead of a merged cross-tool block.
        The per-tool budget is ``_TOOL_RESULT_MAX_CHARS // n_tools`` — with a single
        tool that is the full 4000-char cap. The single authoritative numbered
        evidence block is now injected once, just before synthesis.
        """
        from rag_chat.application.use_cases.chat_orchestrator import ChatOrchestratorUseCase

        block = _make_tool_use_block("get_price_history")
        pipeline = _make_pipeline()

        captured_tool_content: list[str] = []
        captured_tool_ids: list[str] = []
        call_n = [0]

        async def _two_call_capture(messages: list, tools=None, **kwargs: Any):
            call_n[0] += 1
            # Capture tool-role messages on the second call (post-injection).
            if call_n[0] == 2:
                for msg in messages:
                    if msg.get("role") == "tool":
                        captured_tool_content.append(str(msg.get("content", "")))
                        captured_tool_ids.append(str(msg.get("tool_call_id", "")))
            if call_n[0] == 1:
                return _make_llm_tool_response(tool_calls=[block])
            return _make_llm_tool_response(text="Answer.", tool_calls=[])

        pipeline.llm_chain.chat_with_tools = _two_call_capture

        # The per-tool row payload is built from the item's ``text``; make it long
        # so the per-tool cap is exercised. The per-tool budget is
        # ``_TOOL_RESULT_MAX_CHARS // n_tools`` (= _TOOL_RESULT_MAX_CHARS for one tool).
        from rag_chat.application.use_cases.chat_orchestrator import _TOOL_RESULT_MAX_CHARS

        item = _make_retrieved_item()
        item.text = "A" * (_TOOL_RESULT_MAX_CHARS + 5000)
        executor = _make_executor([item])
        factory = _make_factory(executor)

        orch = ChatOrchestratorUseCase(pipeline=pipeline, tool_executor_factory=factory)
        asyncio.run(_collect(orch, _make_request(), MagicMock()))

        # Spec invariants: exactly one tool message per tool call, each with a
        # non-empty tool_call_id; the content carries the (capped) per-tool rows.
        assert captured_tool_content, "expected role='tool' message(s) in second-turn payload"
        assert all(
            tid for tid in captured_tool_ids
        ), f"every role='tool' message must carry a tool_call_id; got {captured_tool_ids!r}"
        # Per-tool RAW rows carry the explicit row prefix.
        assert "row 0:" in captured_tool_content[0]
        # The oversized text must be capped at the per-tool budget.
        assert len(captured_tool_content[0]) <= _TOOL_RESULT_MAX_CHARS
        # The capped portion must still contain "A" (sanity that we didn't strip everything).
        assert "A" in captured_tool_content[0]


# ---------------------------------------------------------------------------
# SSEEmitter new tests
# ---------------------------------------------------------------------------


class TestSSEThinkingEvent:
    def test_sse_thinking_event_has_stage(self) -> None:
        """emit_thinking() returns event with 'stage' field (PLAN-0067 W11-3 T-W11-3-01)."""
        from rag_chat.application.pipeline.sse_emitter import SSEEmitter

        emitter = SSEEmitter()
        event = emitter.emit_thinking(stage="tool_classification")

        assert event["event"] == "thinking"
        data = json.loads(event["data"])
        assert data["stage"] == "tool_classification"

    def test_sse_thinking_default_stage(self) -> None:
        """emit_thinking() defaults to stage='tool_classification'."""
        from rag_chat.application.pipeline.sse_emitter import SSEEmitter

        emitter = SSEEmitter()
        event = emitter.emit_thinking()
        data = json.loads(event["data"])

        assert data["stage"] == "tool_classification"

    def test_sse_thinking_custom_stage(self) -> None:
        """emit_thinking(stage='X') propagates the custom stage value."""
        from rag_chat.application.pipeline.sse_emitter import SSEEmitter

        emitter = SSEEmitter()
        event = emitter.emit_thinking(stage="entity_resolution")
        data = json.loads(event["data"])

        assert data["stage"] == "entity_resolution"


class TestSSEToolCallLabel:
    def test_sse_tool_call_event_has_label(self) -> None:
        """emit_tool_call() includes a 'label' field (PLAN-0067 W11-3 T-W11-3-01)."""
        from rag_chat.application.pipeline.sse_emitter import SSEEmitter

        emitter = SSEEmitter()
        event = emitter.emit_tool_call("get_price_history", {"ticker": "AAPL"})
        data = json.loads(event["data"])

        assert "label" in data
        # Label must be a human-readable string
        assert isinstance(data["label"], str)
        assert len(data["label"]) > 0

    def test_sse_tool_call_known_tool_has_proper_label(self) -> None:
        """Known tools use their descriptive label from _TOOL_LABELS."""
        from rag_chat.application.pipeline.sse_emitter import SSEEmitter

        emitter = SSEEmitter()

        # Known tools must have specific labels
        cases = [
            ("get_price_history", "Fetching price history..."),
            ("get_fundamentals_history", "Fetching fundamentals..."),
            ("search_documents", "Searching documents..."),
        ]
        for tool_name, expected_label in cases:
            event = emitter.emit_tool_call(tool_name, {})
            data = json.loads(event["data"])
            assert data["label"] == expected_label, f"Wrong label for {tool_name}"


class TestSSEToolResultItemCount:
    def test_sse_tool_result_event_has_item_count(self) -> None:
        """emit_tool_result() includes an 'item_count' field (PLAN-0067 W11-3 T-W11-3-01)."""
        from rag_chat.application.pipeline.sse_emitter import SSEEmitter

        emitter = SSEEmitter()
        event = emitter.emit_tool_result("get_price_history", status="ok", item_count=7)
        data = json.loads(event["data"])

        assert "item_count" in data
        assert data["item_count"] == 7

    def test_sse_tool_result_item_count_zero_on_empty(self) -> None:
        """item_count=0 for empty status signals 'no results found'."""
        from rag_chat.application.pipeline.sse_emitter import SSEEmitter

        emitter = SSEEmitter()
        event = emitter.emit_tool_result("search_claims", status="empty", item_count=0)
        data = json.loads(event["data"])

        assert data["item_count"] == 0
        assert data["status"] == "empty"

    def test_sse_tool_result_status_is_string(self) -> None:
        """status must be a string ('ok'|'error'|'empty'), not a boolean."""
        from rag_chat.application.pipeline.sse_emitter import SSEEmitter

        emitter = SSEEmitter()
        for status in ("ok", "error", "empty"):
            event = emitter.emit_tool_result("get_price_history", status=status)
            data = json.loads(event["data"])
            assert isinstance(data["status"], str)
            assert data["status"] == status


# ─────────────────────────────────────────────────────────────────────────────
# PLAN-0095 W2 T-W2-03: classifier ↔ cache reorder.
# Cache check now runs BEFORE validate_input so a cache hit short-circuits
# the 5-8 s LLM injection classifier on the 15% cache-hit fast path.
# ─────────────────────────────────────────────────────────────────────────────


class TestChatPipelineCacheBeforeClassifier:
    def test_chat_pipeline_cache_hit_skips_classifier(self) -> None:
        """Cache HIT → validate_input is NOT invoked (latency fast-path).

        WHY this matters: validate_input runs the LLM injection classifier
        (Layer 2) which takes 5-8 s on DeepInfra. For the ~15% of requests
        that are cache hits, that latency is pure waste — the cached response
        was already classifier-validated on its first write.
        """
        from rag_chat.application.use_cases.chat_orchestrator import ChatOrchestratorUseCase

        pipeline = _make_pipeline()
        # Force a cache HIT — return a payload with an answer.
        pipeline.check_cache = AsyncMock(return_value={"answer": "cached answer"})

        orch = ChatOrchestratorUseCase(pipeline=pipeline)
        events = asyncio.run(_collect(orch, _make_request(), MagicMock()))

        # The classifier (validate_input) MUST NOT be invoked on cache hit.
        pipeline.validate_input.assert_not_called()
        # Cache check WAS invoked.
        pipeline.check_cache.assert_called_once()
        # The cached payload's "answer" was streamed to the client.
        token_events = [e for e in events if e.get("event") == "token"]
        assert any("cached answer" in str(e.get("data", "")) for e in token_events)

    def test_chat_pipeline_cache_miss_still_runs_classifier(self) -> None:
        """Cache MISS → validate_input runs as normal (fall-through to slow path).

        Confirms the reorder did not weaken the classifier on the miss path —
        the only path that ever sees raw user input.
        """
        from rag_chat.application.use_cases.chat_orchestrator import ChatOrchestratorUseCase

        pipeline = _make_pipeline()
        # Force a cache MISS (default in _make_pipeline already returns None).
        pipeline.check_cache = AsyncMock(return_value=None)

        orch = ChatOrchestratorUseCase(pipeline=pipeline)
        asyncio.run(_collect(orch, _make_request(), MagicMock()))

        # Both must have been called exactly once.
        pipeline.check_cache.assert_called_once()
        pipeline.validate_input.assert_called_once()


# ─────────────────────────────────────────────────────────────────────────────
# 2026-06-12 root-cause audit Theme D — plan-only synthesis guard
#
# chain_nvda_competitor_growth_rank shipped a future-tense PLAN ("I'll start
# by… **Step 1**… Let me first…") as the final answer. The synthesis-turn guard
# must detect a plan-only synthesis, re-prompt ONCE for a direct answer, and ship
# the repaired text (or a worded refusal if the re-prompt also fails).
# ─────────────────────────────────────────────────────────────────────────────
# Verbatim plan-only answer from the run_20260612T183758Z artifact (pre-banner).
_PLAN_ONLY_SYNTHESIS = (
    "I'll start by identifying NVIDIA's main competitors and then check their revenue growth.\n\n"
    "**Step 1: Find NVIDIA's competitors**\n\n"
    "I'll search for relationships and entity paths for NVIDIA.\n\n"
    "**Step 2: Get competitor revenue data**\n\n"
    "Let me first get the entity intelligence for NVIDIA to identify competitors, "
    "then fetch fundamentals for those competitors."
)


class TestPlanOnlySynthesisGuard:
    def _build(self, stream_seq: list[str]) -> tuple[Any, list[int]]:
        """Pipeline whose stream_chat yields stream_seq[i] on the i-th call."""
        block = _make_tool_use_block("search_documents", {"query": "NVDA competitors"})
        first_resp = _make_llm_tool_response(tool_calls=[block])
        pipeline = _make_pipeline(first_response=first_resp)

        call_idx = [0]

        async def _stream(messages: list, **kwargs: Any):
            i = call_idx[0]
            call_idx[0] += 1
            yield stream_seq[min(i, len(stream_seq) - 1)]

        pipeline.llm_chain.stream_chat = _stream
        # Pass the final text through unchanged so the final_answer body reflects
        # the repaired/refused ``full_text`` (the default mock returns "Answer.").
        pipeline.process_output = MagicMock(side_effect=lambda text, items, *args: (text, []))

        # A real retrieved item so synthesis runs (not the all-tools-failed path).
        item = _make_retrieved_item()
        item.text = "NVIDIA competes with AMD and Intel in GPUs."
        item.citation_meta = None
        from rag_chat.application.use_cases.chat_orchestrator import ChatOrchestratorUseCase

        factory = _make_factory(_make_executor([item]))
        orch = ChatOrchestratorUseCase(pipeline=pipeline, tool_executor_factory=factory)
        return orch, call_idx

    def test_plan_only_synthesis_repaired_by_reprompt(self) -> None:
        """A plan-only synthesis triggers a re-prompt that yields a real answer."""
        substantive = "NVIDIA's main competitors are AMD and Intel."
        orch, call_idx = self._build([_PLAN_ONLY_SYNTHESIS, substantive])
        events = asyncio.run(_collect(orch, _make_request(), MagicMock()))

        # The re-prompt fired (stream_chat called twice) and the repaired answer ships.
        assert call_idx[0] == 2
        final = [e for e in events if e.get("event") == "final_answer"]
        assert final, f"expected final_answer, got {[e.get('event') for e in events]}"
        body = json.loads(final[0]["data"])["text"]
        assert "I'll start by" not in body
        assert "Step 1" not in body
        assert "AMD and Intel" in body

    def test_plan_only_synthesis_refused_when_reprompt_also_plan(self) -> None:
        """When the re-prompt ALSO returns a plan, ship a worded refusal — never a plan."""
        from rag_chat.application.use_cases.chat_orchestrator import _PLAN_ONLY_REFUSAL

        orch, call_idx = self._build([_PLAN_ONLY_SYNTHESIS, _PLAN_ONLY_SYNTHESIS])
        events = asyncio.run(_collect(orch, _make_request(), MagicMock()))

        assert call_idx[0] == 2  # re-prompt attempted once
        final = [e for e in events if e.get("event") == "final_answer"]
        assert final
        body = json.loads(final[0]["data"])["text"]
        assert "I'll start by" not in body
        assert "Step 1" not in body
        assert body == _PLAN_ONLY_REFUSAL
