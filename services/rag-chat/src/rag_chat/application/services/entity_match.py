"""Reusable per-item entity-overlap predicate (fix/chat-entity-retrieval RC1).

This module extracts the item-level matching logic that previously lived ONLY
inside :func:`rag_chat.application.use_cases.chat_orchestrator._check_entity_grounding`
into a small, dependency-free predicate that the *retrieval ranking* stage can
reuse:

    item_matches_entities(item, entity_ids, entity_names) -> bool

The original grounding gate answered a whole-batch question ("does ANY retrieved
item ground the question?") and returned a refusal string. That is the wrong
shape for ranking: fusion needs to score EACH candidate on whether it overlaps
the question's entity set so an entity-blind chunk (the topically-adjacent AT&T
article under a SpaceX query) can be penalised or dropped BEFORE it ever wins on
raw embedding similarity.

The predicate here is a faithful REPLICATION of the per-item branch of
``_check_entity_grounding`` (chat_orchestrator.py ~L2873-2974) so the two agree
on what "this item is about entity X" means:

  * ``citation_meta.entity_name`` normalised-equals a question identifier, OR
  * ``item.entity_id`` normalised-equals a question identifier, OR
  * a polymarket item (topic-matched by construction — never entity-scoped), OR
  * a whole-word token match of a question identifier inside ``item_id`` + the
    first 2000 chars of ``item.text`` (covers handlers that never set
    ``citation_meta.entity_name`` — e.g. a fundamentals table whose ticker lives
    only in the rendered header), OR
  * a ticker-shaped token in the item text that equals / is a whole-word member
    of a question identifier (bridges "TSLA" in the text ↔ "tesla inc" in the
    question set).

NOTE: this is deliberately a *copy*, not an import from the orchestrator — the
orchestrator owns its own gate and a later refactor can point that gate at this
module. Keeping the logic here dependency-free (no orchestrator import) avoids a
circular dependency (orchestrator → pipeline → this) and lets the fusion stage
depend on a leaf module.
"""

from __future__ import annotations

import re
from typing import Any

__all__ = [
    "ground_items_by_entities",
    "item_matches_entities",
    "normalise_entity_identifier",
]


def normalise_entity_identifier(value: Any) -> set[str]:
    """Flatten any entity-identifier value into a lowercase string set.

    Mirrors ``chat_orchestrator._normalise_entity_identifier``. Accepts scalars
    (UUID, str), lists/tuples/sets of either, or None. Returns an empty set for
    unrecognised shapes so the caller never NPE-explodes on malformed input.
    Lowercasing makes the comparison case-insensitive, matching how the entity
    resolver canonicalises names + tickers.
    """
    if value is None:
        return set()
    if isinstance(value, list | tuple | set):
        out: set[str] = set()
        for v in value:
            out |= normalise_entity_identifier(v)
        return out
    s = str(value).strip().lower()
    return {s} if s else set()


def _question_identifier_set(entity_ids: Any, entity_names: Any) -> set[str]:
    """Build the combined lowercase question-identifier set from ids + names.

    Both inputs are flattened through :func:`normalise_entity_identifier` so the
    caller can pass UUIDs, tickers, canonical names, or collections of any of
    those. We ALSO add the head-word of every multi-word name (>= 4 chars) so a
    news title that leads with "Apple's AI Push..." matches the canonical
    "apple inc." — the same BP-670 head-word rule the orchestrator gate uses.
    "ON Semiconductor Corp." cannot contribute the promiscuous token "on".
    """
    ids = normalise_entity_identifier(entity_ids) | normalise_entity_identifier(entity_names)
    # Whole-word text-scan tokens: >= 2 chars and ASCII so a stray lowercased
    # "a" cannot satisfy the check. Ticker symbols and canonical names survive.
    for qid in list(ids):
        if " " in qid:
            head = qid.split()[0].strip(".,")
            if len(head) >= 4:
                ids.add(head)
    return ids


