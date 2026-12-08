"""RAG pipeline rerankers - Step 8 of the RAG pipeline (T-F-2-01).

Two implementations with the same ``rerank(query, items) -> items`` interface:

``CohereReranker`` (primary when ``cohere_api_key`` is set):
  - Calls Cohere Rerank API v2 (``/v2/rerank``).
  - Uses ``rerank-english-v3.0`` cross-encoder model (~300ms GPU latency).
  - Replaces ``bge-reranker-v2-m3`` which does not exist in the Ollama registry
    and causes 100% reranker failure (always falls back to fusion_score sort).

``BGEReranker`` (fallback when no Cohere key):
  - Calls Ollama ``/api/rerank`` with bge-reranker-v2-m3.
  - Falls back to items[:12] sorted by fusion_score on any error.

Both fall back gracefully to fusion_score sort so the pipeline is never blocked.

CONTRACT (fix/chat-entity-retrieval RC2 — for the citation-pipeline consumer):
``rerank(query, items)`` returns ``list[tuple[RetrievedItem, float | None]]`` —
the reranker is the ONLY true relevance judge in the pipeline and previously
threw its cross-encoder scores away (returning bare items), forcing downstream
``Citation.confidence`` onto broken upstream scales.

The second element is:
  * a cross-encoder relevance score from the reranker model on the happy path;
  * ``None`` on ANY graceful-degradation path (API error, 5xx, malformed
    payload, score-length mismatch).

``None`` is deliberate and load-bearing. An earlier revision returned the item's
``fusion_score`` on the fallback, but ``fusion_score = score * recency_score *
trust_weight`` is NOT a relevance judgment and NOT on the cross-encoder's axis —
substituting it would silently re-introduce the very scale-mixing RC2 exists to
kill (a reranker outage would quietly DEFLATE every displayed "relevance %",
since recency*trust is typically < 1). ``None`` means "no relevance judgment
available"; the consumer must handle it EXPLICITLY — either fall back to the
previous behaviour or suppress the relevance badge entirely. It must never be
coerced to 0.0 (that reads as "irrelevant", which is a different claim).

CALIBRATION CAVEAT (unresolved — verify before surfacing as a percentage):
``DeepInfraReranker`` is the production path (``CohereReranker`` only activates
when ``cohere_api_key`` is set, which it is not in our deploys). Cohere's
``relevance_score`` is documented as normalised ``[0, 1]``. The Qwen3-Reranker
scores returned by DeepInfra's ``/v1/inference`` endpoint are NOT verified to be
bounded or calibrated — they are correct for ORDERING (which is all this module
uses them for) but rendering an uncalibrated raw score as a "% relevance" would
repeat the RC2 defect in a new place. A live probe of the score range is required
before any UI displays this value as a percentage.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import httpx
import structlog

from rag_chat.application.metrics.prometheus import rag_pipeline_stage_input_size

if TYPE_CHECKING:
    from uuid import UUID

    from rag_chat.application.ports.cost_recorder import CostRecorder
    from rag_chat.domain.entities.chat import RetrievedItem

log = structlog.get_logger(__name__)  # type: ignore[no-any-return]

_TOP_K = 12
_DEFAULT_TIMEOUT = 10.0


class BGEReranker:
    """Cross-encoder reranker backed by Ollama bge-reranker-v2-m3.

    Args:
        ollama_base_url: Base URL for the Ollama API.
        model:           Ollama reranker model (default: bge-reranker-v2-m3).
        http_client:     Optional pre-built httpx.AsyncClient (injected in tests).
        timeout:         Request timeout in seconds.
    """

    def __init__(
        self,
        ollama_base_url: str,
        model: str = "bge-reranker-v2-m3",
        *,
        http_client: httpx.AsyncClient | None = None,
        timeout: float = _DEFAULT_TIMEOUT,
    ) -> None:
        self._url = ollama_base_url.rstrip("/")
        self._model = model
        self._client = http_client or httpx.AsyncClient()
        self._timeout = timeout

    async def rerank(self, query: str, items: list[RetrievedItem]) -> list[tuple[RetrievedItem, float | None]]:
        """Re-rank *items* by cross-encoder relevance against *query*.

        Returns at most 12 ``(item, cross_encoder_score)`` pairs sorted by score
        DESC (contract for downstream Citation.confidence — see module note).
        Falls back to ``(item, None)`` pairs (top-12 by fusion_score ORDER, but
        with NO relevance score) if Ollama is unreachable — see the module
        docstring for why the fallback must not substitute ``fusion_score``.
        """
        if not items:
            return []

        rag_pipeline_stage_input_size.labels(stage="reranker").observe(len(items))

        try:
            documents = [item.text for item in items]
            response = await self._client.post(
                f"{self._url}/api/rerank",
                json={
                    "model": self._model,
                    "query": query,
                    "documents": documents,
                },
                timeout=self._timeout,
            )
            response.raise_for_status()
            data = response.json()
            results: list[dict] = data.get("results", [])

            # results is a list of {"index": int, "relevance_score": float}
            scored: list[tuple[int, float]] = [
                (r["index"], float(r.get("relevance_score", 0.0))) for r in results if "index" in r
            ]
            scored.sort(key=lambda x: x[1], reverse=True)
            reranked: list[tuple[RetrievedItem, float | None]] = [
                (items[idx], score) for idx, score in scored[:_TOP_K] if idx < len(items)
            ]
            log.debug(  # type: ignore[no-any-return]
                "reranker_complete",
                input_count=len(items),
                output_count=len(reranked),
            )
            return reranked

        except Exception as exc:
            log.warning(  # type: ignore[no-any-return]
                "reranker_fallback",
                model=self._model,
                error=str(exc),
            )
            # Fallback: top-12 by fusion_score ORDER, but score=None. We must NOT
            # pass fusion_score off as a relevance score — different axis (see
            # module docstring). None = "no relevance judgment available".
            fallback = sorted(items, key=lambda x: x.fusion_score, reverse=True)
            return [(item, None) for item in fallback[:_TOP_K]]

    async def aclose(self) -> None:
        """Close the underlying HTTP client."""
        await self._client.aclose()


# ── Cohere Rerank implementation ───────────────────────────────────────────────

_COHERE_RERANK_URL = "https://api.cohere.com/v2/rerank"
_COHERE_DEFAULT_MODEL = "rerank-english-v3.0"
_COHERE_DEFAULT_TIMEOUT = 15.0


class CohereReranker:
    """Cross-encoder reranker backed by Cohere Rerank API v2.

    Drop-in replacement for ``BGEReranker`` with the same ``rerank()`` interface.
    Uses ``rerank-english-v3.0`` which provides excellent cross-encoder quality
    at ~300ms latency — far below the 10s+ Ollama round-trip.

    Falls back to items[:12] sorted by fusion_score if Cohere is unreachable,
    so the pipeline is never blocked by reranker unavailability.

    Args:
        api_key:     Cohere API key.
        model:       Cohere reranker model (default: rerank-english-v3.0).
        http_client: Optional pre-built httpx.AsyncClient (injected in tests).
        timeout:     Request timeout in seconds.
    """

    def __init__(
        self,
        api_key: str,
        model: str = _COHERE_DEFAULT_MODEL,
        *,
        http_client: httpx.AsyncClient | None = None,
        timeout: float = _COHERE_DEFAULT_TIMEOUT,
        cost_recorder: CostRecorder | None = None,
    ) -> None:
        self._api_key = api_key
        self._model = model
        self._client = http_client or httpx.AsyncClient()
        self._timeout = timeout
        # PLAN-0107 follow-up: per-call USD cost recorder. Cohere Rerank is
        # billed per search (not per token) — the pricing matrix registers
        # ``rerank-english-v3.0`` with ``per_call_usd=$0.002`` so callers
        # can pass tokens_in=1 to signal a successful billable call.
        self._cost_recorder = cost_recorder

    async def rerank(
        self,
        query: str,
        items: list[RetrievedItem],
        *,
        thread_id: UUID | None = None,
    ) -> list[tuple[RetrievedItem, float | None]]:
        """Re-rank *items* by cross-encoder relevance against *query*.

        Returns at most 12 ``(item, cross_encoder_score)`` pairs sorted by score
        DESC. Cohere's ``relevance_score`` is documented as normalised ``[0, 1]``.
        Falls back to ``(item, None)`` pairs if Cohere is unreachable.
        """
        if not items:
            return []

        rag_pipeline_stage_input_size.labels(stage="reranker").observe(len(items))

        try:
            documents = [item.text for item in items]
            response = await self._client.post(
                _COHERE_RERANK_URL,
                headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": self._model,
                    "query": query,
                    "documents": documents,
                    "top_n": _TOP_K,
                },
                timeout=self._timeout,
            )
            response.raise_for_status()
            data = response.json()

            # PLAN-0107 follow-up: emit per-call USD cost on success. Cohere
            # bills flat $0.002 per search via the per_call_usd field —
            # tokens_in=1 signals "successful billable call"; tokens_out=0
            # (Cohere does not return token usage and reranker output is not
            # token-billed). Done BEFORE result parsing so the cost is still
            # recorded if downstream parse logic raises.
            await self._emit_cost(thread_id=thread_id, tokens_in=1)

            # Cohere v2 response: {"results": [{"index": int, "relevance_score": float}, ...]}
            results: list[dict] = data.get("results", [])
            scored: list[tuple[int, float]] = [
                (int(r["index"]), float(r.get("relevance_score", 0.0))) for r in results if "index" in r
            ]
            # Already sorted by Cohere (top_n), but sort defensively
            scored.sort(key=lambda x: x[1], reverse=True)
            reranked: list[tuple[RetrievedItem, float | None]] = [
                (items[idx], score) for idx, score in scored if idx < len(items)
            ]
            log.debug(  # type: ignore[no-any-return]
                "cohere_reranker_complete",
                input_count=len(items),
                output_count=len(reranked),
            )
            return reranked

        except Exception as exc:
            log.warning(  # type: ignore[no-any-return]
                "cohere_reranker_fallback",
                model=self._model,
                error=str(exc),
            )
            # score=None — fusion_score is not a relevance judgment (module docstring).
            fallback = sorted(items, key=lambda x: x.fusion_score, reverse=True)
            return [(item, None) for item in fallback[:_TOP_K]]

    async def _emit_cost(self, *, thread_id: UUID | None, tokens_in: int) -> None:
        """Fire-and-forget per-call cost emit. Never raises.

        WHY a helper: keeps the rerank() body readable and centralises the
        try/except defence. We use ``asyncio.create_task`` rather than
        awaiting so the rerank caller never blocks on the cost recorder's
        DB round-trip. ``tokens_in=0`` means a failed call (per-call pricing
        treats 0/0 tokens as a non-billable failure — see pricing.py).
        """
        if self._cost_recorder is None:
            return
        try:
            asyncio.create_task(  # noqa: RUF006
                self._cost_recorder.record(
                    thread_id=thread_id,
                    model_id=self._model,
                    tokens_in=tokens_in,
                    tokens_out=0,
                    call_site="reranker",
                )
            )
        except Exception as exc:  # pragma: no cover — defence in depth
            log.warning(  # type: ignore[no-any-return]
                "cohere_reranker_cost_recorder_failed",
                model=self._model,
                error=str(exc),
            )

    async def aclose(self) -> None:
        """Close the underlying HTTP client."""
        await self._client.aclose()


# ── DeepInfra Rerank implementation ────────────────────────────────────────────

# PLAN-0052 platform-QA round 5 (2026-05-01): the canonical reranker. Project
# memory + live probe confirmed that BAAI/bge-reranker-v2-m3 is NOT available
# on our DeepInfra account. The Qwen3-Reranker family IS available via
# DeepInfra's `/v1/inference/{model}` endpoint and gives sub-second cross-
# encoder quality at $0.00025-0.000625 per query (3 docs sample). The 0.6B
# variant is the right default — fastest, cheapest, accurate enough for top-k
# rerank of news chunks. We cap input documents at MAX_DOCS so a 100-chunk
# retrieval doesn't balloon the request payload (the reranker scores all docs
# linearly; truncating to the top-N by fusion_score before sending is the
# standard pattern + saves both latency and cost).

_DEEPINFRA_RERANK_BASE = "https://api.deepinfra.com/v1/inference"
_DEEPINFRA_DEFAULT_MODEL = "Qwen/Qwen3-Reranker-0.6B"
_DEEPINFRA_DEFAULT_TIMEOUT = 10.0
# Cap the payload — even though some retrievals hand us 50+ candidates, the
# reranker only needs the top-N pre-filtered by fusion_score. 24 is roughly
# 2x the final top-k (12) so we get genuine reordering signal without paying
# for tokens we'd ignore. Empirically: cost grows ~linearly with doc count.
_DEEPINFRA_MAX_DOCS = 24


class DeepInfraReranker:
    """Cross-encoder reranker backed by DeepInfra Qwen3-Reranker.

    Drop-in replacement for ``BGEReranker`` / ``CohereReranker`` with the
    same ``rerank()`` interface. Uses the DeepInfra inference endpoint
    (NOT the OpenAI-compatible chat endpoint) which exposes a dedicated
    `{queries, documents} → {scores}` schema.

    Payload optimization:
      - Truncate `items` to MAX_DOCS (default 24) by fusion_score before
        sending — the cross-encoder only needs to refine the head.
      - Each document is `item.text` (chunk content already sliced upstream).

    Args:
        api_key:     DeepInfra API key.
        model:       Reranker model (default: ``Qwen/Qwen3-Reranker-0.6B``).
        http_client: Optional pre-built httpx.AsyncClient (injected in tests).
        timeout:     Request timeout in seconds.
        max_docs:    Cap on documents sent to the reranker (default 24).
    """

    def __init__(
        self,
        api_key: str,
        model: str = _DEEPINFRA_DEFAULT_MODEL,
        *,
        http_client: httpx.AsyncClient | None = None,
        timeout: float = _DEEPINFRA_DEFAULT_TIMEOUT,
        max_docs: int = _DEEPINFRA_MAX_DOCS,
        cost_recorder: CostRecorder | None = None,
    ) -> None:
        # cost_recorder accepted for interface symmetry with CohereReranker (PLAN-0107).
        # No per-call cost recording yet for DeepInfra rerank — rerank pricing
        # rolls up into the shared DeepInfra spend; leaving the hook present so
        # app.py wiring stays uniform across reranker implementations.
        self._api_key = api_key
        self._model = model
        self._client = http_client or httpx.AsyncClient()
        self._timeout = timeout
        self._max_docs = max_docs
        self._cost_recorder = cost_recorder

    async def rerank(self, query: str, items: list[RetrievedItem]) -> list[tuple[RetrievedItem, float | None]]:
        """Re-rank *items* by cross-encoder relevance against *query*.

        Returns at most 12 ``(item, cross_encoder_score)`` pairs sorted by score
        DESC. Falls back to ``(item, None)`` pairs if DeepInfra is unreachable or
        returns a malformed payload.

        NOTE (calibration): the Qwen3-Reranker scores are correct for ORDERING —
        which is all this method uses them for — but are NOT verified to be
        bounded/calibrated to ``[0, 1]``. Do not render them as a percentage
        without a live probe of the range first (see module docstring).
        """
        if not items:
            return []

        rag_pipeline_stage_input_size.labels(stage="reranker").observe(len(items))

        # Pre-filter to the top-N candidates by fusion_score so we don't pay
        # the reranker for chunks the caller would have dropped anyway.
        head = sorted(items, key=lambda x: x.fusion_score, reverse=True)[: self._max_docs]
        documents = [item.text for item in head]
        url = f"{_DEEPINFRA_RERANK_BASE}/{self._model}"

        try:
            response = await self._client.post(
                url,
                headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "Content-Type": "application/json",
                },
                json={"queries": [query], "documents": documents},
                timeout=self._timeout,
            )
            response.raise_for_status()
            data = response.json()
            # Reranker-confidence gate (2026-08-11, fix/reranker-confidence-normalization):
            # ``scores`` are SAFE to surface directly as a rendered "relevance %".
            # DeepInfra's reranker inference API documents these as "relevance
            # probabilities in the range [0, 1], in the same order as the input
            # documents" (example [0.98, 0.02, 0.45, 0.31]), and Qwen3-Reranker
            # computes P(yes) via softmax over its yes/no token logits — bounded
            # (0,1) by construction and monotonic with relevance. No order-
            # preserving normalization/clamp is required before assigning these
            # to Citation.confidence. Evidence + probe notes:
            # docs/audits/2026-08-11-reranker-confidence-range-probe.md
            scores = data.get("scores") or []
            if len(scores) != len(documents):
                raise ValueError(
                    f"deepinfra_reranker score-length mismatch: got {len(scores)} for {len(documents)} docs"
                )
            scored = sorted(zip(head, scores, strict=False), key=lambda x: x[1], reverse=True)
            reranked: list[tuple[RetrievedItem, float | None]] = [
                (item, float(score)) for item, score in scored[:_TOP_K]
            ]
            log.debug(  # type: ignore[no-any-return]
                "deepinfra_reranker_complete",
                model=self._model,
                input_count=len(items),
                head_count=len(head),
                output_count=len(reranked),
                input_tokens=data.get("input_tokens"),
            )
            return reranked

        except Exception as exc:
            log.warning(  # type: ignore[no-any-return]
                "deepinfra_reranker_fallback",
                model=self._model,
                error=str(exc),
            )
            # score=None — fusion_score is not a relevance judgment (module docstring).
            fallback = sorted(items, key=lambda x: x.fusion_score, reverse=True)
            return [(item, None) for item in fallback[:_TOP_K]]

    async def aclose(self) -> None:
        """Close the underlying HTTP client."""
        await self._client.aclose()
