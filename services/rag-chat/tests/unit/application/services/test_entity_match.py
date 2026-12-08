"""Unit tests for the entity-match predicate + live-path grounding helper.

Covers:
  * ``item_matches_entities`` core rules + the S1 gate-parity branches
    (LLM-chosen-id fallback, citation-name substring cross-check).
  * ``ground_items_by_entities`` soft-first hard-drop semantics.
"""

from __future__ import annotations

from uuid import UUID

import pytest
from rag_chat.application.services.entity_match import (
    ground_items_by_entities,
    item_matches_entities,
    normalise_entity_identifier,
)
from rag_chat.domain.entities.chat import CitationMeta, RetrievedItem
from rag_chat.domain.enums import ItemType

pytestmark = pytest.mark.unit


def _item(
    *,
    item_id: str = "id",
    item_type: ItemType = ItemType.chunk,
    text: str = "some text",
    entity_name: str | None = None,
    entity_id: UUID | None = None,
    source_name: str = "news",
) -> RetrievedItem:
    return RetrievedItem.create(
        item_id=item_id,
        item_type=item_type,
        text=text,
        score=0.7,
        trust_weight=0.8,
        entity_id=entity_id,
        citation_meta=CitationMeta(
            title=None, url=None, source_name=source_name, published_at=None, entity_name=entity_name
        ),
    )


class TestItemMatchesEntities:
    def test_no_question_entities_returns_true(self) -> None:
        assert item_matches_entities(_item(entity_name="AT&T"), None, None) is True

    def test_entity_name_match(self) -> None:
        assert item_matches_entities(_item(entity_name="SpaceX"), None, {"spacex"}) is True

    def test_disjoint_entity_is_miss(self) -> None:
        assert item_matches_entities(_item(entity_name="AT&T", text="AT&T 5G"), None, {"spacex"}) is False

    def test_polymarket_always_grounded(self) -> None:
        it = _item(entity_name=None, source_name="polymarket", text="Will X win?")
        assert item_matches_entities(it, None, {"spacex"}) is True

    def test_text_token_fallback(self) -> None:
        it = _item(entity_name=None, text="A report on SpaceX Starship launch.")
        assert item_matches_entities(it, None, {"spacex"}) is True

    def test_s1_llm_chosen_id_branch(self) -> None:
        """extra_identifiers admits an item tagged with an LLM-chosen ticker.

        Question ids are canonical names ({"tesla"}); the item is tagged only
        with the ticker "TSLA" — neither side is a substring of the other, so
        only the llm_chosen_ids branch (extra_identifiers) can admit it.
        """
        it = _item(entity_name="TSLA", text="quarterly fundamentals table")
        # Without the LLM-chosen id → miss.
        assert item_matches_entities(it, None, {"tesla"}) is False
        # With the LLM-chosen id (LLM called a tool with ticker="TSLA") → grounded.
        assert item_matches_entities(it, None, {"tesla"}, extra_identifiers={"tsla"}) is True

    def test_s1_citation_name_substring_branch(self) -> None:
        """cm.entity_name substring cross-check admits 'Tesla Inc' vs 'tesla'."""
        it = _item(entity_name="Tesla Inc", text="no ticker in body")
        assert item_matches_entities(it, None, {"tesla"}) is True


class TestGroundItemsByEntities:
    def test_no_entities_is_noop(self) -> None:
        items = [_item(item_id="a", entity_name="AT&T"), _item(item_id="b", entity_name="Ford")]
        assert ground_items_by_entities(items, None, None) == items

    def test_hard_drop_when_enough_matches(self) -> None:
        att = _item(item_id="att", entity_name="AT&T", text="AT&T 5G")
        sx1 = _item(item_id="sx1", entity_name="SpaceX")
        sx2 = _item(item_id="sx2", entity_name="SpaceX")
        out = ground_items_by_entities([att, sx1, sx2], None, {"spacex"})
        ids = [it.item_id for it in out]
        assert "att" not in ids
        assert ids == ["sx1", "sx2"]

    def test_soft_first_keeps_pool_with_single_match(self) -> None:
        att = _item(item_id="att", entity_name="AT&T", text="AT&T 5G")
        sx1 = _item(item_id="sx1", entity_name="SpaceX")
        out = ground_items_by_entities([att, sx1], None, {"spacex"})
        assert {it.item_id for it in out} == {"att", "sx1"}

    def test_non_chunk_miss_is_never_dropped(self) -> None:
        """Only ItemType.chunk misses are hard-dropped; other types are kept."""
        fin_miss = _item(item_id="fin", item_type=ItemType.financial, entity_name="AT&T", text="AT&T fin")
        sx1 = _item(item_id="sx1", entity_name="SpaceX")
        sx2 = _item(item_id="sx2", entity_name="SpaceX")
        out = ground_items_by_entities([fin_miss, sx1, sx2], None, {"spacex"})
        ids = {it.item_id for it in out}
        assert "fin" in ids  # financial miss retained
        assert {"sx1", "sx2"} <= ids

    def test_extra_identifiers_prevents_wrongful_drop(self) -> None:
        """An item grounded only via extra_identifiers survives the hard-drop."""
        tsla = _item(item_id="tsla", entity_name="TSLA", text="fundamentals")
        m1 = _item(item_id="m1", entity_name="Tesla Inc")
        m2 = _item(item_id="m2", entity_name="Tesla Inc")
        # Two 'tesla' matches → hard-drop active; tsla would be a miss WITHOUT
        # extra_identifiers, but the LLM-chosen id keeps it.
        out = ground_items_by_entities([tsla, m1, m2], None, {"tesla"}, extra_identifiers={"tsla"})
        assert "tsla" in {it.item_id for it in out}


def test_normalise_entity_identifier_shapes() -> None:
    assert normalise_entity_identifier(None) == set()
    assert normalise_entity_identifier("AAPL") == {"aapl"}
    assert normalise_entity_identifier(["AAPL", "MSFT"]) == {"aapl", "msft"}
    _uuid = UUID("018f0000-0000-7000-8000-0000000005ac")
    assert normalise_entity_identifier(_uuid) == {str(_uuid).lower()}