def _whole_word_present(token: str, haystack: str) -> bool:
    """True when ``token`` appears as a whole word inside ``haystack``.

    Uses a simple delimiter walk (non-alnum boundaries or string edges) so
    "AAPL" matches "AAPL," / "AAPL:" but NOT "AA" inside "AAPL" and not the
    "aa" fragment of a longer alnum run.
    """
    idx = haystack.find(token)
    while idx != -1:
        left_ok = idx == 0 or not haystack[idx - 1].isalnum()
        right_idx = idx + len(token)
        right_ok = right_idx == len(haystack) or not haystack[right_idx].isalnum()
        if left_ok and right_ok:
            return True
        idx = haystack.find(token, idx + 1)
    return False


def item_matches_entities(
    item: Any,
    entity_ids: Any = None,
    entity_names: Any = None,
    *,
    extra_identifiers: Any = None,
) -> bool:
    """Return True when ``item`` is grounded in the question's entity set.

    Faithful per-item replication of the orchestrator's ``_check_entity_grounding``
    admission branch (chat_orchestrator.py ~L2873-2974). See module docstring for
    the ordered match rules. This predicate is intentionally kept at least as
    PERMISSIVE as that gate: a downstream filter that drops items this returns
    False for must never drop an item the post-answer gate would consider
    grounded, or it would over-filter. Every admission branch of the gate is
    replicated here (including the LLM-chosen-id and citation-name-substring
    fallbacks).

    Args:
        item: A ``RetrievedItem``-shaped object exposing ``citation_meta``
            (with ``entity_name`` / ``source_name``), ``entity_id``, ``item_id``
            and ``text``. Duck-typed via ``getattr`` so the predicate never
            explodes on a partial mock.
        entity_ids: Question entity ids (UUIDs / strings / a collection). Any
            shape ``normalise_entity_identifier`` accepts.
        entity_names: Question canonical names / tickers / aliases (same shape).
        extra_identifiers: Additional grounding identifiers the caller trusts —
            e.g. the tickers/symbols the LLM passed to PRIOR tool calls this turn
            (``llm_chosen_ids`` in the gate). Mirrors the gate's
            ``item_ids & llm_chosen_ids`` admission branch so the predicate does
            not drift STRICTER than the gate. ``None`` = not supplied.

    Returns:
        ``True`` when there is no question entity set to check against
        (entity-free retrieval — nothing to filter on), OR when the item overlaps
        the question entity set by any of the match rules. ``False`` only when a
        non-empty question set is supplied and the item overlaps NONE of it.
    """
    question_ids = _question_identifier_set(entity_ids, entity_names)
    if not question_ids:
        # No entities to scope on — do not penalise anything (soft-first).
        return True

    cm = getattr(item, "citation_meta", None)

    # Polymarket items are TOPIC-matched (the market question was ILIKE-matched
    # to the user's topic), never entity-scoped. Their presence already means the
    # retrieval matched the topic, so treat them as grounded (mirrors the
    # orchestrator gate's polymarket short-circuit / BUG-1).
    if getattr(cm, "source_name", None) == "polymarket":
        return True

    item_ids: set[str] = set()
    if cm is not None:
        item_ids |= normalise_entity_identifier(getattr(cm, "entity_name", None))
    item_ids |= normalise_entity_identifier(getattr(item, "entity_id", None))
    if item_ids & question_ids:
        return True

    # S1 (gate parity): LLM-chosen-id fallback. If the item's entity_name /
    # entity_id matches a ticker/symbol the LLM passed to a prior tool call this
    # turn, admit it — mirrors chat_orchestrator._check_entity_grounding
    # ``if llm_chosen_ids and item_ids & llm_chosen_ids: return None`` (L2891-2899).
    # Covers query_fundamentals(ticker="TSLA") where question ids are canonical
    # names and the item is tagged with the ticker.
    extra_ids = normalise_entity_identifier(extra_identifiers)
    if extra_ids and (item_ids & extra_ids):
        return True

    # Text + item_id token scan for handlers that never set citation_meta.
    # The ':' separators in ids such as ``tool:price_history:BTC-USD`` act as
    # word delimiters for the whole-word walk.
    _id_for_scan = getattr(item, "item_id", None)
    _text = getattr(item, "text", None)
    scan_parts = [p for p in (_id_for_scan, _text) if isinstance(p, str) and p]
    combined = " ".join(scan_parts) if scan_parts else None
    if combined:
        snippet = combined[:2000].lower()
        for tok in question_ids:
            if _whole_word_present(tok, snippet):
                return True

    # Opposite-direction ticker match: an uppercase ticker-shaped token in the
    # ORIGINAL-cased item text that equals / is a whole word inside a question id
    # ("TSLA" in the text ↔ "tsla inc" in the question set).
    if isinstance(_text, str) and _text:
        raw_text = _text[:2000]
        tickers_in_text = {t.lower() for t in re.findall(r"\b[A-Z]{1,5}\b", raw_text)}
        for ticker in tickers_in_text:
            for qid in question_ids:
                if ticker == qid:
                    return True
                if len(ticker) >= 2 and ticker in qid and _whole_word_present(ticker, qid):
                    return True

    # S1 (gate parity): citation-name substring cross-check. Mirrors
    # chat_orchestrator._check_entity_grounding L2964-2974 — helps when the
    # handler set entity_name="Tesla Inc" but the question canonical was just
    # "tesla" (substring either direction, both >= 3 chars).
    if cm is not None:
        cm_name = getattr(cm, "entity_name", None)
        if isinstance(cm_name, str) and cm_name:
            cm_lower = cm_name.strip().lower()
            if len(cm_lower) >= 3:
                for qid in question_ids:
                    if len(qid) >= 3 and (cm_lower in qid or qid in cm_lower):
                        return True

    return False


