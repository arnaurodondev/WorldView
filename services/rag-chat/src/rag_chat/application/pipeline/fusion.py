"""Fusion pipeline: deduplication + trust-weighted scoring + graph enrichment (T-F-1-02).

Steps 6-7 of the RAG pipeline (PRD §6.7):
  - GraphEnricher: injects top-3 relation summaries adjacent to each chunk
  - FusionPipeline: deduplicates by doc_id (keeps highest fusion_score),
    applies trust weights, sorts DESC, returns top-30 candidates for reranking.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog

from rag_chat.application.services.entity_match import item_matches_entities
from rag_chat.domain.entities.chat import RetrievedItem
from rag_chat.domain.enums import ItemType

if TYPE_CHECKING:
    from rag_chat.application.ports.upstream_clients import RelationResult

log = structlog.get_logger(__name__)  # type: ignore[no-any-return]

_MAX_CANDIDATES = 30  # maximum items forwarded to reranking
_MAX_ENTITIES_PER_CHUNK = 2  # max entities enriched per chunk
_MAX_RELATIONS_PER_ENTITY = 3  # top-N relations attached per entity

# RC1 (fix/chat-entity-retrieval): multiplicative demotion applied to a
# candidate that overlaps NONE of the question's resolved entities. Ranking is
# entity-blind today — a topically-adjacent AT&T article wins a SpaceX query on
# raw embedding similarity because no term rewards entity overlap. 0.5 halves an
# entity-miss's effective fusion score so a genuinely on-entity item at a lower
# raw score outranks it, without silently zeroing anything.
_ENTITY_MISS_PENALTY = 0.5

# Hard-drop guard: only PURGE entity-miss ``chunk`` items when at least this many
# ENTITY-MATCHING candidates survive. Soft-first — with fewer than this we keep
# every candidate and rely on the multiplicative penalty above, so we never empty
# the pool for entities whose chunks simply lack entity_mention annotations (a
# private/thinly-covered entity may have zero annotated chunks). Chunks are the
# only type hard-dropped: relations / claims / financial / market items carry
# their entity linkage differently and are governed by the soft penalty only.
_MIN_MATCHING_FOR_HARD_DROP = 2


class GraphEnricher:
    """Attach top-3 relation summaries to chunk items that reference entities.

    For each chunk with entities[], find that entity's top-3 relations from
    the relation_results (ranked by summary_authority) and attach them as
    graph_enrichment on the frozen RetrievedItem (creates a new instance).
    """

    def enrich(
        self,
        items: list[RetrievedItem],
        relation_results: list[RelationResult],
    ) -> list[RetrievedItem]:
        """Return a new list of items with graph context injected into chunks."""
        # Build entity → sorted relations lookup (by summary_authority desc)
        entity_relations: dict[str, list[RelationResult]] = {}
        for rel in relation_results:
            key = rel.subject
            entity_relations.setdefault(key, []).append(rel)
        # Sort each entity's relations by summary_authority (higher is better)
        for key in entity_relations:
            entity_relations[key].sort(
                key=lambda r: r.summary_authority if r.summary_authority is not None else 0.0,
                reverse=True,
            )

        enriched: list[RetrievedItem] = []
        for item in items:
            if item.item_type != ItemType.chunk:
                enriched.append(item)
                continue
            # Extract entity names from citation_meta (entity_name) or graph_enrichment
            entity_name = item.citation_meta.entity_name
            if not entity_name:
                enriched.append(item)
                continue

            # Collect top-3 relations for up to 2 entities per chunk
            graph_ctx: list[dict] = []
            for _idx, ent_name in enumerate([entity_name]):
                if _idx >= _MAX_ENTITIES_PER_CHUNK:
                    break
                relations = entity_relations.get(ent_name, [])
                for rel in relations[:_MAX_RELATIONS_PER_ENTITY]:
                    graph_ctx.append(
                        {
                            "relation_id": rel.relation_id,
                            "relation_type": rel.relation_type,
                            "subject": rel.subject,
                            "object": rel.object,
                            "summary": rel.summary,
                            "confidence": rel.confidence,
                        }
                    )

            if not graph_ctx:
                enriched.append(item)
                continue

            # Build new frozen item with graph_enrichment attached
            enriched.append(
                RetrievedItem(
                    item_id=item.item_id,
                    item_type=item.item_type,
                    text=item.text,
                    score=item.score,
                    recency_score=item.recency_score,
                    trust_weight=item.trust_weight,
                    fusion_score=item.fusion_score,
                    citation_meta=item.citation_meta,
                    entity_id=item.entity_id,
                    doc_id=item.doc_id,
                    published_at=item.published_at,
                    graph_enrichment=tuple(graph_ctx),
                )
            )
        return enriched


class FusionPipeline:
    """Merge, deduplicate, trust-weight, and rank retrieved items.

    PATH NOTE (fix/chat-entity-retrieval M1): this pipeline is NOT on the live
    chat path. The live ``ChatOrchestratorUseCase`` tool-use loop replaced
    ``enrich_and_fuse``; ``FusionPipeline`` now runs ONLY on the eval-only
    ``/v1/internal/retrieve`` path (``RetrieveOnlyUseCase``). The RC1 entity
    grounding for the LIVE path lives in ``chat_orchestrator._entity_ground_pool``
    (which shares the same ``entity_match`` predicate + hard-drop semantics used
    below), applied to the accumulated tool-result pool before rerank. The
    entity-boost/hard-drop here keeps the eval retrieval path consistent with the
    live path — it is reached in prod for the eval endpoint, not dead code.

    Algorithm (PRD §6.7 Step 7):
    1. For each item: fusion_score = score * recency_score * trust_weight
       (already computed by RetrievedItem.create factory — no recomputation needed)
    2. Deduplicate by doc_id: keep only the item with the highest fusion_score per doc_id
    3. Sort by fusion_score DESC
    4. Return top-30 candidates for the reranking stage
    """

    def process(
        self,
        items: list[RetrievedItem],
        *,
        entity_ids: set[str] | None = None,
        entity_names: set[str] | None = None,
    ) -> list[RetrievedItem]:
        """Return up to 30 deduplicated items sorted by entity-aware score DESC.

        Args:
            items: Raw retrieval candidates.
            entity_ids: The question's RESOLVED entity ids (UUID strings). Empty /
                None means "entity-free query" — no boost or drop is applied and
                behaviour is identical to the pre-RC1 fusion (pure fusion_score).
            entity_names: The question's canonical names / tickers / aliases.

        RC1 entity-grounding (fix/chat-entity-retrieval): when the question
        resolved at least one entity, each candidate is scored on an EFFECTIVE
        key = ``fusion_score * (1.0 if entity-overlap else _ENTITY_MISS_PENALTY)``.
        Dedup, sort and truncation all use this effective key so an on-entity item
        at a lower raw score outranks an entity-blind topical neighbour. When
        enough entity-matching chunks survive we additionally HARD-DROP the
        entity-miss ``chunk`` candidates entirely (soft-first — see
        ``_MIN_MATCHING_FOR_HARD_DROP``).
        """
        if not items:
            return []

        # Normalise the question entity set once. ``have_entities`` gates the
        # entire RC1 behaviour: with no resolved entity we cannot know what
        # "on-entity" means, so we must not penalise or drop anything.
        entity_ids = entity_ids or set()
        entity_names = entity_names or set()
        have_entities = bool(entity_ids or entity_names)

        # Memoise the per-item overlap decision — item_matches_entities does a
        # text scan, and we consult it for dedup, sort AND the hard-drop pass.
        _match_cache: dict[int, bool] = {}

        def _matched(item: RetrievedItem) -> bool:
            if not have_entities:
                return True
            key = id(item)
            hit = _match_cache.get(key)
            if hit is None:
                hit = item_matches_entities(item, entity_ids, entity_names)
                _match_cache[key] = hit
            return hit

        def _effective_score(item: RetrievedItem) -> float:
            # Entity-aware ranking key. Frozen RetrievedItem enforces
            # fusion_score == score*recency*trust, so we NEVER mutate the item —
            # the penalty lives only in this sort/dedup key.
            return item.fusion_score if _matched(item) else item.fusion_score * _ENTITY_MISS_PENALTY

        # Deduplicate by doc_id — keep the highest EFFECTIVE score per doc so a
        # doc's on-entity chunk beats its entity-miss chunk of the same doc_id.
        best_by_doc: dict[str, RetrievedItem] = {}
        no_doc: list[RetrievedItem] = []
        for item in items:
            if item.doc_id is None:
                no_doc.append(item)
                continue
            doc_key = str(item.doc_id)
            existing = best_by_doc.get(doc_key)
            if existing is None or _effective_score(item) > _effective_score(existing):
                best_by_doc[doc_key] = item

        merged = list(best_by_doc.values()) + no_doc

        # Hard drop: purge entity-miss CHUNK candidates, but only when enough
        # entity-matching candidates remain (soft-first). This is what stops an
        # AT&T-only article from surfacing at all under a SpaceX query once real
        # SpaceX chunks exist, while never emptying the pool for a private entity
        # whose chunks carry no entity annotations (then the penalty alone ranks).
        dropped_misses = 0
        if have_entities:
            matching_count = sum(1 for it in merged if _matched(it))
            if matching_count >= _MIN_MATCHING_FOR_HARD_DROP:
                kept: list[RetrievedItem] = []
                for it in merged:
                    if it.item_type == ItemType.chunk and not _matched(it):
                        dropped_misses += 1
                        continue
                    kept.append(it)
                merged = kept

        merged.sort(key=_effective_score, reverse=True)
        result = merged[:_MAX_CANDIDATES]
        log.debug(  # type: ignore[no-any-return]
            "fusion_complete",
            input_count=len(items),
            after_dedup=len(merged),
            output_count=len(result),
            entity_scoped=have_entities,
            entity_miss_chunks_dropped=dropped_misses,
        )
        return result
