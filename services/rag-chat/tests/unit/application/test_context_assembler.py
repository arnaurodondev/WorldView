"""Unit tests for ContextAssembler, ContradictionAssembler, and PromptBuilder (T-F-2-02)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from rag_chat.application.pipeline.context_assembler import (
    ContextAssembler,
    ContradictionAssembler,
)
from rag_chat.domain.entities.chat import CitationMeta, RetrievedItem
from rag_chat.domain.entities.conversation import ContradictionRef
from rag_chat.domain.enums import ItemType

pytestmark = pytest.mark.unit


def _item(
    item_id: str = "id-1",
    text: str = "Some evidence text.",
    score: float = 0.80,
    trust: float = 0.90,
    published_at: datetime | None = None,
    source_name: str | None = "SEC",
) -> RetrievedItem:
    return RetrievedItem.create(
        item_id=item_id,
        item_type=ItemType.chunk,
        text=text,
        score=score,
        trust_weight=trust,
        citation_meta=CitationMeta(
            title=None,
            url=None,
            source_name=source_name,
            published_at=published_at,
            entity_name=None,
        ),
        published_at=published_at,
    )


@pytest.fixture
def assembler() -> ContextAssembler:
    return ContextAssembler()


@pytest.fixture
def contradiction_assembler() -> ContradictionAssembler:
    return ContradictionAssembler()


@pytest.mark.unit
def test_context_assembler_numbers_items(assembler: ContextAssembler) -> None:
    """First item gets [1] marker in the output."""
    items = [_item("a"), _item("b")]
    result = assembler.assemble(items)
    assert "[1]" in result
    assert "[2]" in result


@pytest.mark.unit
def test_context_assembler_respects_token_budget(assembler: ContextAssembler) -> None:
    """Very many large items -> output stays within token budget."""
    large_items = [_item(f"item-{i}", text="x" * 2000) for i in range(50)]
    result = assembler.assemble(large_items)
    # Should be well under 32k chars
    assert len(result) < 35_000


@pytest.mark.unit
def test_context_assembler_empty_returns_empty(assembler: ContextAssembler) -> None:
    """No items -> empty string."""
    assert assembler.assemble([]) == ""


@pytest.mark.unit
def test_context_assembler_includes_date(assembler: ContextAssembler) -> None:
    """Published date is included in the context block."""
    item = _item(published_at=datetime(2024, 3, 15, tzinfo=UTC))
    result = assembler.assemble([item])
    assert "2024-03-15" in result


@pytest.mark.unit
def test_context_assembler_unknown_date_on_none(assembler: ContextAssembler) -> None:
    """Items without published_at show 'unknown date'."""
    item = _item(published_at=None)
    result = assembler.assemble([item])
    assert "unknown date" in result


@pytest.mark.unit
def test_contradiction_assembler_empty_returns_empty(
    contradiction_assembler: ContradictionAssembler,
) -> None:
    """No contradictions -> empty text block."""
    block = contradiction_assembler.build([])
    assert not block.has_contradictions
    assert block.text == ""


@pytest.mark.unit
def test_contradiction_assembler_builds_block(
    contradiction_assembler: ContradictionAssembler,
) -> None:
    """Contradictions present -> warning block with claim_type included."""
    ref = ContradictionRef(
        claim_type="revenue_growth",
        strength=0.75,
        sides=({"text": "Revenue grew"}, {"text": "Revenue fell"}),
    )
    block = contradiction_assembler.build([ref])
    assert block.has_contradictions
    assert "revenue_growth" in block.text
    assert len(block.refs) == 1


@pytest.mark.unit
def test_context_assembler_preserves_caller_order_bp669(assembler: ContextAssembler) -> None:
    """BP-669 ORDER CONTRACT — items are numbered in the EXACT order given.

    The assembler used to re-sort by fusion_score before numbering, while
    ``OutputProcessor.process`` resolved ``[N]`` markers against the
    UNSORTED reranked list — every citation pointed at the wrong source
    whenever rerank order != fusion order (live Apple-news failure:
    citations carried Tampa Bay / Anthropic articles while the answer cited
    Morgan Stanley / EU-delay / BofA stories).
    """
    # low-score item FIRST, high-score item SECOND — a fusion sort would swap them.
    low = _item("low", text="LOW-SCORE-ITEM unique text", score=0.10, trust=0.10)
    high = _item("high", text="HIGH-SCORE-ITEM unique text", score=0.99, trust=0.99)
    assert high.fusion_score > low.fusion_score

    block = assembler.assemble([low, high])
    # chat-citation-pipeline edit 2: numbered lines now carry a
    # ``(source: …)`` provenance anchor, but the ORDER contract is unchanged.
    assert block.index("LOW-SCORE-ITEM") < block.index("HIGH-SCORE-ITEM")
    assert block.index("[1] (source:") < block.index("[2] (source:")


# ── chat-citation-pipeline (2026-08) — provenance anchor + speculative header ──


def _stamped_item(
    item_id: str,
    text: str,
    *,
    source_tool: str,
    source_row: int,
    speculative: bool = False,
    item_type: ItemType = ItemType.chunk,
) -> RetrievedItem:
    """A RetrievedItem carrying (tool, row) provenance and an optional speculative flag."""
    base = RetrievedItem.create(
        item_id=item_id,
        item_type=item_type,
        text=text,
        score=0.8,
        trust_weight=0.9,
        citation_meta=CitationMeta(
            title=text[:20],
            url=None,
            source_name="polymarket" if speculative else "SEC",
            published_at=None,
            entity_name=None,
        ),
        speculative=speculative,
    )
    from dataclasses import replace

    return replace(base, source_tool=source_tool, source_row=source_row)


@pytest.mark.unit
def test_context_assembler_renders_tool_row_provenance(assembler: ContextAssembler) -> None:
    """Each numbered line carries its resolution-keyspace ``(source: <tool> row N)``."""
    items = [
        _stamped_item("i0", "First evidence.", source_tool="search_documents", source_row=0),
        _stamped_item("i1", "Second evidence.", source_tool="get_entity_news", source_row=1),
    ]
    block = assembler.assemble(items)
    assert "[1] (source: search_documents row 0)" in block
    assert "[2] (source: get_entity_news row 1)" in block


@pytest.mark.unit
def test_context_assembler_speculative_header_for_prediction_market(assembler: ContextAssembler) -> None:
    """Prediction-market items render under the explicit crowd-implied-odds header, in place."""
    items = [
        _stamped_item("fact", "AAPL revenue is X.", source_tool="query_fundamentals", source_row=0),
        _stamped_item(
            "pm",
            "Yes 63% on the 2026 outcome.",
            source_tool="get_prediction_markets",
            source_row=0,
            speculative=True,
            item_type=ItemType.prediction_market,
        ),
    ]
    block = assembler.assemble(items)
    assert "PREDICTION MARKET — crowd-implied odds, not a reported fact" in block
    # Order preserved (BP-669): the speculative item is still numbered [2], in place.
    assert block.index("AAPL revenue") < block.index("Yes 63%")
    assert "[2]" in block


@pytest.mark.unit
def test_ordering_invariant_context_to_citations() -> None:
    """ORDERING INVARIANT: [k] in the block resolves to the same item's title in citations.

    Build the numbered context from a reranked list, let the model cite plain
    ``[1]..[N]`` markers, run through OutputProcessor.process, and assert the k-th
    citation's title matches the item on block line ``[k]`` — the [n]↔item mapping
    that the whole citation pipeline depends on.
    """
    from rag_chat.application.pipeline.output_processor import OutputProcessor

    reranked = [
        _stamped_item("r0", "Morgan Stanley note.", source_tool="get_entity_news", source_row=0),
        _stamped_item("r1", "EU delay filing.", source_tool="search_documents", source_row=0),
        _stamped_item("r2", "BofA downgrade.", source_tool="search_claims", source_row=0),
    ]
    assembler = ContextAssembler()
    block = assembler.assemble(reranked)
    # Every item numbered [1..3] in order.
    for k in range(1, 4):
        assert f"[{k}] (source:" in block

    # Model answer cites all three positions.
    answer_raw = "A [1]. B [2]. C [3]."
    _clean, citations = OutputProcessor().process(answer_raw, reranked)
    # citations are sorted by ref; each ref k maps to reranked[k-1].
    by_ref = {c.ref: c for c in citations}
    for k in range(1, 4):
        assert by_ref[k].title == reranked[k - 1].citation_meta.title