# ── Live-path entity grounding (fix/chat-entity-retrieval M1) ───────────────────

# Keep in sync with fusion._MIN_MATCHING_FOR_HARD_DROP. Duplicated (not imported)
# to keep this leaf module dependency-free; both mean the same thing: the minimum
# number of entity-MATCHING candidates that must survive before we hard-drop the
# entity-miss chunks. Soft-first — below this we keep the whole pool.
MIN_MATCHING_FOR_HARD_DROP = 2


def ground_items_by_entities(
    items: list[Any],
    entity_ids: Any = None,
    entity_names: Any = None,
    *,
    extra_identifiers: Any = None,
    min_matching: int = MIN_MATCHING_FOR_HARD_DROP,
) -> list[Any]:
    """Drop entity-blind ``chunk`` items from a LIVE retrieval pool, soft-first.

    This is the production hook for RC1: the live chat path is the tool-use ReAct
    loop (``ChatOrchestratorUseCase``), NOT ``FusionPipeline`` (which only runs on
    the eval-only ``/v1/internal/retrieve`` path). Applied to the accumulated
    tool-result pool BEFORE rerank + context-block assembly, it removes the
    topically-adjacent entity-miss articles (the AT&T-under-a-SpaceX-query bug)
    so they never enter the numbered context block or the citation set.

    Semantics (mirrors ``FusionPipeline.process``'s hard-drop, minus the sort
    penalty — the downstream reranker reorders survivors, so a pre-rerank sort
    penalty would be meaningless):

      * No question entity set → return ``items`` unchanged (entity-free chat).
      * Count entity-MATCHING candidates via :func:`item_matches_entities`.
      * If ``>= min_matching`` match → HARD-DROP every ``ItemType.chunk`` item
        that matches NONE of the question entities. Non-chunk items (relations,
        claims, financial, market, price) are never dropped — their entity
        linkage differs and is governed by other guards.
      * If ``< min_matching`` match → return ``items`` unchanged (SOFT-FIRST:
        never empty the pool for a private/thinly-covered entity whose chunks
        carry no entity annotations).

    Order is preserved; the reranker downstream imposes the final ordering.
    """
    # Local import keeps the module import-cheap and avoids a domain import at
    # module load for callers that only need the predicate.
    from rag_chat.domain.enums import ItemType

    if not items:
        return items
    question_ids = _question_identifier_set(entity_ids, entity_names)
    if not question_ids:
        return items

    matched_flags = [
        item_matches_entities(it, entity_ids, entity_names, extra_identifiers=extra_identifiers) for it in items
    ]
    if sum(1 for m in matched_flags if m) < min_matching:
        return items  # soft-first: not enough matches to safely purge

    kept: list[Any] = []
    for it, matched in zip(items, matched_flags, strict=True):
        if getattr(it, "item_type", None) == ItemType.chunk and not matched:
            continue
        kept.append(it)
    return kept
