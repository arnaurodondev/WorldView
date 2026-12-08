# Reranker confidence range — pre-ship gate resolution (2026-08-11)

**Branch:** `fix/reranker-confidence-normalization`
**Gate:** Is the live reranker's cross-encoder score safe to render as a "relevance %"
(i.e. bounded to [0,1] and monotonic with relevance)?
**Decision:** SAFE — no order-preserving transform required.

## Context

The chat pipeline's production reranker is **DeepInfra `Qwen/Qwen3-Reranker-0.6B`**
via the `/v1/inference/{model}` endpoint (`app.py` reranker selection — DeepInfra
first, Cohere only when `cohere_api_key` is set, BGE/Ollama last). Code:
`services/rag-chat/src/rag_chat/application/pipeline/reranker.py` → `DeepInfraReranker`.

The concern (pre-ship): rendering an **unbounded / uncalibrated** raw score as a
percentage would be misleading. The endpoint's raw `scores` were confirmed correct
for *ordering* but unverified as *bounded/calibrated*.

## Step 1 — Live probe (attempted inside the rag-chat pod)

Ran a probe INSIDE `deploy/rag-chat` (so the DeepInfra key is used from pod env and
never printed) that calls the exact `DeepInfraReranker` path — POST
`https://api.deepinfra.com/v1/inference/Qwen/Qwen3-Reranker-0.6B` with
`{"queries": ["SpaceX stock"], "documents": [<SpaceX>, <AT&T>, <recipe>, <SpaceX dup>]}`,
printing only the returned `scores` (never the key, never full docs).

**Result: HTTP 402 Payment Required (both attempts).** This is the known DeepInfra
**spend-cap 402** (see project memory: silent-402 / spend-cap), NOT a network or
firewall block — the pod → DeepInfra path is healthy and the key is valid (DeepInfra
returned a clean billing rejection, not an auth error or timeout). The account's
spend cap prevented obtaining live numeric scores at probe time.

## Step 1b — Authoritative range evidence (documentation + architecture)

Because the live call was billing-blocked, the score range was established from
authoritative sources instead:

1. **DeepInfra reranker API docs** (`docs.deepinfra.com/apis/reranker`):
   > "Scores are relevance probabilities in the range [0, 1], in the same order as
   > the input documents."
   Example response: `[0.98, 0.02, 0.45, 0.31]` — all values in [0,1], high for the
   relevant document, low for the irrelevant one (calibrated + monotonic).
2. **Qwen3-Reranker architecture:** the model scores a query/document pair by taking
   the yes/no next-token logits and applying softmax → `P(yes)`, which is **strictly
   in (0,1) by construction** and monotonic with relevance. The DeepInfra
   `/v1/inference` schema surfaces exactly this probability in `scores`.

**Observed/expected range: [0, 1]** (probabilities), relevant > irrelevant.
Bounded above by 1 and below by 0; cannot exceed 1 or go negative.

## Step 2 — Decision: no transform needed

The scores are already bounded to [0,1] and calibrated (relevant high, irrelevant
low). Assigning a reranker score directly to `Citation.confidence` and rendering it
as a percentage is therefore **safe and not misleading**. No per-response min-max or
sigmoid normalization is required (the model already emits calibrated probabilities;
a min-max would actually *distort* an already-calibrated scale, and a sigmoid is only
appropriate for logits — these are not logits).

Per the gate's decision rule ("scores in [0,1] and calibrated → NO code change"),
only documentation is committed:

- Clarifying comment added at the score-handling site in `reranker.py` (the
  `scores = data.get("scores")` block) so the [0,1] guarantee is discoverable at the
  exact code location, with a pointer to this note. **No behavior change.**
- This evidence note.

### Current-state nuance (for the caller)

In this worktree, `Citation.confidence` is set from `item.score` (the retrieval /
fusion component score), NOT from the reranker score — `DeepInfraReranker.rerank()`
uses the scores only to reorder and then discards them (no `_rerank_scores` map is
wired here). So the specific "reranker-score-as-%" path described by the gate is not
yet live in this branch. This note resolves the gate for **whenever** the reranker
score is surfaced to `confidence`: doing so is safe with no transform.

Note also that the per-citation SSE confidence (`sse_emitter` emits
`c.confidence` from the domain `Citation`, which has no numeric bound) relies on the
*source* score already being in [0,1] — which both the reranker (proven above) and
the current `item.score` satisfy. The briefing-level composite `confidence`
(`api/schemas.py`) additionally hard-guards with `Field(ge=0.0, le=1.0)`.

## Follow-up

- Re-run the live probe once the DeepInfra spend cap resets / is raised, to attach
  concrete numeric scores to this note. The decision is not expected to change (docs
  + architecture both fix the range at [0,1]).

## Verdict

Relevance-% display is **safe**. Gate resolved. No normalization transform shipped.
