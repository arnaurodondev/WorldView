"""LIVE-PATH entity-grounding tests for the tool-use ReAct loop (RC1 / M1).

The adversarial review's M1 blocker: the entity-miss penalty + hard-drop must
run on the ACTUAL live chat path (``ChatOrchestratorUseCase`` tool-use loop →
rerank → context-block assembly), not only in ``FusionPipeline`` (which is the
eval-only ``/v1/internal/retrieve`` path). These tests drive a real turn through
the orchestrator and assert that an AT&T-only article — whose entity set is
disjoint from a SpaceX question — is DROPPED below every SpaceX item before the
pool reaches rerank + ``build_prompt`` (the numbered context block).

The hook under test is ``chat_orchestrator._entity_ground_pool`` →
``entity_match.ground_items_by_entities``.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest
from rag_chat.domain.entities.chat import CitationMeta, ResolvedEntity, RetrievedItem
from rag_chat.domain.enums import ItemType

pytestmark = pytest.mark.unit

_FAKE_UUID = "00000000-0000-0000-0000-000000000002"
_SPACEX_ID = UUID("018f0000-0000-7000-8000-0000000005ac")
_TESLA_ID = UUID("018f0000-0000-7000-8000-00000000751a")


def _chunk(item_id: str, entity_name: str, text: str, score: float = 0.7) -> RetrievedItem:
    """A real ItemType.chunk RetrievedItem (the hard-drop only targets chunks)."""
    return RetrievedItem.create(
        item_id=item_id,
        item_type=ItemType.chunk,
        text=text,
        score=score,
        trust_weight=0.8,
        citation_meta=CitationMeta(
            title=None,
            url=None,
            source_name="news",
            published_at=None,
            entity_name=entity_name,
        ),
    )


def _resolved_spacex_entity() -> ResolvedEntity:
    """A resolved question entity for SpaceX (a KG-tracked private company, no ticker).

    Models the resolvable case: SpaceX has a canonical KG entity_id + name but no
    public ticker. The live grounding scopes on ``{spacex, <entity_id>}`` and the
    SpaceX news chunks match on ``citation_meta.entity_name`` while the AT&T chunk
    matches nothing.
    """
    return ResolvedEntity(
        entity_id=_SPACEX_ID,
        canonical_name="SpaceX",
        entity_type="ORG",
        confidence=0.95,
        matched_text="SpaceX",
        ticker=None,
    )


def _resolved_tesla_entity() -> ResolvedEntity:
    """Tesla resolved by NAME only — NO ticker (the documented TSLA-resolver fault).

    The question resolves to ``{tesla, tesla, inc.}`` with ticker=None, so a chunk
    tagged only ``entity_name="TSLA"`` (whose body never says tesla/tsla) can ONLY
    be grounded via the LLM-passed ticker (``query_fundamentals(ticker="TSLA")``).
    """
    return ResolvedEntity(
        entity_id=_TESLA_ID,
        canonical_name="Tesla, Inc.",
        entity_type="ORG",
        confidence=0.95,
        matched_text="Tesla",
        ticker=None,
    )


def _make_pipeline(captured: dict[str, Any], resolved_entities: list | None = None) -> MagicMock:
    """Mock ChatPipeline that captures the item pool reaching rerank + assembly."""
    pipeline = MagicMock()
    pipeline.validate_input = AsyncMock(return_value="Tell me about SpaceX's latest funding")
    pipeline.check_cache = AsyncMock(return_value=None)
    pipeline.check_rate_limit = AsyncMock()
    pipeline.load_history = AsyncMock(return_value=[])
    # Resolve the question to the private SpaceX entity (no ticker / no entity_id)
    # so _question_entity_ids == {"spacex", ...} and the live grounding fires.
    pipeline.resolve_entities = AsyncMock(
        return_value=resolved_entities if resolved_entities is not None else [_resolved_spacex_entity()]
    )

    def _capture_rerank(query: str, items: list) -> Any:
        captured.setdefault("rerank_pools", []).append(list(items))
        # Return [] so downstream falls back to the (grounded) non_none_items;
        # the assertion is on what the LIVE pool contained, not rerank ordering.
        return []

    pipeline.rerank_items = AsyncMock(side_effect=_capture_rerank)

    def _capture_build_prompt(items: list, *args: Any, **kwargs: Any) -> Any:
        captured.setdefault("prompt_pools", []).append(list(items))
        return ("system prompt", [], "context block")

    pipeline.build_prompt = MagicMock(side_effect=_capture_build_prompt)
    # B (citation-pipeline) widened process_output to (text, items, rerank_scores);
    # *args absorbs the _rerank_scores map so this live-path mock stays valid.
    pipeline.process_output = MagicMock(side_effect=lambda text, items, *args: (text, []))
    pipeline.persist_chat = AsyncMock(return_value=(_FAKE_UUID, _FAKE_UUID))
    pipeline.write_completion_cache = AsyncMock()

    pipeline.llm_chain = MagicMock()
    pipeline.llm_chain.last_provider_name = "deepinfra"
    pipeline.llm_chain._providers = []

    async def _stream_chat(messages: list, **kwargs: Any):
        yield "SpaceX raised a new funding round."

    pipeline.llm_chain.stream_chat = _stream_chat

    from rag_chat.application.pipeline.sse_emitter import SSEEmitter

    pipeline.emitter = SSEEmitter()
    return pipeline


def _make_orch(
    return_items: list,
    *,
    resolved_entities: list | None = None,
    tool_name: str = "search_documents",
    tool_input: dict | None = None,
) -> Any:
    from rag_chat.application.use_cases.chat_orchestrator import ChatOrchestratorUseCase

    captured: dict[str, Any] = {}
    pipeline = _make_pipeline(captured, resolved_entities)

    executor = MagicMock()
    registry = MagicMock()
    registry.to_system_prompt_section = MagicMock(return_value=f"## Tools\n- {tool_name}")
    executor._registry = registry
    # execute_all returns ONE entry per tool call; the single tool call's result
    # is the list of retrieved items (flattened by the loop).
    executor.execute_all = AsyncMock(return_value=[return_items])
    factory = MagicMock()
    factory.for_request = MagicMock(return_value=executor)

    # One tool call on iteration 0, no calls on iteration 1 → loop exits. The
    # tool INPUT is what feeds _prior_tool_calls → the ticker-inclusive
    # llm_chosen_ids the grounding hook uses.
    block = MagicMock()
    block.name = tool_name
    block.input = tool_input if tool_input is not None else {"query": "SpaceX funding"}
    block.tool_use_id = f"call_{tool_name}"
    ct = {"i": 0}

    async def _two_call(messages: Any, tools: Any = None, **_: Any) -> Any:
        ct["i"] += 1
        resp = MagicMock()
        resp.text = ""
        resp.tool_calls = [block] if ct["i"] == 1 else []
        return resp

    pipeline.llm_chain.chat_with_tools = _two_call
    orch = ChatOrchestratorUseCase(pipeline=pipeline, tool_executor_factory=factory)
    return orch, captured


def _make_request() -> Any:
    from rag_chat.domain.entities.chat import ChatContext, ChatRequest

    return ChatRequest(
        message="Tell me about SpaceX's latest funding round",
        context=ChatContext(),
        tenant_id=UUID(_FAKE_UUID),
        user_id=UUID(_FAKE_UUID),
        thread_id=None,
    )


async def _collect(orch: Any, request: Any, uow: Any) -> None:
    async for _ev in orch.execute_streaming(request, uow):
        pass


def _all_pools(captured: dict[str, Any]) -> list[list]:
    return captured.get("rerank_pools", []) + captured.get("prompt_pools", [])


class TestLivePathEntityGrounding:
    def test_att_only_article_dropped_below_every_spacex_item(self) -> None:
        """AT&T-only chunk (disjoint from {SpaceX}) is dropped from the live pool.

        Two SpaceX chunks (>= MIN_MATCHING_FOR_HARD_DROP) survive, so the entity
        miss is HARD-DROPPED before rerank + context-block assembly.
        """
        att = _chunk("chunk:att", "AT&T", "AT&T expands its 5G fiber network nationwide.", score=0.9)
        sx1 = _chunk("chunk:spacex-1", "SpaceX", "SpaceX closed a Series X funding round.", score=0.6)
        sx2 = _chunk("chunk:spacex-2", "SpaceX", "SpaceX Starship reached orbit; investors bullish.", score=0.55)

        orch, captured = _make_orch([att, sx1, sx2])
        asyncio.run(_collect(orch, _make_request(), MagicMock()))

        pools = _all_pools(captured)
        assert pools, "the live loop must have reached rerank/build_prompt at least once"
        for pool in pools:
            ids = [it.item_id for it in pool]
            assert "chunk:att" not in ids, f"AT&T miss must be dropped on the live path; got {ids}"
            assert "chunk:spacex-1" in ids and "chunk:spacex-2" in ids, f"SpaceX items must survive; got {ids}"

    def test_soft_first_keeps_att_when_only_one_spacex_item(self) -> None:
        """Soft-first: a lone SpaceX match (< MIN_MATCHING) never empties the pool.

        With only one matching candidate the hard-drop is suppressed, so the AT&T
        chunk is RETAINED (the reranker, not this filter, arbitrates ordering).
        This guards against over-filtering a thinly-covered/private entity.
        """
        att = _chunk("chunk:att", "AT&T", "AT&T expands its 5G fiber network nationwide.", score=0.9)
        sx1 = _chunk("chunk:spacex-1", "SpaceX", "SpaceX closed a Series X funding round.", score=0.6)

        orch, captured = _make_orch([att, sx1])
        asyncio.run(_collect(orch, _make_request(), MagicMock()))

        pools = _all_pools(captured)
        assert pools
        # At least one pool retains BOTH (no hard drop with a single match).
        assert any(
            {"chunk:att", "chunk:spacex-1"} <= {it.item_id for it in pool} for pool in pools
        ), "soft-first must retain the AT&T item when only one SpaceX match exists"

    def test_ticker_only_tagged_chunk_retained_via_llm_chosen_id(self) -> None:
        """Gate parity: a chunk grounded ONLY by an LLM-passed ticker is RETAINED.

        The documented TSLA-resolver fault: the question resolves to
        ``{tesla, tesla, inc.}`` with NO ticker, the LLM called
        ``query_fundamentals(ticker="TSLA")``, and a Tesla chunk is tagged
        ``entity_name="TSLA"`` with a body that never says tesla/tsla. The
        grounding GATE admits it via ``llm_chosen_ids`` (which walks ticker
        fields); the live hook must too — otherwise it over-drops the item once
        ≥2 other Tesla chunks survive. Regression for the ticker-inclusive
        ``_collect_llm_chosen_grounding_ids`` collector.
        """
        # entity_name="TSLA", body deliberately free of "tesla"/"tsla" — the ONLY
        # grounding path is the ticker the LLM passed to query_fundamentals.
        tsla = _chunk("chunk:tsla", "TSLA", "Q3 automotive revenue rose on higher deliveries.", score=0.9)
        t1 = _chunk("chunk:tesla-1", "Tesla, Inc.", "Tesla opened a new gigafactory.", score=0.6)
        t2 = _chunk("chunk:tesla-2", "Tesla, Inc.", "Tesla energy storage deployments climbed.", score=0.55)

        orch, captured = _make_orch(
            [tsla, t1, t2],
            resolved_entities=[_resolved_tesla_entity()],
            tool_name="query_fundamentals",
            tool_input={"ticker": "TSLA"},
        )
        asyncio.run(_collect(orch, _make_request(), MagicMock()))

        pools = _all_pools(captured)
        assert pools, "the live loop must have reached rerank/build_prompt at least once"
        for pool in pools:
            ids = [it.item_id for it in pool]
            # The ticker-tagged chunk is grounded (via llm_chosen_ids) → RETAINED
            # even though ≥2 name-matched Tesla chunks survive.
            assert "chunk:tsla" in ids, f"ticker-tagged chunk must be retained (gate parity); got {ids}"
            assert "chunk:tesla-1" in ids and "chunk:tesla-2" in ids
