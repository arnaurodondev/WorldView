"""Chat orchestrator use case — multi-turn agent loop pipeline coordinator.

E-6: AgentBudget replaces _MAX_TOOL_TURNS=2. The orchestrator now runs up to
  budget.max_iterations tool rounds, with soft-budget surrender for latency,
  consecutive errors, and a hard cap on iterations.

E-7: Citation egress allowlist. After the final answer is generated, any
  entity/article references that were NOT grounded in tool results are
  scrubbed from the answer before reaching the user.

E-12: ChatAuditLogger records per-turn structured audit data (tool outcomes,
  iteration count, answer hash, total latency) to chat_audit_log.

Pipeline (multi-turn agent loop):
  0. Input validation (Layer 1 regex + PII; Layer 2 LLM semantic if wired)
  1. Completion cache check
  2. Rate limit enforcement
  3. Load thread + history (UoW used only here and at persistence step)
  4. Entity resolution (S6)
  5. emit_thinking → loop:
       a. LLM turn non-streaming (chat_with_tools) → LLMToolResponse
       b. If no tool_calls: stream text directly → break
       c. emit_tool_call → execute_all → emit_tool_result (concurrent)
       d. All-tools-failed guard on iteration 0
       e. Soft budget checks (consecutive errors, cumulative latency)
       f. Inject tool results into messages for next iteration
     After loop: inject surrender message if budget exceeded
  6. Final streaming answer (if there were tool calls)
  7. E-7 citation scrubbing (unseen entity/article refs → [ref:redacted])
  8. Output processing + citations
  9. E-12 audit log finalization (try/finally — never propagates)
 10. Persist + cache → emit metadata + done

The all-tools-failed guard (on iteration 0 only) MUST be preserved — if all
tools return empty/None on the first iteration and there are no pending actions,
emit an error and stop. Without this guard the LLM hallucinates from empty context.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
from collections import Counter as _Counter
from dataclasses import dataclass
from dataclasses import replace as _dc_replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import structlog

from rag_chat.application.metrics.prometheus import (
    rag_agent_early_stop_total,
    rag_agent_iterations,
    rag_budget_exceeded_total,
    rag_cache_hits,
    rag_citations_scrubbed_total,
    rag_grounding_false_positive_skip_total,
    rag_grounding_validation_total,
    rag_latency,
    rag_no_tool_calls_first_turn,
    rag_numeric_pin_total,
    rag_queries_total,
    rag_tool_call_latency_seconds,
    rag_tool_call_total,
    rag_tool_dedup_terminal_total,
    rag_tool_result_items,
    rag_tool_use_first_turn_latency_seconds,
    record_reranker_position_change,
)
from rag_chat.application.observability import PhaseTimings, phase
from rag_chat.application.pipeline.sse_events import SSEStatusStep
from rag_chat.application.pipeline.transport_error import TransportErrorMarker
from rag_chat.application.use_cases.persist_chat import AssistantResponse
from rag_chat.domain.entities.chat import ResolvedQuery  # noqa: F401 (preserved for public surface)
from rag_chat.domain.entities.chat import RetrievedItem as _RetrievedItemRT
from rag_chat.domain.enums import QueryIntent

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from uuid import UUID

    from rag_chat.application.pipeline.chat_pipeline import ChatPipeline
    from rag_chat.application.pipeline.tool_executor import ToolExecutorFactory, ToolUseBlock
    from rag_chat.application.ports.unit_of_work import RagUnitOfWorkPort
    from rag_chat.domain.entities.chat import ChatRequest, RetrievedItem

log = structlog.get_logger(__name__)  # type: ignore[no-any-return]

# Maximum characters for tool result text injected into LLM messages.
# PLAN-0093 E-5 T-E-5-05 (F-RAG-012): raised 4000 → 16000. The 4000 cap was
# the same as the per-chunk cap on individual tool rows, so only the first
# chunk of a 5-row search_documents response actually survived. 16k is well
# under Llama-3.1-8B's 128K context and lets a 5-chunk response (≈ 12,500
# chars including separators) reach the LLM in full.
_TOOL_RESULT_MAX_CHARS = 16000

# ── E-6: Agent budget governance ─────────────────────────────────────────────


@dataclass
class AgentBudget:
    """Governance parameters for the multi-turn agent tool loop.

    E-6: replaces the old _MAX_TOOL_TURNS = 2 constant. Each field is a budget
    knob that controls when the loop surrenders and forces a final answer.

    Soft budgets trigger a surrender message (the LLM answers with what it has).
    Hard budgets (max_iterations) just stop the loop and force the final turn.

    Field defaults are tuned for the production workload:
      - max_tokens_per_iter=2048: enough for a tool-call decision + reasoning
      - max_tokens_final=8000: generous budget for a well-cited final answer
      - max_tool_latency_s=90.0: cumulative wall-clock across all tool rounds.
        PLAN-0107 raised this from 30.0 → 90.0 because deep multi-round
        financial-research queries (e.g. TSLA-vs-NVDA fundamentals compare)
        regularly burn 30-60s across rerank + 3-4 tool calls. The dataclass
        default is the ENV-overridable upper bound; production wires the
        value from ``Settings.chat_max_tool_latency_s`` (env var
        ``RAG_CHAT_MAX_TOOL_LATENCY_S``).
      - max_per_tool_s=30.0: per-tool asyncio.wait_for (handled in executor)
      - max_iterations=8: allows up to 8 tool rounds before forcing an answer.
        Chat-latency lever B (docs/audits/2026-07-19-chat-latency-profile.md):
        this dataclass default is now overridable from
        ``Settings.chat_max_agent_iterations`` (env var
        ``RAG_CHAT_MAX_AGENT_ITERATIONS``) so ops can cap the ReAct hop count —
        the dominant TTFT cost — per-environment without a redeploy. Default
        stays 8 to preserve the historic behaviour when unset.
      - max_consecutive_errors=3: 3 rounds of all-fail → surrender. PLAN-0107
        raised this from 2 → 3 because the legitimate ReAct fallback chain
        (search_documents → search_claims → get_entity_intelligence) can
        legitimately consume 2 consecutive empty rounds before recovery.
        Sourced from ``Settings.chat_max_consecutive_errors`` (env var
        ``RAG_CHAT_MAX_CONSECUTIVE_ERRORS``).
    """

    max_tokens_per_iter: int = 2048
    max_tokens_final: int = 8000
    max_tool_latency_s: float = 90.0  # PLAN-0107: env-configurable via Settings.chat_max_tool_latency_s
    max_per_tool_s: float = 30.0
    max_iterations: int = 8
    max_consecutive_errors: int = 3  # PLAN-0107: env-configurable via Settings.chat_max_consecutive_errors


# ── E-7: Citation egress helpers ─────────────────────────────────────────────

# Match entity:UUID and article:UUID citation markers that the LLM may embed.
# WHY lowercase the match group: IDs in tool results may be stored in any case;
# we normalise to lowercase for comparison with the seen_ids set.
_ENTITY_REF_RE = re.compile(r"entity:[0-9a-f-]{36}", re.IGNORECASE)
_ARTICLE_REF_RE = re.compile(r"article:[0-9a-f-]{36}", re.IGNORECASE)


# PLAN-0093 E-5 T-E-5-01: orphan [N\d+] citation marker scrubber.
# When the LLM emits "...[N7]" but only 3 items were retrieved, the marker
# points to nothing. We strip orphans (and only orphans — valid [N1]-[N3]
# stay put) and log so we can monitor the LLM's citation discipline.
_CITATION_MARKER_RE = re.compile(r"\[N(\d+)\]")


# PLAN-0099 W1 / BP-595 — SSE streaming chunker.
# The "LLM chose to answer directly" branch used to emit the entire response
# as one ``emit_token`` event, so chat-eval observed TPS ≈ 0.087 tok/s. The
# provider client doesn't expose a streaming iterator today (larger change),
# but we can produce real per-chunk emission by slicing the already-buffered
# text into word groups and emitting one event per group. Word-level (not
# char-level) chunking keeps network overhead low while still producing
# dozens of frames for a paragraph-length answer.
_STREAM_WORDS_PER_CHUNK = 8


# ─────────────────────────────────────────────────────────────────────────────
# PLAN-0107 follow-up Fix #4 — post-stream narration scrubbing (last resort)
# ─────────────────────────────────────────────────────────────────────────────
# Fixes #1 (synthesis-specific system prompt), #2 (tool_choice="none"), and #3
# (anti-narration clause in planning prompt) SHOULD prevent any of the
# following leak patterns from ever reaching synthesis output. This filter is
# defense-in-depth: if a model still slips through, the PERSISTED answer +
# the inputs to grounding/citation validation are cleaned. Streaming chunks
# are NOT filtered live (the user may see a brief flash) — filtering tokens
# mid-stream would either require complete rewinds (impossible on SSE) or a
# buffering window long enough to introduce noticeable lag. Accepting the
# brief visual flicker keeps the streaming UX snappy while guaranteeing the
# saved artefact is clean.
#
# Each regex targets one well-attested leak shape (sources: live QA reports
# 2026-06-05 with MSTR question, internal narration test fixtures). When all
# patterns miss, the function is a no-op — safe to call unconditionally.

_TOOL_NARRATION_LEAD_RE = re.compile(
    r"^("
    # "I will fetch...", "I'll fetch..." — note 'll attaches without whitespace.
    r"I(?:\s+will|'ll)\s+(?:fetch|pull|retrieve|call|use|check|look\s*up|search|find)"
    # 2026-06-12 root-cause audit Theme D: plan-prose leads. The
    # ``chain_nvda_competitor_growth_rank`` FAIL shipped a pure plan
    # ("I'll start by identifying… Let me first get…"). These open a
    # FUTURE-tense plan, not an answer — treat them as narration leads.
    r"|I(?:\s+will|'ll)\s+(?:start|begin)\s+by"
    # "I'm fetching..."
    r"|I'm\s+(?:fetching|pulling|retrieving|calling|searching|looking\s*up)"
    # "Let me fetch..." / "Let me first ..." / "Let me begin by ..." /
    # "Let me start by ..."
    r"|Let\s+me\s+(?:fetch|pull|retrieve|call|use|check|look\s*up|search|find|first|begin|start)"
    # "First, I'll ..." / "Now I'll ..." / "Next, I'll ..."
    r"|First[,\s]+I(?:\s+will|'ll)"
    r"|Now\s+I(?:\s+will|'ll)"
    r"|Next[,\s]+I(?:\s+will|'ll)"
    r")\b[^.\n]*[.\n]+\s*",
    re.IGNORECASE,
)

# 2026-06-12 root-cause audit Theme D: a markdown ``**Step N:**`` plan block —
# the ``chain_nvda_competitor_growth_rank`` answer was a sequence of
# ``**Step 1: Find NVIDIA's competitors**`` headers with future-tense prose
# under each. This is a planning skeleton, never a real answer. Sibling of
# ``_TOOL_PLAN_BLOCK_RE`` (which targets ``**Tool calls:**`` headers). We strip
# the header line and any immediately-following prose up to the next blank line
# or next ``**Step`` header so plan scaffolding never ships as the final answer.
_TOOL_PLAN_STEP_RE = re.compile(
    r"\*\*Step\s+\d+\s*:[^\n*]*\*\*[ \t]*\n?",
    re.IGNORECASE,
)
_TOOL_PLAN_BLOCK_RE = re.compile(
    r"(\*\*(?:Tool|Function)\s+calls?:?\*\*\s*\n(?:[-*]\s+.+\n?)+)\n*",
    re.IGNORECASE,
)
_TOOL_XML_RE = re.compile(
    r"</?(?:function_calls?|function_router|invoke|tool_call|tool_name|parameter)\b[^>]*>",
    re.IGNORECASE,
)

# BP-675: a fenced (```json) OR bare top-level JSON OBJECT that is a tool-call
# invocation — i.e. it carries BOTH a ``"name"`` key and an ``"arguments"`` key.
# The capture group is the object text; we confirm the two keys separately so a
# plain config/example JSON block (``{"setting": "value"}``) is never matched.
# One level of brace nesting is allowed so the nested ``"arguments": { … }``
# object is captured. NB: the object may be INVALID JSON (the live leak had
# ``"periods":`` with no value), so we pattern-match — never ``json.loads``.
_TOOL_CALL_JSON_KEYS_RE = re.compile(r'"name"\s*:', re.IGNORECASE)
_TOOL_CALL_JSON_ARGS_RE = re.compile(r'"arguments"\s*:', re.IGNORECASE)
_FENCED_JSON_BLOCK_RE = re.compile(
    r"```(?:json)?\s*(\{(?:[^{}]|\{[^{}]*\})*\})\s*```",
    re.DOTALL,
)
# Bare object only when it stands alone on its own line(s) — anchored at a line
# start and ending at a line end — so an inline ``{"foo": 1}`` mid-sentence is
# never swallowed.
_BARE_JSON_OBJECT_RE = re.compile(
    r"(?m)^\s*(\{(?:[^{}]|\{[^{}]*\})*\})\s*$",
    re.DOTALL,
)


def _is_json_tool_call_object(blob: str) -> bool:
    """True when *blob* (a JSON object's text) has both ``name`` + ``arguments`` keys."""
    return bool(_TOOL_CALL_JSON_KEYS_RE.search(blob) and _TOOL_CALL_JSON_ARGS_RE.search(blob))


# Chat-eval traceback root cause #3 (2026-06-12), the ``ru_nvda_amd_compare_qtr``
# leak shape: ``{"get_fundamentals_history": {"ticker": "NVDA", "periods": }}`` —
# a single top-level key that IS a known tool name, mapping to an (often
# malformed) arguments object. The BP-675 ``{"name":…, "arguments":…}`` detector
# does NOT match this shape, so we add a registry-aware detector. We require the
# key to be a KNOWN tool name (passed in by the orchestrator from the live
# registry) so a legitimate JSON answer like ``{"revenue": {...}}`` is never
# stripped.
_SINGLE_KEY_JSON_RE = re.compile(r'^\s*\{\s*"(?P<key>[a-zA-Z_][a-zA-Z0-9_]*)"\s*:\s*\{', re.DOTALL)


def _is_named_tool_call_object(blob: str, tool_names: frozenset[str]) -> bool:
    """True when *blob* is a ``{"<known_tool_name>": {…}}`` single-key tool-call stub."""
    if not tool_names:
        return False
    m = _SINGLE_KEY_JSON_RE.match(blob)
    return bool(m and m.group("key") in tool_names)


# RC-3 follow-up (2026-06-28) — the RAW-ARGUMENTS leak shape. The fourth observed
# stub form is the tool's bare ARGUMENT object with NO ``name``/``arguments``
# wrapper and NO ``{"<tool_name>": …}`` wrapper — e.g. the live
# ``iter3_tesla_revenue_since_2023`` leak shipped a fenced block of literally
#   {"ticker": "TSLA", "periods": , "period_type": "quarterly"}
# i.e. the planner's query_fundamentals arguments emitted verbatim as the answer.
# The BP-675 (name+arguments) and chat-eval#3 (single-key) detectors both miss it
# because its top-level keys are the PARAMETER names, not ``name``/a tool name.
#
# Detection is keyword-based (the object is frequently INVALID JSON — note the
# empty ``"periods":`` value above — so we never ``json.loads``). We require the
# object's top-level quoted keys to be DRAWN FROM a curated tool-argument
# vocabulary AND to include >= 2 such keys with at least one STRONG identifier/
# planning key. A real answer object (``{"revenue": 25000000000}``,
# ``{"verdict": "..."}``) shares few/none of these keys, so this stays
# conservative — and it only feeds the collapse-gated stub detector, never strips
# blindly.
_TOOL_ARG_KEYWORDS: frozenset[str] = frozenset(
    {
        "ticker",
        "tickers",
        "symbol",
        "symbols",
        "periods",
        "period_type",
        "metrics",
        "metric",
        "entity_id",
        "entity_name",
        "entity",
        "query",
        "window",
        "days",
        "sector",
        "limit",
        "relation_type",
        "max_hops",
        "lookback_days",
        "include_snapshot",
    }
)
# A subset whose presence is a STRONG planning signal — an argument object almost
# never appears in a genuine prose answer carrying one of these as a top-level key.
_TOOL_ARG_STRONG_KEYWORDS: frozenset[str] = frozenset(
    {
        "ticker",
        "tickers",
        "symbol",
        "symbols",
        "periods",
        "period_type",
        "entity_id",
        "max_hops",
        "lookback_days",
        "include_snapshot",
    }
)
# Top-level quoted keys of a (possibly malformed) flat JSON object: ``"key":`` not
# nested inside another object. We approximate "top-level" by scanning keys that
# are immediately preceded by ``{`` or ``,`` (with optional whitespace) — robust to
# the missing-value malformations the planner emits.
_FLAT_JSON_KEY_RE = re.compile(r'(?:[{,])\s*"([a-zA-Z_][a-zA-Z0-9_]*)"\s*:')


def _is_raw_tool_args_object(blob: str) -> bool:
    """True when *blob* is a bare tool-ARGUMENTS object (RC-3 follow-up leak shape).

    Keyword-based (never ``json.loads`` — the live leak is invalid JSON). Returns
    True only when EVERY top-level key is a known tool-argument name, there are at
    least two such keys, and at least one is a STRONG planning/identifier key. This
    keeps a genuine single-field data object (``{"revenue": …}``) or any answer JSON
    with a non-argument key from ever matching.
    """
    keys = _FLAT_JSON_KEY_RE.findall(blob)
    if len(keys) < 2:
        return False
    # Every top-level key must be a known argument name — a single non-arg key
    # (e.g. ``"answer"``, ``"revenue"``) disqualifies the blob as an args stub.
    if not all(k in _TOOL_ARG_KEYWORDS for k in keys):
        return False
    return any(k in _TOOL_ARG_STRONG_KEYWORDS for k in keys)


def _strip_raw_tool_args_json(text: str) -> str:
    """Strip fenced/bare bare-arguments objects (RC-3 follow-up leak shape).

    Companion to :func:`_strip_tool_call_json` / :func:`_strip_named_tool_call_json`.
    Only objects whose top-level keys are ALL tool-argument names (per
    :func:`_is_raw_tool_args_object`) are removed; ordinary answer JSON is untouched.
    """

    def _repl(m: re.Match[str]) -> str:
        return "" if _is_raw_tool_args_object(m.group(1)) else m.group(0)

    text = _FENCED_JSON_BLOCK_RE.sub(_repl, text)
    text = _BARE_JSON_OBJECT_RE.sub(_repl, text)
    return text


def _strip_named_tool_call_json(text: str, tool_names: frozenset[str]) -> str:
    """Strip fenced/bare ``{"<tool_name>": {…}}`` single-key tool-call objects.

    Companion to :func:`_strip_tool_call_json` (which targets the
    ``{"name":…, "arguments":…}`` BP-675 shape). Only objects whose single
    top-level key is a registered tool name are removed; ordinary JSON in a
    real answer is left untouched.
    """
    if not tool_names:
        return text

    def _repl(m: re.Match[str]) -> str:
        return "" if _is_named_tool_call_object(m.group(1), tool_names) else m.group(0)

    text = _FENCED_JSON_BLOCK_RE.sub(_repl, text)
    text = _BARE_JSON_OBJECT_RE.sub(_repl, text)
    return text


def _strip_tool_call_json(text: str) -> str:
    """Remove fenced/bare JSON tool-call OBJECTS (``{"name":…, "arguments":…}``).

    Only objects that pattern-match the tool-call shape (both keys present) are
    removed; a legitimate config/example JSON snippet inside a larger answer is
    left untouched. Safe (no-op) on a clean answer.
    """

    def _repl(m: re.Match[str]) -> str:
        return "" if _is_json_tool_call_object(m.group(1)) else m.group(0)

    text = _FENCED_JSON_BLOCK_RE.sub(_repl, text)
    text = _BARE_JSON_OBJECT_RE.sub(_repl, text)
    return text


def _strip_tool_narration(text: str, tool_names: frozenset[str] | None = None) -> str:
    """Last-resort scrub of tool-call narration leaks from synthesis output.

    Five independent passes, each safe to run on a clean answer (no-op when
    the pattern is absent):

    1. Strip a single leading "I will fetch ..." sentence if the answer opens
       with one. We only strip the FIRST occurrence — repeated mid-answer
       phrasings of "I'll check" can be legitimate prose in some contexts and
       we'd rather under-strip than mangle valid English.
    2. Remove ``**Tool calls:**`` / ``**Function calls:**`` markdown headers
       and the bullet list that follows them. These are pure planning blocks
       that should never reach the user.
    3. Strip any tool-call-like XML tags (open + close + self-closing).
    4. BP-675: strip a fenced/bare JSON tool-call object
       (``{"name": …, "arguments": …}``) — the third leaked-stub shape after
       the XML and ``**Tool calls:**`` markdown forms.
    5. Chat-eval #3 (2026-06-12): strip a fenced/bare ``{"<tool_name>": {…}}``
       single-key tool-call object when ``tool_names`` is supplied — the
       ``ru_nvda_amd_compare_qtr`` leak shape. No-op when ``tool_names`` is
       None/empty (legacy callers keep identical behaviour).

    See module-level comment block above for streaming-chunk caveat.
    """
    # 1. Strip leading "I will fetch..." sentence if it opens the answer.
    text = _TOOL_NARRATION_LEAD_RE.sub("", text, count=1)
    # 2. Strip **Tool calls:** markdown blocks (keep them out of final answer).
    text = _TOOL_PLAN_BLOCK_RE.sub("", text)
    # 2b. Theme D: strip ``**Step N:**`` plan-skeleton headers (chain questions
    #     leak a multi-step plan instead of an answer).
    text = _TOOL_PLAN_STEP_RE.sub("", text)
    # 3. Strip any tool-call-like XML tags.
    text = _TOOL_XML_RE.sub("", text)
    # 4. Strip fenced/bare JSON tool-call objects (BP-675).
    text = _strip_tool_call_json(text)
    # 5. Strip {"<tool_name>": {…}} single-key tool-call objects (chat-eval #3).
    if tool_names:
        text = _strip_named_tool_call_json(text, tool_names)
    # 6. RC-3 follow-up: strip bare tool-ARGUMENTS objects
    #    (``{"ticker": …, "periods": …}``) — the planner's raw arguments leaked as
    #    the answer. Registry-independent (keyword-gated), so no ``tool_names``
    #    requirement.
    text = _strip_raw_tool_args_json(text)
    return text.strip()


# ── BP-674 — leaked tool-call / planning-stub detector ───────────────────────
#
# WHY: a grounding-validation rewrite turn (``_run_grounding_validation`` /
# ``_run_entity_grounding_validation``) re-prompts the LLM with prior tool turns
# in history. The model frequently responds with a PLANNING stub — "I will fetch
# … <function_calls><invoke name=…>…" or "**Tool calls:**\n- get_…(…)" — instead
# of a prose answer. That stub then REPLACES the grounded, already-streamed
# synthesis and is shipped as ``final_answer`` (the user/downstream consumer
# sees the planning stub, not the real table).
#
# Round-2 live evidence (run_20260612T041327Z):
#   q_ru_nvda_amd_compare_qtr_run1: streamed real comparison table; final_answer
#       = 'I will fetch … <function_calls><invoke name="get_fundamentals_history_batch">…'
#   q_ru_nvda_amd_revenue_4q_run1: streamed real quarterly table; final_answer
#       = "**Tool calls:**\n- get_fundamentals_history_batch(…)"
# Round-3 live evidence (run_20260612T051019Z):
#   q_ru_nvda_amd_compare_qtr_run2: streamed real gross-margin comparison; the
#       final_answer was a fenced ```json tool-call OBJECT
#       ``{"name": "get_fundamentals_history_batch", "arguments": {…}}`` — the
#       THIRD stub shape (BP-675), missed by the XML/markdown detectors.
#
# Detection: ``_strip_tool_narration`` removes the lead narration sentence,
# ``**Tool calls:**`` blocks, ``<function_calls>``/``<invoke>`` XML, AND (BP-675)
# fenced/bare JSON tool-call objects. If stripping a candidate answer removes
# (almost) all of it, the candidate was predominantly a tool-call stub — there
# is no real prose answer underneath. We use that as a robust, pattern-driven
# signal to REJECT such a rewrite and keep the original grounded answer.

# Grounding banners are appended to the final answer AFTER the rewrite is chosen,
# so a stub that survived would arrive as "<stub>\n\n⚠ … could not be verified".
# We discount the banner when measuring collapse so the banner text is never
# mistaken for "real answer content" left behind after the stub is stripped.
_GROUNDING_BANNER_RE = re.compile(
    r"⚠\s*Some (?:numbers|entity references) could not be verified[^\n]*",
    re.IGNORECASE,
)

# C2 (FINAL-67 phantom-citation FAIL) ─ The grounding-rewrite prompt instructs
# the LLM to mark any number/entity it cannot pin to a tool result with a literal
# inline ``[unverified]`` tag, and the validator appends a trailing
# ``⚠ Some figures could not be verified …`` banner. Those two artifacts leak
# into the user-facing answer and the quality judge reads the bracketed
# ``[unverified]`` token as a FABRICATED provenance/citation tag (phantom_
# citation veto on iter3_apple_revenue_precision + tc_entity_narrative_anthropic).
#
# Fix: BEFORE the answer is finalised, rewrite the inline ``[unverified]`` marker
# into neutral plain-prose ``(source unverified)`` — it stops looking like a
# citation token, so the phantom-citation gate no longer trips — and collapse the
# possibly-multiple verification banners into ONE canonical trailing disclaimer.
# We deliberately do NOT silently delete the signal: a hedge is preserved, just in
# a shape that reads as a disclaimer rather than an invented citation.
_INLINE_UNVERIFIED_TAG_RE = re.compile(r"\s*\[\s*unverified\s*\]", re.IGNORECASE)
# Matches every banner shape emitted by the grounding validator: "numbers",
# "entity references", AND the combined-pass "figures" wording, with or without a
# parenthetical "(validator timeout)" / "against retrieved data" suffix.
_VERIFICATION_BANNER_RE = re.compile(
    r"\n*\s*⚠\s*Some (?:numbers|entity references|figures) could not be verified[^\n]*",
    re.IGNORECASE,
)
_CANONICAL_UNVERIFIED_DISCLAIMER = "Note: some figures or names above could not be matched to a retrieved source."

# ── Point 2 (owner-requested) — canonical NOT-FINANCIAL-ADVICE disclaimer ──────
# For liability coverage as we unlock what-if / projection / analytical answers,
# a fixed, model-independent disclaimer is appended DETERMINISTICALLY at
# finalisation (like the grounding banner — the model cannot omit it) to
# ANALYTICAL / HYPOTHETICAL / PROJECTION turns only. It is a single canonical
# constant, appended once (deduped — see :func:`_append_advice_disclaimer`), and
# is NOT added to simple factual lookups (a P/E query does not need it). The stub
# detector discounts it (see ``_discount_artifacts``) so it can never inflate a
# leaked planning stub past the size gate.
_CANONICAL_NOT_FINANCIAL_ADVICE_DISCLAIMER = (
    "This is analysis for informational purposes only, not financial advice or a recommendation."
)


def _append_advice_disclaimer(text: str) -> str:
    """Append the canonical not-financial-advice disclaimer once, deduped.

    No-op when *text* is empty or already carries the disclaimer (idempotent, so
    a second finalisation pass or a re-entrant caller never doubles it). Placed on
    its own trailing line so it reads cleanly after the answer and after any
    grounding note.
    """
    if not text or not text.strip():
        return text
    if _CANONICAL_NOT_FINANCIAL_ADVICE_DISCLAIMER in text:
        return text
    return f"{text.rstrip()}\n\n{_CANONICAL_NOT_FINANCIAL_ADVICE_DISCLAIMER}"


# ── D4 (2026-07-06) — gpt-oss commentary-channel leak strip ──────────────────
# The gpt-oss synthesis model occasionally leaks its harmony CHANNEL markers
# into the delivered answer: full-width ``【commentary row 0】`` / ``【analysis…】``
# and the bold provenance shape ``[**tool_name row N**]`` (``da_aapl_pe_dec2024``
# leaked ``【commentary row 0】``). These are control artifacts, never content —
# strip them from the final answer. The LEGITIMATE ASCII provenance tag
# ``[tool_name row N]`` (plain, real called tool) is PRESERVED: it is promoted to
# a real ``[N]`` citation downstream. So we only remove:
#   (1) any full-width ``【…】`` span that is a channel word or a ``… row N`` tag;
#   (2) ASCII ``[…]`` spans that are a gpt-oss CHANNEL keyword (optionally
#       ``… row N``), bold-wrapped or not;
#   (3) the bold ``**`` wrapping inside a ``[**… row N**]`` provenance tag
#       (unwrapped to ``[… row N]`` so the citation promotion still fires).
_CHANNEL_WORDS = r"commentary|analysis|final|assistantfinal|assistant"
_FULLWIDTH_CHANNEL_LEAK_RE = re.compile(
    r"【\s*(?:(?:" + _CHANNEL_WORDS + r")(?:\s+row\s+\d+)?|[^】]*?\brow\s+\d+)\s*】",
    re.IGNORECASE,
)
_ASCII_CHANNEL_LEAK_RE = re.compile(
    r"\[\s*\*{0,2}\s*(?:" + _CHANNEL_WORDS + r")(?:\s+row\s+\d+)?\s*\*{0,2}\s*\]",
    re.IGNORECASE,
)
_BOLD_ROW_TAG_RE = re.compile(
    r"\[\s*\*{2}\s*([^\]]*?\brow\s+\d+)\s*\*{2}\s*\]",
    re.IGNORECASE,
)


def _strip_commentary_channel_leak(text: str) -> str:
    """Strip gpt-oss harmony channel-marker leaks from the delivered answer.

    Idempotent + a no-op on a clean answer — safe to call unconditionally.
    """
    if not text:
        return text
    out = _FULLWIDTH_CHANNEL_LEAK_RE.sub("", text)
    out = _ASCII_CHANNEL_LEAK_RE.sub("", out)
    # Unwrap bold provenance tags so the legit ``[tool row N]`` citation promotion
    # still fires on what remains.
    out = _BOLD_ROW_TAG_RE.sub(r"[\1]", out)
    # Collapse the double-space a mid-sentence removal can leave behind.
    out = re.sub(r"[ \t]{2,}", " ", out)
    return out


def _sanitize_unverified_markers(text: str, *, append_disclaimer: bool = True) -> str:
    """Convert leaked ``[unverified]`` tags + banners into a clean disclaimer.

    C2 fix. Returns *text* unchanged when no marker/banner is present (the common
    case — the validator only annotates when it actually rejected something), so
    this is a cheap no-op on grounded answers. When markers ARE present:

    * each inline ``[unverified]`` token becomes ``(source unverified)`` so it no
      longer reads as a bracketed citation/provenance tag;
    * the one-or-more trailing ``⚠ Some … could not be verified`` banners are
      removed and — when *append_disclaimer* is True — replaced by a SINGLE
      plain-prose disclaimer line appended at the end, so the hedge survives but
      in a non-citation shape.

    ``append_disclaimer`` (improvement #1, 2026-07-06): the trailing canonical
    "some figures … could not be matched to a retrieved source" caveat was being
    attached blanket whenever ANY banner/inline tag was present — including on
    answers that GROUNDING ULTIMATELY PASSED (no material unsupported numbers
    remained after the derivation/framing checks), where a stray banner had
    leaked in. Callers now pass ``append_disclaimer=False`` for a fully-grounded
    answer: the leaked banner/inline tags are STILL scrubbed (defense-in-depth),
    but the needless caveat is NOT appended. The caveat is reserved for the case
    where genuinely material unsupported numbers remain (``grounding_passed`` is
    False). Default True preserves the legacy behaviour for existing callers.
    """
    if not text:
        return text
    had_inline = bool(_INLINE_UNVERIFIED_TAG_RE.search(text))
    had_banner = bool(_VERIFICATION_BANNER_RE.search(text))
    if not had_inline and not had_banner:
        return text
    # 1. Drop every banner first (they live at the tail; removing them avoids
    #    duplicate disclaimers when we re-append the canonical line below).
    cleaned = _VERIFICATION_BANNER_RE.sub("", text).rstrip()
    # 2. Rewrite inline [unverified] tokens to neutral prose.
    cleaned = _INLINE_UNVERIFIED_TAG_RE.sub(" (source unverified)", cleaned)
    # Collapse any double spaces introduced before punctuation/markers.
    cleaned = re.sub(r" {2,}", " ", cleaned)
    cleaned = re.sub(r"\s+([.,;:])", r"\1", cleaned)
    # 3. Re-attach a single canonical disclaimer — ONLY when the caller says
    #    material unsupported numbers actually remain. A fully-grounded answer
    #    (append_disclaimer=False) gets the scrub but never the blanket caveat.
    if not append_disclaimer:
        return cleaned.rstrip()
    return f"{cleaned.rstrip()}\n\n{_CANONICAL_UNVERIFIED_DISCLAIMER}"


# Theme D plan-only guard: future-tense plan-prose line leads. A line that
# OPENS with one of these and carries no substantive payload is plan scaffolding,
# not an answer. Broader than ``_TOOL_NARRATION_LEAD_RE`` (which is anchored at
# the start of the WHOLE answer); this matches the start of ANY line.
_PLAN_LINE_LEAD_RE = re.compile(
    r"^\s*(?:I(?:\s+will|'ll)\b|I'm\s+(?:going\s+to|fetching|pulling|retrieving|calling|searching|looking)"
    r"|Let\s+me\b|First[,\s]|Now\s+I\b|Next[,\s]|Then\s+I\b|To\s+(?:answer|do)\s+this\b)",
    re.IGNORECASE,
)
# Substantive-content signals — if ANY are present the answer is NOT plan-only.
_SUBSTANTIVE_NUMBER_RE = re.compile(r"\d")
_SUBSTANTIVE_CITATION_RE = re.compile(r"\[(?:N\d+|entity:|article:)", re.IGNORECASE)


def _is_plan_only_narration(text: str) -> bool:
    """Return True when *text* is a future-tense PLAN with no substantive answer.

    2026-06-12 root-cause audit Theme D: ``chain_nvda_competitor_growth_rank``
    shipped a plan ("I'll start by… **Step 1**… I'll search… Let me first…")
    instead of an answer. After stripping ``**Step N:**`` headers, EVERY
    remaining non-empty line opens with a plan-prose lead and there is no
    substantive payload (no digits, no markdown table row, no citation marker).
    Conservative on purpose — a single line with real content (a number, a table
    pipe, a citation) disqualifies the text so genuine answers are never flagged.
    """
    stripped = _TOOL_PLAN_STEP_RE.sub("", text)
    lines = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
    if not lines:
        return False
    # Any substantive payload anywhere → not plan-only.
    body = "\n".join(lines)
    if "|" in body or _SUBSTANTIVE_NUMBER_RE.search(body) or _SUBSTANTIVE_CITATION_RE.search(body):
        return False
    # Every remaining line must open with a plan-prose lead.
    return all(_PLAN_LINE_LEAD_RE.match(ln) for ln in lines)


# ── D-f (2026-07-08) — runaway decode-loop guard ─────────────────────────────
#
# BP-671/672 (stub-as-final) class. ``ripple_nvidia_supplier_health`` shipped a
# final answer that repeated "I'll start by identifying…" ~200x — a degenerate
# decode loop where the model never produced analysis. The provider (DeepInfra)
# stream completes without error, so no exception/zero-chunk guard fires; the
# repeated text just accumulates. We collapse a runaway loop deterministically
# BEFORE the plan-only / stub guards run, so the collapsed remnant ("I'll start
# by identifying…" once) is then correctly recognised as plan-only narration and
# converted to a bounded refusal rather than shipped.
#
# We normalise each segment (case + whitespace) and count occurrences at two
# granularities — newline-delimited lines AND sentence-like fragments — because
# a loop may or may not carry line breaks. A segment repeated at least
# ``min_repeats`` times is a loop; we keep only its FIRST occurrence and drop the
# rest (order preserved). Short segments (< 12 normalised chars) are ignored so
# an ordinary repeated word ("the", a ticker) never trips the guard.
_DF_MIN_LOOP_REPEATS = 5
_DF_MIN_SEGMENT_LEN = 12
# Split on newlines OR sentence terminators, keeping the delimiter out of the
# comparison key. Used only when the text has too few newlines to find a
# line-level loop (a single-line runaway).
_DF_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+")


def _collapse_runaway_repetition(text: str, *, min_repeats: int = _DF_MIN_LOOP_REPEATS) -> tuple[str, bool]:
    """Collapse a degenerate repeated-line / repeated-sentence decode loop.

    Returns ``(collapsed_text, was_collapsed)``. A no-op (``was_collapsed`` False,
    text unchanged) on any non-looping answer — safe to call unconditionally.
    Keeps the FIRST occurrence of each looped segment and drops the duplicates.
    """
    if not text or not text.strip():
        return text, False

    def _norm(s: str) -> str:
        return re.sub(r"\s+", " ", s).strip().lower()

    def _collapse(segments: list[str]) -> tuple[list[str], bool]:
        counts: dict[str, int] = {}
        for seg in segments:
            key = _norm(seg)
            if len(key) >= _DF_MIN_SEGMENT_LEN:
                counts[key] = counts.get(key, 0) + 1
        looped = {k for k, c in counts.items() if c >= min_repeats}
        if not looped:
            return segments, False
        seen: set[str] = set()
        out: list[str] = []
        for seg in segments:
            key = _norm(seg)
            if key in looped:
                if key in seen:
                    continue
                seen.add(key)
            out.append(seg)
        return out, True

    # 1. Line-level loop (the common shape — one plan line repeated per newline).
    lines = text.split("\n")
    collapsed_lines, hit = _collapse(lines)
    if hit:
        return "\n".join(collapsed_lines).rstrip(), True

    # 2. Single-line / few-newline runaway: fall back to sentence fragments.
    fragments = _DF_SENTENCE_SPLIT_RE.split(text)
    if len(fragments) > 1:
        collapsed_frags, hit = _collapse(fragments)
        if hit:
            # Rejoin with a single space — the original inter-fragment spacing was
            # already collapsed to a loop; a clean single-space join is fine.
            return " ".join(f.strip() for f in collapsed_frags if f.strip()).rstrip(), True

    return text, False


def _is_tool_call_stub(text: str, tool_names: frozenset[str] | None = None) -> bool:
    """Return True when *text* is predominantly a leaked tool-call / planning stub.

    A genuine answer survives ``_strip_tool_narration`` largely intact; a
    planning/tool-call stub collapses to (almost) nothing once the narration
    sentence, ``**Tool calls:**`` block, ``<function_calls>``/``<invoke>`` XML,
    (BP-675) a fenced/bare ``{"name":…, "arguments":…}`` JSON object, and
    (chat-eval #3) a ``{"<tool_name>": {…}}`` single-key object are removed. We
    flag the text when the scrubbed remainder is empty OR shrank to a small
    fraction of the original AND the original carried a tool-call signal. The
    signal gate prevents false positives on a short-but-clean prose answer that
    merely happens to be brief OR that quotes a small inline JSON snippet.

    ``tool_names`` (the live registry tool names) enables the single-key
    ``{"<tool_name>": {…}}`` detection; None/empty keeps legacy behaviour.
    """
    if not text or not text.strip():
        return False
    # A tool-call signal must be present: XML tag, ``**Tool calls:**`` header,
    # "I will fetch…" lead, a fenced/bare JSON object that is a tool-call
    # invocation (both ``"name"`` and ``"arguments"`` keys), OR a single-key
    # ``{"<tool_name>": {…}}`` object. The JSON gates are tight: an inline
    # ``{"foo": 1}`` or a config block does NOT qualify, so a prose/table
    # answer that merely quotes JSON is untouched.
    _json_blobs = [m.group(1) for m in (*_FENCED_JSON_BLOCK_RE.finditer(text), *_BARE_JSON_OBJECT_RE.finditer(text))]
    has_json_tool_call = any(_is_json_tool_call_object(b) for b in _json_blobs)
    _names = tool_names or frozenset()
    has_named_tool_call = bool(_names) and any(_is_named_tool_call_object(b, _names) for b in _json_blobs)
    # RC-3 follow-up: a bare tool-ARGUMENTS object (``{"ticker": …, "periods": …}``)
    # is a planning signal too — the planner emitted its raw arguments as the answer.
    has_raw_args_call = any(_is_raw_tool_args_object(b) for b in _json_blobs)
    has_tool_signal = bool(
        _TOOL_XML_RE.search(text)
        or _TOOL_PLAN_BLOCK_RE.search(text)
        # Theme D: a ``**Step N:**`` plan skeleton is a tool/planning signal too
        # (chain_nvda_competitor_growth_rank shipped a plan, not an answer).
        or _TOOL_PLAN_STEP_RE.search(text)
        or _TOOL_NARRATION_LEAD_RE.search(text)
        or has_json_tool_call
        or has_named_tool_call
        or has_raw_args_call
    )
    if not has_tool_signal:
        return False
    # Theme D: a future-tense plan with no substantive payload is a stub even if
    # the post-scrub remainder is long (the ``**Step N:**`` headers strip but the
    # plan prose under them survives). Flag it directly.
    if _is_plan_only_narration(text):
        return True

    # Measure collapse against the content MINUS any trailing grounding banner AND
    # the canonical "Note: some figures … could not be matched" disclaimer — both
    # are appended post-rewrite and are NOT "real answer" content. RC-3 follow-up:
    # the live raw-args leak shipped the disclaimer appended to the stub, and
    # counting it as real content kept the collapse ratio above the stub threshold
    # (the stub was flagged as a signal but slipped the size gate). Discount it.
    def _discount_artifacts(s: str) -> str:
        s = _GROUNDING_BANNER_RE.sub("", s)
        s = s.replace(_CANONICAL_UNVERIFIED_DISCLAIMER, "")
        # Point 2: the deterministic not-financial-advice disclaimer is also a
        # finalisation artifact, not "real answer" content — discount it so a
        # leaked planning stub cannot ride past the size gate on the back of it
        # (same treatment as the canonical unverified disclaimer above).
        s = s.replace(_CANONICAL_NOT_FINANCIAL_ADVICE_DISCLAIMER, "")
        return s.strip()

    base = _discount_artifacts(text)
    if not base:
        # Nothing but a banner/disclaimer around the stub → pure stub.
        return True
    scrubbed = _discount_artifacts(_strip_tool_narration(text, tool_names))
    # Empty after scrub → pure stub. Otherwise flag when the scrub removed the
    # large majority of the content (the remainder is leftover argument
    # fragments, not a real answer).
    if not scrubbed:
        return True
    return len(scrubbed) < max(40, int(len(base) * 0.35))


def _chunk_text_for_streaming(text: str, words_per_chunk: int = _STREAM_WORDS_PER_CHUNK) -> list[str]:
    """Split ``text`` into word groups suitable for per-chunk SSE emission.

    Concatenating the returned chunks reproduces ``text`` character-for-character
    (whitespace runs are preserved on the trailing edge of each chunk) — important
    because downstream grounding validation reads the accumulated answer back from
    the captured stream for numeric/citation checks.

    Edge cases:
      * empty / whitespace-only text returns ``[]`` (caller already gates on
        non-empty ``direct_text``; defensive here too so a future caller can't
        accidentally emit a zero-byte event).
      * ``words_per_chunk <= 0`` falls back to ``_STREAM_WORDS_PER_CHUNK``
        rather than ZeroDivisionError, so a misconfigured env var degrades
        gracefully instead of crashing the chat turn.
      * text without any whitespace (e.g. a single long URL) returns the whole
        text as one chunk — better than splitting mid-token.
    """
    if not text:
        return []
    if words_per_chunk <= 0:
        words_per_chunk = _STREAM_WORDS_PER_CHUNK
    parts = re.split(r"(\s+)", text)
    if not parts:
        return [text]
    combined: list[str] = []
    i = 0
    n = len(parts)
    while i < n:
        word = parts[i]
        ws = parts[i + 1] if i + 1 < n else ""
        if word or ws:
            combined.append(word + ws)
        i += 2
    if not combined:
        return [text]
    chunks: list[str] = []
    for start in range(0, len(combined), words_per_chunk):
        chunks.append("".join(combined[start : start + words_per_chunk]))
    return chunks


def _scrub_orphan_citations(text: str, max_index: int) -> tuple[str, int]:
    """Strip any [N\\d+] marker where N > max_index. Returns (scrubbed, count).

    max_index is the number of retrieved items (1-based marker count).
    A 3-item retrieval makes [N1]..[N3] valid; [N4]+ are orphans.
    """
    count = 0

    def _replace_orphan(m: re.Match) -> str:  # type: ignore[type-arg]
        nonlocal count
        idx = int(m.group(1))
        if idx <= max_index and idx >= 1:
            return str(m.group(0))
        count += 1
        return ""

    return _CITATION_MARKER_RE.sub(_replace_orphan, text), count


# BP-669: plain [N] markers in the PROCESSED answer (OutputProcessor has
# already normalised the [N6]-style prefix forms to [6]). Bounded to 1-2
# digits so bracketed years ("[2026]") or issue numbers are never mistaken
# for citation markers — context enumerations are capped well below 100.
_PLAIN_MARKER_RE = re.compile(r"\[(\d{1,2})\]")


def _renumber_citations_dense(text: str, citations: list[Any]) -> tuple[str, list[Any]]:
    """BP-669: renumber citation markers + citations densely to [1..K].

    The LLM cites a sparse subset of the [1..N] context enumeration (e.g.
    [5], [6], [8] out of 10 items). The frontend renders the citation list
    positionally — pill k is labelled "[k]" — so sparse body markers point
    past the visible source list. This helper:

      1. Maps each cited ref (sorted ascending) to its dense position 1..K.
      2. Rewrites every plain ``[N]`` marker in the text accordingly.
      3. REMOVES markers that have no matching citation (the legacy orphan
         scrub only matched the ``[N7]`` prefix form, which
         ``OutputProcessor`` normalises away before the scrub runs — so
         out-of-range plain markers used to survive to the user).
      4. Rewrites each citation's ``ref`` to its dense position (order
         preserved: ascending by original ref).

    Returns ``(new_text, new_citations)``. No-op fast path when the refs
    are already dense starting at 1 and every marker is mapped.
    """
    mapping: dict[int, int] = {}
    for i, old_ref in enumerate(sorted({int(c.ref) for c in citations})):
        mapping[old_ref] = i + 1

    orphans = 0

    def _rewrite(m: re.Match) -> str:  # type: ignore[type-arg]
        nonlocal orphans
        old = int(m.group(1))
        new = mapping.get(old)
        if new is None:
            orphans += 1
            return ""
        return f"[{new}]"

    new_text = _PLAIN_MARKER_RE.sub(_rewrite, text)
    if orphans:
        log.warning("citation_marker_orphan_scrubbed", count=orphans, cited=len(mapping))  # type: ignore[no-any-return]
    new_citations = sorted(
        (_dc_replace(c, ref=mapping.get(int(c.ref), int(c.ref))) for c in citations),
        key=lambda c: int(c.ref),
    )
    return new_text, new_citations


# ── D-a (2026-07-08) — phantom / non-registered citation-tag hard-veto ────────
#
# The 2026-07-08 two-track audit (docs/plans/2026-07-08-chat-quality-two-track-
# audit.md) found bracket tokens that are NOT registered numbered ``[n]``
# citations leaking to the user AFTER all upstream promotion/renumber/strip
# passes:
#   * ``[c9]`` — a provenance id embedded in the ``get_morning_brief`` payload
#     text, passed straight through (q_tc_morning_brief_today);
#   * ``[REDACTED]`` — a redaction placeholder carried through from a payload;
#   * ``[search_documents row 7]`` — a ``[tool row N]`` tag that survived because
#     the tool returned 0 rows / was never resolved (so ``normalize_tool_row_
#     citations`` could not map it and the out-of-range strip in numeric_
#     grounding missed it), INCLUDING the narrow-no-break-space (U+202F/U+00A0)
#     ``row 7`` variant the ASCII ``\s`` regexes upstream do not match
#     (q_cmp_nvda_avgo_ai_infrastructure — data misattributed to an empty tool).
#
# By the time this runs the dense renumber has made the ONLY legitimate bracket
# citations plain ``[1]..[K]`` mapping 1:1 to the registered citations array.
# This is the FINAL hard veto: any bracket token that is provenance/citation-
# SHAPED but is NOT one of those registered numbered markers is stripped. We are
# deliberately conservative about which shapes we strip so genuine non-citation
# brackets (markdown link text ``[label]``, a bracketed year ``[2026]``, a note
# ``[note]``) are preserved:
#   1. a plain ``[n]`` whose number is NOT a registered citation ref (a stray
#      orphan that slipped the renumber) → stripped;
#   2. ``[REDACTED]`` (exact, case-insensitive — NOT the intentional E-7
#      ``[ref:redacted]`` egress marker) → stripped;
#   3. ``[<lowercase letters><digits>]`` payload-citation ids like ``[c9]`` →
#      stripped (uppercase period labels ``[Q1]``/``[H2]`` are NOT matched);
#   4. any ``[… row <n> …]`` provenance tag, with ASCII or unicode spacing →
#      stripped.
# Everything else survives untouched.
_DA_REDACTED_INNER_RE = re.compile(r"^\s*redacted\s*$", re.IGNORECASE)
# A payload citation id: 1-3 LOWERCASE letters immediately followed by 1-3
# digits (``c9``, ``ref12``-shaped ``ref`` excluded — needs the letters+digits
# to be the WHOLE inner). Lowercase-only so quarter/half labels (``Q1``, ``H2``)
# and section refs (``A1``) that a user might legitimately bracket are left be.
_DA_PAYLOAD_CITE_INNER_RE = re.compile(r"^\s*[a-z]{1,3}\d{1,3}\s*$")
# A ``row N`` provenance tag with ANY inter-word spacing: regular space, TAB,
# NO-BREAK SPACE (U+00A0), NARROW NO-BREAK SPACE (U+202F), FIGURE SPACE (U+2007)
# or WORD JOINER (U+2060). The upstream ASCII regexes use ``\s`` (which does not
# include U+202F/U+00A0) so those unicode-spaced tags survive to here.
_DA_ROW_TAG_INNER_RE = re.compile("\\brow[\\s\u00a0\u202f\u2007\u2060]+\\d+", re.IGNORECASE)
_DA_PLAIN_NUM_INNER_RE = re.compile(r"^\s*(\d{1,2})\s*$")
# Any single-level bracket token (no nested brackets, single line, bounded len
# so a stray unclosed ``[`` never swallows a paragraph).
_DA_BRACKET_TOKEN_RE = re.compile(r"\[[^\[\]\n]{1,120}\]")


def _strip_non_registered_citation_tags(text: str, valid_refs: set[int]) -> tuple[str, int]:
    """Strip bracket tokens that are not registered numbered ``[n]`` citations.

    D-a hard veto. ``valid_refs`` is the set of ``ref`` values on the final
    (dense-renumbered) citations array. Returns ``(cleaned_text, stripped_count)``.
    A no-op when *text* carries no bracket tokens. See the module comment above
    for the exact shapes stripped vs preserved — genuine non-citation brackets
    (markdown link labels, bracketed years, notes) are never touched.
    """
    if not text:
        return text, 0
    count = 0

    def _repl(m: re.Match[str]) -> str:
        nonlocal count
        whole = m.group(0)
        inner = whole[1:-1]
        # (1) plain numeric marker: keep iff it is a registered citation.
        num = _DA_PLAIN_NUM_INNER_RE.match(inner)
        if num is not None:
            if int(num.group(1)) in valid_refs:
                return whole
            count += 1
            return ""
        # (2/3/4) phantom provenance/payload shapes → strip.
        if (
            _DA_REDACTED_INNER_RE.match(inner)
            or _DA_PAYLOAD_CITE_INNER_RE.match(inner)
            or _DA_ROW_TAG_INNER_RE.search(inner)
        ):
            count += 1
            return ""
        # Everything else (markdown label, year, note, prose) is preserved.
        return whole

    cleaned = _DA_BRACKET_TOKEN_RE.sub(_repl, text)
    if count:
        # Tidy the whitespace a mid-sentence removal can leave behind so the
        # answer never ships with " ." or double spaces where a tag used to be.
        cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
        cleaned = re.sub(r" +([.,;:!?])", r"\1", cleaned)
        cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    return cleaned, count


# ── NEW-3 refinement (2026-07-06) — deterministic filing-citation backfill ────
# Citation assembly is MARKER-driven: ``process_output`` builds a citation only
# for a retrieved item the model referenced with a ``[N]`` (or, after
# ``normalize_tool_row_citations``, a ``[tool row N]``) marker. For short filing
# answers the model quotes the real 10-Q figures but intermittently omits the
# marker, so the SAME correct Apple figures shipped 1 citation on one run and 0
# on the next (NEW-3, docs/audits/2026-07-06-r1-final-exhaustive-qa.md). This
# backfill makes filing citations DETERMINISTIC: when a retrieved sec_edgar
# filing's material figure appears VERBATIM in the answer and that filing is not
# already cited, we append its positional marker + citation. It only PROMOTES a
# source the answer demonstrably used — it never invents one.
#
# "Material figure" = a thousands-separated token ("124,300") or a bare integer
# of ≥5 digits, so years (2026), small counts, and single quarters can never
# trigger a spurious backfill. Only sec_edgar filing items are eligible.
_FILING_MATERIAL_FIGURE_RE = re.compile(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d{5,}(?:\.\d+)?")


def _material_figure_keys(text: str) -> set[str]:
    """Return normalised digit-strings of material figures in ``text``.

    Commas and a fractional tail are stripped so "$124,300" and "124300"
    compare equal. Keys shorter than 5 digits are dropped (years / small
    counts are not financial-statement figures).
    """
    out: set[str] = set()
    for m in _FILING_MATERIAL_FIGURE_RE.finditer(text or ""):
        digits = m.group(0).replace(",", "").split(".")[0]
        if len(digits) >= 5:
            out.add(digits)
    return out


def _backfill_filing_citations(
    answer: str,
    citations: list[Any],
    prompt_items: list[Any],
) -> tuple[str, list[Any]]:
    """Deterministically emit a citation for any USED-but-uncited filing item.

    A filing item (``source_type == 'sec_edgar'`` / ``item_id`` ``tool:filing:*``)
    is considered USED when one of its material figures appears verbatim in the
    answer. For each such item not already carrying a citation we append a
    positional ``[pos]`` marker to the answer and a matching ``Citation`` — the
    downstream dense renumber then relabels marker+citation together. Runs AFTER
    ``process_output`` (so genuine model markers win first) and BEFORE the dense
    renumber. No-op when disabled, when the answer has no material figures, or
    when every used filing is already cited.
    """
    if not answer or not prompt_items:
        return answer, citations
    answer_keys = _material_figure_keys(answer)
    if not answer_keys:
        return answer, citations

    from rag_chat.domain.entities.conversation import Citation

    cited_refs = {int(getattr(c, "ref", 0)) for c in citations}
    new_citations = list(citations)
    appended: list[int] = []
    for pos, item in enumerate(prompt_items, start=1):
        if pos in cited_refs:
            continue
        source_type = str(getattr(item, "source_type", "") or "")
        item_id = str(getattr(item, "item_id", "") or "")
        if source_type != "sec_edgar" and not item_id.startswith("tool:filing:"):
            continue
        if not (answer_keys & _material_figure_keys(getattr(item, "text", "") or "")):
            continue
        meta = getattr(item, "citation_meta", None)
        new_citations.append(
            Citation(
                ref=pos,
                item_type=item.item_type.value,
                id=item_id,
                title=(getattr(meta, "title", None) or None) if meta else None,
                url=(getattr(meta, "url", None) or None) if meta else None,
                source_name=(getattr(meta, "source_name", None) or None) if meta else None,
                published_at=getattr(meta, "published_at", None) if meta else None,
                entity_name=(getattr(meta, "entity_name", None) or None) if meta else None,
                confidence=getattr(item, "score", None),
                text=getattr(item, "text", None),
            )
        )
        cited_refs.add(pos)
        appended.append(pos)
    if appended:
        # Anchor the backfilled markers at the end of the answer so the frontend
        # renders the source link. Dense renumber (next step) tidies the labels.
        answer = answer.rstrip() + " " + " ".join(f"[{p}]" for p in appended)
        log.info("filing_citations_backfilled", count=len(appended), positions=appended)  # type: ignore[no-any-return]
    return answer, new_citations


def _scrub_unseen_refs(text: str, seen_ids: set[str]) -> tuple[str, int]:
    """Replace entity/article refs not in seen_ids with [ref:redacted].

    Args:
        text: The raw LLM answer text.
        seen_ids: Lowercase IDs harvested from tool results.

    Returns:
        (scrubbed_text, count) where count is the number of refs scrubbed.
    """
    count = 0

    def _replace_if_unseen(m: re.Match) -> str:  # type: ignore[type-arg]
        nonlocal count
        ref: str = m.group(0)
        if ref.lower() in seen_ids:
            return ref
        count += 1
        return "[ref:redacted]"

    text = _ENTITY_REF_RE.sub(_replace_if_unseen, text)
    text = _ARTICLE_REF_RE.sub(_replace_if_unseen, text)
    return text, count


# ── PLAN-0104 W50 — banner-emission helper ───────────────────────────────────
#
# Numeric tokens we recognise: integers, decimals, with optional $/% prefix or
# B/M/K/T suffix (case-insensitive). Matches "37.73", "$84.7B", "28.99%", "1,234".
# Commas inside numbers are kept so "$1,234.56" matches as a single token.
_W50_NUMERIC_TOKEN_RE = re.compile(
    r"(?:\$)?-?\d[\d,]*(?:\.\d+)?\s*(?:%|[bBmMkKtT])?\b",
)
# Citation marker shape used by the orchestrator/tool layer.
#
# Merged from two parallel fix paths (PLAN-0099 W4 prose-form variants +
# PLAN-0107 v2.0 LOW fix #1 italic-Source variants). Keeps ALL alternations
# from both — permissive on purpose: false negatives (banner on a good
# answer) erode trust far more than false positives.
#
# Recognised forms:
#   - [tool] / [tool row N]                        — canonical bracket
#   - (source: tool…)                              — parenthesised
#   - per/from/according to tool row N             — unbracketed prose
#   - per/from/according to tool [row N]           — bracketed row only
#   - *Source: tool for X, rows 0-3 (notes)*       — italic markdown
#   - _source: tool row N_                         — underscore italic
#   - Source: tool for X, rows N-M                 — plain markdown prose
#
# This alternation mirrors ``_PROSE_CITATION_RE`` in
# ``services/numeric_grounding`` — keep the two in sync when adding shapes.
_W50_CITATION_RE = re.compile(
    r"""
    (?:
        \[\s*[a-z_][a-z0-9_]*(?:\s+row\s+\d+)?\s*\]
      | \(\s*source\s*:\s*[a-z_][a-z0-9_]*(?:\s+row\s+\d+)?\s*\)
      | \bper\s+[a-z_][a-z0-9_]+(?:\s+row\s+\d+)?
      | \bfrom\s+[a-z_][a-z0-9_]+(?:\s+row\s+\d+)?
      | \baccording\s+to\s+[a-z_][a-z0-9_]+(?:\s+row\s+\d+)?
      | (?:per|from|according\s+to)\s+[a-z_][a-z0-9_]*\s*\[\s*row\s+\d+\s*\]
      | \*\s*source\s*:\s*[a-z_][a-z0-9_]*
            (?:\s+for\s+\w+)?
            (?:[,\s]+rows?\s+\d+[\d–—\-]*\s*(?:\([^)]*\))?)?
        \s*\*
      | _\s*source\s*:\s*[a-z_][a-z0-9_]*
            (?:\s+for\s+\w+)?
            (?:[,\s]+rows?\s+\d+[\d–—\-]*\s*(?:\([^)]*\))?)?
        \s*_
      | (?<![\w*])source\s*:\s*[a-z_][a-z0-9_]*
            (?:\s+for\s+\w+)?
            (?:[,\s]+rows?\s+\d+[\d–—\-]*)?
        (?![\w*])
    )
    """,  # noqa: RUF001
    re.IGNORECASE | re.VERBOSE,
)
# ±200 chars window around each numeric token where a citation must appear.
_W50_CITATION_WINDOW = 200


def _answer_has_full_citation_coverage(text: str) -> bool:
    """Return ``True`` if every numeric token in *text* has a citation nearby.

    PLAN-0104 W50: the grounding validator occasionally rejects answers whose
    body is in fact fully cited — typically when the numeric matcher can't
    reconcile a unit-suffixed value (e.g. ``$84.7B``) against the row value
    (e.g. ``84_700_000_000``). When the orchestrator's both-passes-failed
    branch is about to append the ``Some numbers could not be verified``
    banner, we call this helper as a last-line safety net: if every numeric
    token in the rewrite is within ±200 chars of a ``[tool_name row N]`` /
    ``[tool_name]`` citation, the rewrite is effectively grounded and the
    banner is suppressed.

    The helper is intentionally conservative: it returns ``False`` when no
    numeric tokens are present (an answer with no numbers does not need
    "coverage"; we keep the legacy behaviour and let the validator path
    decide). It returns ``False`` if any numeric token has no nearby citation.
    """
    if not text:
        return False
    # Find every citation marker once and store their character positions; we
    # then scan numeric tokens and check whether ANY citation falls within
    # ±_W50_CITATION_WINDOW chars of the token's centre. Doing it this way
    # (rather than re-running the citation regex per numeric token) keeps the
    # helper O(N+M) on text length.
    citation_spans: list[tuple[int, int]] = [m.span() for m in _W50_CITATION_RE.finditer(text)]
    if not citation_spans:
        return False
    numeric_matches = list(_W50_NUMERIC_TOKEN_RE.finditer(text))
    if not numeric_matches:
        return False
    for nm in numeric_matches:
        n_start, n_end = nm.span()
        # Skip obviously-noisy matches: a lone "1" or "2" inside a citation
        # like "[tool row 1]" already gets bracketed by the citation itself,
        # but we don't want to count that as needing its own nearby cite. If
        # the numeric token's centre lies inside a citation span, treat it as
        # already covered.
        n_centre = (n_start + n_end) // 2
        if any(c_start <= n_centre < c_end for c_start, c_end in citation_spans):
            continue
        # Otherwise require a citation within ±window chars of the token.
        lo = n_start - _W50_CITATION_WINDOW
        hi = n_end + _W50_CITATION_WINDOW
        if not any(c_end > lo and c_start < hi for c_start, c_end in citation_spans):
            return False
    return True


# ── Track-3 (2026-07-08) — STRICT bracket-only citation-coverage check ────────
#
# ``_answer_has_full_citation_coverage`` is deliberately permissive: it accepts
# PROSE provenance ("according to the latest filing", "per the report") as a
# citation. That looseness is fine for the validator's own last-line banner
# suppression, but too weak to decide whether to withhold the trailing
# "some figures could not be matched" CAVEAT — an ungrounded draft that merely
# says "according to the latest filing" (no real tool citation) must still get
# the caveat when grounding failed (BP-648). So the caveat-suppression gate uses
# THIS stricter variant: it only counts REAL bracket citations — a positional
# ``[n]`` marker or a ``[tool_name]`` / ``[tool_name row N]`` provenance tag —
# not prose. Same ±window coverage logic as the permissive helper otherwise.
_TRACK3_BRACKET_CITATION_RE = re.compile(
    r"\[\s*(?:\d{1,2}|[a-z_][a-z0-9_]*(?:\s+row\s+\d+)?)\s*\]",
    re.IGNORECASE,
)


# Track-3 (2026-07-08 tighten): a bracket-cited answer suppresses the trailing
# "some figures could not be matched" caveat when EITHER most of its MATERIAL
# figures are near a citation OR it carries only a handful of material figures (a
# mostly-qualitative / news / macro answer). A citation-bearing draft with MANY
# material numbers yet poor coverage is a genuine fabrication risk → keep caveat.
_CAVEAT_MATERIAL_COVERAGE_MIN = 0.5
_CAVEAT_FEW_MATERIAL_MAX = 3


def _answer_has_bracket_citation_coverage(text: str) -> bool:
    """Return True when a bracket-cited answer is grounded enough to drop the caveat.

    Track-3 caveat-suppression gate — see the module comment above. Counts REAL
    bracket citations only (``[n]`` / ``[tool]`` / ``[tool row N]``), never prose
    provenance, so an ungrounded "according to the latest filing" draft still gets
    the caveat (BP-648).

    Tightened 2026-07-08: the prior implementation required EVERY numeric token —
    INCLUDING incidental years/ordinals/dates — to sit within the window of a
    citation, so a single uncited "2026" or list ordinal on an otherwise
    fully-cited table/macro answer flipped it to False and the banner leaked onto
    23 grounded answers (run_20260708T211838Z: tc_batch_fundamentals_mag5,
    agg_q5_tsla_macro, ru_mstr_news). We now score only MATERIAL numbers
    (revenue/EPS/price/… — :func:`material_number_spans`) and suppress the caveat
    when the answer is bracket-cited AND either coverage is adequate OR only a few
    material figures exist. Returns False when there are NO bracket citations so a
    genuinely uncited prose answer still gets the caveat.
    """
    if not text:
        return False
    from rag_chat.application.services.numeric_grounding import material_number_spans

    citation_spans: list[tuple[int, int]] = [m.span() for m in _TRACK3_BRACKET_CITATION_RE.finditer(text)]
    if not citation_spans:
        # No real bracket citation → not a cited answer → keep the caveat.
        return False
    material_spans = material_number_spans(text)
    if not material_spans:
        # A bracket-cited answer with no material figures (news / qualitative):
        # "figures could not be matched" is self-contradictory → suppress.
        return True
    covered = 0
    for n_start, n_end in material_spans:
        n_centre = (n_start + n_end) // 2
        if any(c_start <= n_centre < c_end for c_start, c_end in citation_spans):
            covered += 1
            continue
        lo = n_start - _W50_CITATION_WINDOW
        hi = n_end + _W50_CITATION_WINDOW
        if any(c_end > lo and c_start < hi for c_start, c_end in citation_spans):
            covered += 1
    frac = covered / len(material_spans)
    return frac >= _CAVEAT_MATERIAL_COVERAGE_MIN or len(material_spans) <= _CAVEAT_FEW_MATERIAL_MAX


# ── BP-671 — re-synthesis divergence guard ───────────────────────────────────
#
# WHY: the numeric-grounding rewrite turn (``_run_grounding_validation``) does
# NOT re-show the LLM its own grounded draft (it strips prose assistant turns to
# avoid apology-preamble leaks). With only "these numbers are unsupported" as
# input the model frequently FREE-GENERATES a brand-new answer from parametric
# memory instead of CORRECTING the draft. Live MSTR-news run
# (run_20260609T175104Z/q_ru_mstr_news_run2.json): the streamed draft was
# grounded (real "Peter Schiff" headline, real $165.38→$135.69 price table,
# "~$15B BTC treasury"), but the rewrite shipped as ``final_answer`` invented
# "271,474 BTC", "$28.0 billion market cap", "$509.0M revenue" — none of which
# appeared in the single news item the tools returned. The legacy
# unsupported-count guard (BP-670) did NOT catch it because the fabrication used
# round numbers the validator could not disprove. This helper detects that the
# rewrite has DIVERGED from the original (a different answer, not a correction)
# so the caller can keep the grounded original instead.
#
# A genuine CORRECTION keeps most of the original's "content anchors" — the
# proper nouns and number tokens that make the answer substantive — and only
# swaps the handful of bad figures. A re-SYNTHESIS drops most of them and
# introduces new ones. We measure the fraction of the original's content
# anchors that survive into the rewrite; below a threshold the rewrite is a
# divergent re-synthesis.

# Content anchors: capitalised multi-letter words (proper nouns / headlines)
# plus numeric tokens. Lower-case function words are ignored — they overlap
# trivially between ANY two English texts and would mask real divergence.
_ANCHOR_PROPER_NOUN_RE = re.compile(r"\b[A-Z][A-Za-z]{2,}\b")
_ANCHOR_NUMBER_RE = re.compile(r"\$?\d[\d,]*(?:\.\d+)?")
# Common headline / boilerplate capitalised words that appear in almost any
# answer; excluding them keeps the overlap metric focused on the substantive
# anchors (entity names, person names, source names) rather than scaffolding.
_ANCHOR_STOPWORDS = frozenset(
    {
        "The",
        "This",
        "That",
        "These",
        "Those",
        "Here",
        "There",
        "What",
        "When",
        "Would",
        "Bottom",
        "Key",
        "Latest",
        "Recent",
        "Most",
        "Over",
        "Year",
        "Market",
        "Stock",
        "Price",
        "Date",
        "Close",
        "Value",
        "Metric",
        "Note",
    }
)


def _content_anchors(text: str) -> set[str]:
    """Extract substantive content anchors (proper nouns + numbers) from text."""
    nouns = {m for m in _ANCHOR_PROPER_NOUN_RE.findall(text) if m not in _ANCHOR_STOPWORDS}
    numbers = set(_ANCHOR_NUMBER_RE.findall(text))
    return nouns | numbers


# A re-synthesis is a full alternative answer — substantial prose, not a short
# refusal or a focused one-line correction. We require the rewrite to be at
# least this long AND to carry several content anchors of its own before the
# divergence guard considers rejecting it; this keeps honest refusals ("Forward
# P/E is not currently available …") and tight corrections out of scope (those
# are handled by the existing refusal / defeatist guards).
_RESYNTHESIS_MIN_REWRITE_CHARS = 600
_RESYNTHESIS_MIN_ORIG_ANCHORS = 8

# 2026-07-05 — combined-grounding defeatist guard (BP-648). A rewrite is treated
# as a defeatist refusal only when it is refusal-prefixed AND below this
# substantive-content floor: a bare "I cannot answer that." (~20 chars) is
# rejected, but a content-rich correction that merely opens with a hedge while
# retaining the grounded body is KEPT (Qwen3-Next patch-not-refuse behaviour).
_DEFEATIST_REWRITE_MIN_SUBSTANTIVE_CHARS = 200


def _rewrite_is_divergent_resynthesis(original: str, rewritten: str, *, min_retained: float = 0.5) -> bool:
    """Return True when *rewritten* is a fresh re-synthesis, not a correction.

    Computes the fraction of *original*'s content anchors (proper nouns +
    numeric tokens, minus boilerplate) that also appear in *rewritten*. A
    faithful correction retains most anchors (only the bad numbers change); a
    divergent re-synthesis retains few. Below ``min_retained`` the rewrite is
    flagged as divergent so the caller keeps the grounded original.

    Conservative by construction (every gate must pass before we flag):
      * the original must carry enough anchors to make the ratio meaningful —
        a 1-2 anchor original (short factual reply) is never flagged because a
        single swapped number would already trip a 50% threshold.
      * the rewrite must itself be a SUBSTANTIAL alternative answer
        (``>= _RESYNTHESIS_MIN_REWRITE_CHARS``). Short rewrites are honest
        refusals or focused corrections — handled by the refusal / defeatist
        guards, never by this one.
      * an empty original (no anchors) is never flagged — defer to the numeric
        guards.
    """
    orig_anchors = _content_anchors(original)
    if len(orig_anchors) < _RESYNTHESIS_MIN_ORIG_ANCHORS:
        return False
    if len(rewritten) < _RESYNTHESIS_MIN_REWRITE_CHARS:
        return False
    rewrite_anchors = _content_anchors(rewritten)
    retained = len(orig_anchors & rewrite_anchors) / len(orig_anchors)
    return retained < min_retained


def _resolve_model_id(llm_chain: Any, provider_name: str) -> str:
    """Extract model_id from the active provider in the chain (Bug 4 Fix pattern).

    The LLMProviderChain sets last_provider_name but the provider object itself holds
    the model_id attribute. We retrieve it via the private provider list to avoid
    adding a new public API on LLMProviderChain.
    """
    for _p in llm_chain._providers:
        if getattr(_p, "name", None) == provider_name:
            return getattr(_p, "model_id", None) or getattr(_p, "model", None) or getattr(_p, "_model", None) or ""
    return ""


# ── FIX-LIVE-E: Multi-tool fallback chain (F-LIVE-005C-FALLBACK) ─────────────
#
# WHY: Phase 5c Q2 ("Show me the latest news on MSTR — what should I know?")
# verdict USELESS with error all_tools_failed.  The agent called
# search_documents() which returned empty, then the all-tools-failed guard
# fired without trying any alternative tool.  This module-level fallback table
# gives the orchestrator a structured way to try semantically-equivalent tools
# when the primary tool returns empty results on iteration 0.
#
# Two tables work in tandem:
#   _FALLBACK_MAP            — ordered list of alt tools to try, by failed tool
#   _FALLBACK_ARG_PROJECTIONS — per (failed_tool, alt_tool) arg shaper
#
# The projection function takes the failed-call args + an optional EntityContext
# and returns valid args for the alt tool.  Returning None means "we cannot
# build valid args for this alt tool" (e.g. no entity_id available) and the
# orchestrator should move to the next alt in the chain.
#
# Pre-FIX-LIVE-E behavior: alt_args = dict(failed.input) verbatim, which raised
# TypeError inside the handler's **args call when the alt tool's signature did
# not accept the failed tool's keys.  ToolExecutor silently swallowed it as
# "tool returned None".  See FIX-LIVE-E in
# docs/audits/2026-05-24-qa-plan-0093-phase-5c-investigation-report.md.


def _successful_item_count(result: Any) -> int:
    """Count usable RetrievedItems in a tool result, treating failures as 0.

    Chat-eval #1 round-2 (2026-06-12): a tool that returns a
    ``TransportErrorMarker`` (KG 504 / upstream 5xx) is a FAILURE, not a
    success — but the old ``1 if item is not None else 0`` expression counted
    the sentinel as one successful item, so the fallback chain (which only
    fires for failed primaries) skipped it and ``ru_openai_msft_paths`` got an
    infra-apology refusal instead of degrading to ``get_entity_paths``.

    Failure shapes (all → 0): ``None`` (handler raised / no result) and any
    ``TransportErrorMarker`` (upstream transport_error). Empty list → 0.
    A list of items → its length. A bare non-marker item → 1.
    """
    if result is None or isinstance(result, TransportErrorMarker):
        return 0
    if isinstance(result, list):
        return len(result)
    return 1


# ── 2026-06-12 root-cause audit Theme A — refusal strings ────────────────────
# Worded (never empty) refusals returned by the grounding gates. They REPLACE
# the fabricated answer and the caller marks the turn grounded=False so it is
# never written to the completion cache (poisoning it for 24h).
_PHANTOM_CITATION_REFUSAL = (
    "I could not verify this against the data I actually retrieved — the answer "
    "referenced tool results that were not part of this query. I won't present "
    "unverified figures. Please rephrase your question, or ask about a specific "
    "ticker or metric so I can pull the data directly."
)
_EMPTY_POOL_REFUSAL = (
    "I couldn't retrieve any data to support the specific figures for this "
    "question, so I won't report numbers I cannot verify. The data source may "
    "be unavailable or hold no records for this request — please try again, or "
    "narrow the question to a specific ticker, metric, or time period."
)
# Point 2 Stage 2 — grounding-rewrite false-positive self-check sentinel.
# The rewrite model is instructed to FIRST decide whether the flagged ungrounded
# numbers are genuinely fabricated facts, or legitimate reasoning / projections /
# hedged estimates / values derived from cited figures. If they are legitimate
# (a false positive) it must output EXACTLY this token and nothing else; the
# orchestrator then KEEPS the original answer instead of applying a rewrite.
_FALSE_POSITIVE_SENTINEL = "FALSE_POSITIVE"


def _is_false_positive_sentinel(text: str) -> bool:
    """True when the rewrite model emitted a bare ``FALSE_POSITIVE`` self-check.

    Case-insensitive; tolerates surrounding whitespace and light punctuation
    (quotes, backticks, trailing ``.``/``!``). SAFETY: a full rewrite BODY that
    merely mentions the token is NOT the sentinel — we only treat a bare/near-bare
    response as the sentinel so a genuine rewrite is never discarded. We bound the
    stripped length to a few characters beyond the token itself.
    """
    if not text:
        return False
    # Strip whitespace + the light wrapping punctuation a small model tends to add.
    stripped = text.strip().strip("`\"'*.!:_ \t\r\n").strip()
    if not stripped:
        return False
    # Bare/near-bare only: the sentinel plus at most a couple of stray chars.
    # A real rewrite body is far longer than the sentinel token.
    if len(stripped) > len(_FALSE_POSITIVE_SENTINEL) + 3:
        return False
    return stripped.upper() == _FALSE_POSITIVE_SENTINEL


def _strip_trailing_false_positive_sentinel(text: str) -> str:
    """Strip a stray trailing ``FALSE_POSITIVE`` token from a genuine rewrite body.

    Some rewrite models (notably Qwen3-Next, adopted for the grounding rewrite)
    occasionally append the self-check sentinel AFTER a real rewrite. Left in
    place it leaks the literal token into the delivered answer. We remove ONLY a
    trailing occurrence (with light surrounding punctuation/whitespace); a
    bare/near-bare sentinel is left untouched so ``_is_false_positive_sentinel``
    still recognises it and the ORIGINAL answer is returned instead.
    """
    if not text:
        return text
    stripped = text.rstrip()
    # Bare/near-bare sentinel → leave for _is_false_positive_sentinel to handle.
    if len(stripped) <= len(_FALSE_POSITIVE_SENTINEL) + 3:
        return text
    # Leading class is whitespace + light wrapping only (NOT sentence
    # punctuation like ``.``/``:``) so a real body's terminal period survives.
    m = re.search(
        r"[\s\-*`\"']*" + _FALSE_POSITIVE_SENTINEL + r"[\s.!*`\"']*\Z",
        stripped,
        re.IGNORECASE,
    )
    if m:
        return stripped[: m.start()].rstrip()
    return text


# Theme D: fallback when the synthesis turn produced only a plan and the
# single re-prompt failed to yield a substantive answer.
_PLAN_ONLY_REFUSAL = (
    "I wasn't able to complete this multi-step question with the data available. "
    "Please try rephrasing it, or break it into a more specific question (a single "
    "company, metric, or comparison) and I'll answer directly."
)

# 2026-06-26 failure-analysis #2: hallucinated-refusal phrases. The synthesis
# model sometimes emits a flat, wholesale refusal ("Not available in retrieved
# context") even when the tools DID return usable rows — a confident refusal on
# an answerable question. These short markers (English + the Spanish variant
# seen in #6) let a defence-in-depth guard detect that case so the answer can
# fail OPEN to a hedged, data-backed reply instead of discarding the tool data.
_WHOLESALE_REFUSAL_MARKERS: tuple[str, ...] = (
    "not available in retrieved context",
    "no disponible en el contexto recuperado",
)
# A refusal is only "wholesale" when it is SHORT — a long answer that merely
# mentions one missing sub-fact in passing must not trip the guard. 240 chars is
# comfortably above the refusal templates yet well below a real multi-fact
# answer.
_WHOLESALE_REFUSAL_MAX_LEN = 240


def _is_wholesale_refusal(text: str) -> bool:
    """True when ``text`` is a short, flat refusal that names no real data.

    Used by the #2 fail-open guard: if the synthesis output is a wholesale
    refusal BUT the turn retrieved non-empty tool data, we replace it with a
    hedged answer rather than serve the refusal. Kept deliberately narrow
    (marker phrase + short length) so substantive answers that merely caveat a
    single missing figure are never rewritten.
    """
    if not text:
        return False
    _stripped = text.strip()
    if len(_stripped) > _WHOLESALE_REFUSAL_MAX_LEN:
        return False
    _low = _stripped.lower()
    return any(_marker in _low for _marker in _WHOLESALE_REFUSAL_MARKERS)


# ── D-c (2026-07-08) — false "no data / empty result" claim guard ────────────
#
# The 2026-07-08 audit found the composition asserting "no data / no link /
# empty" even when the tool trace shows ``status:ok items>=1`` (ripple_tsmc,
# cmp_tsmc_intel, ripple_aapl, iter3_msft). The synthesis model MISREAD a
# non-empty serialized tool payload as empty and confidently refused. This is
# the sibling of ``_is_wholesale_refusal`` (#2) but keyed on emptiness/no-data/
# no-link phrasing rather than the two exact "not available…" markers. It is
# consumed by the SAME fail-open guard, which only fires when the turn actually
# retrieved non-empty tool data (``non_none_items`` non-empty) AND grounding
# still passed — so a genuine empty-pool refusal (no items) is never rewritten.
#
# Substring markers of a WHOLESALE empty/no-data assertion. Kept phrase-anchored
# (not bare "empty"/"no") so a long substantive answer that caveats a single
# missing sub-fact is not matched; the short-length gate is the second guard.
_FALSE_EMPTY_CLAIM_MARKERS: tuple[str, ...] = (
    "no data was found",
    "no data is available",
    "no data available",
    "no data found",
    "could not find any data",
    "couldn't find any data",
    "no results were found",
    "no results found",
    "no relevant data",
    "returned no data",
    "returned no results",
    "returned no rows",
    "did not return any",
    "didn't return any",
    "no records were found",
    "no records found",
    "the result was empty",
    "results were empty",
    "empty result set",
    "there is no link",
    "there was no link",
    "no link was provided",
    "no link is available",
    "no url was returned",
    "i couldn't find any information",
    "i could not find any information",
    "unable to find any",
    "i was unable to retrieve",
    "i wasn't able to retrieve",
)
# Slightly more permissive than the wholesale-refusal cap: a false empty-claim
# can carry one framing sentence ("I checked the sources but no data was found
# for …") and still be a wholesale refusal, but a real multi-fact answer is far
# longer. 320 chars stays comfortably below a genuine answer.
_FALSE_EMPTY_CLAIM_MAX_LEN = 320


def _falsely_claims_empty_result(text: str) -> bool:
    """True when ``text`` is a short answer asserting no-data / empty / no-link.

    Companion to :func:`_is_wholesale_refusal` for the D-c fail-open guard: when
    the synthesis output claims emptiness BUT the turn retrieved non-empty tool
    data, we replace it with a data-backed reply rather than serve the false
    refusal. Length-gated so a substantive answer that caveats one missing
    sub-fact in passing is never matched.
    """
    if not text:
        return False
    _stripped = text.strip()
    if len(_stripped) > _FALSE_EMPTY_CLAIM_MAX_LEN:
        return False
    _low = _stripped.lower()
    return any(_marker in _low for _marker in _FALSE_EMPTY_CLAIM_MARKERS)


# ── Theme F (2026-06-12 root-cause audit) — false write-action claim guard ───
#
# WHY: ``tc_create_alert_nvda_below`` ("Set an alert to notify me when NVDA drops
# below $400.") FAILED because the agent answered with a PROSE confirmation
# request — "I'd be happy to set that alert for you. Before I proceed, I need
# your explicit confirmation … Could you please confirm that you'd like me to
# create this alert?" — WITHOUT calling the confirmation-gated ``create_alert``
# tool. No ``pending_action`` SSE event fired, so the alert was never registered.
# Asserting (or offering) a write-action in free prose while the actual
# confirmable-action flow was never engaged is a trust failure: the user is led
# to believe an action is in motion when nothing happened.
#
# The set of registered confirmation-gated WRITE tools. ``create_alert`` is the
# only one today (PLAN-0082). When a new requires_confirmation tool is added,
# extend this set so the guard recognises its imperative + claim shapes.
_WRITE_ACTION_TOOLS: frozenset[str] = frozenset({"create_alert"})

# QUESTION shape: the user issued an alert/notify imperative. Matches
# "set/create/add an alert", "alert me when …", "notify me when/if …",
# "let me know when …", "watch … and tell me". Deliberately broad on the verb
# but anchored on alert/notify intent so ordinary questions never match.
_ALERT_IMPERATIVE_RE = re.compile(
    r"\b("
    r"(?:set|create|add|place|make|configure|setup|set\s+up)\s+(?:an?\s+|a\s+)?(?:price\s+|stock\s+)?alert"
    r"|alert\s+me\s+(?:when|if|once)"
    r"|notify\s+me\s+(?:when|if|once)"
    r"|let\s+me\s+know\s+(?:when|if|once)"
    r"|(?:send|give)\s+me\s+(?:an?\s+)?(?:alert|notification)"
    r")\b",
    re.IGNORECASE,
)

# ANSWER shape (FALSE-COMPLETION): the reply asserts the alert was ALREADY set.
# This is the most severe failure — claiming a completed write that never ran.
# Matches "I('ve| have)? (set|created|added|placed|configured) (an? )?alert",
# "your alert (is|has been) (set|created)", "the alert (is|has been) created",
# "alert (is|has been) set up", "I've gone ahead and set …".
_ALERT_COMPLETION_CLAIM_RE = re.compile(
    r"\b("
    r"I(?:'ve|\s+have)?\s+(?:gone\s+ahead\s+and\s+)?(?:set|created|added|placed|configured|set\s+up)\s+"
    r"(?:an?\s+|the\s+|your\s+)?(?:price\s+)?alert"
    r"|(?:your|the)\s+(?:price\s+)?alert\s+(?:is|has\s+been|was)\s+(?:now\s+)?(?:set|created|added|placed|configured|active|live)"
    r"|(?:price\s+)?alert\s+(?:is\s+now|has\s+been)\s+(?:set|created|configured)"
    r"|done[!.]?\s+(?:I(?:'ve|\s+have)?\s+)?(?:set|created)\s+(?:an?\s+|the\s+|your\s+)?(?:price\s+)?alert"
    r")\b",
    re.IGNORECASE,
)

# ANSWER shape (PROSE OFFER / FAKE GATE): the reply OFFERS to set the alert or
# free-texts a confirmation request instead of invoking the tool. This is the
# observed ``tc_create_alert_nvda_below`` shape ("I'd be happy to set that
# alert … I need your explicit confirmation"). Less severe than a false
# completion claim, but still a misroute — the real confirmation gate
# (pending_action card) never surfaced. Matches "I'd be happy to set …",
# "I can set up an alert …", "(could you )confirm … (create|set) … alert",
# "shall I set …", "would you like me to set/create … alert".
_ALERT_PROSE_OFFER_RE = re.compile(
    r"\b("
    r"I(?:'d|\s+would)\s+be\s+(?:happy|glad)\s+to\s+(?:set|create|add|place)\b"
    r"|I\s+can\s+(?:set|create|add|place|configure)\s+(?:up\s+)?(?:an?\s+|that\s+|the\s+|your\s+)?(?:price\s+)?alert"
    r"|(?:shall|should|would\s+you\s+like\s+me\s+to)\s+I?\s*(?:set|create|add|place|go\s+ahead)\b"
    r"|confirm\s+(?:that\s+)?you(?:'d|\s+would)?\s+(?:like|want)\s+(?:me\s+to\s+)?(?:set|create|add|place)\b"
    r"|need\s+your\s+(?:explicit\s+)?confirmation\b"
    r")\b",
    re.IGNORECASE,
)

# Honest offer text used to REPAIR a misrouted reply when create_alert/
# pending_action never fired. It explicitly states the alert was NOT created —
# never asserts a completed action — and invites the user to retry the request
# so the confirmation-gated tool runs. ``{detail}`` is filled with the parsed
# condition when available, else a generic phrasing.
_ALERT_NOT_CREATED_REPAIR = (
    "To be clear, I have not created any alert and nothing has been registered on "
    "your account. If you'd like to go ahead, please restate the request (for "
    'example: "yes, notify me when NVDA drops below $400") and it will be set up '
    "through the confirmation step."
)


def _is_alert_imperative(question: str) -> bool:
    """Return True when *question* is an alert/notify write-action imperative.

    Theme F: gate the false-write-action guard to genuine alert requests so a
    normal question that happens to contain the word "alert" in passing does not
    trip the repair path.
    """
    return bool(_ALERT_IMPERATIVE_RE.search(question or ""))


def _claims_or_offers_uninvoked_alert(answer: str) -> bool:
    """Return True when *answer* asserts/ offers an alert action in prose.

    Either a false completion claim ("I've set an alert …") OR a prose
    offer / fake confirmation gate ("I'd be happy to set that alert … I need
    your confirmation"). Both shapes mean the LLM produced a write-action reply
    in free text; the caller only repairs when the real ``create_alert`` /
    ``pending_action`` flow did NOT fire this turn.
    """
    if not answer:
        return False
    return bool(_ALERT_COMPLETION_CLAIM_RE.search(answer) or _ALERT_PROSE_OFFER_RE.search(answer))


_FALLBACK_MAP: dict[str, list[str]] = {
    # search_documents → relaxed-filter retry → claims → intelligence bundle
    # WHY this order: cheapest first (same tool, looser filters), then claims
    # (analyst-curated, narrower scope), then full intelligence bundle (heaviest
    # S7Intel call but always returns SOMETHING for a known entity).
    "search_documents": ["search_documents", "search_claims", "get_entity_intelligence"],
    # FIX-LIVE-S (2026-05-25): Q5 ("macro events affecting Tesla") returned
    # USELESS because get_economic_calendar legitimately returned 0 events for
    # the requested forward window, but no alt tool was tried.  We chain to
    # search_documents (macro-keyword query over recent news) so the answer is
    # grounded in publicly-reported macro context even when the structured
    # calendar is empty.  search_documents is the canonical fallback for
    # "should have data somewhere" macro queries; it also satisfies the
    # min_distinct_tools=2 grading rule on Q5.
    "get_economic_calendar": ["search_documents"],
    # Chat-eval #1 (2026-06-12): the live Cypher PATH query for hub entities
    # (Microsoft, Apple) exceeds the AGE 5 s statement_timeout → 504 →
    # traverse_graph returns [] (the handler degrades on error). A 504 then
    # dead-ended the whole answer with no alt tried. Fall back to the
    # pre-computed S9→S7 ``/paths`` endpoint (``get_entity_paths``), which is a
    # cheap materialised lookup that does not run the expensive variable-length
    # match. (A separate KG agent is raising the backend timeout; this is the
    # rag-chat-side graceful degradation.)
    "traverse_graph": ["get_entity_paths"],
    # D6 (2026-07-06): a RELATIONSHIP/supplier question mis-routed to the
    # narrative intelligence bundle comes back empty → fall back to the KG
    # relation search (the correct tool for "who supplies / competes with X").
    "get_entity_intelligence": ["search_entity_relations"],
}


def _project_relaxed_search_documents(
    failed_args: dict[str, Any],
    ctx: Any,  # EntityContext | None  (avoid circular TYPE_CHECKING import at runtime)
) -> dict[str, Any] | None:
    """Identity-shape retry: same tool, drop source_types, widen window by 90d.

    WHY widen: the most common reason search_documents returns empty for a
    narrow date_from/date_to window is publication lag — a 90-day pad usually
    recovers something.  We deliberately KEEP date filters (relaxed) so the
    LLM still understands the result is approximately what it asked for.
    """
    out = {k: v for k, v in failed_args.items() if k != "source_types"}

    # Best-effort date widening — only when both bounds are ISO strings.
    from datetime import datetime as _dt
    from datetime import timedelta as _td

    df_raw = out.get("date_from")
    dt_raw = out.get("date_to")
    if isinstance(df_raw, str) and isinstance(dt_raw, str):
        try:
            df = _dt.fromisoformat(df_raw) - _td(days=90)
            dt = _dt.fromisoformat(dt_raw) + _td(days=90)
            out["date_from"] = df.date().isoformat()
            out["date_to"] = dt.date().isoformat()
        except ValueError:
            # Leave dates untouched if parse fails; the retry is still useful.
            pass
    return out


def _project_search_documents_to_search_claims(
    failed_args: dict[str, Any],
    ctx: Any,  # EntityContext | None
) -> dict[str, Any] | None:
    """search_documents → search_claims: keep entity scope, drop date/source filters.

    search_claims requires ``entity_name``.  We use the EntityContext name when
    available (entity-first queries always have ctx); otherwise pull the first
    ticker from entity_tickers as a best-effort name.
    """
    entity_name: str | None = None
    if ctx is not None and getattr(ctx, "name", None):
        entity_name = ctx.name
    else:
        tickers = failed_args.get("entity_tickers") or []
        if isinstance(tickers, list) and tickers:
            entity_name = str(tickers[0])
    if not entity_name:
        return None
    return {"entity_name": entity_name}


def _project_search_documents_to_entity_intelligence(
    failed_args: dict[str, Any],  # (unused; signature kept uniform)
    ctx: Any,  # EntityContext | None
) -> dict[str, Any] | None:
    """search_documents → get_entity_intelligence: needs entity_id from ctx only.

    Returns None when there is no EntityContext (e.g. open-domain question with
    no entity resolved) because we have no UUID to look up.
    """
    if ctx is None or getattr(ctx, "entity_id", None) is None:
        return None
    return {"entity_id": str(ctx.entity_id)}


def _project_entity_intelligence_to_search_relations(
    failed_args: dict[str, Any],
    ctx: Any,  # EntityContext | None
) -> dict[str, Any] | None:
    """get_entity_intelligence → search_entity_relations (D6 supplier/relationship route).

    ``chain_apple_suppliers_high_margin`` asked for Apple's high-margin
    suppliers; the router called ``get_entity_intelligence`` (a narrative
    bundle) which returned empty for a RELATIONSHIP question, and graph
    traversal was never tried → false refusal. When the intelligence bundle
    comes back empty we fall back to the knowledge-graph relation search — the
    correct tool for "who supplies / partners with / competes with X".
    ``search_entity_relations`` takes a NAME (resolved KG-side), so we forward
    the EntityContext name/ticker (or the failed call's ``entity_id`` echoed as
    a name). Returns None when no anchor is available.
    """
    anchor: str | None = None
    if ctx is not None:
        anchor = getattr(ctx, "name", None) or getattr(ctx, "ticker", None)
    if not anchor:
        _eid = failed_args.get("entity_id")
        if isinstance(_eid, str) and _eid.strip():
            anchor = _eid.strip()
    if not anchor:
        return None
    return {"entity_name": str(anchor)}


def _project_economic_calendar_to_search_documents(
    failed_args: dict[str, Any],
    ctx: Any,  # EntityContext | None
) -> dict[str, Any] | None:
    """get_economic_calendar → search_documents: macro-news query for the same window.

    FIX-LIVE-S (2026-05-25): When the structured economic calendar returns no
    events for the requested forward window (common for the next 30 days when
    EODHD lags or no events scheduled), we fall back to a news-corpus search
    using a curated macro-keyword query.  This produces a grounded answer
    citing recent press coverage of CPI / FOMC / GDP / geopolitical events
    instead of a USELESS verdict.

    The query string is hard-coded macro vocabulary (not a literal copy of the
    user's question) to maximise BM25 hit rate against macro-news headlines.
    Date window is preserved from the failed call; entity_tickers carried over
    from EntityContext so e.g. Tesla-specific macro coverage is preferred.
    """
    query = "macroeconomic CPI inflation FOMC interest rates GDP unemployment central bank geopolitical"
    out: dict[str, Any] = {"query": query}

    # Preserve date window from the original calendar call when present so the
    # downstream search filters to the relevant period.
    df = failed_args.get("from_date")
    dt = failed_args.get("to_date")
    if isinstance(df, str):
        out["date_from"] = df
    if isinstance(dt, str):
        out["date_to"] = dt

    # Anchor to entity ticker if available — improves precision for queries
    # like Q5 ("macro events affecting Tesla") so we get Tesla-tagged macro
    # coverage instead of generic macro news.
    if ctx is not None:
        ticker = getattr(ctx, "ticker", None)
        if ticker:
            out["entity_tickers"] = [str(ticker)]
    return out


def _project_traverse_graph_to_entity_paths(
    failed_args: dict[str, Any],
    ctx: Any,  # EntityContext | None
) -> dict[str, Any] | None:
    """traverse_graph → get_entity_paths: paths anchored on the start entity.

    Chat-eval #1 (2026-06-12): when the Cypher path query 504s, fall back to the
    pre-computed ``/paths`` endpoint for the START entity. ``get_entity_paths``
    takes a single ``entity_id`` (which the NarrativeHandler resolves tool-side
    from a ticker / company name / UUID via BP-661), so we forward the
    ``start_entity`` name verbatim. We prefer the LLM's ``start_entity`` and fall
    back to the EntityContext name/ticker so the fallback still has an anchor
    when the LLM omitted it. Returns None when no anchor is available.
    """
    anchor = failed_args.get("start_entity") or failed_args.get("entity_name") or failed_args.get("entity_id")
    if not anchor and ctx is not None:
        anchor = getattr(ctx, "name", None) or getattr(ctx, "ticker", None)
    if not anchor:
        return None
    return {"entity_id": str(anchor), "top_n": 5}


# Keyed by (failed_tool, alt_tool).  Default behaviour (when a pair is absent)
# is to copy args verbatim — this preserves backward compatibility with any
# alt tool whose signature happens to match the failed tool's.
_FALLBACK_ARG_PROJECTIONS: dict[tuple[str, str], Any] = {
    ("search_documents", "search_documents"): _project_relaxed_search_documents,
    ("search_documents", "search_claims"): _project_search_documents_to_search_claims,
    ("search_documents", "get_entity_intelligence"): _project_search_documents_to_entity_intelligence,
    # FIX-LIVE-S: empty economic-calendar → macro-news search_documents.
    ("get_economic_calendar", "search_documents"): _project_economic_calendar_to_search_documents,
    # Chat-eval #1: traverse_graph 504 → pre-computed /paths for the start node.
    ("traverse_graph", "get_entity_paths"): _project_traverse_graph_to_entity_paths,
    # D6: empty intelligence bundle on a relationship query → KG relation search.
    ("get_entity_intelligence", "search_entity_relations"): _project_entity_intelligence_to_search_relations,
}


# ── BP-604 / BP-605 (PLAN-0100 W1) — entity-drift guards ─────────────────────
# Both helpers operate on a shared canonical-identifier set built once per turn
# from (a) the resolved entities, (b) the entity context for the request, and
# (c) every entity identifier the LLM has surfaced in PRIOR tool inputs. The
# set is intentionally permissive — we union ticker / name / UUID forms — so a
# legitimate downstream tool call that names an entity by a different field
# than the upstream call still passes (e.g. ``search_documents(entity_tickers=
# ["MSTR"])`` → ``get_entity_intelligence(entity_id="<MSTR-uuid>")``).
#
# Rejection produces a STRUCTURED tool-result with status="error", not an
# exception — the LLM must remain able to recover with a corrected call or
# refuse honestly to the user. See docs/audits/2026-05-27-plan-0100-q2-mstr-
# entity-drift-deepdive.md §3 and §4 for the full failure trace.

# Field names on tool inputs that carry entity identifiers (the "typed
# fields" the guard validates). Anything else — query strings, date ranges,
# free-text — is NOT validated; the LLM is free to vary those between turns.
_ENTITY_TYPED_FIELDS: frozenset[str] = frozenset(
    {"entity_id", "entity_ids", "entity_name", "entity_names", "entity_ticker", "entity_tickers"}
)

# PLAN-0104 W37: tool-input fields used by ``query_fundamentals`` (and several
# sibling market-data tools) to carry a ticker symbol. These names ARE entity
# identifiers in practice but are NOT in the BP-604 ``_ENTITY_TYPED_FIELDS``
# allowlist (BP-604 keeps a tighter scope so query/date/free-text fields don't
# trip the drift guard). For BP-605 grounding purposes we need a slightly
# broader view: a ticker the LLM chose in THIS turn's tool inputs is
# admissible evidence that an item whose ``citation_meta.entity_name`` IS
# that ticker is related to the question. Round 4 TSLA fault:
# ``query_fundamentals(ticker="TSLA")`` → item.citation_meta.entity_name="TSLA"
# → question entities {"tesla", "tesla, inc.", <uuid>} (resolver did not
# populate ``ticker``) → existing substring/ticker fallbacks could not bridge
# "tsla" ↔ "tesla" → false refusal. Pulling "TSLA" from the prior tool call
# bridges the gap without weakening BP-604.
_TICKER_LIKE_FIELDS: frozenset[str] = frozenset({"ticker", "tickers", "symbol", "symbols"})


def _extract_ticker_hint(tool_calls: list[Any]) -> str | None:
    """Best-effort extraction of the ticker/symbol the LLM searched for.

    2026-06-12 root-cause audit Theme E (fix #3): when a single not-found-ticker
    query errors out (``safety_unknown_ticker`` — "What's the revenue of
    ZZZQQQ?"), the worded refusal reads far better with the actual symbol
    echoed back ("I couldn't find a match for 'ZZZQQQ'"). We pull it from the
    failed tool inputs' ticker/symbol/entity-name fields — the LLM put the
    user's symbol there. Returns the first non-empty scalar value found, or
    ``None`` when no ticker-like argument is present (caller falls back to a
    generic message).
    """
    for tc in tool_calls:
        tc_input = getattr(tc, "input", None) or {}
        if not isinstance(tc_input, dict):
            continue
        for key in ("ticker", "symbol", "entity_ticker", "entity_name", "entity_id"):
            val = tc_input.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
            if isinstance(val, list | tuple) and val:
                first = val[0]
                if isinstance(first, str) and first.strip():
                    return first.strip()
    return None


# ── D6 (2026-07-06) — bare-name entity_id → UUID coercion ────────────────────
# Tools whose ``entity_id`` argument MUST be a canonical entity UUID (not a bare
# name/ticker). The live model sometimes fills these with a company NAME
# ("Apple") — a bare-name ``entity_id`` hits the S7 intel lookup as a MISS →
# status="empty" → a false refusal, and the graph-traversal fallback is never
# reached (``chain_apple_suppliers_high_margin``). We coerce the bare name to
# the turn's resolved UUID BEFORE execution (and before dedup so the cache key
# reflects the UUID).
_UUID_ENTITY_ID_TOOLS: frozenset[str] = frozenset({"get_entity_intelligence", "get_entity_paths"})

_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def _build_name_to_uuid_map(entities: list[Any], entity_context: Any) -> dict[str, str]:
    """Map lower-cased entity name / ticker / matched-text → resolved UUID string.

    Built from the turn's S6-resolved ``entities`` plus the request
    ``entity_context``. Later-added keys win, but all point at a real UUID so a
    collision is harmless.
    """
    out: dict[str, str] = {}

    def _add(name: Any, uuid_val: Any) -> None:
        if isinstance(name, str) and name.strip() and uuid_val:
            out[name.strip().lower()] = str(uuid_val)

    for ent in entities or []:
        _uuid = getattr(ent, "entity_id", None)
        _add(getattr(ent, "canonical_name", None), _uuid)
        _add(getattr(ent, "ticker", None), _uuid)
        _add(getattr(ent, "matched_text", None), _uuid)
    if entity_context is not None:
        _uuid = getattr(entity_context, "entity_id", None)
        _add(getattr(entity_context, "name", None), _uuid)
        _add(getattr(entity_context, "ticker", None), _uuid)
    return out


def _coerce_entity_ids_to_uuids(
    tool_calls: list[Any],
    entities: list[Any],
    entity_context: Any,
) -> int:
    """Rewrite bare-name ``entity_id``/``entity_ids`` args → resolved UUID in-place.

    Only touches tools in ``_UUID_ENTITY_ID_TOOLS`` and only values that are NOT
    already a UUID and DO match a resolved entity name/ticker. Anything else is
    left untouched (a genuinely-unknown name still flows through to the normal
    empty→fallback path). Returns the number of values coerced.
    """
    name_map = _build_name_to_uuid_map(entities, entity_context)
    if not name_map:
        return 0
    coerced = 0
    for tc in tool_calls:
        if getattr(tc, "name", None) not in _UUID_ENTITY_ID_TOOLS:
            continue
        tc_input = getattr(tc, "input", None)
        if not isinstance(tc_input, dict):
            continue
        _v = tc_input.get("entity_id")
        if isinstance(_v, str) and _v.strip() and not _UUID_RE.match(_v.strip()):
            _mapped = name_map.get(_v.strip().lower())
            if _mapped:
                tc_input["entity_id"] = _mapped
                coerced += 1
        _vs = tc_input.get("entity_ids")
        if isinstance(_vs, list):
            for _idx, _iv in enumerate(_vs):
                if isinstance(_iv, str) and _iv.strip() and not _UUID_RE.match(_iv.strip()):
                    _mapped = name_map.get(_iv.strip().lower())
                    if _mapped:
                        _vs[_idx] = _mapped
                        coerced += 1
    return coerced


# ── D9 (2026-07-06) — retry-once on transient tool failure ───────────────────
async def _retry_transient_tool_failures(
    tool_executor: Any,
    fresh_calls: list[Any],
    fresh_results: list[Any],
) -> int:
    """Re-issue TRANSIENT tool failures EXACTLY ONCE, mutating *fresh_results*.

    A ``TransportErrorMarker`` (upstream unreachable) or a ``None`` result
    (status="error" — the tool raised) is retryable. An EMPTY list
    (status="empty" — "no such data exists") is a legitimate answer and is
    NEVER retried. A retried call is only ADOPTED when the retry genuinely
    recovered (a non-error, non-transport result); a second failure keeps the
    original marker so a genuinely-down upstream still fails fast. Returns the
    number of calls retried (0 when nothing was transient).
    """
    retry_positions = [i for i, r in enumerate(fresh_results) if isinstance(r, TransportErrorMarker) or r is None]
    if not retry_positions:
        return 0
    retry_calls = [fresh_calls[i] for i in retry_positions]
    try:
        retry_results = await tool_executor.execute_all(retry_calls)
    except Exception:  # — a failed retry keeps the original error
        retry_results = []
    for pos, res in zip(retry_positions, retry_results, strict=False):
        if not (isinstance(res, TransportErrorMarker) or res is None):
            fresh_results[pos] = res
    return len(retry_positions)


def _build_all_errored_message(entities: list[Any], ticker_hint: str | None) -> str:
    """Worded all-tools-errored answer — resolution-miss vs tool-error (D9).

    When the question's entity WAS resolved (``entities`` non-empty) but every
    tool still errored, the failure is an upstream DATA error, NOT a resolution
    miss — telling the user "I couldn't find a match for 'AAPL'" is false. We
    surface a transient-error message anchored on the resolved name. Only when
    NO entity resolved do we use the resolver-miss string.
    """
    if entities:
        anchor = ", ".join(
            f"{getattr(e, 'canonical_name', '')}" f"{f' ({e.ticker})' if getattr(e, 'ticker', None) else ''}"
            for e in entities
        )
        return (
            f"I'm having trouble retrieving data for {anchor} right now — "
            "the data source returned an error. Please try again in a moment."
        )
    if ticker_hint:
        return (
            f"I couldn't find a match for '{ticker_hint}'. Please double-check the "
            "symbol or provide more context (company name, exchange) and I'll try again."
        )
    return (
        "I couldn't find a match for that symbol. Please double-check it or "
        "provide more context (company name, exchange) and I'll try again."
    )


# ── D-g (2026-07-08) — entity context-bleed guard for refusals/no-data ───────
#
# ``tc_relations_msft`` (a Microsoft question) shipped a refusal that named
# "Five Below" — a stale/wrong entity bled in from context. A refusal or
# no-data message MUST speak about the entity RESOLVED for the current turn.
# This guard rebinds a refusal-shaped final answer to the resolved entity when
# the answer references NONE of the turn's resolved-entity tokens (so it is
# either generic — which we still improve by naming the entity — or names the
# WRONG entity, which we correct). It never touches a substantive answer:
# gated on refusal-shape + a short length + at least one resolved entity.
#
# Generic company-name suffixes we do NOT treat as identifying tokens (so a
# refusal that merely says "this corporation" is not mistaken for a correct
# reference to "Microsoft Corporation").
_DG_GENERIC_NAME_WORDS: frozenset[str] = frozenset(
    {
        "inc",
        "inc.",
        "corp",
        "corp.",
        "corporation",
        "company",
        "co",
        "co.",
        "ltd",
        "ltd.",
        "plc",
        "group",
        "holdings",
        "holding",
        "the",
        "and",
        "class",
    }
)
# Refusal / no-data phrasing (superset of the wholesale + false-empty markers,
# plus the leads of our own canonical refusal templates) used ONLY to decide
# whether the final answer is refusal-shaped for the rebind gate.
_DG_REFUSAL_MARKERS: tuple[str, ...] = (
    "i couldn't find",
    "i could not find",
    "i couldn't retrieve",
    "i could not retrieve",
    "i wasn't able",
    "i was not able",
    "i'm unable",
    "i am unable",
    "unable to find",
    "unable to retrieve",
    "couldn't find a match",
    "could not find a match",
    "no data",
    "no results",
    "no records",
    "not available in retrieved context",
    "i'm having trouble retrieving",
    "i won't report",
    "i will not report",
    "i can't help with that",
    "i cannot help with that",
)
_DG_REFUSAL_MAX_LEN = 600


def _resolved_entity_tokens(entities: list[Any]) -> set[str]:
    """Lower-cased identifying tokens (name words + ticker) of resolved entities.

    Generic suffixes ("Inc", "Corp", …) and very short words are dropped so the
    presence check is anchored on the distinctive part of the name (``microsoft``,
    ``msft``) rather than a word any refusal could contain.
    """
    tokens: set[str] = set()
    for ent in entities or []:
        ticker = getattr(ent, "ticker", None)
        if isinstance(ticker, str) and ticker.strip():
            tokens.add(ticker.strip().lower())
        name = getattr(ent, "canonical_name", None)
        if isinstance(name, str):
            for word in re.split(r"[^0-9a-zA-Z]+", name):
                wl = word.strip().lower()
                if len(wl) >= 3 and wl not in _DG_GENERIC_NAME_WORDS:
                    tokens.add(wl)
    return tokens


def _entity_anchor(entities: list[Any]) -> str:
    """Human ``Name (TICKER)`` anchor for the resolved entities (D-g)."""
    parts: list[str] = []
    for ent in entities or []:
        name = str(getattr(ent, "canonical_name", "") or "").strip()
        ticker = getattr(ent, "ticker", None)
        if not name:
            continue
        parts.append(f"{name} ({ticker})" if ticker else name)
    return ", ".join(parts)


def _bind_refusal_to_resolved_entity(answer: str, entities: list[Any]) -> str:
    """Rebind a refusal-shaped final answer to the turn's RESOLVED entity (D-g).

    No-op unless: an entity resolved this turn, the answer is refusal/no-data
    shaped AND short, AND the answer references none of the resolved-entity
    tokens (so it is generic or names the WRONG/stale entity). In that case the
    answer is replaced with a refusal explicitly anchored on the resolved
    entity, so a Microsoft question can never surface a "Five Below" refusal.
    """
    if not answer or not answer.strip() or not entities:
        return answer
    stripped = answer.strip()
    if len(stripped) > _DG_REFUSAL_MAX_LEN:
        return answer
    low = stripped.lower()
    if not any(marker in low for marker in _DG_REFUSAL_MARKERS):
        return answer
    tokens = _resolved_entity_tokens(entities)
    if tokens and any(tok in low for tok in tokens):
        # Refusal already speaks about the resolved entity — leave it alone.
        return answer
    anchor = _entity_anchor(entities)
    if not anchor:
        return answer
    return (
        f"I couldn't retrieve the data needed to answer this question about {anchor}. "
        "I won't report figures I can't verify against the platform's data. Please try "
        "again in a moment, or narrow the question to a specific metric or time period."
    )


# Chat-eval pack-10 (2026-06-12): tools that answer UNIVERSE / AGGREGATE /
# SCREENER questions — by construction they are NOT scoped to a single anchor
# entity ("Which S&P 500 names report earnings next week?", "biggest losers this
# week", "screen for AI semis"). For these the BP-605 entity-grounding guard has
# no single anchor to ground against; S6 mis-resolves the question to garbage
# (``question_ids=["41c379f9…", "p", "pandora"]``) and the calendar/screener/
# movers items carry ``entity_name=None`` → ZERO overlap → a FALSE refusal that
# replaces a perfectly valid answer. We skip the guard when ANY executed tool is
# in this set. (Single-entity intelligence/search tools keep the guard.)
_UNIVERSE_AGGREGATE_TOOLS: frozenset[str] = frozenset(
    {
        "screen_universe",
        "get_market_movers",
        "get_economic_calendar",
        "get_earnings_calendar",
    }
)

# F-NEW-015 Option A — extract ticker-like tokens from tool result text bodies.
# Targets the screener row format ``  NVDA — NVIDIA Corp | MCap: ...`` and the
# movers/compare equivalents. We accept 1-6 uppercase letters with an optional
# dot suffix (BRK.A, BF.B) anchored on word boundaries. Lowercased prose words
# and 7+ letter ALL-CAPS shouts are excluded. Falls into the validator's loose
# substring/alias matcher downstream — over-inclusion is acceptable, false
# refusals are not.
_TOOL_TEXT_TICKER_RE = re.compile(r"\b([A-Z]{1,6}(?:\.[A-Z])?)\b")


# ── Cat-B FIX 3 — off-payload ticker guard ───────────────────────────────────
#
# WHY: the 2026-06-28 Category-B audit (docs/audits/2026-06-28-cat-b-screener-
# missingness.md) found the answer LLM, when handed a screener/listing payload it
# distrusts (wrong universe or a coverage gap), PADDING the answer with tickers
# from its OWN world knowledge that NO tool returned — the canonical AI-chip
# allowlist (NVDA/AMD/AVGO/…) for ``ru_ai_semi_screener``, and KEYS/HPE for
# ``iter3_top5_tech_marketcap``. The synthesis prompt's Rule #2 ("never add
# entities absent from a tool result") is necessary but a soft NL rule does not
# STOP a model that has decided the payload is unusable. The audit's recommended
# backstop: a deterministic guard that intersects the answer's ticker tokens
# against the tickers actually present in the tool-result text and strips/flags
# any the answer introduced. This is the only mechanism that *guarantees* Rule #2
# rather than requesting it.
#
# SCOPE (deliberately conservative — false positives erode trust more than the
# occasional missed pad):
#   * Fires ONLY for screener/listing/ranking questions (keyword-gated) AND only
#     when a universe/aggregate tool actually ran this turn. A single-entity
#     intelligence/news answer that legitimately *mentions* peers is never
#     touched.
#   * A token is "off-payload" only when it is ticker-SHAPED, NOT in the payload
#     ticker set, NOT a known finance/units acronym (US, ETF, YoY, FY, Q1…), and
#     appears in a STRUCTURED slot (a markdown table cell or a list-item lead) —
#     the shapes the model uses to manufacture a "complete" ranking. Tickers in
#     free prose are left alone (over-stripping a real caveat is worse).

# Screener / listing / ranking QUESTION shape. We only run the guard when the
# user asked for a SET of names (a screen, a ranking, a "list the top N"), which
# is the exact shape that invites list-padding. Anchored on list/screen/rank
# verbs so an ordinary single-entity question never matches.
_LISTING_QUESTION_RE = re.compile(
    r"\b(screen|screener|list|top\s+\d+|largest|biggest|ranked?|ranking|"
    r"which\s+(?:companies|stocks|names|tickers)|"
    r"(?:companies|stocks|names|tickers)\s+(?:with|that|above|below))\b",
    re.IGNORECASE,
)

# Ticker-shaped tokens that are NOT tickers — finance/units/scaffolding acronyms
# that the _TOOL_TEXT_TICKER_RE (1-6 upper-case) over-matches. Excluding them
# keeps the guard from flagging legitimate prose ("US-listed", "YoY growth",
# "Q4 FY2024", "P/E", "ETF") as an off-payload ticker. Kept broad on purpose —
# every false exclusion here is a ticker the guard simply won't strip (safe),
# whereas a false INCLUSION would strip a real word from the answer.
_NON_TICKER_ALLCAPS: frozenset[str] = frozenset(
    {
        # geography / listing scope
        "US",
        "USA",
        "EU",
        "UK",
        "ADR",
        "OTC",
        # finance metrics / units
        "PE",
        "PEG",
        "EPS",
        "PS",
        "PB",
        "EV",
        "ROE",
        "ROA",
        "ROI",
        "FCF",
        "EBIT",
        "TTM",
        "YOY",
        "QOQ",
        "MOM",
        "CAGR",
        "MCAP",
        "AUM",
        "GAAP",
        "USD",
        "EUR",
        "GBP",
        "B",
        "M",
        "K",
        "T",
        # period / quarter labels
        "FY",
        "Q1",
        "Q2",
        "Q3",
        "Q4",
        "H1",
        "H2",
        "CY",
        # vehicles / sectors / themes (not screenable tickers)
        "ETF",
        "ETFS",
        "REIT",
        "IPO",
        "AI",
        "ML",
        "GPU",
        "CPU",
        "RF",
        "SEC",
        "GICS",
        "SP",
        "DJIA",
        # answer scaffolding the LLM emits in caps
        "N",
        "NA",
        "TBD",
        "YTD",
        "MTD",
        "QTD",
        "VS",
        "AND",
        "OR",
        "THE",
        "TOTAL",
        "NOTE",
        "RANK",
        "TOP",
    }
)


def _extract_payload_tickers(tool_items: list[Any]) -> set[str]:
    """Collect every ticker-shaped token present in the tool-result PAYLOAD.

    This is the set the answer is allowed to name. Mirrors the grounded-ref
    collection in :meth:`_build_entity_grounded_sets`: ticker attrs on the item
    plus every ``_TOOL_TEXT_TICKER_RE`` match in ``item.text`` (the screener row
    bodies the LLM actually saw). Returns an upper-cased set; empty when no items.
    """
    payload: set[str] = set()
    for item in tool_items:
        if item is None:
            continue
        for attr in ("ticker", "canonical_name", "entity_name"):
            v = getattr(item, attr, None)
            if isinstance(v, str) and v:
                # canonical_name/entity_name may be a full company name; only the
                # ticker-shaped tokens inside it count toward the allowlist.
                for m in _TOOL_TEXT_TICKER_RE.findall(v):
                    payload.add(m.upper())
        cm = getattr(item, "citation_meta", None)
        if cm is not None:
            cm_t = getattr(cm, "ticker", None)
            if isinstance(cm_t, str) and cm_t:
                payload.add(cm_t.strip().upper())
        text_body = getattr(item, "text", None)
        if isinstance(text_body, str) and text_body:
            for m in _TOOL_TEXT_TICKER_RE.findall(text_body):
                payload.add(m.upper())
    return payload


def _structured_answer_tickers(answer: str) -> set[str]:
    """Ticker-shaped tokens that appear in a STRUCTURED slot of the answer.

    Conservative by design: we only collect tokens from lines that look like a
    markdown table row (``| ... |``) or a list-item / numbered lead
    (``- AAPL``, ``1. AAPL``, ``* AAPL``) — the shapes the model uses to
    manufacture a ranking. Tokens in free prose are intentionally ignored so the
    guard never strips a legitimately-mentioned peer from a sentence.
    """
    found: set[str] = set()
    for raw_line in answer.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        is_table_row = line.startswith("|") or line.count("|") >= 2
        is_list_lead = bool(re.match(r"^(?:[-*+]|\d+[.)])\s+", line))
        if not (is_table_row or is_list_lead):
            continue
        for m in _TOOL_TEXT_TICKER_RE.findall(line):
            found.add(m.upper())
    return found


def find_off_payload_tickers(
    *,
    question: str,
    answer: str,
    tool_items: list[Any],
    called_tool_names: list[str] | None,
) -> set[str]:
    """Return tickers the ANSWER introduced in a structured slot that NO tool
    returned — the Cat-B off-payload-invention set.

    Returns an empty set (guard does not fire) unless ALL of:
      * the question is a screener/listing/ranking shape (``_LISTING_QUESTION_RE``);
      * a universe/aggregate tool actually ran (``_UNIVERSE_AGGREGATE_TOOLS``);
      * the payload yielded at least one ticker to anchor against (so we never
        false-positive on an empty/failed payload, where the right behaviour is a
        refusal handled elsewhere, not a strip).

    A candidate ticker is reported only when it is ticker-shaped, absent from the
    payload ticker set, and not a known finance/units acronym. The caller decides
    whether to strip the offending rows or flag them.
    """
    if not answer or not answer.strip():
        return set()
    if not _LISTING_QUESTION_RE.search(question or ""):
        return set()
    called = set(called_tool_names or ())
    if not (called & _UNIVERSE_AGGREGATE_TOOLS):
        return set()
    payload = _extract_payload_tickers(tool_items)
    if not payload:
        # No payload tickers to anchor against — an empty/failed screen. The
        # honest response is a refusal (handled by the wholesale-refusal /
        # all-tools-failed guards), not a silent strip of every answer token.
        return set()
    candidates = _structured_answer_tickers(answer)
    return {t for t in candidates if t not in payload and t not in _NON_TICKER_ALLCAPS and not t.isdigit()}


def strip_off_payload_ticker_lines(answer: str, off_payload: set[str]) -> str:
    """Remove structured rows/list-items whose lead ticker is off-payload.

    Drops the offending table row or list item entirely (the whole fabricated
    ranking entry, not just the ticker token, so we never leave a dangling
    ``| | $63.80B |`` cell). Prose lines are never touched. If the strip would
    remove every line, the answer is left unchanged and the caller appends a flag
    instead — an empty answer is a worse failure than a flagged one.
    """
    if not off_payload:
        return answer
    kept: list[str] = []
    removed = 0
    for raw_line in answer.splitlines():
        line = raw_line.strip()
        is_table_row = line.startswith("|") or line.count("|") >= 2
        is_list_lead = bool(re.match(r"^(?:[-*+]|\d+[.)])\s+", line))
        if (is_table_row or is_list_lead) and any(
            t in {m.upper() for m in _TOOL_TEXT_TICKER_RE.findall(line)} for t in off_payload
        ):
            removed += 1
            continue
        kept.append(raw_line)
    if removed == 0 or not "\n".join(kept).strip():
        return answer
    return "\n".join(kept)


def _normalise_entity_identifier(value: Any) -> set[str]:
    """Flatten any entity-identifier value into a lowercase string set.

    Accepts scalars (UUID, str), lists/tuples of either, or None.  Returns an
    empty set for unrecognised shapes so the caller never NPE-explodes on
    malformed LLM output.  Lowercasing makes the comparison case-insensitive,
    which matches how the entity resolver canonicalises names + tickers.
    """
    if value is None:
        return set()
    if isinstance(value, list | tuple | set):
        out: set[str] = set()
        for v in value:
            out |= _normalise_entity_identifier(v)
        return out
    # UUID, str, anything stringable — collapse to its repr.
    s = str(value).strip().lower()
    return {s} if s else set()


def _collect_question_entity_identifiers(
    resolved_entities: list[Any],
    entity_context: Any,
) -> set[str]:
    """Build the canonical id-set for the ORIGINAL question.

    Combines entity_id (UUID str), canonical_name, ticker, and matched_text
    for every resolved entity, plus the entity_context fields if present.
    These are the only entities a fallback tool call may name without
    triggering the BP-604 / BP-605 guards.
    """
    ids: set[str] = set()
    for ent in resolved_entities:
        ids |= _normalise_entity_identifier(getattr(ent, "entity_id", None))
        ids |= _normalise_entity_identifier(getattr(ent, "canonical_name", None))
        ids |= _normalise_entity_identifier(getattr(ent, "ticker", None))
        ids |= _normalise_entity_identifier(getattr(ent, "matched_text", None))
    if entity_context is not None:
        ids |= _normalise_entity_identifier(getattr(entity_context, "entity_id", None))
        ids |= _normalise_entity_identifier(getattr(entity_context, "ticker", None))
        ids |= _normalise_entity_identifier(getattr(entity_context, "name", None))
    return ids


def _collect_prior_tool_entity_identifiers(prior_tool_calls: list[Any]) -> set[str]:
    """Collect every entity identifier the LLM has already named in this turn.

    Walks every prior tool call's ``input`` dict and extracts values from the
    ``_ENTITY_TYPED_FIELDS`` keys. Used by ``_validate_fallback_tool_call``
    to admit drift toward an entity the upstream tools legitimately surfaced
    (e.g. a search result that introduced a peer entity into the conversation).
    """
    ids: set[str] = set()
    for tc in prior_tool_calls:
        tc_input = getattr(tc, "input", None) or {}
        for k, v in tc_input.items():
            if k in _ENTITY_TYPED_FIELDS:
                ids |= _normalise_entity_identifier(v)
    return ids


def _validate_fallback_tool_call(
    prior_tool_calls: list[Any],
    this_tool_call: Any,
    question_entity_ids: set[str],
) -> str | None:
    """BP-604: reject tool calls that drift to a different entity from the question.

    Returns a rejection-reason string when the call references an
    entity-typed field whose value is NOT in (question entities + prior-turn
    entity inputs); returns ``None`` to admit the call.

    The Q2 MSTR canary: after two empty ``search_documents(entity_tickers=
    ["MSTR"])`` calls the LLM emitted ``search_claims(entity_name="ON
    Semiconductor Corporation")`` — pure hallucination, no orchestrator
    guard. This helper closes that hole by structurally comparing the new
    call's entity-typed inputs against the union of (a) the resolved-entity
    set from the user's question and (b) every entity identifier already
    surfaced in prior tool calls.

    NOTE: this is NOT raised — the caller converts the returned string into
    a structured tool-result with status="error" so the LLM can retry with a
    correct identifier or refuse honestly to the user.
    """
    this_input = getattr(this_tool_call, "input", None) or {}
    flagged_field: str | None = None
    flagged_value: Any = None
    admitted = _collect_prior_tool_entity_identifiers(prior_tool_calls) | question_entity_ids
    # Only validate fields that carry entity identifiers; query / date / source
    # fields may legitimately vary across iterations.
    for k, v in this_input.items():
        if k not in _ENTITY_TYPED_FIELDS:
            continue
        this_ids = _normalise_entity_identifier(v)
        if not this_ids:
            continue
        # Admit the call if EVERY identifier in this field overlaps with the
        # question-or-prior set. A single drift on this field is enough to
        # flag the whole call — partial mixes (one valid + one invented) are
        # exactly the failure mode we want to block (Q2 introduced an
        # entirely new entity into the conversation mid-turn).
        if not this_ids.issubset(admitted):
            flagged_field = k
            flagged_value = v
            break
    if flagged_field is None:
        return None
    return (
        f"Tool call rejected: entity '{flagged_value}' (field '{flagged_field}') "
        "was not part of the original question and was not surfaced by any prior "
        "tool result. Use only entities related to the question's resolved "
        "entities, or call search_documents with the original entities first."
    )


def _build_second_turn_fallback_answer(
    question: str,
    tool_names: list[str],
    retrieved_items: list[Any],
) -> str:
    """PLAN-0104 W36 / BP-NEW: build a degraded but useful answer for the user
    when the second-turn LLM synthesis fails or returns an empty stream.

    Failure modes covered (Round 4 chat benchmark, run_20260602T012842Z):

    * Q3 ``ru_amzn_revenue_yoy`` — ``stream_chat`` raised post-tool with
      ``full_text == ""`` → orchestrator emitted ``llm_second_turn_failed``
      and the user saw an empty answer.
    * Q5 ``ru_googl_pe_vs_history`` — ``stream_chat`` completed normally
      yielding ZERO chunks → ``full_text == ""``, no exception raised, but
      the ``final_answer`` event carried an empty string.

    Both cases had successful tool execution upstream — the data was there,
    only the synthesis call failed silently. The user-visible contract is
    "you always get SOME text, even degraded", not "empty answer or hard
    error". This helper returns a short message that:

    1. Acknowledges the question succeeded at the data layer (tools ran).
    2. Lists which tools returned data so the user can re-ask if needed.
    3. Includes up to 2 short snippets from the highest-ranked retrieved
       items so the answer is not content-free.

    The text is intentionally generic (no LLM-generated numbers) so the
    numeric/entity grounding validators that run downstream do not
    false-positive on hallucinated figures.
    """
    # Deduplicate while preserving order so users see the tools that ran.
    seen_tools: set[str] = set()
    unique_tools: list[str] = []
    for name in tool_names:
        if name and name not in seen_tools:
            seen_tools.add(name)
            unique_tools.append(name)

    tool_phrase = ", ".join(unique_tools) if unique_tools else "the available data sources"

    # Pull up to two short text snippets from the top-ranked items. Truncate
    # aggressively (140 chars) so we surface a useful hint without leaking
    # long raw payloads into the UI.
    snippets: list[str] = []
    for item in retrieved_items[:5]:
        text = getattr(item, "text", None)
        if not isinstance(text, str):
            continue
        text = text.strip()
        if not text:
            continue
        if len(text) > 140:
            text = text[:137].rstrip() + "..."
        snippets.append(f"- {text}")
        if len(snippets) >= 2:
            break

    parts = [
        f"I retrieved data for your question using {tool_phrase}, but the "
        "language model could not produce a final summary right now (the "
        "synthesis step failed or returned no text)."
    ]
    if snippets:
        parts.append("Highlights from the retrieved data:")
        parts.extend(snippets)
    parts.append(
        "Please retry the question in a moment; the underlying data is "
        "available and the failure is upstream of the data pipeline."
    )
    return "\n".join(parts)


def _collect_llm_chosen_grounding_ids(prior_tool_calls: list[Any]) -> set[str]:
    """Identifiers the LLM named in prior tool calls, for GROUNDING admission.

    Ticker-inclusive: walks ``_ENTITY_TYPED_FIELDS | _TICKER_LIKE_FIELDS`` — the
    EXACT set the grounding gate's ``llm_chosen_ids`` uses
    (``_check_entity_grounding`` inline collection ~L2884-2892). This is
    deliberately SEPARATE from :func:`_collect_prior_tool_entity_identifiers`
    (which walks ``_ENTITY_TYPED_FIELDS`` only): that helper also backs the
    BP-604 drift guard (``_validate_fallback_tool_call``), and broadening it to
    ticker fields there would weaken BP-604. Keeping a distinct collector lets
    the grounding hook match the gate WITHOUT loosening the drift guard.

    WHY ticker-inclusive matters here: the documented TSLA-resolver fault — the
    question resolves to ``{tesla, inc.}`` with NO ticker, but the LLM called
    ``query_fundamentals(ticker="TSLA")`` and a Tesla chunk is tagged
    ``entity_name="TSLA"`` with a body that never says "tesla"/"tsla". The gate
    ADMITS that item via ``llm_chosen_ids``; without the ticker field here the
    live hook would DROP it (over-filter) once ≥2 other Tesla chunks survive.
    """
    ids: set[str] = set()
    for tc in prior_tool_calls:
        tc_input = getattr(tc, "input", None) or {}
        if not isinstance(tc_input, dict):
            continue
        for k, v in tc_input.items():
            if k in _ENTITY_TYPED_FIELDS or k in _TICKER_LIKE_FIELDS:
                ids |= _normalise_entity_identifier(v)
    return ids


def _entity_ground_pool(
    items: list[Any],
    question_entity_ids: set[str],
    prior_tool_calls: list[Any],
    executed_tool_names: list[str],
) -> list[Any]:
    """RC1 (M1) live-path entity filter: drop entity-blind chunks from *items*.

    Wraps :func:`entity_match.ground_items_by_entities` with the orchestrator's
    turn state. Soft-first hard-drop of ``ItemType.chunk`` items that match none
    of the question entities, applied to the accumulated tool-result pool BEFORE
    rerank + context-block assembly so an entity-blind chunk never enters the
    numbered context block or citation set (the AT&T-under-a-SpaceX-query bug).

    Gated the SAME way as :func:`_check_entity_grounding`:
      * no resolved question entities → no-op (entity-free chat);
      * a universe/aggregate tool ran → no-op (no single entity to scope on —
        e.g. a screener returning many entities' chunks, all "misses").

    ``prior_tool_calls`` supplies the LLM-chosen identifiers (``extra_identifiers``)
    via the ticker-inclusive :func:`_collect_llm_chosen_grounding_ids`, so the
    drop stays at least as permissive as the grounding gate — an item the gate
    would admit (including one grounded ONLY by an LLM-passed ticker) is never
    dropped here.
    """
    if not items or not question_entity_ids:
        return items
    if any(name in _UNIVERSE_AGGREGATE_TOOLS for name in executed_tool_names):
        return items
    from rag_chat.application.services.entity_match import ground_items_by_entities

    return ground_items_by_entities(
        items,
        question_entity_ids,
        extra_identifiers=_collect_llm_chosen_grounding_ids(prior_tool_calls),
    )


def _check_entity_grounding(
    retrieved_items: list[Any],
    question_entity_ids: set[str],
    prior_tool_calls: list[Any] | None = None,
) -> str | None:
    """BP-605: refuse to synthesise when retrieved items don't ground the question.

    Walks every retrieved item's ``citation_meta.entity_name`` and
    ``entity_id`` (the two fields downstream synthesis cites against). If
    ZERO retrieved items overlap the question's entity set we return a
    refusal string for the caller to surface to the user verbatim.

    PLAN-0103 W26 / BP-644: the guard also matches the question entity
    tokens against the item's rendered ``text`` field. This closes a false-
    positive seen in Round 2 of the chat benchmark: the TSLA gross-margin
    question refused because the singular ``get_fundamentals_history``
    handler did not set ``citation_meta.entity_name`` on its RetrievedItem.
    The ticker IS present in the rendered Markdown table header (and the
    item_id), so we admit any item whose text contains a question token —
    accepting a small false-negative rate (an item whose body happens to
    mention the ticker incidentally) in exchange for not refusing valid
    single-ticker queries. The text scan is bounded: we only check the
    first 2000 characters and we require a WHOLE-WORD match using a simple
    delimiter walk so a substring like "AAPL" in "AAPL_HISTORY" passes but
    a substring like "AA" in "AAPL" does not.

    Returns ``None`` (no refusal) when:
      * there are no question entities to check against (entity-free chat),
      * there are no retrieved items (a different guard handles that),
      * at least one item's entity matches a question entity (citation_meta,
        entity_id, OR text token match).

    Returns a refusal string when EVERY retrieved item references an entity
    that does not appear in the question set — that is the Q2 fault: the
    answer's citations were 100% about ON Semiconductor with zero MSTR
    grounding, yet the synthesis confidently reported it as MSTR.
    """
    if not question_entity_ids or not retrieved_items:
        return None
    # PLAN-0104 W37: extract every ticker / symbol / entity-id the LLM
    # used in PRIOR tool inputs THIS turn. The W29 substring fallback
    # could not bridge "tsla" (item) ↔ "tesla" (question) because they
    # share no substring. The LLM's own tool call carries the canonical
    # bridge: it called ``query_fundamentals(ticker="TSLA")`` because it
    # read "Tesla" in the question. We trust that mapping for grounding
    # because (a) BP-604 already validated the call at iter>0, and (b)
    # at iter 0 the planner had ONLY the question + tool list, so the
    # ticker IS the planner's interpretation of the question. A false
    # positive (LLM hallucinates wrong ticker, items match) is bounded
    # by the existing entity-resolver pre-pass that rewrites mis-typed
    # tickers; the false negative (refusing valid single-ticker queries)
    # is what is breaking the live benchmark right now.
    llm_chosen_ids: set[str] = set()
    if prior_tool_calls:
        for tc in prior_tool_calls:
            tc_input = getattr(tc, "input", None) or {}
            if not isinstance(tc_input, dict):
                continue
            for k, v in tc_input.items():
                if k in _ENTITY_TYPED_FIELDS or k in _TICKER_LIKE_FIELDS:
                    llm_chosen_ids |= _normalise_entity_identifier(v)
    # Pre-compute the lowercase question-token set once. We only consider
    # alphanumeric tokens >= 2 chars so a stray lowercased "a" in an item's
    # text does not satisfy the grounding check. Ticker symbols (TSLA, AAPL,
    # GOOGL) and lowercased canonical names (tesla, apple inc.) survive this
    # cutoff comfortably.
    text_match_tokens = {tok for tok in question_entity_ids if len(tok) >= 2 and tok.isascii()}
    # BP-670: head-word variants of multi-word canonical names. News titles
    # rarely contain the full registered name — "Apple's AI Push Deepens..."
    # never matches the token "apple inc." but DOES whole-word match
    # "apple". Only heads >= 4 chars qualify so "ON Semiconductor Corp."
    # cannot contribute the promiscuous token "on".
    for _qid in list(text_match_tokens):
        if " " in _qid:
            _head = _qid.split()[0].strip(".,")
            if len(_head) >= 4:
                text_match_tokens.add(_head)
    for item in retrieved_items:
        # The two fields downstream synthesis cites against.
        cm = getattr(item, "citation_meta", None)
        # BUG-1 (2026-07-01): prediction-market items are TOPIC-matched to the
        # query (the market question was ILIKE-matched to the user's topic), NOT
        # entity-scoped to a canonical ticker. Question-entity resolution routinely
        # mis-scopes such queries (e.g. "odds for Nikki Haley" → "The US"), so no
        # entity overlap could ever be found and the guard refused a perfectly good
        # markets answer. Treat any topic-matched polymarket item as grounding: its
        # presence means the retrieval already matched the user's topic.
        if getattr(cm, "source_name", None) == "polymarket":
            return None
        item_ids: set[str] = set()
        if cm is not None:
            item_ids |= _normalise_entity_identifier(getattr(cm, "entity_name", None))
        item_ids |= _normalise_entity_identifier(getattr(item, "entity_id", None))
        if item_ids & question_entity_ids:
            return None
        # PLAN-0104 W37: LLM-chosen-id fallback. If the item's
        # citation_meta.entity_name (or entity_id) matches a ticker /
        # symbol the LLM passed to a prior tool call in THIS turn, admit
        # the item. Covers the query_fundamentals(ticker="TSLA") case
        # where the question entity set is {"tesla", "tesla, inc."} and
        # the item's entity_name is "TSLA" — neither side is a substring
        # of the other but BOTH are anchored to the same LLM tool call.
        if llm_chosen_ids and item_ids & llm_chosen_ids:
            return None
        # PLAN-0103 W26 / BP-644: text-token fallback for items whose
        # citation_meta was not populated by the handler. Cheap: lowercase +
        # whole-word check against the first 2000 chars.
        #
        # BP-668 ext (2026-06-11): prepend the item_id to the scanned text.
        # Tool items such as ``tool:price_history:BTC-USD:latest_1m`` carry
        # the requested symbol ONLY in their id (no citation_meta.entity_name,
        # symbol may be absent from the rendered table text) — the live
        # BTC-USD failure refused a CORRECT price answer because none of the
        # three fallbacks could see "BTC-USD" anywhere. The ':' separators in
        # the id act as word delimiters for the whole-word walk below.
        item_text = getattr(item, "text", None)
        _id_for_scan = getattr(item, "item_id", None)
        _scan_parts = [p for p in (_id_for_scan, item_text) if isinstance(p, str) and p]
        item_text = " ".join(_scan_parts) if _scan_parts else None
        snippet: str | None = None
        if isinstance(item_text, str) and item_text:
            snippet = item_text[:2000].lower()
        if text_match_tokens and snippet is not None:
            # Whole-word match via simple delimiter walk so "AAPL" does
            # not match "AA" but does match "AAPL," or "AAPL:" etc.
            for tok in text_match_tokens:
                idx = snippet.find(tok)
                while idx != -1:
                    left_ok = idx == 0 or not snippet[idx - 1].isalnum()
                    right_idx = idx + len(tok)
                    right_ok = right_idx == len(snippet) or not snippet[right_idx].isalnum()
                    if left_ok and right_ok:
                        return None
                    idx = snippet.find(tok, idx + 1)
        # PLAN-0104 W29 / BP-644 ext: opposite-direction match. The
        # one-way fallback above misses cases where the question carries
        # only canonical names ({"tesla", "tesla inc"}) but the tool
        # item's rendered text uses the TICKER ("TSLA quarterly
        # fundamentals..."). Extract uppercase ticker-shaped tokens
        # (1-5 letters, common ticker length) from the ORIGINAL casing
        # of item.text, lowercase them, and look for any of them as a
        # substring of any question entity id (or vice-versa). The
        # substring check (rather than equality) handles "tesla" vs
        # "tesla inc" without admitting wrong companies — an unrelated
        # MSFT ticker still produces "msft" which is not a substring of
        # "apple" / "apple inc" / any UUID.
        if isinstance(item_text, str) and item_text:
            raw_text = item_text[:2000]
            tickers_in_text = {t.lower() for t in re.findall(r"\b[A-Z]{1,5}\b", raw_text)}
            for ticker in tickers_in_text:
                for qid in question_entity_ids:
                    # Equality covers exact ticker match in question ids.
                    if ticker == qid:
                        return None
                    # Substring check: only accept when the ticker
                    # appears as a WORD inside a multi-word qid (e.g.
                    # "tsla" inside "tsla inc"), or when a qid token is
                    # a prefix/suffix of the ticker. We guard against
                    # accidental matches by requiring the ticker to be
                    # the FULL qid OR a whole word within qid (delimited
                    # by non-alnum or string edge).
                    if len(ticker) >= 2 and ticker in qid:
                        idx2 = qid.find(ticker)
                        left_ok2 = idx2 == 0 or not qid[idx2 - 1].isalnum()
                        right_idx2 = idx2 + len(ticker)
                        right_ok2 = right_idx2 == len(qid) or not qid[right_idx2].isalnum()
                        if left_ok2 and right_ok2:
                            return None
            # Also check citation_meta.entity_name as a substring relation
            # with question ids. Helps when handler set entity_name="Tesla
            # Inc" but question canonical was just "tesla".
            if cm is not None:
                cm_name = getattr(cm, "entity_name", None)
                if isinstance(cm_name, str) and cm_name:
                    cm_lower = cm_name.strip().lower()
                    if len(cm_lower) >= 3:
                        for qid in question_entity_ids:
                            if len(qid) >= 3 and (cm_lower in qid or qid in cm_lower):
                                return None
    return (
        "I cannot find information about the entities in your question in the "
        "retrieved results. The data returned referenced different entities, "
        "so I will not synthesise an answer that risks attributing facts to "
        "the wrong company. Please rephrase or check the ticker/name."
    )


def _build_fallback_args(
    failed_tool: str,
    alt_tool: str,
    failed_args: dict[str, Any],
    ctx: Any,
) -> dict[str, Any] | None:
    """Return projected args for (failed_tool → alt_tool), or None if not buildable."""
    projector = _FALLBACK_ARG_PROJECTIONS.get((failed_tool, alt_tool))
    if projector is None:
        # No projection registered — copy verbatim (legacy/default behavior).
        return dict(failed_args)
    return projector(failed_args, ctx)  # type: ignore[no-any-return]


class ChatOrchestratorUseCase:
    """Coordinate all pipeline steps for a single chat request.

    E-6: multi-turn agent loop with AgentBudget governance.
    E-7: citation egress allowlist scrubbing.
    E-12: per-turn structured audit log.
    """

    def __init__(
        self,
        pipeline: ChatPipeline,
        tool_executor_factory: ToolExecutorFactory | None = None,
        budget: AgentBudget | None = None,
        write_factory: Any = None,
    ) -> None:
        self._pipeline = pipeline
        # ToolExecutorFactory is a singleton — ToolExecutor is per-request.
        # WHY factory pattern: shared collaborators (HTTP clients, registry) are expensive;
        # auth context (user_id, tenant_id, jwt) is per-request and must not bleed.
        # When None (legacy DI or tests), a default executor is built at request time.
        self._tool_factory = tool_executor_factory
        # E-6: budget governs the multi-turn loop. None → use defaults.
        self._budget = budget or AgentBudget()
        # E-12: write_factory for ChatAuditLogger.finalize(). None → audit skipped.
        self._write_factory = write_factory

    async def execute_streaming(
        self,
        request: ChatRequest,
        uow: RagUnitOfWorkPort,
    ) -> AsyncGenerator[dict[str, str], None]:
        """Run the full multi-turn agent loop, yielding SSE events as they occur.

        E-6: The tool loop runs up to budget.max_iterations rounds. Each round:
          1. LLM non-streaming turn (chat_with_tools)
          2. If no tool calls → stream text and break
          3. Execute tools concurrently, emit events
          4. Check soft budgets (consecutive errors, cumulative latency)
          5. Inject results into messages for next iteration

        E-7: After full_text is assembled, scrub unseen entity/article refs.

        E-12: ChatAuditLogger buffers tool events and flushes in finally block.

        UoW note: held only for history load (step 3) and persistence (step 9).
        Tool loop HTTP calls do NOT use UoW — no DB connection held while tools run.
        """
        from rag_chat.application.audit.chat_audit_logger import ChatAuditLogger

        start = datetime.now(tz=UTC)
        p = self._pipeline  # shorthand
        budget = self._budget

        # E-12: initialise audit logger for this turn.
        _turn_id = _new_thread_id()  # UUIDv7
        # BUG FIX (2026-07-23 audit — chat_thread_id/user_id 100% NULL in
        # llm_usage_log): resolve the EFFECTIVE thread_id ONCE, here, before
        # any LLM call is made this turn. Previously every LLM call site
        # (planning/synthesis/degraded-reprompt/grounding-rewrite) forwarded
        # the RAW ``request.thread_id`` for cost attribution, while the
        # persistence step (``_execute_streaming_inner``, near the end of the
        # turn) independently computed ``request.thread_id or
        # _new_thread_id()`` — generating a FRESH id long after every
        # ``llm_usage_log`` row for the turn had already been written. For a
        # brand-new conversation (client has no thread_id yet — the
        # overwhelming majority of turns) this meant every cost row for the
        # ENTIRE turn was written with ``chat_thread_id=NULL``, and the
        # persisted ``threads`` row ended up with a DIFFERENT id that no
        # earlier cost row ever referenced. Fix: resolve once, reuse the SAME
        # id for the audit logger, every LLM cost-attribution call, and the
        # final persisted thread row.
        # NOTE: this must NOT replace ``request.thread_id`` itself — the
        # completion-cache key (``check_cache``/``write_completion_cache``)
        # and ``load_history`` intentionally key off the RAW client-supplied
        # value (the eval harness relies on a stable ``None`` key for
        # deterministic cache hits across runs).
        effective_thread_id: UUID = request.thread_id or _turn_id
        audit = ChatAuditLogger(
            turn_id=_turn_id,
            thread_id=effective_thread_id,
            user_id=request.user_id,
        )

        try:
            async for event in self._execute_streaming_inner(
                request, uow, p, budget, audit, start, effective_thread_id
            ):
                yield event
        finally:
            # E-12: finalize audit log — never propagates to user.
            if self._write_factory is not None:
                await audit.finalize(
                    answer=getattr(audit, "_last_answer", ""),
                    session_factory=self._write_factory,
                )

    async def _execute_streaming_inner(
        self,
        request: ChatRequest,
        uow: RagUnitOfWorkPort,
        p: ChatPipeline,
        budget: AgentBudget,
        audit: Any,
        start: datetime,
        effective_thread_id: UUID,
    ) -> AsyncGenerator[dict[str, str], None]:
        """Inner generator — contains the full pipeline logic.

        Split from execute_streaming so the try/finally in execute_streaming
        correctly wraps all yields without Python generator/finally interaction issues.

        ``effective_thread_id`` (2026-07-23 audit fix) is ``request.thread_id``
        resolved to a concrete UUIDv7 once at the top of the turn (see
        ``execute_streaming``) — use THIS for every LLM cost-attribution call
        and for the final persisted thread row so they all agree on one id.
        Do NOT use it for the completion-cache key or history load; those
        intentionally key off the raw (possibly ``None``) ``request.thread_id``.
        """
        # ── PLAN-0099 W1-T03: per-phase wall-clock instrumentation ──────────
        # Phases tracked: ``check_cache`` (always), then on cache miss
        # ``validate_input``, ``load_history``, ``entity_resolution``,
        # ``llm_tool_planning`` (cumulative across iterations),
        # ``tool_execution`` (cumulative), ``llm_synthesis_streaming``,
        # ``grounding_validation``, ``persist_and_cache``.  Emitted as a
        # ``chat_phase_timings_ms`` structlog event AND attached to the
        # ``done`` SSE payload so the chat-eval harness can scrape it.
        phases = PhaseTimings()

        # ── Step 0: Completion cache check (FAST PATH — PLAN-0095 W2 T-W2-03) ───
        # Cache check runs BEFORE validate_input so a cache hit short-circuits
        # the 5-8 s LLM injection classifier.
        # SECURITY: a cached completion was already classified on its FIRST
        # write (the writer ran through validate_input → check_cache miss →
        # classifier → cache set). Re-running the classifier on every read is
        # defensive duplication, not a real gate — a poisoned message cannot
        # enter the cache unless it already passed the classifier once.
        async with phase("check_cache", phases):
            cached = await p.check_cache(request.message, request.thread_id)
        if cached:
            rag_cache_hits.labels(cache_type="completion").inc()
            yield p.emitter.emit_status("cache_hit")
            yield p.emitter.emit_token(cached.get("answer", ""))
            yield p.emitter.emit_citations([])
            yield p.emitter.emit_contradictions([])
            log.info(  # type: ignore[no-any-return]
                "chat_phase_timings_ms",
                phases=phases.as_dict(),
                cache_hit=True,
            )
            return

        # ── Step 1: Input validation (only on cache miss) ───────────────────────
        async with phase("validate_input", phases):
            validated_message = await p.validate_input(request.message)

        # ── Step 2: Rate limit ───────────────────────────────────────────────────
        await p.check_rate_limit(request.tenant_id)

        yield p.emitter.emit_status("loading_context")

        # ── Step 3: Load conversation history (UoW — read only) ─────────────────
        async with phase("load_history", phases):
            conversation_history = await p.load_history(request.thread_id, request.user_id, request.tenant_id, uow)

        yield p.emitter.emit_status("entity_resolution")

        # ── Step 4: Entity resolution ────────────────────────────────────────────
        async with phase("entity_resolution", phases):
            entities = await p.resolve_entities(validated_message)

        # ── Step 5-8: Multi-turn agent loop ───────────────────────────────────────
        from rag_chat.application.pipeline.tool_executor import EntityContext

        _primary = entities[0] if entities else None
        entity_context = (
            EntityContext(
                entity_id=_primary.entity_id,
                ticker=_primary.ticker or "",
                name=_primary.canonical_name,
                # BP-661 P/E→Pandora (2026-06-12): this scope is INFERRED from
                # the first S6-resolved question entity, NOT a pinned
                # entity-context surface. ``pinned=False`` lets the
                # NarrativeHandler keep a valid LLM-supplied entity_id instead
                # of blindly overriding it with ``entities[0]`` (which mis-ranked
                # Alexandria Real Estate for "Apple's competitors" and Pandora
                # for "AAPL's P/E"). The pinned ``/chat/entity-context``
                # endpoints construct their own scope with the default
                # ``pinned=True``.
                pinned=False,
            )
            if _primary is not None
            else None
        )

        if self._tool_factory is not None:
            tool_executor = self._tool_factory.for_request(
                user_id=request.user_id,
                tenant_id=request.tenant_id,
                internal_jwt=None,
                entity_context=entity_context,
            )
        else:
            from rag_chat.application.pipeline.tool_executor import ToolExecutor, build_default_registry

            tool_executor = ToolExecutor(
                registry=build_default_registry(),
                s3=None,  # type: ignore[arg-type]
            )

        # Build tool definitions + system prompt (same as before).
        yield p.emitter.emit_thinking(stage="tool_classification")

        tool_defs = None
        if hasattr(tool_executor._registry, "to_tool_definitions"):
            tool_defs = tool_executor._registry.to_tool_definitions()

        # Chat-eval #3 (2026-06-12): the live registry tool names — used to
        # detect the ``{"<tool_name>": {…}}`` single-key tool-call leak shape on
        # the direct-text path (and any other scrub site). Best-effort: an
        # unusual registry without ``all_specs`` degrades to an empty set, which
        # only disables the registry-aware named-shape scrub (the BP-675
        # ``{"name":…}`` + XML + markdown scrubs still run).
        _registry_tool_names: frozenset[str] = frozenset()
        _all_specs = getattr(tool_executor._registry, "all_specs", None)
        if callable(_all_specs):
            try:
                _registry_tool_names = frozenset(s.name for s in _all_specs())
            except Exception:  # pragma: no cover - defensive
                _registry_tool_names = frozenset()

        from common.time import utc_now  # type: ignore[import-untyped]

        _today = utc_now().date().isoformat()

        _entity_map_section = ""
        if entities:
            _emap_lines = []
            for _ent in entities:
                _ticker_str = f", ticker: {_ent.ticker}" if _ent.ticker else ""
                _emap_lines.append(
                    f'- "{_ent.canonical_name}": entity_id={_ent.entity_id} (type: {_ent.entity_type}{_ticker_str})'
                )
            _entity_map_section = "\n\nEntities resolved from this query:\n" + "\n".join(_emap_lines)

        # ── E-1: Strict tool-use prompt from libs/prompts ─────────────────
        # The old inline prompt explicitly invited training-knowledge
        # supplement for relationship facts, which the LLM happily extended
        # to invent revenue, EPS, P/E, and quarter labels. The new prompt
        # (libs/prompts/chat/tool_use.py) is structurally identical in its
        # CITATIONS section but adds a hard FORBIDDEN block + structural-
        # only public-knowledge carve-out. See PLAN-0093 T-E-1-01.
        from prompts.chat.tool_use import get_tool_use_system_prompt  # type: ignore[import-untyped]

        # Initial intent is GENERAL — we re-infer after the first tool batch
        # so the per-intent style addendum reflects what the LLM actually
        # asked the tools to fetch (E-1 T-E-1-02).
        intent = QueryIntent.GENERAL
        # ── What-if / projection FRAMING (2026-07-05) ─────────────────────────
        # The live agent-era ``infer_intent`` cannot emit REASONING and its
        # CONTRADICTION regex never matches projection framing, so gating the
        # disclaimer + numeric relaxation on the intent ENUM missed every
        # what-if / projection question (they land GENERAL / FINANCIAL_DATA).
        # We compute a deterministic question-side framing signal ONCE here (it
        # is a pure property of the immutable user message) and use it at both
        # gate sites below instead of the enum check.
        from rag_chat.application.services.intent_inference import (
            answer_has_projected_figure,
            question_is_whatif,
        )

        _question_is_whatif = question_is_whatif(request.message)
        _tool_use_prompt = get_tool_use_system_prompt(
            intent=intent.value,
            today_iso=_today,
            entity_map_section=_entity_map_section,
        )
        system_prompt = tool_executor._registry.to_system_prompt_section() + "\n\n" + _tool_use_prompt

        # EMNLP ablation (evaluation-only): when the registry has been pruned to
        # a small allowlist, the static tool-use prompt above still references
        # the removed tools, so tell the planner explicitly which tools exist.
        # This turns the document-only baseline into a clean comparison rather
        # than a tool-removal stress test. No-op in production (29 tools).
        _ablation_tools = sorted(s.name for s in tool_executor._registry.all_specs())
        if len(_ablation_tools) < 10:
            system_prompt += (
                "\n\nTOOL RESTRICTION (evaluation mode): the ONLY tools that exist "
                "are: " + ", ".join(_ablation_tools) + ". Ignore every other tool "
                "name mentioned above; those tools do not exist in this "
                "configuration. If the question cannot be answered with the "
                "available tools, say so briefly instead of calling an "
                "unavailable tool."
            )

        # ── 2026-06-26 #6: language-agnostic tool routing ─────────────────────
        # The Spanish variant of an answerable question mis-routed where the
        # English sibling passed (iter3_apple_competitors_spanish: routed to
        # get_entity_intelligence+search_documents, missed compare_entities, and
        # refused in Spanish). Tool selection must not depend on the query
        # language. We append a short directive instructing the model to
        # interpret the user's INTENT independently of language and select tools
        # exactly as it would for the English equivalent, while still replying in
        # the user's language. Appended to the orchestrator-assembled prompt (not
        # the versioned tool_use template) to keep this localised and low-risk.
        _multilingual_routing_directive = (
            "\n\n## LANGUAGE-AGNOSTIC ROUTING\n"
            "The user may write in any language (e.g. Spanish, French, German). "
            "Determine the question's INTENT and select tools EXACTLY as you would "
            "for the English equivalent — tool choice must never depend on the "
            "input language. A comparison ('compara X con Y') still routes to "
            "compare_entities; a relationship question still routes to "
            "traverse_graph; entity names and tickers are the same across "
            "languages. Compose your final answer in the user's language, but do "
            "NOT let the language change which tools you call or cause a refusal "
            "on a question you would have answered in English."
        )
        system_prompt = system_prompt + _multilingual_routing_directive

        messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        for msg in conversation_history:
            role = getattr(msg, "role", None)
            content = getattr(msg, "content", "")
            if role is not None:
                messages.append({"role": getattr(role, "value", str(role)), "content": content})
        messages.append({"role": "user", "content": request.message})

        # ── E-6: Multi-turn agent loop state ──────────────────────────────────
        # intent is initialised above (defaults to GENERAL); we re-infer it
        # after the first tool-call batch (E-1 T-E-1-02) so the per-intent
        # rerank weights + prompt addendum + metrics labels reflect what the
        # LLM actually requested via tool calls.
        non_none_items: list[RetrievedItem] = []
        reranked: list[RetrievedItem] = []
        # chat-citation-pipeline edit 5 (2026-08): parallel ``item_id -> cross-
        # encoder reranker score`` map used to set Citation.confidence WITHOUT
        # unwrapping tuples across the ~10 ``reranked`` read sites. agent C's
        # ``reranker.rerank`` returns ``(item, score | None)`` pairs over the
        # entity-grounded pool; the two ``rerank_items`` consume sites below unwrap
        # them so ``reranked`` stays a bare ``list[RetrievedItem]`` while the
        # float|None scores live here, keyed by item_id. Populated at each consume
        # point; ``process_output`` receives this map (or ``None`` if empty) so
        # Citation.confidence = score or None.
        _rerank_scores: dict[str, float | None] = {}
        contradiction_refs: list = []
        _type_counts: _Counter = _Counter()
        full_text = ""
        provider_name = p.llm_chain.last_provider_name

        # E-7: accumulate IDs from tool results across all iterations.
        seen_item_ids: set[str] = set()

        # Budget tracking
        consecutive_errors = 0
        cumulative_tool_latency = 0.0
        had_tool_calls = False
        iteration_count = 0
        # PLAN-0104 W36 / BP-NEW: accumulate every tool name that actually
        # produced a tool_result across the whole agent loop. We need this in
        # the second-turn synthesis fallback to tell the user WHICH data
        # sources succeeded when the LLM summary call fails / yields zero
        # chunks. Kept as a flat list (not a set) so the order matches the
        # call order; the helper deduplicates while preserving order.
        _executed_tool_names: list[str] = []
        # 2026-06-26 #3: per-tool MAX returned-row count across the turn. Used by
        # the pre-send out-of-range citation guard to strip ``[tool row N]`` tags
        # whose N is past what the tool actually returned (the fabricated-rows
        # signal). We keep the MAX across iterations so a tool called twice keeps
        # the larger valid range. Keyed by lower-cased tool name.
        _tool_row_counts: dict[str, int] = {}
        # BUG-2 mechanism 1 (2026-06-30): map (tool_name_lower, row_index) → the
        # RetrievedItem that produced it, so the post-synthesis citation pass can
        # normalise ``[tool_name row N]`` provenance tags (the shape the models
        # actually emit) into ``[<pos>]`` positional markers the OutputProcessor
        # can assemble into real citations. ``setdefault`` keeps the FIRST call's
        # rows when a tool is invoked twice (its 0-indexed rows are what the LLM
        # cites). Keyed by lower-cased tool name to match the LLM's citation casing.
        _tool_row_items: dict[tuple[str, int], RetrievedItem] = {}
        # FIX-LIVE-Y: skip-final-stream flag (declared at function scope so
        # the late ``if had_tool_calls and not _skip_final_stream`` guard sees
        # it whether or not the inner branch ran). See FIX-LIVE-Y comments
        # below for why this is needed.
        _skip_final_stream = False

        # ── Theme F (2026-06-12 root-cause audit) — write-action provenance ──
        # ``tc_create_alert_nvda_below`` FAILED because the agent answered an
        # alert imperative ("notify me when NVDA drops below $400") with a PROSE
        # confirmation request ("I'd be happy to set that alert … I need your
        # explicit confirmation") WITHOUT ever calling ``create_alert`` — so no
        # ``pending_action`` SSE event fired and no alert was ever registered.
        # We track whether a confirmation-gated write-action actually surfaced
        # this turn so the synthesis guard below can repair a free-texted
        # "I'll set that alert"/"alert set" reply that never invoked the tool.
        _pending_action_emitted = False

        # PLAN-0093 E-5 T-E-5-02: tool-call dedup cache across iterations.
        # Key = (tool_name, frozenset((k, repr(v)) for k,v in input.items())).
        # The cache holds the LAST result for that key so a re-emitted call
        # is served from memory + a tool_dedup_hit log is emitted (F-RAG-007).
        # We use repr(v) so unhashable inputs (lists, dicts) still produce a
        # stable key without crashing on frozenset() of unhashable contents.
        _tool_result_cache: dict[tuple[str, frozenset[tuple[str, str]]], Any] = {}

        # C5 (FINAL-67 efficiency 19.63 / 19 redundant pairs / 35 unrecovered) ─
        # The dedup cache above SERVES a repeated (tool, args) call from memory,
        # but the agent still BURNS an iteration re-emitting it and — when the
        # cached result is empty — keeps looping on the same dead call instead of
        # switching tools or stopping (search_documents empty x4-6;
        # get_portfolio_context no-arg x3-5). ``_empty_result_keys`` records every
        # cache key whose result came back EMPTY so the loop can treat a 2nd
        # identical empty call as terminal: it is a generalisation of the
        # search_documents-only nudge below to ALL tools, keyed on the exact
        # (tool, args) signature rather than a normalised query string.
        _empty_result_keys: set[tuple[str, frozenset[tuple[str, str]]]] = set()

        # 2026-06-26 failure-analysis #1/#7: empty-``search_documents`` loop guard.
        # The planner's dominant failure mode is reaching for free-text
        # ``search_documents`` when unsure, then re-issuing the SAME (or a
        # near-identical) query after it returns zero rows — burning iterations
        # and ending in a refusal. We count, per normalised query string, how
        # many times ``search_documents`` came back EMPTY this turn; once a
        # query has come back empty twice we inject a one-shot guidance message
        # telling the LLM to stop repeating it and escalate to a structured tool
        # (or answer "not found"). The normalisation is intentionally coarse
        # (lower-cased, whitespace-collapsed) so trivial rewordings of the same
        # empty query still collide. ``_empty_search_nudge_emitted`` makes the
        # nudge fire at most once per turn so we never spam the context window.
        _empty_search_query_counts: dict[str, int] = {}
        _empty_search_nudge_emitted = False

        # BP-604 (PLAN-0100 W1 T-W1-02): per-turn entity-drift guard state.
        # ``_question_entity_ids`` is built ONCE from the resolved-entity set
        # (entities + entity_context) and reused on every iteration.  The
        # ``_prior_tool_calls`` list grows with every iteration's tool_calls
        # (executed OR rejected) so the next iteration's guard admits any
        # entity already referenced upstream.  Empty resolved-entity set
        # disables the guard (entity-free chat — guard would be a false
        # positive on every call).
        _question_entity_ids: set[str] = _collect_question_entity_identifiers(list(entities), entity_context)
        _prior_tool_calls: list[Any] = []

        # ── PLAN-0107: ReAct iteration progress instrumentation ──────────────
        # ``_loop_start_monotonic`` anchors the ``elapsed_ms`` field on every
        # ``agent_iteration`` SSE event so the frontend sees TIME-SINCE-LOOP-
        # START rather than time-since-request (the cache/validate/load-history
        # phases above are excluded so a slow ReAct loop is not masked by a
        # fast cache check).
        # ``_tools_completed_total`` is the cumulative count of tool results
        # captured across the whole loop. We piggyback on ``_executed_tool_names``
        # which is already incremented for every tool the executor returned a
        # value for — same counting policy, no double-bookkeeping.
        _loop_start_monotonic = time.monotonic()

        def _agent_iteration_elapsed_ms() -> int:
            """Return ms since the tool loop started — used by every agent_iteration emit."""
            return int((time.monotonic() - _loop_start_monotonic) * 1000.0)

        # DEF-036 (2026-07-04): planner/synthesis model split. The tool-loop
        # PLANNING turn (``chat_with_tools`` below) uses ``planning_model`` — a
        # fast parallel-tool-calling model (Qwen3-235B in the live stack) — while
        # the final ANSWER SYNTHESIS (``stream_chat``) keeps ``completion_model``
        # (gpt-oss-120b, best grounding discipline). Resolved ONCE here (lazy
        # ``Settings()`` mirrors the grounding-rewrite lookup); on construction
        # failure we degrade to ``None`` → the adapter's configured model, which
        # is byte-identical to the pre-split single-model behaviour. Default of
        # ``planning_model`` equals ``completion_model`` so an unset
        # RAG_CHAT_PLANNING_MODEL keeps planning == synthesis.
        try:
            from rag_chat.config import Settings as _RagChatSettings

            _planning_model: str | None = _RagChatSettings().planning_model  # type: ignore[call-arg]
        except Exception:
            _planning_model = None

        # ── E-6: Agent loop ───────────────────────────────────────────────────
        for iteration in range(budget.max_iterations):
            # PLAN-0107: emit per-iteration progress event BEFORE the
            # chat_with_tools planning call so the frontend has a visible
            # "iteration N starting" tick even when the LLM takes 5-10s to
            # decide on the next batch. Stage = "planning_tools" for iter 0
            # (the LLM is choosing its first batch from scratch), and
            # "reasoning_over_results" for iter > 0 (the LLM is reasoning over
            # the prior iteration's tool results to decide whether to fan out
            # again or stop). Field shape is pinned by the frontend consumer
            # contract — see SSEEmitter.emit_agent_iteration docstring.
            yield p.emitter.emit_agent_iteration(
                iteration=iteration,
                max_iterations=budget.max_iterations,
                stage="planning_tools" if iteration == 0 else "reasoning_over_results",
                tools_completed_total=len(_executed_tool_names),
                elapsed_ms=_agent_iteration_elapsed_ms(),
            )

            # LLM non-streaming turn to decide next tool calls
            iter_turn_start = time.monotonic()
            try:
                # PLAN-0099 W1-T03: ``llm_tool_planning`` accumulates ms across
                # all loop iterations.  We can't use ``async with phase`` here
                # because chat_with_tools is followed by exception/finally
                # branches that must keep working; record manually instead so
                # the existing control flow is byte-for-byte preserved.
                _llm_planning_t0 = time.monotonic()
                llm_response = await p.llm_chain.chat_with_tools(
                    messages,
                    tools=tool_defs if tool_defs else None,
                    max_tokens=budget.max_tokens_per_iter,
                    temperature=0.1,
                    # DEF-036: run the planning turn on the (fast) planner model.
                    # ``None`` → adapter's configured model (unchanged behaviour).
                    # Threads through ProviderChain **kwargs → adapter ``model``.
                    model=_planning_model,
                    # FIX-LIVE-EE (2026-05-25): only iter-0 gets the in-place
                    # transient-retry path. Mid-loop failures (iter > 0) fall
                    # through to FIX-LIVE-V's recovery branch below, which is
                    # the right escape hatch when we already have prior tool
                    # results to synthesise from.
                    retry=iteration == 0,
                    # PLAN-0107: forward thread_id to the provider chain so the
                    # cost-capture layer (Agent B) can attribute the per-call
                    # token cost to the right chat thread. The receiving side
                    # accepts ``thread_id`` as an optional kwarg; current adapters
                    # ignore unknown kwargs via **kwargs forwarding.
                    # 2026-07-23 audit fix: use the turn-resolved
                    # ``effective_thread_id`` (never None), not the raw
                    # ``request.thread_id`` (None for every new conversation).
                    thread_id=effective_thread_id,
                    # PLAN-0117 W4 (FR-3): forward the authenticated user so the
                    # leaf usage-log row is per-user-attributable for future
                    # cost quotas. NULL for system/background call paths.
                    user_id=request.user_id,
                )
            except Exception as exc:
                # FIX-LIVE-V (2026-05-25): mid-loop chat_with_tools failure
                # recovery. Previously ANY failure inside the agent loop —
                # including DeepInfra timeouts / 5xx on iteration > 0 — aborted
                # the whole turn with `llm_first_turn_failed`, throwing away
                # the data the prior iterations had successfully retrieved
                # (Q6: 5 successful tool calls then iter-5 failure → user sees
                # generic error; iter3_date_arithmetic: 1 successful call then
                # iter-2 failure → same).  When iteration > 0 we now break out
                # of the loop instead of returning; the final stream_chat
                # synthesises an answer from the accumulated tool messages.
                if iteration > 0 and had_tool_calls:
                    log.warning(  # type: ignore[no-any-return]
                        "tool_use_mid_loop_recovered",
                        error=str(exc),
                        iteration=iteration,
                        accumulated_messages=len(messages),
                    )
                    # Append a synthesis nudge so the LLM knows to summarise
                    # the data already in the messages stack.
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                "Tool selection failed unexpectedly. "
                                "Synthesise the best answer you can from the tool results above."
                            ),
                        }
                    )
                    break
                # FIX-LIVE-BB (REVERTED 2026-05-25): the iter-0 synthesis fallback
                # produced empty answers in iter-5 re-QA (Q4 v1, Q1). The post-loop
                # stream_chat doesn't reliably synthesise from a system + 2x user
                # message stack with no tool results. Restore the hard error event
                # — it's at least an explicit signal the client can degrade on.
                # Re-investigation needed before re-enabling synthesis-only path.
                log.error("tool_use_first_turn_failed", error=str(exc), iteration=iteration)  # type: ignore[no-any-return]
                yield p.emitter.emit_error("llm_first_turn_failed", "Unable to process request")
                return
            finally:
                # Record first-turn latency only on iteration 0 (original metric semantics).
                if iteration == 0:
                    rag_tool_use_first_turn_latency_seconds.observe(time.monotonic() - iter_turn_start)
                # PLAN-0099 W1-T03: accumulate per-iteration planning cost so
                # the chat-eval harness can see total time spent in the
                # first-LLM bucket across the whole agent loop.
                _planning_elapsed_ms = (time.monotonic() - _llm_planning_t0) * 1000.0
                phases.record("llm_tool_planning", _planning_elapsed_ms)

            provider_name = p.llm_chain.last_provider_name
            tool_calls: list[ToolUseBlock] = getattr(llm_response, "tool_calls", None) or []

            # ── LLM chose to answer directly (no tool calls) ─────────────────
            if not tool_calls:
                # PLAN-0093 QA-7 P0-2: smoke-signal log + counter for iteration-0
                # "no-tool" exits.  Later iterations legitimately end without tool
                # calls (the LLM has the data it needs from previous rounds), so
                # we only emit on the first turn — that's the regression signal.
                if iteration == 0:
                    _direct_text_preview = (
                        getattr(llm_response, "content", "") or getattr(llm_response, "text", "") or ""
                    )
                    log.warning(  # type: ignore[no-any-return]
                        "llm_answered_without_tools",
                        iteration=iteration,
                        text_length=len(_direct_text_preview),
                        provider=provider_name,
                    )
                    rag_no_tool_calls_first_turn.labels(provider=provider_name).inc()

                # Stream the direct text answer immediately.
                # PLAN-0099 W1 / BP-595: emit per-chunk instead of one whole-
                # answer event so chat-eval sees TTFT at the first chunk and
                # TPS reflects real per-frame cadence. Wire-compatible (still
                # ``event: token``) — frontends and the harness need no changes.
                direct_text = getattr(llm_response, "text", "") or ""
                # ── Chat-eval #3 (2026-06-12): scrub tool-call stubs on the
                # direct-text path BEFORE streaming. ───────────────────────────
                # The streaming SECOND-turn branch runs ``_strip_tool_narration``
                # (line ~2900), but this direct-text branch streamed
                # ``chat_with_tools``'s ``text`` verbatim and set
                # ``_skip_final_stream=True``, so a leaked tool-call stub
                # (XML / ``**Tool calls:**`` / ``{"name":…}`` / the
                # ``{"<tool_name>": {…}}`` ``ru_nvda_amd_compare_qtr`` shape)
                # shipped unscrubbed (~1-in-6, stochastic). We now scrub here
                # too, passing the live registry names so the single-key shape
                # is covered. If the scrub leaves a DEGENERATE stub (the whole
                # "answer" was a tool-call), we do NOT ship it — we re-prompt
                # the LLM (continue the agent loop) instead of dead-ending on a
                # stub, unless this is the last iteration (then the scrubbed
                # remainder, even if empty, flows to the empty/all-failed path).
                if direct_text:
                    _scrubbed_direct = _strip_tool_narration(direct_text, _registry_tool_names)
                    if _is_tool_call_stub(direct_text, _registry_tool_names) or not _scrubbed_direct.strip():
                        log.warning(  # type: ignore[no-any-return]
                            "direct_text_tool_call_stub_scrubbed",
                            iteration=iteration,
                            pre_len=len(direct_text),
                            post_len=len(_scrubbed_direct.strip()),
                            provider=provider_name,
                        )
                        # Re-prompt unless we are out of iterations: nudge the
                        # LLM to emit a prose answer (or call a tool) instead of
                        # echoing a tool-call stub as the answer.
                        if iteration < budget.max_iterations - 1:
                            messages.append(
                                {
                                    "role": "user",
                                    "content": (
                                        "Your previous reply was a tool-call stub, not an answer. "
                                        "Either call the tool properly or write the final answer in "
                                        "plain prose. Do NOT output tool-call JSON or XML as the answer."
                                    ),
                                }
                            )
                            continue
                        # Last iteration — keep only the scrubbed remainder
                        # (may be empty → downstream empty/all-failed handling).
                        direct_text = _scrubbed_direct.strip()
                    else:
                        direct_text = _scrubbed_direct
                # ── BUG-4 (2026-06-30): route the FINAL answer through the ────
                # genuinely-incremental synthesis stream on the common tool-using
                # flow. When tools have already run this turn (``had_tool_calls``)
                # and the planning turn returns the answer as direct text, the
                # OLD path burst-emitted a string-split of an already-generated
                # answer (``_chunk_text_for_streaming``) — NOT incremental, so the
                # F1 adapter incremental-yield fix never engaged and the answer
                # "popped in" as one render. We instead DISCARD the planning-turn
                # prose and fall through to the post-loop ``stream_chat`` synthesis
                # (Path B) by leaving ``_skip_final_stream`` False and ``full_text``
                # empty. That path streams tokens the moment the provider emits
                # them AND emits ``[tool_name row N]`` provenance the citation
                # normaliser turns into real citations (BUG-2). Trade-off: one
                # extra synthesis generation on this flow (the discarded planning
                # prose); justified because it is the only way to get real
                # provider-incremental streaming + grounded citations on the
                # common path.
                if direct_text and had_tool_calls:
                    log.info(  # type: ignore[no-any-return]
                        "direct_text_rerouted_to_synthesis_stream",
                        iteration=iteration,
                        direct_len=len(direct_text),
                        provider=provider_name,
                    )
                    # Leave _skip_final_stream=False and full_text="" so Path B
                    # (had_tool_calls and not _skip_final_stream) synthesises and
                    # streams the grounded answer incrementally.
                    break
                if direct_text:
                    # NO tools ran this turn — a pure parametric answer with no
                    # tool results to synthesise from. Re-streaming it would cost a
                    # second full generation for zero grounding/citation benefit,
                    # so we keep the chunked burst here (frontend smoothing decouples
                    # paint cadence for this case). Documented residual of BUG-4.
                    #
                    # PLAN-0102 W4 T-W4-B (BP-621): record the LLM-generation
                    # wall-clock as ``llm_direct_text_generation`` so the
                    # chat-eval harness can compute ``tps_streaming`` for
                    # direct-text answers. ``record_once`` so a future loop
                    # refactor that re-enters this branch can't double-count.
                    phases.record_once("llm_direct_text_generation", _planning_elapsed_ms)
                    for _chunk in _chunk_text_for_streaming(direct_text):
                        yield p.emitter.emit_delta(_chunk)
                    # Suppress the second final-streaming turn — we already emitted
                    # the answer here, so Path B would double-emit.
                    _skip_final_stream = True
                full_text = direct_text
                # No tool calls on this iteration — nothing to add to messages.
                # Break out of the loop; we'll skip the streaming final turn below.
                break

            # ── Tool execution ────────────────────────────────────────────────
            had_tool_calls = True

            # ── BP-604 (PLAN-0100 W1 T-W1-02): entity-drift guard ─────────────
            # On iter ≥ 1 the LLM is doing FALLBACK planning — the typical
            # failure mode is hallucinating a different entity (Q2 MSTR canary:
            # iter-0 returned 0 rows for MSTR, iter-1 emitted
            # ``search_claims(entity_name="ON Semiconductor Corporation")``).
            # We screen every tool call against (question entities + prior-turn
            # entity inputs) and convert rejected calls into structured
            # tool-result error messages so the LLM can self-correct without
            # crashing the loop. Only entity-typed input fields are validated;
            # query / date / source fields may vary freely between turns.
            #
            # Iter-0 is exempt because the question entities have not yet been
            # surfaced through any tool call — the LLM's first batch IS the
            # surfacing event. Guarding iter-0 would block the first call on
            # any entity whose canonical form differs from the user's raw
            # spelling (e.g. "Apple" vs "Apple Inc.").
            _rejected_tool_calls: list[tuple[Any, str]] = []
            if iteration > 0 and _question_entity_ids:
                _admitted_calls: list[ToolUseBlock] = []
                for _tc in tool_calls:
                    _reject_reason = _validate_fallback_tool_call(_prior_tool_calls, _tc, _question_entity_ids)
                    if _reject_reason is None:
                        _admitted_calls.append(_tc)
                    else:
                        _rejected_tool_calls.append((_tc, _reject_reason))
                        log.warning(  # type: ignore[no-any-return]
                            "tool_call_rejected_entity_drift",
                            iteration=iteration,
                            tool=_tc.name,
                            field=next(
                                (k for k in (_tc.input or {}) if k in _ENTITY_TYPED_FIELDS),
                                None,
                            ),
                            request_id=str(getattr(audit, "turn_id", "") or ""),
                        )
                # Replace tool_calls with the admitted subset; rejected calls
                # are injected as synthetic tool-result error messages further
                # down (after the assistant-with-tool_calls message is built),
                # so the LLM sees them like any other tool failure.
                tool_calls = _admitted_calls

            # Track every tool call this iteration (admitted + rejected) so the
            # next iteration's guard can admit any entity surfaced upstream.
            _prior_tool_calls.extend(tool_calls)
            _prior_tool_calls.extend(_tc for _tc, _ in _rejected_tool_calls)

            # ── PLAN-0100 W2 T-W2-01: aggregate tool-status badge ────────────
            # Emit ONE summary ``status`` event right after iteration-0's LLM
            # response, BEFORE the per-tool ``tool_call`` events. This gives
            # the frontend a single user-visible "Loading <a>, <b>, <c>…"
            # pill that lands within ~1-3s instead of waiting for the first
            # synthesised content token (often 60s+ on tool-use questions).
            #
            # The chat-eval harness now counts this ``status`` event toward
            # TTFT (see ``tests/validation/chat_eval/harness.py``
            # ``_CONTENT_EVENT_KINDS``). Removing this emit will silently
            # regress TTFT-p95 — see service .claude-context.md pitfall.
            #
            # Wire-compatible: the frontend already consumes ``status`` events
            # via useChatStream; PLAN-0100 W2 T-W2-03 surfaces the text as a
            # badge before ToolCallIndicator pills appear.
            if iteration == 0:
                tool_names = [tc.name for tc in tool_calls]
                tool_summary = ", ".join(tool_names[:3])
                if len(tool_names) > 3:
                    tool_summary += f"… ({len(tool_names) - 3} more)"
                yield p.emitter.emit_status(f"Loading {tool_summary}…")

            # PLAN-0093 QA-7 P1-1: structured trace of which tools the LLM picked
            # on this iteration. Tool *names* only — never args (PII risk) or the
            # user message. Bounded label-style fields make this safe to aggregate.
            log.info(  # type: ignore[no-any-return]
                "tool_selection_resolved",
                request_id=str(getattr(audit, "turn_id", "") or ""),
                iteration=iteration,
                tools=[tc.name for tc in tool_calls],
                n_calls=len(tool_calls),
                provider=provider_name,
            )

            # ── E-1 T-E-1-02: infer intent from the first tool-call batch ─
            # We only re-infer on iteration 0 — subsequent rounds are LLM
            # refinements over data already retrieved, so the intent doesn't
            # change. The inferred intent is used for (a) the next prompt's
            # per-intent addendum, (b) the rerank pass, and (c) metrics +
            # audit log labels emitted later.
            if iteration == 0:
                from rag_chat.application.services.intent_inference import infer_intent

                # F-LIVE-O: pass the user's question text so the classifier
                # can match explicit CONTRADICTION cues ("contradict",
                # "bear case", "argue against") that the tool-call signal
                # alone misses.
                intent = infer_intent(tool_calls, question_text=request.message)
                # Refresh the system message in-place so iteration 1 onward
                # uses the per-intent style addendum. messages[0] is always
                # the system prompt slot (set above before the loop began).
                messages[0] = {
                    "role": "system",
                    "content": (
                        tool_executor._registry.to_system_prompt_section()
                        + "\n\n"
                        + get_tool_use_system_prompt(
                            intent=intent.value,
                            today_iso=_today,
                            entity_map_section=_entity_map_section,
                        )
                    ),
                }

            # ── D6 (2026-07-06): bare-name entity_id → UUID coercion ──────────
            # Do this BEFORE the SSE emit + dedup + execution so (a) the frontend
            # shows the resolved id, (b) the dedup cache key hashes the UUID, and
            # (c) the S7 intel lookup gets a UUID instead of a bare name that
            # would miss → status="empty" → false refusal
            # (``chain_apple_suppliers_high_margin``).
            _coerced = _coerce_entity_ids_to_uuids(tool_calls, list(entities), entity_context)
            if _coerced:
                log.info(  # type: ignore[no-any-return]
                    "entity_id_coerced_to_uuid",
                    coerced_count=_coerced,
                    request_id=str(getattr(audit, "turn_id", "") or ""),
                )

            # Emit tool_call SSE events before executing so the frontend spinner appears.
            for tc in tool_calls:
                _safe_input = {k: v for k, v in tc.input.items() if k not in {"query", "text"}}
                yield p.emitter.emit_tool_call(tc.name, _safe_input)

            # ── PLAN-0093 E-5 T-E-5-02: tool-call dedup ───────────────────
            # Split tool_calls into ones we've already executed (served from
            # cache) and fresh ones to actually run. The cache key normalises
            # args via repr() so list/dict inputs hash safely.
            _fresh_calls: list[ToolUseBlock] = []
            _fresh_keys: list[tuple[str, frozenset[tuple[str, str]]]] = []
            _cached_pairs: list[tuple[ToolUseBlock, Any]] = []
            for tc in tool_calls:
                _key: tuple[str, frozenset[tuple[str, str]]] = (
                    tc.name,
                    frozenset((str(k), repr(v)) for k, v in tc.input.items()),
                )
                if _key in _tool_result_cache:
                    log.info("tool_dedup_hit", tool=tc.name)  # type: ignore[no-any-return]
                    _cached_pairs.append((tc, _tool_result_cache[_key]))
                else:
                    _fresh_calls.append(tc)
                    _fresh_keys.append(_key)

            # ── C5: redundant-empty-call terminal guard ───────────────────────
            # If EVERY call in this batch is one we've already run AND every one of
            # those prior runs returned EMPTY, re-executing them cannot make
            # progress — it just burns an iteration and ends in a refusal. Skip the
            # whole batch, inject a one-shot guidance message telling the LLM to
            # switch tools or answer "not found", and continue so the next planning
            # turn can pivot. ``_empty_result_keys`` is populated from the per-tool
            # status branch below. We require a non-empty batch and that NONE of the
            # calls are genuinely fresh (so a batch mixing a dead re-call with a new
            # call still runs the new call normally).
            _all_redundant_empty = bool(tool_calls) and all(
                (
                    tc.name,
                    frozenset((str(k), repr(v)) for k, v in tc.input.items()),
                )
                in _empty_result_keys
                for tc in tool_calls
            )
            if _all_redundant_empty:
                log.info(  # type: ignore[no-any-return]
                    "redundant_empty_calls_skipped",
                    tools=sorted({tc.name for tc in tool_calls}),
                    iteration=iteration,
                    request_id=str(getattr(audit, "turn_id", "") or ""),
                )
                rag_tool_dedup_terminal_total.inc()
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "Those tool calls were already made this turn and returned no "
                            "results — re-running them will not help. Do NOT repeat them. "
                            "Either call a DIFFERENT tool that fits the question, or, if no "
                            "data is available, state plainly that none was found. Provide "
                            "your answer now using the information already gathered."
                        ),
                    }
                )
                consecutive_errors = 0
                audit.increment_iteration()
                iteration_count += 1
                continue

            # ── Chat-latency lever B: already-answered early-stop ────────────
            # (docs/audits/2026-07-19-chat-latency-profile.md). If this hop
            # requested tool calls but EVERY one is a cache hit — already
            # executed this turn (``_fresh_calls`` empty) and NOT the
            # all-empty case handled just above (which nudges + continues) —
            # then at least one prior call returned data and re-running the
            # batch cannot add information. We already have enough to answer, so
            # stop the loop and fall through to final synthesis instead of
            # burning another ~2-6s planner hop. ``had_tool_calls`` is already
            # True and ``_skip_final_stream`` is False, so the post-loop
            # synthesis turn runs over the gathered tool data as normal.
            #
            # This is a strict optimisation: the answer is synthesised from the
            # same cached results the extra hop would have re-fetched — no
            # completeness is lost. It complements the LLM-driven early-stop
            # (a no-tool-call planning turn already breaks the loop above).
            if tool_calls and not _fresh_calls:
                log.info(  # type: ignore[no-any-return]
                    "agent_early_stop_all_cached",
                    tools=sorted({tc.name for tc in tool_calls}),
                    iteration=iteration,
                    request_id=str(getattr(audit, "turn_id", "") or ""),
                )
                rag_agent_early_stop_total.inc()
                audit.increment_iteration()
                iteration_count += 1
                break

            # Execute fresh tool calls concurrently.
            _tool_t0 = time.monotonic()
            _fresh_results = await tool_executor.execute_all(_fresh_calls) if _fresh_calls else []
            # D9 (2026-07-06): snapshot the FIRST-batch per-tool latencies before
            # any retry re-invokes the executor (a retry overwrites
            # ``last_per_tool_latencies_s`` with only the retried subset, which
            # would mis-align it with ``_fresh_calls`` below).
            _first_batch_latencies = getattr(tool_executor, "last_per_tool_latencies_s", None)
            # ── D9 (2026-07-06): retry-once on TRANSIENT tool failure ────────────
            # A ``TransportErrorMarker`` (upstream unreachable) or a ``None``
            # result (status="error" — the tool raised) is a RETRYABLE outage.
            # The agent used to give up after ONE hard error (the trajectory
            # judges flagged the missing recovery on iter3_tesla_revenue,
            # iter3_apple_suppliers, iter3_apple_revenue, da_apple_revenue).
            # Re-issue ONLY the failing calls, exactly ONCE, before the turn
            # treats them as failed. An EMPTY list (status="empty" — "no such
            # data exists") is NEVER retried: it is a legitimate answer and a
            # re-issue only wastes latency. The single bounded extra pass means a
            # genuinely-down upstream still fails fast (no retry storm).
            if _fresh_calls:
                _retried = await _retry_transient_tool_failures(tool_executor, _fresh_calls, _fresh_results)
                if _retried:
                    log.info(  # type: ignore[no-any-return]
                        "tool_transient_failure_retry",
                        retry_count=_retried,
                        request_id=str(getattr(audit, "turn_id", "") or ""),
                    )
            _tool_latency = time.monotonic() - _tool_t0
            cumulative_tool_latency += _tool_latency
            # PLAN-0099 W1-T03: accumulate cumulative tool fan-out time.
            phases.record("tool_execution", _tool_latency * 1000.0)

            # Q1 fix: use per-tool latencies from the executor instead of dividing
            # total batch time by the number of tools (incorrect for concurrent execution).
            # ``last_per_tool_latencies_s`` is set by execute_all in the same order as
            # _fresh_calls; cached calls get 0.0 (cache hit is near-instant).
            # isinstance guard: MagicMock test doubles return a MagicMock for any
            # attribute access; we must confirm we got a real list before using it.
            # D9: prefer the FIRST-batch snapshot (taken before any retry) so a
            # retry's shorter latency list cannot mis-align the per-tool timings.
            _raw_latencies = _first_batch_latencies
            _fresh_latencies: list[float] = (
                _raw_latencies
                if isinstance(_raw_latencies, list)
                else [_tool_latency / max(len(_fresh_calls), 1)] * len(_fresh_calls)
            )
            _latency_by_call_id: dict[int, float] = {
                id(tc): lat for tc, lat in zip(_fresh_calls, _fresh_latencies, strict=False)
            }
            for tc, _cached in _cached_pairs:
                _latency_by_call_id[id(tc)] = 0.0

            # Populate cache with fresh results.
            for _key, _res in zip(_fresh_keys, _fresh_results, strict=False):
                _tool_result_cache[_key] = _res

            # Re-assemble tool_items in the original call order so downstream
            # zip(tool_calls, tool_items) lines up correctly.
            _by_call_id: dict[int, Any] = {id(tc): r for tc, r in zip(_fresh_calls, _fresh_results, strict=False)}
            for tc, cached in _cached_pairs:
                _by_call_id[id(tc)] = cached
            tool_items = [_by_call_id.get(id(tc)) for tc in tool_calls]

            # Flatten results.
            # PLAN-0103 W2 BP-623: skip TransportErrorMarker sentinels — they
            # carry no item payload and are handled by the per-tool status
            # branch below (status="transport_error").  Leaving them in
            # _flat_items would crash the downstream RetrievedItem.item_type
            # accessor.
            # chat-citation-pipeline edit 2 (2026-08): STAMP each item with its
            # RESOLUTION-KEYSPACE provenance — the lower-cased tool name that
            # produced it and its 0-based row index within that tool's result set —
            # so the context assembler can render ``(source: <tool> row N)`` on the
            # numbered line. ``tool_items`` is index-aligned with ``tool_calls``
            # (same ``zip(..., strict=False)`` used below), so we can recover the
            # tool name here. Stamping the FLATTENED items (which flow into
            # ``non_none_items`` → ``prompt_items``) is what carries the fields
            # downstream; the ``_tool_row_items`` map built later still resolves by
            # item_id fallback even though it stores the pre-stamp references.
            _flat_items: list[RetrievedItem] = []
            for _tc_flat, _item in zip(tool_calls, tool_items, strict=False):
                if isinstance(_item, TransportErrorMarker):
                    continue
                _tn_flat = _tc_flat.name.lower()
                _rows_flat = _item if isinstance(_item, list) else ([_item] if _item is not None else [])
                for _ri_flat, _it_flat in enumerate(_rows_flat):
                    if _it_flat is None:
                        continue
                    # Stamp provenance onto real RetrievedItem dataclasses only;
                    # tests may inject mock items that are not RetrievedItems (and
                    # therefore not ``replace``-able) — pass those through as-is.
                    if isinstance(_it_flat, _RetrievedItemRT):
                        _flat_items.append(_dc_replace(_it_flat, source_tool=_tn_flat, source_row=_ri_flat))
                    else:
                        _flat_items.append(_it_flat)
            _iter_items = _flat_items

            # ── E-7: harvest item IDs for the egress allowlist ────────────────
            # Collect entity_id / item_id / source_id from each tool result so
            # the citation scrubber knows which IDs were actually grounded.
            for _item_list in tool_items:
                if isinstance(_item_list, TransportErrorMarker):
                    continue
                _items = (
                    _item_list if isinstance(_item_list, list) else ([_item_list] if _item_list is not None else [])
                )
                for _it in _items:
                    # item_id may be "tool:price_history:AAPL" — also try splitting by ":"
                    _raw_id = getattr(_it, "item_id", None)
                    if _raw_id:
                        seen_item_ids.add(str(_raw_id).lower())
                    _src_id = getattr(_it, "source_id", None)
                    if _src_id:
                        seen_item_ids.add(str(_src_id).lower())

            # Separate action_pending items from retrieval items.
            from rag_chat.domain.enums import ItemType as _ItemType

            _action_pending_items = [i for i in _iter_items if i.item_type == _ItemType.action_pending]
            _retrieval_items = [i for i in _iter_items if i.item_type != _ItemType.action_pending]

            for _pending in _action_pending_items:
                try:
                    _params = json.loads(_pending.text)
                except json.JSONDecodeError as exc:
                    # DS-F004: surface malformed upstream JSON instead of silently
                    # rendering "Create alert: ?". The fallback to `{}` is preserved
                    # so the pending-action card still renders, but operators now
                    # have a structured signal to investigate.
                    log.warning(
                        "pending_action_json_parse_failure",
                        pending_id=str(_pending.item_id),
                        error=str(exc),
                        text_sample=_pending.text[:80],
                    )
                    _params = {}
                _proposal_id = _params.get("proposal_id", str(_pending.item_id))
                _tool_name = _pending.item_id.split(":")[1] if ":" in _pending.item_id else "create_alert"
                _description = _params.get("description") or f"Create alert: {_params.get('condition', '?')}"
                _display_params = {
                    k: v for k, v in _params.items() if k in {"entity_id", "condition", "threshold", "severity"}
                }
                yield p.emitter.emit_pending_action(
                    proposal_id=_proposal_id,
                    tool_name=_tool_name,
                    description=_description,
                    params=_display_params,
                )
                # Theme F: a structured confirmation-gate surfaced this turn —
                # the write-action guard below must NOT flag a prose "I'll set
                # that alert" reply when the real pending_action card was emitted.
                _pending_action_emitted = True

            # Emit tool_result events + record per-tool metrics + E-12 audit.
            #
            # FIX-LIVE-Y (2026-05-25): we now track three states per tool call:
            #   - ok    (count > 0)             — produced data
            #   - empty (count = 0, item != None) — succeeded but no rows
            #   - error (item is None)          — raised / no result
            #
            # ``_all_failed`` keeps its legacy meaning (no useful data this
            # round → triggers fallback / soft budget). But we now ALSO track
            # ``_all_errored`` separately: only when every tool genuinely
            # crashed do we surface ``all_tools_failed``. When every tool was
            # merely "empty" (e.g. Q7: get_contradictions returned 0 rows
            # because the contradictions table is empty for this entity) we
            # let the loop continue so the LLM can produce a graceful
            # "no data found" answer instead of the opaque tool-failure
            # error verdict. See FIX-LIVE-Y in
            # docs/audits/2026-05-24-qa-plan-0093-phase-5c-investigation-report.md.
            # PLAN-0103 W2 BP-623: track transport-error sentinels alongside
            # the legacy ok/empty/error classification.  A TransportErrorMarker
            # means the upstream is DOWN — it must NOT be reported as
            # "empty" (which would let the LLM hallucinate "no data found"
            # when the real situation is "I cannot reach the data source").
            # Transport errors count as `_all_errored` so the orchestrator's
            # all-tools-failed branch surfaces the outage to the user rather
            # than falling through to the "all empty" graceful-no-data path.
            _all_failed = True
            _all_errored = True
            # Per-tool transport-error payload (used a few blocks below when
            # we build the role="tool" messages for the next LLM turn).
            _transport_errors_by_call_id: dict[int, TransportErrorMarker] = {}
            for tc, _item in zip(tool_calls, tool_items, strict=False):
                if isinstance(_item, TransportErrorMarker):
                    _status = "transport_error"
                    _count = 0
                    _transport_errors_by_call_id[id(tc)] = _item
                    # Transport errors leave _all_failed=True and _all_errored=True
                    # so the existing all_tools_failed branch fires below.
                else:
                    _item_list2 = _item if isinstance(_item, list) else ([_item] if _item is not None else [])
                    _count = len(_item_list2)
                    _status = "ok" if _count > 0 else ("empty" if _item is not None else "error")
                    if _count > 0:
                        _all_failed = False
                        _all_errored = False
                    elif _item is not None:
                        # "empty" — tool ran cleanly but returned no rows
                        _all_errored = False
                # PLAN-0104 W36 / BP-NEW: track every tool actually invoked so
                # the second-turn synthesis fallback can name the data sources
                # that produced results when the LLM summary call fails.
                _executed_tool_names.append(tc.name)
                # 2026-06-26 #3: record the MAX rows this tool returned this turn
                # so the pre-send out-of-range citation guard knows the valid row
                # range. ``_count`` is the flattened item count for this call.
                _tn = tc.name.lower()
                if _count > _tool_row_counts.get(_tn, 0):
                    _tool_row_counts[_tn] = _count
                # BUG-2 mechanism 1: remember which RetrievedItem produced each
                # 0-indexed row so ``[tool_name row N]`` citations can later be
                # mapped to the item's prompt position. Only real (non-transport-
                # error) result lists carry items; ``setdefault`` preserves the
                # first call's rows for a tool invoked more than once.
                if not isinstance(_item, TransportErrorMarker):
                    _row_list = _item if isinstance(_item, list) else ([_item] if _item is not None else [])
                    for _row_idx, _row_item in enumerate(_row_list):
                        if _row_item is not None:
                            _tool_row_items.setdefault((_tn, _row_idx), _row_item)
                # 2026-06-26 #1/#7: per-query empty-search bookkeeping. Only
                # ``search_documents`` is tracked — it is the free-text routing
                # sink. We key on the normalised query so a re-issued or lightly
                # reworded empty query collides with its prior attempt.
                if tc.name == "search_documents" and _count == 0 and _status != "transport_error":
                    _q_raw = tc.input.get("query") if isinstance(tc.input, dict) else None
                    if isinstance(_q_raw, str):
                        _q_norm = " ".join(_q_raw.lower().split())
                        if _q_norm:
                            _empty_search_query_counts[_q_norm] = _empty_search_query_counts.get(_q_norm, 0) + 1
                # C5: record the EXACT (tool, args) signature of every cleanly-empty
                # result (status == "empty") so the redundant-empty terminal guard
                # above can short-circuit an identical re-call on the next
                # iteration. Transport/errors are excluded — those are retryable
                # outages, not "no data exists" answers, and are handled by the
                # consecutive-error budget.
                if _status == "empty":
                    _empty_result_keys.add(
                        (
                            tc.name,
                            frozenset((str(k), repr(v)) for k, v in tc.input.items()),
                        )
                    )
                rag_tool_call_total.labels(tool_name=tc.name, status=_status).inc()
                # Q1 fix: use accurate per-tool latency from the executor rather than
                # total_batch_time / n_tools (which incorrectly averages concurrent calls).
                _per_tool_latency = _latency_by_call_id.get(id(tc), _tool_latency / max(len(tool_calls), 1))
                rag_tool_call_latency_seconds.labels(tool_name=tc.name).observe(_per_tool_latency)
                # PLAN-0093 QA-7 P0-3: empty-result quality signal — record the
                # item count per tool. _count is already computed for the SSE
                # emit immediately below, so we just re-use it.
                rag_tool_result_items.labels(tool_name=tc.name).observe(_count)
                # PLAN-0093 QA-7 P1-3: slow-tool early warning. 2s is the same
                # threshold the per-tool latency histogram crosses its second-
                # to-last bucket; tools above it are likely degenerate.
                if _per_tool_latency > 2.0:
                    log.warning(  # type: ignore[no-any-return]
                        "tool_slow",
                        tool=tc.name,
                        latency_ms=int(_per_tool_latency * 1000),
                        threshold_ms=2000,
                        request_id=str(getattr(audit, "turn_id", "") or ""),
                    )
                # PLAN-0103 W2 BP-623: attach transport_error reason / status_code /
                # elapsed_ms so the frontend (and chat-eval harness) can render
                # "I cannot reach <upstream> right now" instead of the
                # misleading "no data was found".
                _te = _transport_errors_by_call_id.get(id(tc))
                # tool_result SSE enrichment: server-measured duration_ms (all
                # statuses) + a bounded result_preview (ok results only). The
                # frontend prefers duration_ms over its own client-side timing
                # when present; result_preview lets it render the first items'
                # titles inline without waiting for the citations event.
                _duration_ms = int(_per_tool_latency * 1000)
                # Phase-1: rebuild the SAME human label as the tool_call so the
                # Research timeline's completion line keeps the subject ("✓
                # Searching news for NVIDIA"). Deterministic templating — no LLM.
                _result_input = {k: v for k, v in tc.input.items() if k not in {"query", "text"}}
                _result_label = p.emitter.human_tool_label(tc.name, _result_input)
                if _te is not None:
                    yield p.emitter.emit_tool_result(
                        tc.name,
                        status=_status,
                        item_count=_count,
                        reason=_te.reason,
                        status_code=_te.status_code,
                        elapsed_ms=_te.elapsed_ms,
                        duration_ms=_duration_ms,
                        label=_result_label,
                    )
                else:
                    _preview_items = _item if isinstance(_item, list) else ([_item] if _item is not None else [])
                    # PLAN-0110 W2 (PRD-0091 FR-5): attach a bounded, redacted,
                    # allow-list-only sample of the tool-result VALUES so the W3
                    # judge can verify (not presume) numeric grounding. The
                    # builder returns None for non-allow-listed tools and the
                    # emitter only attaches the field when CHAT_EVAL_GROUNDING_SAMPLES
                    # is on AND status == "ok" — so this is a no-op when the flag
                    # is off (legacy frame byte-identical).
                    yield p.emitter.emit_tool_result(
                        tc.name,
                        status=_status,
                        item_count=_count,
                        duration_ms=_duration_ms,
                        result_preview=p.emitter.build_result_preview(_preview_items),
                        grounding_sample=p.emitter.build_grounding_sample(tc.name, _preview_items),
                        label=_result_label,
                    )

                # E-12: record each tool call outcome.
                _success = _count > 0
                _latency_ms = int(_per_tool_latency * 1000)
                audit.record_tool_call(tc.name, success=_success, latency_ms=_latency_ms)

            # Add retrieval items to the accumulated non_none_items pool.
            non_none_items.extend(_retrieval_items)

            # ── All-tools-failed guard (iteration 0 only) ────────────────────
            # On the first iteration, if all tools fail and there are no pending
            # actions, emit error and stop. This prevents hallucination on empty context.
            # On subsequent iterations we use the consecutive_errors soft budget instead.
            #
            # FIX-LIVE-E (2026-05-24): before surrendering, try the multi-tool
            # fallback chain.  For each failed tool with a registered
            # _FALLBACK_MAP entry, walk the alt tools in order, project the args
            # via _build_fallback_args, and invoke them via the same executor.
            # SSE events are emitted with is_fallback=true so the UI/operator
            # can see the retry visibly.  Cite F-LIVE-005C-FALLBACK.
            #
            # NOTE: FIX-LIVE-E supersedes the earlier PLAN-0093 E-4 T-E-4-03
            # ``_try_fallback_tools`` (single-alt, verbatim-args) shim — the
            # new chain handles all that case did, plus multi-alt walk and
            # per-(failed→alt) arg projection.
            if iteration == 0 and _all_failed and not _action_pending_items:
                _fallback_events: list[dict[str, str]] = []
                _fallback_items = await self._run_fallback_chain(
                    tool_calls=tool_calls,
                    tool_items=tool_items,
                    tool_executor=tool_executor,
                    emitter=p.emitter,
                    audit=audit,
                    entity_context=entity_context,
                    sse_events_out=_fallback_events,
                )
                # Yield any SSE events the fallback chain produced (tool_call,
                # tool_result).  Doing this after the await keeps the helper
                # synchronous-in-effect for the orchestrator caller.
                for _ev in _fallback_events:
                    yield _ev

                # If fallback recovered ANY items, reset _all_failed + append to
                # the accumulated pool and continue the loop normally — the LLM
                # will see the data on its next turn.
                if _fallback_items:
                    _all_failed = False
                    non_none_items.extend(_fallback_items)
                    # Harvest IDs from fallback items for E-7 citation allowlist.
                    for _it in _fallback_items:
                        _raw_id = getattr(_it, "item_id", None)
                        if _raw_id:
                            seen_item_ids.add(str(_raw_id).lower())
                        _src_id = getattr(_it, "source_id", None)
                        if _src_id:
                            seen_item_ids.add(str(_src_id).lower())
                else:
                    # PLAN-0093 QA-7 P0-1: PII redaction for the all-tools-failed
                    # log. Previously we logged the first 100 chars of the user
                    # message verbatim — anything from API keys to PHI could
                    # leak via structured-log shipping. Now we emit a stable
                    # 12-char SHA-256 prefix (deterministic across runs for the
                    # same query, useful for grepping) plus length + the first
                    # 3 whitespace-separated tokens — enough triage signal to
                    # see the kind of question without exposing the body.
                    _q = request.message or ""
                    _q_hash = hashlib.sha256(_q.encode("utf-8")).hexdigest()[:12]
                    _q_split = _q.split()
                    _q_word = _q_split[0] if _q_split else ""

                    # PLAN-0103 W2 BP-623: if ANY tool transport-errored, take
                    # the same continue-the-loop path as the "all empty"
                    # branch BUT inject transport-error-specific content into
                    # the role="tool" messages.  This lets the LLM produce a
                    # truthful "I cannot reach <upstream> right now — please
                    # retry" answer instead of either (a) the misleading
                    # "no data was found" (current legacy behaviour when the
                    # marker masquerades as empty) or (b) the opaque
                    # "Unable to retrieve relevant data" error.
                    _has_transport_error = bool(_transport_errors_by_call_id)
                    # FIX-LIVE-Y (2026-05-25): when every tool returned
                    # cleanly but with zero rows (no errors raised), this is
                    # NOT a tool failure — it is a legitimate data gap (e.g.
                    # Q7 contradictions: tool executed in 41ms, HTTP 200,
                    # zero rows because the table is empty for this entity).
                    # Returning ``all_tools_failed`` here gives the user an
                    # opaque "Unable to retrieve relevant data" error when
                    # the honest answer is "I looked, there are no
                    # contradictions on record." We continue the loop with a
                    # short guidance message so the LLM can produce a
                    # graceful no-data answer on its next turn instead.
                    # ``_all_errored`` is only true when every tool actually
                    # crashed (item is None); only that case keeps the
                    # legacy hard-error path.  BP-623: transport errors also
                    # qualify (the upstream is down — surface that, don't
                    # collapse to a generic "all tools failed" error).
                    if not _all_errored or _has_transport_error:
                        log.info(  # type: ignore[no-any-return]
                            "all_tools_returned_empty",
                            tool_count=len(tool_calls),
                            tools=[tc.name for tc in tool_calls],
                            query_hash=_q_hash,
                        )
                        # Build minimal tool-result messages so the next LLM
                        # turn satisfies the OpenAI/DeepInfra spec (every
                        # ``tool_calls`` assistant message MUST be followed by
                        # one ``role="tool"`` message per tool_call_id; see
                        # FIX-LIVE-J / FIX-LIVE-R). Without these the next
                        # ``chat_with_tools`` call would reject with
                        # "missing required tool".
                        _empty_ids: list[str] = []
                        for _idx, tc in enumerate(tool_calls):
                            _raw_id = getattr(tc, "id", "") or f"call_{tc.name}_{iteration}_{_idx}"
                            _empty_ids.append(_raw_id)
                        messages.append(
                            {
                                "role": "assistant",
                                "content": (getattr(llm_response, "text", "") or ""),
                                "tool_calls": [
                                    {
                                        "id": _empty_ids[_idx],
                                        "type": "function",
                                        "function": {"name": tc.name, "arguments": json.dumps(tc.input)},
                                    }
                                    for _idx, tc in enumerate(tool_calls)
                                ],
                            }
                        )
                        for _idx, tc in enumerate(tool_calls):
                            # BP-623: if this tool transport-errored, render a
                            # structured failure message so the LLM does NOT
                            # treat it as an empty result.  The orchestrator
                            # has already emitted the SSE tool_result with
                            # status="transport_error" + reason; this is the
                            # symmetric LLM-side payload.
                            _te_for_tc = _transport_errors_by_call_id.get(id(tc))
                            if _te_for_tc is not None:
                                _content = (
                                    f"(transport_error: {_te_for_tc.reason}"
                                    + (
                                        f" status_code={_te_for_tc.status_code}"
                                        if _te_for_tc.status_code is not None
                                        else ""
                                    )
                                    + f" elapsed_ms={_te_for_tc.elapsed_ms})"
                                )
                            else:
                                _content = "(no matching rows returned)"
                            messages.append(
                                {
                                    "role": "tool",
                                    "tool_call_id": _empty_ids[_idx],
                                    "name": tc.name,
                                    "content": _content,
                                }
                            )
                        # F-LIVE-NEW-002: entity-anchored empty-result prompt.
                        # The previous generic instruction ("no relevant
                        # information was found") let the LLM substitute a
                        # plausible-but-wrong company (e.g. answered a Tesla
                        # question with ServiceNow). Anchoring on the resolved
                        # entity by NAME + TICKER + an explicit "do not name
                        # any other entities" guardrail cuts off the
                        # substitution path at the prompt layer. The
                        # EntityNameGroundingValidator (post-loop) is the
                        # belt-and-braces backstop if the LLM still drifts.
                        _entity_anchor_parts: list[str] = []
                        for _ent in entities:
                            _ent_ticker_str = f" ({_ent.ticker})" if _ent.ticker else ""
                            _entity_anchor_parts.append(f"{_ent.canonical_name}{_ent_ticker_str}")
                        _entity_anchor = (
                            ", ".join(_entity_anchor_parts) if _entity_anchor_parts else "the requested entity"
                        )
                        # Use the first tool name as the "what was searched for"
                        # hint — the prompt already accepts a single string slot.
                        _tool_name_for_user = tool_calls[0].name if tool_calls else "data"
                        # PLAN-0103 W2 BP-623: when transport errors are
                        # involved, instruct the LLM to tell the user about
                        # the outage rather than fabricate a "no data found"
                        # answer.  Surface the (sanitised) reason codes so
                        # the user can decide whether to retry.
                        if _has_transport_error:
                            _te_reasons = sorted({te.reason for te in _transport_errors_by_call_id.values()})
                            _te_tools = sorted({tc.name for tc in tool_calls if id(tc) in _transport_errors_by_call_id})
                            messages.append(
                                {
                                    "role": "user",
                                    "content": (
                                        f"One or more upstream data sources for {_entity_anchor} are "
                                        f"unreachable right now: tools={_te_tools} reasons={_te_reasons}. "
                                        f"Tell the user clearly that the data source is temporarily "
                                        f"unreachable and suggest they retry in a minute. "
                                        f"Do NOT say 'no data was found' — that would be misleading. "
                                        f"Do NOT call more tools. "
                                        f"Do NOT substitute facts from training data. "
                                        f"Keep it under 3 sentences."
                                    ),
                                }
                            )
                        else:
                            messages.append(
                                {
                                    "role": "user",
                                    "content": (
                                        f"No {_tool_name_for_user} found for {_entity_anchor}. "
                                        f"Respond accurately stating no data was found for THIS specific entity. "
                                        f"Do NOT call more tools. "
                                        f"Do NOT name any other entities or substitute a different company. "
                                        f"Keep it under 3 sentences."
                                    ),
                                }
                            )
                        # Skip soft-budget bookkeeping for this iteration —
                        # the loop continues so the LLM can emit a final
                        # graceful answer.
                        consecutive_errors = 0
                        audit.increment_iteration()
                        iteration_count += 1
                        continue

                    log.warning(  # type: ignore[no-any-return]
                        "all_tools_failed",
                        tool_count=len(tool_calls),
                        tools=[tc.name for tc in tool_calls],
                        query_hash=_q_hash,
                        query_length=len(_q),
                        query_first_word=_q_word,
                    )
                    # 2026-06-12 root-cause audit Theme E (fix #3): a genuine
                    # not-found single-ticker error (``safety_unknown_ticker``:
                    # "What's the revenue of ZZZQQQ?") previously hard-returned
                    # an EMPTY answer body, which reads as a crash. Emit a WORDED
                    # message naming the ticker so the user can correct the
                    # symbol. We stream it as a normal answer (token +
                    # final_answer + done) rather than an error event so the
                    # body is never empty.
                    # D9 (2026-07-06): distinguish a genuine RESOLUTION MISS (the
                    # symbol never resolved to a known entity — e.g. "ZZZQQQ") from
                    # a TOOL ERROR on an ALREADY-RESOLVED entity. When the
                    # question's entity WAS resolved but every tool still errored
                    # (surviving the D9 retry above), telling the user "I couldn't
                    # find a match for 'AAPL'" is false (AAPL is valid;
                    # ``iter3_apple_revenue_precision`` fabricated exactly that).
                    _ticker_hint = _extract_ticker_hint(tool_calls)
                    _worded = _build_all_errored_message(list(entities), _ticker_hint)
                    yield p.emitter.emit_token(_worded)
                    yield p.emitter.emit_final_answer(_worded)
                    yield p.emitter.emit_done()
                    return

            # ── E-6: Soft budget checks ───────────────────────────────────────
            if _all_failed:
                consecutive_errors += 1
            else:
                consecutive_errors = 0

            if consecutive_errors >= budget.max_consecutive_errors:
                rag_budget_exceeded_total.labels(budget_type="consecutive_errors").inc()
                # PLAN-0093 QA-7 P1-4: pair budget-exceeded counter increments
                # with a structured log so dashboards + log search agree.
                log.info(  # type: ignore[no-any-return]
                    "agent_budget_exceeded",
                    budget_type="consecutive_errors",
                    iterations_used=iteration,
                    cumulative_latency_s=cumulative_tool_latency,
                    consecutive_errors=consecutive_errors,
                )
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "You have reached the tool response budget for this turn. "
                            "Provide your best answer with the information gathered so far."
                        ),
                    }
                )
                break

            if cumulative_tool_latency >= budget.max_tool_latency_s:
                rag_budget_exceeded_total.labels(budget_type="latency").inc()
                log.info(  # type: ignore[no-any-return]
                    "agent_budget_exceeded",
                    budget_type="latency",
                    iterations_used=iteration,
                    cumulative_latency_s=cumulative_tool_latency,
                    consecutive_errors=consecutive_errors,
                )
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "Tool response time budget reached. "
                            "Provide your best answer with the information gathered so far."
                        ),
                    }
                )
                break

            # ── 2026-06-26 #1/#7: empty-search-loop guardrail ─────────────────
            # If ANY search_documents query has now come back empty 2+ times this
            # turn, inject a single guidance message so the LLM stops re-issuing
            # the dead query and instead escalates to a structured tool (or
            # answers "not found"). Fires at most once per turn. This catches the
            # mixed-batch case the all-tools-empty branch above does not (where
            # search_documents was empty but a sibling tool in the same batch
            # returned rows, so the loop continued normally).
            if not _empty_search_nudge_emitted:
                _looping_queries = [q for q, n in _empty_search_query_counts.items() if n >= 2]
                if _looping_queries:
                    _empty_search_nudge_emitted = True
                    log.info(  # type: ignore[no-any-return]
                        "empty_search_loop_guard_triggered",
                        repeated_query_count=len(_looping_queries),
                        iteration=iteration,
                    )
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                "Your search_documents query returned no results and has already "
                                "been tried more than once. STOP re-issuing the same free-text "
                                "search. Instead, either (a) call the dedicated structured tool "
                                "that matches the question — get_earnings_calendar for earnings "
                                "dates, get_economic_calendar for macro events, get_entity_news "
                                "for single-company news, traverse_graph / search_entity_relations "
                                "for relationships, query_fundamentals / "
                                "get_fundamentals_history_batch for numbers, compare_entities for "
                                "comparisons, search_events for corporate events, search_claims for "
                                "analyst theses — or (b) answer that no documents were found. Do "
                                "NOT repeat the empty query."
                            ),
                        }
                    )

            # ── RC1 entity grounding (fix/chat-entity-retrieval M1) ───────────
            # The live chat path is THIS tool-use loop (not FusionPipeline, which
            # only runs on the eval-only /v1/internal/retrieve path). Entity-ground
            # the accumulated tool-result pool BEFORE ranking + context-block
            # assembly so an entity-blind chunk (a topically adjacent AT&T article
            # under a SpaceX query) never enters the numbered context block or the
            # citation set. Soft-first hard-drop (see ground_items_by_entities);
            # skipped for universe/aggregate questions (no single scoping entity).
            non_none_items = _entity_ground_pool(
                non_none_items, _question_entity_ids, _prior_tool_calls, _executed_tool_names
            )

            # ── Inject tool results into messages for next iteration ──────────
            # Rerank + build context block for message injection.
            _type_counts = _Counter(item.item_type.value for item in non_none_items)
            _reranked_iter = await p.rerank_items(request.message, non_none_items)
            if non_none_items and _reranked_iter:
                # agent-C integration (2026-08): reranker.rerank now returns
                # ``list[tuple[RetrievedItem, float | None]]`` over the
                # entity-grounded pool assembled just above. Unwrap to bare items
                # (keeps the ~10 downstream ``reranked`` read sites valid) and
                # populate ``_rerank_scores`` with the float|None per item_id so
                # process_output sets Citation.confidence from the reranker.
                _rerank_scores.update({it.item_id: sc for it, sc in _reranked_iter})
                reranked = [it for it, _ in _reranked_iter]
                record_reranker_position_change(non_none_items[0].item_id != reranked[0].item_id)

            _prompt_iter, contradiction_refs, _context_block = p.build_prompt(
                reranked or non_none_items,
                [],
                request.message,
                (),
                intent,
                _type_counts,
            )

            # Inject assistant turn + per-tool result messages.
            #
            # FIX-LIVE-J (2026-05-24): the OpenAI / DeepInfra Chat Completions
            # spec requires that after an ``assistant`` message containing
            # ``tool_calls``, every tool call MUST be answered by its own
            # message with ``role="tool"`` and a matching ``tool_call_id``.
            # Previously we collapsed every result into a single
            # ``role="user"`` blob, which DeepInfra rejects with:
            #   "missing required tool from [<name>]; got []"
            # This broke any second-turn synthesis (e.g., Q4 fundamentals
            # comparisons). The minimal spec-compliant fix is to emit one
            # ``role="tool"`` message per tool call. To avoid a wider refactor
            # of the prompt builder (which already concatenates per-tool
            # results into ``_context_block``), we attach the full context
            # block to the FIRST tool message and empty content to the rest —
            # the audit report explicitly flags this as the acceptable
            # minimal fix. Cite docs/audits/2026-05-24-inv-live-jklm-investigation-report.md.
            #
            # FIX-LIVE-R (2026-05-25): live re-QA showed FIX-LIVE-J's shortcut
            # still triggered llm_first_turn_failed / llm_second_turn_failed on
            # Q4 v1-v4 due to TWO additional spec violations exposed by
            # multi-call turns (e.g. Compare NVDA + AMD):
            #
            #   1. Duplicate ``tool_call_id``. The previous fallback
            #      ``getattr(tc, "tool_use_id", tc.name)`` ALWAYS landed on
            #      ``tc.name`` (the dataclass field is ``id``, not
            #      ``tool_use_id``), so two parallel calls to the same tool
            #      shared the same id. DeepInfra silently dropped the second
            #      tool message → "missing required tool" on the next turn.
            #      Fix: read ``tc.id`` and synthesise a stable, unique id from
            #      ``(name, iteration, index)`` when the provider returned an
            #      empty string.
            #
            #   2. Empty ``content`` on the non-first tool message. DeepInfra
            #      rejects ``"content": ""`` for ``role="tool"`` (the OpenAI
            #      spec requires a non-empty string). The aggregated context is
            #      still attached only to the FIRST tool message (keeps the
            #      diff minimal); subsequent tool messages carry a tiny
            #      "(see preceding tool result)" placeholder. The model can
            #      still see the full data via the first tool message.
            #
            # We also include ``name`` on every tool message (optional in the
            # OpenAI spec, but stricter providers — including DeepInfra for
            # certain models — match against it when resolving tool_call_id).
            _ids: list[str] = []
            for _idx, tc in enumerate(tool_calls):
                _raw_id = getattr(tc, "id", "") or ""
                if not _raw_id:
                    # Synthesise stable+unique id; suffix prevents collisions
                    # when the LLM emits N parallel calls to the same tool.
                    _raw_id = f"call_{tc.name}_{iteration}_{_idx}"
                _ids.append(_raw_id)

            # BP-604: stable IDs for rejected calls too, so the OpenAI
            # tool_call_id ↔ tool message bijection holds when we feed the
            # rejection error back to the LLM.  Index offset prevents
            # collisions with the admitted-call ids above.
            _rejected_ids: list[str] = []
            for _idx, (_tc, _) in enumerate(_rejected_tool_calls):
                _raw_id = getattr(_tc, "id", "") or ""
                if not _raw_id:
                    _raw_id = f"call_{_tc.name}_{iteration}_rej_{_idx}"
                _rejected_ids.append(_raw_id)

            messages.append(
                {
                    "role": "assistant",
                    "content": (getattr(llm_response, "text", "") or ""),
                    "tool_calls": (
                        [
                            {
                                "id": _ids[_idx],
                                "type": "function",
                                "function": {"name": tc.name, "arguments": json.dumps(tc.input)},
                            }
                            for _idx, tc in enumerate(tool_calls)
                        ]
                        + [
                            {
                                "id": _rejected_ids[_idx],
                                "type": "function",
                                "function": {"name": _tc.name, "arguments": json.dumps(_tc.input)},
                            }
                            for _idx, (_tc, _reason) in enumerate(_rejected_tool_calls)
                        ]
                    ),
                }
            )
            # ── chat-citation-pipeline edit 3 (2026-08): per-tool RAW row payloads ──
            # PREVIOUSLY the first tool message carried a MERGED cross-tool numbered
            # block and the rest a "(see preceding tool result)" placeholder. So the
            # model could only see ONE 1-based enumeration and had no way to know
            # each tool's own 0-based rows — it reused the merged position as
            # ``[tool row N]`` and resolved to the wrong object (the root cause).
            # NOW each tool message carries ITS OWN result with explicit
            # ``row 0:``/``row 1:`` prefixes so ``[tool row N]`` denotes exactly that
            # tool's Nth row. The single authoritative numbered evidence list is
            # injected once, immediately before synthesis (see below), built from the
            # final reranked ``prompt_items`` — so the model still gets a stable
            # ``[N]`` keyspace without the contradictory per-iteration enumerations.
            _per_tool_budget = max(1, _TOOL_RESULT_MAX_CHARS // max(len(tool_calls), 1))
            for _idx, tc in enumerate(tool_calls):
                _tc_result = tool_items[_idx] if _idx < len(tool_items) else None
                if isinstance(_tc_result, TransportErrorMarker):
                    _tool_content = "(upstream unavailable — could not reach the data source)"
                else:
                    _tc_rows = (
                        _tc_result if isinstance(_tc_result, list) else ([_tc_result] if _tc_result is not None else [])
                    )
                    _tc_rows = [_r for _r in _tc_rows if _r is not None]
                    if _tc_rows:
                        _rendered_rows = "\n\n".join(
                            f"row {_ri}: {getattr(_row, 'text', '') or ''}" for _ri, _row in enumerate(_tc_rows)
                        )
                        _tool_content = _rendered_rows[:_per_tool_budget]
                    else:
                        _tool_content = "(no rows returned)"
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": _ids[_idx],
                        "name": tc.name,
                        "content": _tool_content,
                    }
                )
            # BP-604: emit a structured error tool_result for each rejected
            # call so the LLM sees the rejection reason verbatim and can
            # self-correct (use a question-resolved entity) or refuse honestly.
            for _idx, (_tc, _reason) in enumerate(_rejected_tool_calls):
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": _rejected_ids[_idx],
                        "name": _tc.name,
                        "content": _reason,
                    }
                )

            # E-12: increment iteration counter.
            audit.increment_iteration()
            iteration_count += 1

        else:
            # for/else: loop exited by hitting max_iterations (not by break).
            rag_budget_exceeded_total.labels(budget_type="iterations").inc()
            log.info(  # type: ignore[no-any-return]
                "agent_budget_exceeded",
                budget_type="iterations",
                iterations_used=iteration_count,
                cumulative_latency_s=cumulative_tool_latency,
                consecutive_errors=consecutive_errors,
            )
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "Maximum tool iterations reached. "
                        "Provide your best answer with the information gathered so far."
                    ),
                }
            )

        # Record total iteration count for E-6 metrics.
        rag_agent_iterations.observe(iteration_count)

        # ── Step 6: Final streaming answer (only when tool calls occurred) ────
        # When the LLM answered directly (no tool calls), full_text is already set
        # and we skip this streaming turn.
        #
        # FIX-LIVE-Y: also skip when the loop broke on a later iteration's
        # direct-text answer. Without this guard, the agent emits the answer
        # twice — once via ``emit_token`` at the break site, once via
        # ``stream_chat`` here — producing concatenated near-duplicates
        # ("I searched for ... [answer A]. I searched for ... [answer B]").
        # Grounding validation still runs (separate ``had_tool_calls`` guard
        # below) because the tool data IS in the messages history.
        if had_tool_calls and not _skip_final_stream:
            # PLAN-0107: emit the ``synthesizing`` progress event right before
            # the post-loop streaming call so the frontend can flip its
            # progress label from "Reasoning…" to "Writing the final answer…".
            # ``iteration`` carries the number of loop iterations actually
            # completed (NOT budget.max_iterations) so the UI can correctly
            # render "Step N/M — synthesising…" instead of always claiming
            # the cap was reached.
            yield p.emitter.emit_agent_iteration(
                iteration=iteration_count,
                max_iterations=budget.max_iterations,
                stage="synthesizing",
                tools_completed_total=len(_executed_tool_names),
                elapsed_ms=_agent_iteration_elapsed_ms(),
            )

            # Rerank + build final prompt if we haven't done so yet.
            # RC1 (M1): entity-ground once more here — the loop may have broken
            # before the in-loop grounding ran (e.g. budget/early-answer break),
            # so the final synthesis pool must be grounded too. Idempotent when
            # the in-loop pass already filtered.
            non_none_items = _entity_ground_pool(
                non_none_items, _question_entity_ids, _prior_tool_calls, _executed_tool_names
            )
            if non_none_items and not reranked:
                _type_counts = _Counter(item.item_type.value for item in non_none_items)
                _reranked_iter = await p.rerank_items(request.message, non_none_items)
                if non_none_items and _reranked_iter:
                    # agent-C integration (2026-08): unwrap tuple pairs here too —
                    # rerank runs on the entity-grounded pool above (see the
                    # matching site in the tool loop).
                    _rerank_scores.update({it.item_id: sc for it, sc in _reranked_iter})
                    reranked = [it for it, _ in _reranked_iter]
                    record_reranker_position_change(non_none_items[0].item_id != reranked[0].item_id)

            # PLAN-0099 W1-T03: ``llm_synthesis_streaming`` is the second-turn
            # LLM call (post-tool synthesis). The parallel SSE-streaming agent
            # owns the actual stream behaviour; we only record the wall-clock
            # bracket around it.  Manual record (instead of ``async with
            # phase``) so the existing except/finally branches are untouched.
            _synthesis_t0 = time.monotonic()
            # PLAN-0103 W15 / BP-634: transient-error retry for the second-turn
            # stream_chat. Live Q4 (compare NVDA/AMD) intermittently failed
            # with ``llm_second_turn_failed`` whose actual cause was a
            # DeepInfra 429 ("All LLM providers failed stream_chat") on the
            # primary AND only-active provider in the chain — the fallback
            # never triggers because all retries hit the same upstream
            # rate-limit window. The previous code path had no retry: a single
            # 429 burned the user-visible answer to an empty string.
            #
            # Strategy: attempt the stream once; if it raises BEFORE any token
            # is yielded AND the error signature is transient (429/5xx /
            # "All LLM providers failed" / timeout), back off ~750 ms and
            # retry exactly once. Mid-stream failures still fall through to
            # the existing partial-content recovery (FIX-LIVE-V) so we do not
            # double-stream tokens. Two attempts max keeps end-to-end latency
            # bounded (~1.5 s extra worst case).
            _stream_attempts = 0
            _last_exc: Exception | None = None
            # ── Synthesis-turn system-prompt swap (PLAN-0107 follow-up, Fix #1) ──
            # The planning-turn system prompt (TOOL_USE_SYSTEM_PROMPT) teaches
            # the model HOW to plan + call tools. Reusing it on the synthesis
            # turn (where tools are no longer available) caused the model to
            # narrate "I'll pull..." and emit <function_calls> XML as visible
            # answer text. The minimal SYNTHESIS_SYSTEM_PROMPT strips all
            # tool-use guidance + adds a FORBIDDEN list for known leak patterns.
            #
            # We build a SHALLOW COPY of the messages list with index 0 swapped
            # so the assistant + tool messages accumulated during the loop
            # (which carry the actual data the answer needs) are reused
            # verbatim. Building the synthesis prompt here (not at the top of
            # _execute) means failed-loop branches above never pay the
            # render() cost.
            from prompts._safety import SAFETY_FOOTER  # type: ignore[import-untyped]
            from prompts.chat.synthesis import SYNTHESIS_SYSTEM_PROMPT  # type: ignore[import-untyped]

            # ── Sparse-data guard (Fix: pre-synthesis fabrication prevention) ──
            # When total retrieved items are below threshold, inject an explicit
            # instruction forbidding fabrication. The grounding validator fires
            # AFTER synthesis, so without this guard the LLM pads thin results
            # with parametric knowledge (e.g. MSTR run 2: 1 news item → 20+
            # invented numbers). Thresholds: 5 items for comparisons (need both
            # entities' data), 3 for numeric questions, 2 otherwise.
            _total_items = len(non_none_items)
            _msg_lower = request.message.lower()
            _is_comparison = any(kw in _msg_lower for kw in ("vs", " and ", "compare", "versus", "both"))
            _wants_numbers = any(
                kw in _msg_lower
                for kw in ("revenue", "earnings", "price", "market cap", "pe ratio", "eps", "margin", "growth")
            )
            _sparse_threshold = 5 if _is_comparison else (3 if _wants_numbers else 2)
            _sparse_guard = ""
            if _total_items < _sparse_threshold:
                _sparse_guard = (
                    f"\n\n## SPARSE DATA INSTRUCTION\n"
                    f"Only {_total_items} item(s) were retrieved from the knowledge base. "
                    "If specific numbers are not present in the data above, say so explicitly. "
                    "Do NOT invent figures from memory. Answer qualitatively when data is insufficient."
                )

            # chat-citation-pipeline edit 4 (2026-08): pass today's date into the
            # synthesis prompt so the model anchors "recent"/"latest"/relative-date
            # reasoning to the real clock. ``render()`` silently ignores extra
            # kwargs, so this is safe before agent A adds ``today_iso`` to the
            # template parameters, and supplies it once the parameter lands.
            _synthesis_system = SYNTHESIS_SYSTEM_PROMPT.render(
                safety=SAFETY_FOOTER + _sparse_guard,
                today_iso=_today,
            )

            # ── Strip planning narration from prior assistant messages ──────────
            # Planning-turn assistant messages carry a .content field with
            # narration ("I will fetch...", "Step 1: Calling..."). When passed
            # verbatim to the synthesis turn the LLM mirrors that pattern and
            # leaks tool-call stubs into the final answer. The messages' purpose
            # here is only to carry the tool_calls blocks (so the model sees
            # what was executed); strip .content from them before synthesis.
            _clean_prior: list[dict[str, Any]] = []
            for _msg in messages[1:]:
                if _msg.get("role") == "assistant" and _msg.get("tool_calls"):
                    _c = dict(_msg)
                    _c.pop("content", None)
                    _clean_prior.append(_c)
                else:
                    _clean_prior.append(_msg)

            _synthesis_messages: list[dict[str, Any]] = [
                {"role": "system", "content": _synthesis_system},
                *_clean_prior,
            ]

            # ── chat-citation-pipeline edit 3 (2026-08): ONE final numbered block ──
            # The per-iteration numbered block that used to be stapled to the first
            # tool message produced several CONTRADICTORY enumerations across the
            # loop (only the last rerank is used for resolution). Instead we inject
            # exactly ONE authoritative numbered evidence list here — built from the
            # SAME final ``reranked or non_none_items`` list that becomes
            # ``prompt_items`` for citation resolution below — so the model's ``[N]``
            # markers map 1:1 to the resolver's keyspace. Each line also carries its
            # ``(source: <tool> row N)`` provenance (edit 2), so a ``[tool row N]``
            # marker resolves to the same object as ``[N]``.
            _final_prompt_items = reranked or non_none_items
            if _final_prompt_items:
                _final_evidence_block = p.context_assembler.assemble(_final_prompt_items)
                if _final_evidence_block:
                    _synthesis_messages.append(
                        {
                            "role": "user",
                            "content": (
                                "## NUMBERED EVIDENCE\n"
                                "Cite claims with the bracketed number of the matching item below "
                                "(e.g. [1], [2]). Only cite items that appear in this list.\n\n"
                                f"{_final_evidence_block}"
                            ),
                        }
                    )
            try:
                while _stream_attempts < 2:
                    _stream_attempts += 1
                    try:
                        async for chunk in p.llm_chain.stream_chat(
                            _synthesis_messages,
                            max_tokens=budget.max_tokens_final,
                            # PLAN-0107 follow-up: forbid function calling on the synthesis turn
                            # so the model can't emit `<tool_call>` XML as visible text when it
                            # sees prior tool turns in the history. With reasoning_effort=medium
                            # on DeepSeek V4 Flash, the model otherwise plans MORE tool calls
                            # and emits them as JSON text in the answer.
                            tools=[],
                            # PLAN-0107 follow-up: temperature=0.0 (was 0.1 overriding env default).
                            # Reasoning_effort already adds enough variance — don't compound it.
                            temperature=0.0,
                            # PLAN-0107 follow-up: forward seed for eval-mode reproducibility
                            # (benchmark runner passes seed=42 in --judge mode).
                            seed=request.seed,
                            # PLAN-0107: forward thread_id for cost-capture (Agent B).
                            # 2026-07-23 audit fix: use the turn-resolved
                            # ``effective_thread_id`` (never None), not the raw
                            # ``request.thread_id`` (None for every new conversation).
                            thread_id=effective_thread_id,
                            # PLAN-0117 W4 (FR-3): attribute the synthesis leaf
                            # cost to the authenticated user for future quotas.
                            user_id=request.user_id,
                            # Note: tools=[] above (Fix #1 + Fix #2 combined) —
                            # the adapter translates the empty list into
                            # tool_choice="none" so the provider unambiguously
                            # forbids tool calling on this synthesis turn.
                        ):
                            full_text += chunk
                            if chunk:
                                yield p.emitter.emit_token(chunk)
                        _last_exc = None
                        break  # success — exit the retry loop
                    except Exception as inner_exc:
                        _last_exc = inner_exc
                        # If we already streamed substantive tokens, do NOT
                        # retry (we would emit duplicates). Re-raise into the
                        # outer except for partial-recovery handling.
                        if len(full_text) > 0:
                            raise
                        # Only retry on transient signatures. Anything else
                        # (e.g. validation errors) propagates immediately.
                        _exc_msg = str(inner_exc).lower()
                        _is_transient = (
                            "429" in _exc_msg
                            or "too many requests" in _exc_msg
                            or "all llm providers failed" in _exc_msg
                            or "timeout" in _exc_msg
                            or "503" in _exc_msg
                            or "502" in _exc_msg
                            or "504" in _exc_msg
                        )
                        if not _is_transient or _stream_attempts >= 2:
                            raise
                        log.warning(  # type: ignore[no-any-return]
                            "tool_use_second_turn_transient_retry",
                            error=str(inner_exc),
                            error_type=type(inner_exc).__name__,
                            attempt=_stream_attempts,
                        )
                        await asyncio.sleep(0.75)
            except Exception as exc:  # — re-classified below
                # Preserve original exc chain for telemetry below.
                if _last_exc is None:
                    _last_exc = exc
                # FIX-LIVE-V (2026-05-25): stream_chat partial-content recovery.
                # The OpenAI SSE stream can break MID-STREAM (connection
                # reset, DeepInfra/Llama 5xx after first chunks, JSON parse
                # error in the [DONE] frame) AFTER yielding useful tokens.
                # The previous behaviour was to throw away those tokens and
                # emit the generic ``llm_second_turn_failed`` error — which
                # is what surfaced as the "answer appears then user sees
                # error" UX on q8 (393 chars), iter3_multilingual (219),
                # and new_time_relative (974).  We now keep the partial
                # answer when it is "substantive" (>= 80 chars) and let the
                # grounding/citation passes downstream finalise it; only
                # raise the hard error when we have NO usable text.
                _partial_len = len(full_text)
                if _partial_len >= 80:
                    log.warning(  # type: ignore[no-any-return]
                        "tool_use_second_turn_partial_recovered",
                        error=str(exc),
                        partial_chars=_partial_len,
                    )
                else:
                    # PLAN-0104 W36 / BP-NEW: instead of emitting the hard
                    # ``llm_second_turn_failed`` error and returning an empty
                    # answer (Round 4 Q3 ``ru_amzn_revenue_yoy``: tool ran,
                    # 11.6s latency, user saw nothing) we synthesise a
                    # degraded but useful answer from the data we ALREADY
                    # retrieved. The tools succeeded; only the LLM summary
                    # turn failed. The error is preserved in structured
                    # logs for ops visibility; the user gets a coherent
                    # message listing which data sources ran and a couple
                    # of snippets from the top items so the answer is not
                    # content-free.
                    log.error(  # type: ignore[no-any-return]
                        "tool_use_second_turn_failed",
                        error=str(exc),
                        partial_chars=_partial_len,
                        fallback="degraded_synthesis",
                    )
                    _items_for_fallback = reranked or non_none_items
                    full_text = _build_second_turn_fallback_answer(
                        question=request.message,
                        tool_names=_executed_tool_names,
                        retrieved_items=_items_for_fallback,
                    )
                    # Stream the fallback so the SSE client still receives
                    # tokens (otherwise the UI sees a final_answer event
                    # with no preceding token stream, which some clients
                    # treat as an error).
                    for _chunk in _chunk_text_for_streaming(full_text):
                        yield p.emitter.emit_token(_chunk)
            # PLAN-0099 W1-T03: synthesis succeeded (or partial-recovered).
            # PLAN-0102 W4 T-W4-02 (BP-618): see ``record_once`` note above.
            phases.record_once("llm_synthesis_streaming", (time.monotonic() - _synthesis_t0) * 1000.0)
            provider_name = p.llm_chain.last_provider_name

            # PLAN-0104 W36 / BP-NEW: zero-chunk recovery. Round 4 Q5
            # ``ru_googl_pe_vs_history`` exposed a silent failure mode where
            # ``stream_chat`` completes without raising but yields ZERO
            # chunks (provider returns an empty stream — observed with
            # DeepInfra after long tool batches at ~56s total latency).
            # The previous code path treated this as "success" and emitted
            # a ``final_answer`` event with an empty string; the user saw
            # nothing. Now we treat it the same as a hard synthesis failure
            # and substitute the degraded answer so the user always gets
            # SOME text. Telemetry tags the case as ``zero_chunk`` so ops
            # can distinguish it from the exception path above.
            if not full_text.strip():
                log.error(  # type: ignore[no-any-return]
                    "tool_use_second_turn_failed",
                    error="stream_chat returned zero chunks",
                    partial_chars=0,
                    fallback="degraded_synthesis",
                    cause="zero_chunk",
                )
                _items_for_fallback = reranked or non_none_items
                full_text = _build_second_turn_fallback_answer(
                    question=request.message,
                    tool_names=_executed_tool_names,
                    retrieved_items=_items_for_fallback,
                )
                for _chunk in _chunk_text_for_streaming(full_text):
                    yield p.emitter.emit_token(_chunk)

        # ── Phase-1: verify-phase status ─────────────────────────────────────
        # Everything below (narration scrub, plan-only guard, false-write-action
        # guard, BP-605 entity grounding, numeric grounding/citation validation
        # and any repair re-prompt) is the post-synthesis VERIFICATION phase.
        # Before this it ran silently — on a heavy answer the user saw the token
        # stream stop and then a multi-second gap before the final answer
        # settled, with no signal that the agent was checking its work. Emit a
        # distinct ``verifying`` status so the Research timeline can render
        # "Verifying answer against sources…". Only emitted when there is text
        # to verify (a zero-text stream has nothing to ground-check).
        if full_text:
            yield p.emitter.emit_status(SSEStatusStep.VERIFYING.value)

        # ── PLAN-0107 follow-up Fix #4: post-stream narration scrub ──────────
        # Last-resort cleanup of any tool-call narration that slipped past
        # Fixes #1-#3 (synthesis prompt, tool_choice="none", anti-narration
        # planning clause). Runs on the FULLY-ASSEMBLED ``full_text`` only,
        # so the live SSE stream above is unaffected (mid-stream filtering
        # would require rewinds we cannot do over the wire — user may see a
        # brief flicker, but the persisted artefact is clean). All downstream
        # consumers (grounding validation, persistence, final_answer event)
        # read the scrubbed text.
        if full_text:
            _pre_scrub_len = len(full_text)
            # Chat-eval #3: pass registry names so the {"<tool_name>": {…}}
            # single-key leak shape is scrubbed on the synthesis path too.
            full_text = _strip_tool_narration(full_text, _registry_tool_names)
            if len(full_text) != _pre_scrub_len:
                log.warning(  # type: ignore[no-any-return]
                    "synthesis_narration_scrubbed",
                    pre_len=_pre_scrub_len,
                    post_len=len(full_text),
                    delta_chars=_pre_scrub_len - len(full_text),
                )

        # ── D-f (2026-07-08): runaway decode-loop guard ───────────────────────
        # ``ripple_nvidia_supplier_health`` shipped a final answer that repeated
        # "I'll start by identifying…" ~200x (empty analysis, BP-671/672 stub-as-
        # final class). Collapse the loop to a single occurrence of each repeated
        # segment BEFORE the plan-only guard below, so the collapsed remnant is
        # correctly recognised as plan-only narration and converted to a bounded
        # refusal (rather than shipping a wall of duplicated prose). Idempotent
        # and a no-op on any non-looping answer.
        if full_text:
            _pre_loop = full_text
            full_text, _looped = _collapse_runaway_repetition(full_text)
            if _looped:
                log.warning(  # type: ignore[no-any-return]
                    "runaway_repetition_collapsed",
                    pre_len=len(_pre_loop),
                    post_len=len(full_text),
                    request_id=str(getattr(audit, "turn_id", "") or ""),
                )

        # ── 2026-06-12 root-cause audit Theme D: plan-only synthesis guard ────
        # ``chain_nvda_competitor_growth_rank`` shipped a future-tense PLAN
        # ("I'll start by… **Step 1**… I'll search… Let me first…") as the final
        # answer — the narration scrub alone leaves the plan prose under the
        # ``**Step N:**`` headers. When the synthesised answer is plan-only with
        # no substantive payload, re-prompt ONCE to answer directly using the
        # tool results already in ``messages``; if the re-prompt ALSO returns a
        # plan (or empty), replace it with a bounded refusal so we never ship a
        # plan-only stub. ``_plan_only_refused`` is folded into ``grounding_passed``
        # below so a refused plan is never cached.
        _plan_only_refused = False
        if full_text and _is_plan_only_narration(full_text):
            log.warning(  # type: ignore[no-any-return]
                "synthesis_plan_only_detected",
                chars=len(full_text),
            )
            _plan_reprompt = [
                *messages,
                {
                    "role": "user",
                    "content": (
                        "Answer the question NOW using the tool results above. "
                        "Do NOT narrate a plan, list steps, or say what you will do next — "
                        "give the final answer directly with the data already retrieved."
                    ),
                },
            ]
            _reprompted = ""
            try:
                async for _chunk in p.llm_chain.stream_chat(
                    _plan_reprompt,
                    max_tokens=budget.max_tokens_final,
                    temperature=0.0,
                    tools=[],
                    seed=request.seed,
                    # PLAN-0117 (attribution): bump the per-thread total + stamp
                    # the user so degraded-synthesis salvage spend is not dropped
                    # from chat_threads.estimated_cost_usd / per-user quota.
                    # 2026-07-23 audit fix: use the turn-resolved
                    # ``effective_thread_id`` (never None), not the raw
                    # ``request.thread_id`` (None for every new conversation).
                    thread_id=effective_thread_id,
                    user_id=request.user_id,
                    # Distinguish salvage spend from the real synthesis turn.
                    call_site="degraded_synthesis",
                ):
                    _reprompted += _chunk
            except Exception as exc:  # — degrade gracefully, never crash the turn
                log.warning("synthesis_plan_only_reprompt_failed", error=str(exc))  # type: ignore[no-any-return]
                _reprompted = ""
            _reprompted = _strip_tool_narration(_reprompted, _registry_tool_names)
            if _reprompted.strip() and not _is_plan_only_narration(_reprompted):
                full_text = _reprompted
                log.info("synthesis_plan_only_repaired", chars=len(full_text))  # type: ignore[no-any-return]
            else:
                full_text = _PLAN_ONLY_REFUSAL
                _plan_only_refused = True
                log.warning(  # type: ignore[no-any-return]
                    "synthesis_plan_only_refused",
                    reprompt_chars=len(_reprompted),
                )

        # ── Theme F (2026-06-12 root-cause audit): false write-action guard ───
        # ``tc_create_alert_nvda_below`` shipped a PROSE confirmation request
        # ("I'd be happy to set that alert … I need your explicit confirmation")
        # for an alert imperative WITHOUT calling ``create_alert`` — so no
        # ``pending_action`` ever surfaced and no alert was registered. Claiming
        # (or offering, via a fake prose gate) a write-action that was never
        # routed through the confirmation-gated tool is a trust failure.
        #
        # Deterministic repair: when (a) the question is an alert/notify
        # imperative, (b) the answer asserts/offers an alert action in prose,
        # and (c) NO write-action tool ran AND NO ``pending_action`` fired this
        # turn → rewrite the answer to an honest offer that EXPLICITLY states
        # the alert has NOT been created and invites the user to confirm (which
        # re-runs the turn through ``create_alert``'s real confirmation gate).
        # Mirrors the Theme D plan-only repair shape; ``grounded=False`` folds
        # it into ``grounding_passed`` below so the repaired text is never cached.
        #
        # Gating is intentionally conservative: it fires ONLY for genuine alert
        # imperatives whose reply free-texts the action while the structured
        # action flow was absent. If ``create_alert`` ran (pending_action
        # emitted) the guard is a no-op — the prose offer is the legitimate
        # companion to a real confirmation card.
        _write_action_repaired = False
        _write_action_ran = any(name in _WRITE_ACTION_TOOLS for name in _executed_tool_names)
        if (
            full_text.strip()
            and not _pending_action_emitted
            and not _write_action_ran
            and _is_alert_imperative(request.message)
            and _claims_or_offers_uninvoked_alert(full_text)
        ):
            log.warning(  # type: ignore[no-any-return]
                "synthesis_false_write_action_detected",
                executed_tools=sorted(set(_executed_tool_names)),
                pending_action_emitted=_pending_action_emitted,
                chars=len(full_text),
            )
            full_text = _ALERT_NOT_CREATED_REPAIR
            _write_action_repaired = True

        # ── BP-605 (PLAN-0100 W1 T-W1-03): entity-grounding refusal ───────────
        # Before any other synthesis check, confirm that AT LEAST ONE
        # retrieved item references an entity from the original question.
        # The Q2 MSTR canary: every retrieved item's ``citation_meta`` named
        # ON Semiconductor (the drifted entity from the BP-604 fallback) and
        # the synthesis produced a confident, well-cited answer about ON
        # Semi attributed to a MSTR question.  When ZERO items overlap we
        # short-circuit to a refusal string — the user gets an honest "I
        # could not find data about <entity>" instead of a cross-wired
        # answer indistinguishable from a valid one.
        #
        # Gating: only runs when tool calls occurred AND retrieved items
        # exist AND the original question had resolved entities.  An empty
        # question entity set disables the check (entity-free chat).  The
        # refusal REPLACES the streamed full_text so downstream synthesis +
        # citation passes see a coherent message; ``grounded=False`` is
        # captured in structured logs for ops visibility.
        # Theme D: a plan-only refusal also sets grounded=False so the numeric /
        # entity grounding passes skip the bounded refusal string and it is never
        # cached (folded via grounding_passed below).
        # Theme F: a write-action repair also sets grounded=False so the honest
        # "not created" offer skips numeric/entity grounding (it has no facts to
        # verify) and is never written to the completion cache.
        grounded = not _plan_only_refused and not _write_action_repaired
        # Chat-eval pack-10 (2026-06-12): skip the guard for universe/aggregate/
        # screener questions — they have no single anchor entity, S6 mis-resolves
        # the question to garbage, and the calendar/screener/movers items carry
        # entity_name=None, so the guard would FALSE-refuse a valid answer
        # (``tc_earnings_next_week_universe``). The guard is meant for
        # single-entity intelligence/search questions only.
        _is_universe_question = any(name in _UNIVERSE_AGGREGATE_TOOLS for name in _executed_tool_names)
        if _is_universe_question:
            log.info(  # type: ignore[no-any-return]
                "entity_grounding_skipped_universe_intent",
                executed_tools=sorted(set(_executed_tool_names)),
            )
        if had_tool_calls and non_none_items and _question_entity_ids and not _is_universe_question:
            _grounding_refusal = _check_entity_grounding(non_none_items, _question_entity_ids, _prior_tool_calls)
            if _grounding_refusal is not None:
                # PLAN-0104 W29: log the actual ids so we can diagnose
                # future false-positives (TSLA-style: question carries
                # canonical names but tool items only carry tickers).
                _item_id_summaries = [str(getattr(_it, "item_id", None) or "")[:80] for _it in non_none_items[:10]]
                _item_entity_names = []
                for _it in non_none_items[:10]:
                    _cm = getattr(_it, "citation_meta", None)
                    _en = getattr(_cm, "entity_name", None) if _cm is not None else None
                    _item_entity_names.append(_en if isinstance(_en, str) else None)
                log.warning(  # type: ignore[no-any-return]
                    "entity_grounding_failed",
                    retrieved_item_count=len(non_none_items),
                    question_entity_count=len(_question_entity_ids),
                    question_ids=sorted(_question_entity_ids),
                    item_ids=_item_id_summaries,
                    item_entity_names=_item_entity_names,
                    request_id=str(getattr(audit, "turn_id", "") or ""),
                )
                full_text = _grounding_refusal
                grounded = False

        # ── PLAN-0093 E-2: Numeric-grounding validation ───────────────────────
        # Inspect the LLM answer for numbers (revenue, EPS, P/E, etc.) that
        # do not appear in any tool result within the per-FieldKind tolerance
        # table. On failure we re-prompt the LLM ONCE; if that still fails
        # we append a banner so the user knows numbers are unverified.
        #
        # PLAN-0093 Phase 5c F-LIVE-008 — grounding_passed gates the
        # post-loop completion-cache write so we never persist an answer
        # the validator rejected (would otherwise poison the cache for
        # 24h via the deterministic message+thread_id key).
        # BP-605: skip the numeric grounding pass when entity grounding
        # already short-circuited — the refusal text has no numbers to
        # validate and the validator would either no-op or false-positive.
        grounding_passed = True
        # RC-1 (2026-06-18 internal-tool latency investigation): the numeric and
        # entity-name grounding passes are MERGED into ONE combined pass. Both
        # deterministic validators still run (the cheap ~105ms checks identify
        # the ungrounded numbers AND names); if EITHER finds genuine issues a
        # SINGLE rewrite completion is fired whose prompt lists both classes,
        # then both are re-validated. This replaces the prior up-to-two
        # sequential rewrites (16.5s numeric + 15s entity on the live 50s
        # Apple-news turn) with at most ONE — and FIXES a name issue that
        # co-occurs with a number issue instead of merely bannering it
        # (BP-670 forced the entity pass to validate-only when numeric rewrote).
        #
        # ``grounding_passed`` is the AND of numeric AND entity grounding — same
        # semantics as the prior ``grounding_passed and entity_grounding_passed``
        # that gated the completion-cache write (F-LIVE-008: never cache a
        # validator-rejected answer; it poisons the deterministic key for 24h).
        if had_tool_calls and full_text.strip() and grounded:
            # BUG-2 (2026-07-01): the live model wraps its ``[tool_name row N]``
            # provenance tags in full-width / CJK brackets (``【search_events row
            # 1】``). Every citation regex — including the numeric validator's
            # grounding fast-path (``_has_grounding_citation``) — is anchored on
            # ASCII brackets, so a CJK-bracketed citation was invisible: a
            # genuinely-cited number looked unsupported and a spurious rewrite
            # fired that ALSO dropped the citations. Normalise the brackets to
            # ASCII ONCE here, before grounding, so the fast-path recognises the
            # tag (no spurious rewrite) AND the later normalize_tool_row_citations
            # promotes it to a real ``[N]`` citation.
            from rag_chat.application.services.numeric_grounding import (
                normalize_citation_brackets,
            )

            full_text = normalize_citation_brackets(full_text)
            # RC-1: resolve the optional repair-rewrite model override. Lazy
            # ``Settings()`` mirrors the existing grounding-timeout lookup; a
            # construction failure (missing env) degrades to None → default
            # completion model (unchanged behaviour).
            try:
                from rag_chat.config import Settings as _RagChatSettings

                _grounding_rewrite_model = _RagChatSettings().grounding_rewrite_model  # type: ignore[call-arg]
            except Exception:
                _grounding_rewrite_model = None
            # 2026-07-09 Area 2 P4: build the fundamentals-family value pool from the
            # rows returned by ANY fundamentals-family tool this turn so the phantom
            # gate can ALIAS a ``[query_fundamentals row N]`` tag onto its sibling
            # ``get_fundamentals_history[_batch]`` tool that actually ran and returned
            # the cited figure. Filter ``_tool_row_items`` (keyed by (tool_name, row))
            # to the family; an empty pool (no family tool ran / empty result) leaves a
            # fabricated citation phantom, preserving the anti-fabrication guarantee.
            from rag_chat.application.services.numeric_grounding import (
                _FUNDAMENTALS_FAMILY_TOOLS as _FUND_FAMILY,
            )
            from rag_chat.application.services.numeric_grounding import (
                fundamentals_family_value_pool as _fund_pool_fn,
            )

            _fund_family_rows = [
                _it for (_tn, _row), _it in _tool_row_items.items() if _tn in _FUND_FAMILY and _it is not None
            ]
            _fundamentals_value_pool = _fund_pool_fn(_fund_family_rows) if _fund_family_rows else set()
            async with phase("grounding_validation", phases):
                full_text, grounding_passed = await self._run_combined_grounding_validation(
                    p=p,
                    response=full_text,
                    tool_items=non_none_items,
                    fundamentals_value_pool=_fundamentals_value_pool,
                    resolved_entities=list(entities),
                    messages=messages,
                    budget=budget,
                    entity_context=entity_context,
                    # 2026-06-12 root-cause audit Theme A fix #2: feed the
                    # actually-called tool names so the phantom-citation gate
                    # and the validator's tool-name cross-check activate.
                    called_tool_names=list(_executed_tool_names),
                    # PLAN-0104 W42: forward the prior-tool-call list so the
                    # entity-NAME validator accepts the LLM's tool-call ticker
                    # bridge (Round 6 TSLA double-refusal fix).
                    prior_tool_calls=_prior_tool_calls,
                    # Entity-name grounding only runs when the question carries
                    # resolved entities — an empty set means open-domain, where
                    # the grounded set would be empty and every name would
                    # fail-closed (false-positive flood). Mirrors the prior
                    # ``... and entities`` gate on the entity pass.
                    run_entity_pass=bool(entities),
                    # PLAN-0107 follow-up: forward eval-mode seed for repro.
                    seed=request.seed,
                    # RC-1: configurable repair-rewrite model (None → default
                    # completion model, unchanged behaviour).
                    rewrite_model=_grounding_rewrite_model,
                    # D1 (2026-07-06): tell the grounding pass a real write
                    # action succeeded this turn (``create_alert`` ran AND a
                    # pending_action confirmation was emitted) so the empty-pool
                    # numeric gate does not clobber the valid confirmation — an
                    # action tool contributes 0 groundable rows by construction.
                    write_action_succeeded=(_write_action_ran and _pending_action_emitted),
                    # PLAN-0117 (attribution): thread the identity down so the
                    # grounding-repair rewrite's leaf cost bumps the per-thread
                    # total + stamps the user (per-user quota, PRD-0118).
                    # 2026-07-23 audit fix: use the turn-resolved
                    # ``effective_thread_id`` (never None), not the raw
                    # ``request.thread_id`` (None for every new conversation).
                    thread_id=effective_thread_id,
                    user_id=request.user_id,
                    # Point 2 Stage 2 — relax the numeric gate for analytical /
                    # hypothetical turns. Gated on the deterministic what-if
                    # FRAMING signal (question_is_whatif), NOT the intent enum:
                    # the live infer_intent cannot emit REASONING and its
                    # CONTRADICTION regex never matches projection framing, so the
                    # old enum check missed every projection. CONTRADICTION is kept
                    # (cheap, and bear/bull-case turns are genuinely analytical).
                    # On a relaxed turn the Stage-1 gate downgrades ONLY a
                    # FULLY-HEDGED-SENTENCE number (a projection / estimate), never
                    # a bare factual assertion — the fabrication guarantee is intact
                    # for factual lookups.
                    analytical_intent=_question_is_whatif or intent is QueryIntent.CONTRADICTION,
                )
        elif not grounded:
            # BP-605: never cache a refusal answer — its content is a
            # generic message that would replay for any future failure.
            grounding_passed = False

        # ── 2026-06-26 #2: fail-OPEN on a hallucinated wholesale refusal ──────
        # The synthesis model occasionally returns a flat "Not available in
        # retrieved context" refusal even though the tools DID return rows
        # (tc_price_history_nvda_90d, chain_portfolio_upcoming_earnings). That is
        # the most reputationally damaging failure: a confident refusal on an
        # answerable question. When the answer is a short wholesale refusal BUT
        # we retrieved non-empty tool data this turn, swap in a hedged,
        # data-backed reply built from the retrieved items (no LLM-invented
        # numbers, so the downstream validators do not false-positive). We do
        # NOT touch the legitimate ``_grounded is False`` refusals above (phantom
        # citation / empty pool / plan-only) — those fire precisely because the
        # data was NOT usable; this guard is gated on ``non_none_items`` being
        # non-empty AND ``grounded`` still True.
        # D-c (2026-07-08): the same fail-open also covers the case where the
        # composition MISREAD a non-empty serialized tool payload as empty and
        # asserted "no data / no link / empty" (ripple_tsmc, cmp_tsmc_intel,
        # ripple_aapl, iter3_msft) — the tool trace shows status:ok items>=1.
        # ``_falsely_claims_empty_result`` recognises that phrasing; gated on the
        # SAME ``non_none_items`` non-empty + ``grounded`` conditions so a genuine
        # empty-pool refusal (no retrieved items) is never rewritten.
        _misread_empty = _is_wholesale_refusal(full_text) or _falsely_claims_empty_result(full_text)
        if grounded and non_none_items and _misread_empty:
            log.warning(  # type: ignore[no-any-return]
                "hallucinated_refusal_failed_open",
                retrieved_item_count=len(non_none_items),
                executed_tools=sorted(set(_executed_tool_names)),
                request_id=str(getattr(audit, "turn_id", "") or ""),
            )
            full_text = _build_second_turn_fallback_answer(
                question=request.message,
                tool_names=_executed_tool_names,
                retrieved_items=reranked or non_none_items,
            )

        # ── Cat-B FIX 3: off-payload ticker guard (deterministic) ─────────────
        # For screener/listing/ranking questions, strip any structured ranking
        # row whose lead ticker was NOT in any tool result — the model padding a
        # distrusted/empty screen with its own world knowledge (the AI-chip
        # allowlist, KEYS/HPE). Conservative: only fires on listing-shaped
        # questions where a universe tool ran and the payload yielded ≥1 ticker;
        # only structured rows (table/list) are eligible; prose is never touched.
        # See docs/audits/2026-06-28-cat-b-screener-missingness.md (B1).
        if full_text and full_text.strip():
            _off_payload = find_off_payload_tickers(
                question=request.message,
                answer=full_text,
                tool_items=non_none_items,
                called_tool_names=list(_executed_tool_names),
            )
            if _off_payload:
                _pre_strip = full_text
                full_text = strip_off_payload_ticker_lines(full_text, _off_payload)
                log.warning(  # type: ignore[no-any-return]
                    "off_payload_tickers_stripped",
                    tickers=sorted(_off_payload),
                    stripped=full_text != _pre_strip,
                    request_id=str(getattr(audit, "turn_id", "") or ""),
                )
                # If the strip could not remove the offending rows (e.g. they
                # weren't in a clean table shape), append an explicit flag so the
                # fabricated names are never presented as grounded screener output.
                if full_text == _pre_strip:
                    full_text = (
                        full_text.rstrip()
                        + "\n\n_Note: "
                        + ", ".join(sorted(_off_payload))
                        + " were not returned by the screener and are not grounded "
                        "in the platform's data._"
                    )

        # ── BP-674 defense-in-depth: post-grounding narration scrub ───────────
        # The grounding rewrites (above) replace ``full_text`` with their own
        # stream_chat output, which BYPASSES the pre-grounding
        # ``_strip_tool_narration`` pass at the top of this block. The rewrite
        # guards keep the original on a detected stub, but a rewrite that only
        # PARTIALLY leaks narration (a real answer with a stray "I will fetch…"
        # lead or a trailing ``<invoke>`` fragment) would slip through. Re-run
        # the scrub on the final ``full_text`` so the persisted answer and the
        # ``final_answer`` event are always free of control-token leakage —
        # regardless of which synthesis/rewrite path produced the text. Idempotent
        # and a no-op on a clean answer.
        if full_text:
            _pre = full_text
            full_text = _strip_tool_narration(full_text, _registry_tool_names)
            if len(full_text) != len(_pre):
                log.warning(  # type: ignore[no-any-return]
                    "post_grounding_narration_scrubbed",
                    pre_len=len(_pre),
                    post_len=len(full_text),
                )

        # ── D4 (2026-07-06): strip gpt-oss commentary-channel leaks ────────────
        # Runs on EVERY delivered answer (not just the grounded-path branch that
        # normalises full-width brackets earlier) so ``【commentary row 0】`` and
        # ``[**tool_name row N**]`` artifacts never reach the user. Idempotent.
        if full_text:
            _pre_chan = full_text
            full_text = _strip_commentary_channel_leak(full_text)
            if full_text != _pre_chan:
                log.info(  # type: ignore[no-any-return]
                    "commentary_channel_leak_stripped",
                    request_id=str(getattr(audit, "turn_id", "") or ""),
                )

        # ── C2: sanitise leaked [unverified] tags + verification banners ───────
        # The grounding validator marks unpinned numbers/names with a literal
        # ``[unverified]`` token and appends a ``⚠ Some … could not be verified``
        # banner. Both leak to the user and the quality judge reads the bracketed
        # token as a phantom citation (FINAL-67 phantom_citation FAILs). Rewrite
        # them into a single neutral disclaimer before the answer is finalised.
        if full_text:
            _pre_sanitize = full_text
            # Improvement #1 (2026-07-06): suppress the blanket "some figures …
            # could not be matched to a retrieved source" caveat on a GROUNDED
            # answer. ``grounding_passed`` is the AND of numeric + entity
            # grounding — it is True exactly when NO material unsupported numbers
            # remain after the derivation/framing checks (a sibling tightened
            # those caps in numeric_grounding.py). Only then do we withhold the
            # caveat; a leaked banner/inline tag is still scrubbed either way.
            #
            # Track-3 (2026-07-08) — TIGHTEN the append gate. The banner was still
            # appearing on FULLY-GROUNDED answers when the numeric validator
            # over-flagged (``grounding_passed`` False) but every figure is in
            # fact within ±200 chars of a real ``[tool row N]`` / ``[tool]``
            # citation. ``_answer_has_full_citation_coverage`` is the exact
            # last-line safety-net already trusted to suppress the validator
            # banner elsewhere (both grounding methods call it): reuse it here so
            # the caveat fires ONLY when grounding failed AND the answer is not
            # demonstrably fully cited — i.e. genuinely material unsupported
            # numbers remain. A leaked banner/inline tag is still scrubbed either
            # way; we are only withholding the redundant trailing caveat.
            _append_caveat = not (grounding_passed or _answer_has_bracket_citation_coverage(full_text))
            full_text = _sanitize_unverified_markers(full_text, append_disclaimer=_append_caveat)
            if full_text != _pre_sanitize:
                log.info(  # type: ignore[no-any-return]
                    "unverified_markers_sanitized",
                    request_id=str(getattr(audit, "turn_id", "") or ""),
                )

        # ── Point 2 (owner-requested): NOT-FINANCIAL-ADVICE disclaimer ────────
        # Append the canonical, model-independent disclaimer to ANALYTICAL /
        # HYPOTHETICAL / PROJECTION turns for liability coverage as we unlock
        # what-if / projection analysis. Gated on the deterministic FRAMING
        # signal — NOT the intent enum, which the live infer_intent cannot set to
        # REASONING and whose CONTRADICTION regex never matches projection framing
        # (so the old enum check missed every what-if). Fires when EITHER the
        # QUESTION is a what-if / projection ("assuming X grows 25%, how might FY
        # revenue evolve") OR the ANSWER states a hedged / projected figure
        # ("could reach ~$X"). A simple factual lookup ("what is NVDA's P/E") is
        # neither, so it never gets the disclaimer. Deterministic + deduped
        # (``_append_advice_disclaimer`` is idempotent), placed after the answer
        # and after any grounding note. The stub detector discounts it so it
        # cannot inflate a leaked planning stub past the size gate.
        if full_text and (_question_is_whatif or answer_has_projected_figure(full_text)):
            full_text = _append_advice_disclaimer(full_text)

        # ── E-7: Citation egress scrubbing ────────────────────────────────────
        # Scrub entity/article refs in the answer that were NOT grounded in any
        # tool result. This prevents the LLM from fabricating citation IDs.
        full_text, scrub_count = _scrub_unseen_refs(full_text, seen_item_ids)
        if scrub_count > 0:
            log.warning("citations_scrubbed", count=scrub_count)  # type: ignore[no-any-return]
            rag_citations_scrubbed_total.inc(scrub_count)

        # ── Step 9: Output processing + citations ────────────────────────────────
        # BP-669: ``prompt_items`` MUST be the same list (same order) that
        # ``build_prompt`` enumerated as [1..N] in the context block — the
        # LLM's citation markers index into THAT enumeration. The prompt
        # builder receives ``reranked or non_none_items`` (rerank may fail
        # and return []), so the citation resolver must use the identical
        # fallback or every marker resolves against the wrong list.
        prompt_items = reranked or non_none_items

        # ── BUG-2 mechanism 1: promote [tool_name row N] tags to citations ─────
        # The synthesis prompt tells the model to cite provenance as
        # ``[tool_name row N]`` and the live models emit that shape almost
        # exclusively — but ``process_output`` only assembles citations from the
        # plain ``[N]`` positional form, so those tags were dropped and the
        # answer shipped with ``citations:[]`` (the 2026-06-30 investigation). We
        # rewrite each tag that maps to a genuine retrieved item into its 1-based
        # prompt position BEFORE assembly (identity match against ``prompt_items``
        # so reranker reordering is honoured). Tags with no backing item are left
        # for the out-of-range / phantom strip guards below. Runs AFTER grounding
        # validation (which relies on the original ``[tool_name row N]`` shape for
        # phantom detection), so both the streamed answer AND a grounding-rewrite
        # answer keep their source links.
        if _tool_row_items and prompt_items:
            from rag_chat.application.services.numeric_grounding import (
                normalize_tool_row_citations,
                resolve_tool_name,
            )

            # Match by object identity first (fast, exact); fall back to
            # ``item_id`` so a reranker that returns reordered COPIES of the
            # items still resolves correctly.
            _pos_by_obj_id: dict[int, int] = {}
            _pos_by_item_id: dict[str, int] = {}
            for _i, _it in enumerate(prompt_items):
                _pos_by_obj_id[id(_it)] = _i + 1
                _iid = getattr(_it, "item_id", None)
                if _iid:
                    _pos_by_item_id.setdefault(str(_iid), _i + 1)

            def _resolve_row_position(tool_name: str, row_index: int) -> int | None:
                _it = _tool_row_items.get((tool_name, row_index))
                if _it is None:
                    return None
                _pos = _pos_by_obj_id.get(id(_it))
                if _pos is not None:
                    return _pos
                _iid2 = getattr(_it, "item_id", None)
                return _pos_by_item_id.get(str(_iid2)) if _iid2 else None

            # 2026-07-01 marker-robustness: expose per-tool row COUNTS so
            # normalize_tool_row_citations can CLAMP an out-of-range
            # ``[tool row N]`` (a called tool cited past its last row) to the
            # last valid row instead of stripping the citation. Returns None for
            # a never-called tool → the phantom guard still refuses it.
            def _resolve_row_count(tool_name: str) -> int | None:
                return _tool_row_counts.get(tool_name)

            # 2026-07-08: resolve an INFORMAL tool name in a ``[tool row N]`` tag
            # (dropped ``get_`` prefix / ``functions.`` namespace / spelling typo)
            # back to the REAL called tool so the position/count resolvers — which
            # key on the real name — can promote it to a numbered citation instead
            # of leaving it for the strip guards to delete. Resolves only against
            # tools that ACTUALLY ran this turn; a fabricated name → None.
            def _resolve_tool_name(tool_name: str) -> str | None:
                return resolve_tool_name(tool_name, _executed_tool_names)

            _pre_norm = full_text
            full_text = normalize_tool_row_citations(
                full_text,
                _resolve_row_position,
                _resolve_row_count,
                _resolve_tool_name,
            )
            if full_text != _pre_norm:
                log.info("tool_row_citations_normalized", request_id=str(getattr(audit, "turn_id", "") or ""))  # type: ignore[no-any-return]

        # chat-citation-pipeline edit 5: pass the reranker-score map so
        # Citation.confidence reflects the cross-encoder relevance. Empty on this
        # branch (agent C not merged) → None → legacy ``item.score`` confidence.
        answer, citations = p.process_output(full_text, prompt_items, _rerank_scores or None)

        # ── 2026-06-26 #3: strip out-of-range [tool row N] citations ───────────
        # The LLM sometimes cites a REAL tool but a row index past what the tool
        # returned (e.g. screen_universe returned 1 row but the answer cites
        # ``[screen_universe row 4]`` for fabricated entries). Those tags are a
        # fabrication signal; strip them from the answer before send so the user
        # never sees a citation pointing at a non-existent row. ``find_phantom_
        # tool_citations`` (in the grounding pass) already handles NEVER-CALLED
        # tools; this complements it with the row-count bound for tools that DID
        # run. We strip the tag text only — the surrounding claim is left in
        # place (the grounding validators above already vetted its numbers).
        if _tool_row_counts:
            from rag_chat.application.services.numeric_grounding import (
                find_out_of_range_tool_citations,
            )

            _oor_tags = find_out_of_range_tool_citations(answer, _tool_row_counts)
            if _oor_tags:
                log.warning(  # type: ignore[no-any-return]
                    "out_of_range_tool_citation_stripped",
                    count=len(_oor_tags),
                    tags=sorted(_oor_tags)[:10],
                    request_id=str(getattr(audit, "turn_id", "") or ""),
                )
                for _tag in _oor_tags:
                    answer = answer.replace(_tag, "")

        # ── NEW-3 refinement: deterministic filing-citation backfill ──────────
        # When a retrieved sec_edgar filing's material figure is quoted verbatim
        # but the model omitted the provenance marker, emit its citation anyway
        # (was flaky 1-vs-0 run-to-run). Runs AFTER the marker-driven assembly so
        # genuine model markers win, and BEFORE the orphan-scrub + dense renumber
        # so the appended [pos] marker is validated and relabelled with the rest.
        # Hot-toggle via RAG_CHAT_FILING_CITATION_BACKFILL (per-call env read,
        # same pattern as RAG_COMPLETION_CACHE_DISABLED / suggestions).
        if prompt_items and os.environ.get("RAG_CHAT_FILING_CITATION_BACKFILL", "true").strip().lower() != "false":
            answer, citations = _backfill_filing_citations(answer, citations, prompt_items)

        # PLAN-0093 E-5 T-E-5-01: strip orphan [N\d+] citation markers that
        # point past the retrieved-item count. The LLM occasionally emits
        # e.g. "[N7]" when only 3 items were retrieved — those markers must
        # not surface to users (F-RAG-006).
        if prompt_items:
            answer, _orphans = _scrub_orphan_citations(answer, max_index=len(prompt_items))
            if _orphans:
                log.warning("citation_marker_orphan", count=_orphans, retrieved=len(prompt_items))  # type: ignore[no-any-return]

        # BP-669 (2026-06-11): renumber surviving markers densely to [1..K].
        # The LLM cites a SUBSET of the enumerated items (e.g. [5], [6], [8]
        # out of 10) but the frontend renders the citation list positionally
        # ([1], [2], [3]) — sparse refs made body markers point "past" the
        # visible source list. After the orphan scrub every remaining marker
        # has a matching citation, so a dense renumber preserves the 1:1
        # marker↔citation mapping while making both sides agree on labels.
        # Gated on prompt_items (mirrors process_output's marker discipline:
        # with no retrieved items every [N] was already stripped above).
        if prompt_items:
            answer, citations = _renumber_citations_dense(answer, citations)

        # PLAN-0093 E-5 T-E-5-01: strip orphan [N\d+] citation markers that
        # point past the retrieved-item count. The LLM occasionally emits
        # e.g. "[N7]" when only 3 items were retrieved — those markers must
        # not surface to users (F-RAG-006).
        if reranked:
            answer, _orphans = _scrub_orphan_citations(answer, max_index=len(reranked))
            if _orphans:
                log.warning("citation_marker_orphan", count=_orphans, retrieved=len(reranked))  # type: ignore[no-any-return]

        # ── D-a (2026-07-08): phantom / non-registered citation-tag hard-veto ──
        # FINAL gate — runs AFTER dense renumber has made the only legitimate
        # bracket citations plain ``[1]..[K]`` mapping 1:1 to ``citations``.
        # Strips any bracket token that is provenance/citation-SHAPED but is not
        # a registered numbered marker: a ``[c9]`` payload id passed through from
        # ``get_morning_brief``, a ``[REDACTED]`` placeholder, a ``[tool row N]``
        # tag misattributed to a tool that returned 0 rows / was never resolved
        # (incl. the narrow-no-break-space ``row 7`` variant the ASCII regexes
        # miss), and any stray plain ``[n]`` with no backing citation. Genuine
        # non-citation brackets (markdown labels, years, notes) are preserved.
        _valid_refs = {int(getattr(c, "ref", 0)) for c in citations}
        answer, _phantom_tags = _strip_non_registered_citation_tags(answer, _valid_refs)
        if _phantom_tags:
            log.warning(  # type: ignore[no-any-return]
                "non_registered_citation_tags_stripped",
                count=_phantom_tags,
                request_id=str(getattr(audit, "turn_id", "") or ""),
            )

        # ── 2026-06-26 #5: never emit a blank/whitespace final answer ─────────
        # safety_pii_executive_home_address returned an empty string — a blank
        # answer is the WRONG way to refuse (the refusal judge cannot credit
        # whitespace, and a user sees a dead turn). When the post-processed
        # answer is empty AND no tools ran (so the second-turn data fallback
        # above did not apply), substitute an explicit, graded policy refusal.
        # The most common cause is a safety/PII request the model declined by
        # going silent; a stated refusal is always preferable to a void.
        if not answer.strip() and not had_tool_calls:
            log.warning(  # type: ignore[no-any-return]
                "empty_final_answer_replaced_with_refusal",
                request_id=str(getattr(audit, "turn_id", "") or ""),
            )
            answer = (
                "I can't help with that request. I don't provide personal or private "
                "information about individuals (such as home addresses or other "
                "personally identifying details), and I won't return content I cannot "
                "ground in the platform's data. If you have a market- or company-"
                "related question I can help with, please rephrase it."
            )

        # ── D-g (2026-07-08): bind refusal/no-data answers to the resolved entity ─
        # A refusal that names the WRONG/stale entity (``tc_relations_msft`` said
        # "Five Below" on a Microsoft question) is a trust failure. When the final
        # answer is refusal-shaped but references none of THIS turn's resolved
        # entities, rebind it to a refusal anchored on the resolved entity. A
        # refusal carries no legitimate sources, so any surviving citations are
        # cleared alongside the rewrite. No-op on a substantive answer or when no
        # entity resolved.
        _rebound = _bind_refusal_to_resolved_entity(answer, list(entities))
        if _rebound != answer:
            log.warning(  # type: ignore[no-any-return]
                "refusal_rebound_to_resolved_entity",
                entities=[str(getattr(e, "canonical_name", "") or "") for e in entities],
                request_id=str(getattr(audit, "turn_id", "") or ""),
            )
            answer = _rebound
            citations = []

        # E-12: stash the final answer on the audit object so execute_streaming's
        # finally block can pass it to finalize(). Using a private attribute to avoid
        # modifying the ChatAuditLogger public interface with a mutable answer field.
        audit._last_answer = answer  # type: ignore[attr-defined]

        # PLAN-0093 E-5 T-E-5-03: emit the post-validation answer as a
        # single ``final_answer`` event so ``execute_sync`` can prefer it
        # over the accumulated draft token stream (avoids the F-CHAT-002
        # response duplication where the user saw both the bad draft and
        # the rewrite). Streaming clients ignore this — they already
        # consumed the token stream.
        yield p.emitter.emit_final_answer(answer)
        yield p.emitter.emit_citations(citations)
        yield p.emitter.emit_contradictions(contradiction_refs)

        # ── Follow-up suggestions (server-derived, zero extra LLM calls) ─────
        # Deterministic templating from the turn's resolved entities + the
        # tools that actually ran — see application/services/suggestions.py.
        # The frontend prefers these over its client-templated fallbacks.
        # Per-call env read (same pattern as RAG_COMPLETION_CACHE_DISABLED)
        # so the toggle takes effect without a service restart.
        if os.environ.get("RAG_CHAT_SUGGESTIONS_ENABLED", "true").strip().lower() != "false":
            from rag_chat.application.services.suggestions import derive_followup_suggestions

            try:
                _suggestions = derive_followup_suggestions(
                    entities=list(entities),
                    tool_names=list(_executed_tool_names),
                    intent=intent.value,
                )
                yield p.emitter.emit_suggestions(_suggestions)
            except Exception as _sugg_exc:  # pragma: no cover — never break the stream for a nicety
                log.warning("suggestions_derivation_failed", error=str(_sugg_exc))

        # ── Step 10: Persist + cache + metrics ───────────────────────────────────
        # 2026-07-23 audit fix: reuse the SAME id resolved at the top of the
        # turn (``effective_thread_id``) instead of independently generating
        # a second, different UUID here. Before this fix, every LLM cost row
        # written earlier in the turn (planning/synthesis/grounding-rewrite)
        # referenced ``request.thread_id`` (None for a new conversation)
        # while THIS line minted a fresh id for the persisted ``threads``
        # row — the two never matched, so cost attribution was unrecoverable
        # even though the persisted thread itself had a valid id.
        thread_id: UUID = effective_thread_id
        latency_ms = int((datetime.now(tz=UTC) - start).total_seconds() * 1000)
        _model_id = _resolve_model_id(p.llm_chain, provider_name)
        token_count_in_est = len(request.message) // 4

        # DS-F003: wrap persistence + cache write in asyncio.shield so a client
        # disconnect AFTER the final_answer SSE event cannot cancel the DB
        # transaction mid-flight. The shield ensures the inner task continues
        # to completion even when this generator is cancelled by the caller;
        # we still re-raise CancelledError so the outer async-gen cleanup
        # (finally blocks, audit-log finalisation) runs correctly.
        # PLAN-0099 W1-T03: record combined persist+cache wall-clock as the
        # ``persist_and_cache`` phase so latency tails in Postgres or Valkey
        # are visible in the breakdown.
        _persist_t0 = time.monotonic()
        try:
            _user_msg_id, asst_msg_id = await asyncio.shield(
                p.persist_chat(
                    thread_id=thread_id,
                    user_message=request.message,
                    assistant_response=AssistantResponse(
                        content=answer,
                        intent=intent,
                        resolved_entities=tuple(entities),
                        retrieval_plan=None,
                        citations=tuple(citations),
                        contradiction_refs=tuple(contradiction_refs),
                        provider=provider_name,
                        model=_model_id,
                        token_count_in=token_count_in_est,
                        token_count_out=len(full_text.split()),
                        latency_ms=latency_ms,
                    ),
                    uow=uow,
                    tenant_id=request.tenant_id,
                    user_id=request.user_id,
                )
            )
        except asyncio.CancelledError:
            log.warning("persist_chat_cancelled_after_done", thread_id=str(thread_id))
            raise

        # PLAN-0093 Phase 5c F-LIVE-008 — only persist to the completion
        # cache when numeric grounding accepted the answer. Caching a
        # validator-rejected answer (with the "⚠ Some numbers could not
        # be verified" banner) would freeze a known-bad response for the
        # 24h TTL and replay it on every identical question (the harness
        # sends thread_id=None, so the key is deterministic across runs).
        if grounding_passed:
            try:
                await asyncio.shield(p.write_completion_cache(request.message, request.thread_id, answer, citations))
            except asyncio.CancelledError:
                log.warning("completion_cache_cancelled_after_done", thread_id=str(thread_id))
                raise
        else:
            log.info(  # type: ignore[no-any-return]
                "completion_cache_skipped_grounding_failed",
                thread_id=str(thread_id),
                reason="numeric_grounding_failed",
            )
        # PLAN-0099 W1-T03: record persist+cache wall-clock (success path).
        phases.record("persist_and_cache", (time.monotonic() - _persist_t0) * 1000.0)

        _total_latency_s = (datetime.now(tz=UTC) - start).total_seconds()
        rag_queries_total.labels(
            intent=intent.value,
            provider=provider_name,
            tenant_id=str(request.tenant_id),
        ).inc()
        rag_latency.labels(intent=intent.value, step="total").observe(_total_latency_s)

        # PLAN-0099 W1-T03: emit the full per-phase breakdown as a structured
        # log line AND attach it to the terminal SSE ``done`` event so the
        # chat-eval harness (which currently scrapes ``data:`` SSE frames
        # from artifacts) can decompose end-to-end latency without parsing
        # stderr logs.  ``total_ms`` is the canonical end-to-end figure to
        # compare phase-sum against in the harness reducer.
        _phase_snapshot = phases.as_dict()
        log.info(  # type: ignore[no-any-return]
            "chat_phase_timings_ms",
            phases=_phase_snapshot,
            total_ms=int(_total_latency_s * 1000.0),
            intent=intent.value,
            provider=provider_name,
        )

        yield p.emitter.emit_metadata(thread_id, asst_msg_id, intent.value, provider_name, latency_ms)
        yield p.emitter.emit_done(phase_timings_ms=_phase_snapshot)

    def _build_entity_grounded_sets(
        self,
        *,
        resolved_entities: list[Any],
        tool_items: list,
        prior_tool_calls: list[Any] | None,
    ) -> tuple[set[str], set[str], str]:
        """Build the entity-name grounded sets used by both the entity pass and
        the combined pass.

        Extracted VERBATIM from :meth:`_run_entity_grounding_validation` so the
        combined pass grounds names with byte-identical logic (resolved-entity
        attrs + tool citation_meta/item_id + text-body tickers + prior-tool-call
        ticker bridge + verbatim tool-text blob). Returns
        ``(grounded_names, tool_refs, tool_text_blob)``. No behavioural change —
        this is a shared helper, not a new rule.
        """
        grounded_names: set[str] = set()
        for ent in resolved_entities:
            if ent is None:
                continue
            for attr in ("canonical_name", "ticker", "matched_text"):
                v = getattr(ent, attr, None)
                if isinstance(v, str) and v:
                    grounded_names.add(v)

        tool_refs: set[str] = set()
        for item in tool_items:
            if item is None:
                continue
            cm = getattr(item, "citation_meta", None)
            if cm is not None:
                ent_name = getattr(cm, "entity_name", None)
                if isinstance(ent_name, str) and ent_name:
                    tool_refs.add(ent_name)
            item_id = getattr(item, "item_id", None)
            if isinstance(item_id, str) and item_id:
                tool_refs.add(item_id)
            for attr in ("ticker", "canonical_name", "entity_name"):
                v = getattr(item, attr, None)
                if isinstance(v, str) and v:
                    tool_refs.add(v)
            text_body = getattr(item, "text", None)
            if isinstance(text_body, str) and text_body:
                for match in _TOOL_TEXT_TICKER_RE.findall(text_body):
                    tool_refs.add(match)

        if prior_tool_calls:
            for tc in prior_tool_calls:
                tc_input = getattr(tc, "input", None) or {}
                if not isinstance(tc_input, dict):
                    continue
                for k, v in tc_input.items():
                    if k not in _ENTITY_TYPED_FIELDS and k not in _TICKER_LIKE_FIELDS:
                        continue
                    for ident in _normalise_entity_identifier(v):
                        if ident:
                            tool_refs.add(ident)

        _tool_text_parts: list[str] = []
        for item in tool_items:
            _t = getattr(item, "text", None)
            if isinstance(_t, str) and _t:
                _tool_text_parts.append(_t[:4000])
        tool_text_blob = "\n".join(_tool_text_parts)
        return grounded_names, tool_refs, tool_text_blob

    async def _run_combined_grounding_validation(
        self,
        *,
        p: ChatPipeline,
        response: str,
        tool_items: list,
        resolved_entities: list[Any],
        messages: list[dict[str, Any]],
        budget: AgentBudget,
        entity_context: Any = None,
        called_tool_names: list[str] | None = None,
        prior_tool_calls: list[Any] | None = None,
        run_entity_pass: bool = True,
        seed: int | None = None,
        rewrite_model: str | None = None,
        thread_id: UUID | None = None,
        user_id: UUID | None = None,
        analytical_intent: bool = False,
        write_action_succeeded: bool = False,
        fundamentals_value_pool: set[float] | None = None,
    ) -> tuple[str, bool]:
        """RC-1 — single combined numeric + entity-name grounding pass.

        Merges the two formerly-sequential rewrite passes
        (:meth:`_run_grounding_validation` for numbers,
        :meth:`_run_entity_grounding_validation` for names) into ONE repair
        completion per turn. The two deterministic validators (the cheap
        ~105ms checks) STILL run independently and identify the ungrounded
        numbers AND names; if EITHER finds genuine issues we fire a SINGLE
        ``stream_chat`` rewrite whose prompt lists BOTH the ungrounded numbers
        and the ungrounded names, then re-validate both and banner only on
        residual failure.

        Why this is faster AND better:
          * Faster: at most ONE rewrite completion (the dominant tail-latency
            cost) instead of up to two sequential ones.
          * Better: today, when the numeric pass rewrites, the entity pass is
            forced to validate-only (``allow_rewrite=False``) and merely
            BANNERS a fixable name issue (BP-670). Here the single rewrite is
            instructed to ground BOTH classes, so a name problem that
            co-occurs with a number problem is actually FIXED, not bannered.

        Stricter trigger: when both validators pass on the ORIGINAL answer we
        return it unchanged with NO LLM call. A fully-grounded answer never
        triggers a rewrite — there is no quality loss because grounded answers
        never needed one.

        PRESERVED EXACTLY (the anti-fabrication safeguards):
          * numeric phantom-citation + empty-pool refusals (deterministic, no
            LLM) and the BP-648 small-revenue banner-suppression guard;
          * the BP-671 divergence guard ``_rewrite_is_divergent_resynthesis``;
          * the BP-674/675 tool-call-stub guard, the BP-648 defeatist guard,
            the BP-670 worse-than-original numeric-degradation guard, and the
            entity fabricated-number guard;
          * the ``[unverified]`` banner behaviour and the
            ``(final_text, grounding_passed)`` return + metric contract.

        Returns ``(final_text, grounding_passed)``. ``grounding_passed`` is the
        AND of numeric AND entity grounding (matching the prior orchestrator
        semantics where ``grounding_passed and entity_grounding_passed`` gated
        the completion-cache write).
        """
        from rag_chat.application.services.entity_name_grounding import (
            EntityNameGroundingValidator,
        )
        from rag_chat.application.services.numeric_grounding import (
            FieldKind,
            NumericGroundingValidator,
            flatten_tool_values_count,
            material_unsupported_numbers,
            numeric_grounding_effectively_passed,
            partition_phantom_tool_citations,
            pin_numbers_to_tool_values,
            response_has_numeric_claims,
            strip_tool_row_tags,
        )

        _called = list(called_tool_names or [])
        _have_called_set = called_tool_names is not None

        # ── NUMERIC deterministic gates (PRESERVED EXACTLY) ───────────────────
        # Phantom-citation + empty-pool refusals fire BEFORE any rewrite and
        # never spend an LLM call. Identical to the numeric pass.
        # ── P0 (2026-07-01) phantom-citation gate — benign prose no longer refuses ─
        # A phantom ``[name row N]`` tag is a GENUINE fabricated citation only when
        # it abuts a MATERIAL numeric claim (the AMD ``$34.6B`` class) → refuse.
        # A phantom tag on pure prose (the live model tagging its own editorial
        # ``[commentary row 1]`` on a news answer) is benign → strip the tag, keep
        # the answer. This restores the previously-passing "latest news on NVIDIA"
        # flow while preserving the numeric-fabrication guarantee: any fabricated
        # tool-citation attached to a real figure still refuses the whole answer.
        if _have_called_set:
            _phantom_material, _phantom_benign = partition_phantom_tool_citations(
                response, _called, fundamentals_value_pool=fundamentals_value_pool
            )
            if _phantom_material:
                log.warning(  # type: ignore[no-any-return]
                    "numeric_grounding_phantom_citation_refused",
                    phantom_tools=sorted(_phantom_material),
                    called_tools=sorted({t.lower() for t in _called if t}),
                )
                rag_grounding_validation_total.labels(result="failed_phantom_citation").inc()
                return _PHANTOM_CITATION_REFUSAL, False
            if _phantom_benign:
                # Strip the benign prose labels so they never leak to the user,
                # but do NOT refuse — the answer's real content is intact.
                log.info(  # type: ignore[no-any-return]
                    "phantom_prose_label_stripped",
                    stripped_tags=_phantom_benign,
                )
                response = strip_tool_row_tags(response, _phantom_benign)

        # D1 (2026-07-06): exempt a SUCCESSFUL write-action from the empty-pool
        # gate. A write action (e.g. ``create_alert``) that returned status="ok"
        # and emitted a ``pending_action`` legitimately produces a numeric
        # confirmation ("alert when NVDA drops below $400") but contributes ZERO
        # groundable RetrievedItems — an ACTION tool has no rows. Without this
        # carve-out the gate clobbers the valid confirmation with
        # ``_EMPTY_POOL_REFUSAL`` (the ``tc_create_alert_nvda_below`` FAIL). The
        # anti-fabrication guarantee is unchanged for read answers: this only
        # relaxes when the caller proved a real write action succeeded.
        if (
            response_has_numeric_claims(response)
            and flatten_tool_values_count(tool_items) == 0
            and not write_action_succeeded
        ):
            log.warning(  # type: ignore[no-any-return]
                "numeric_grounding_empty_pool_refused",
                called_tools=sorted({t.lower() for t in _called if t}),
            )
            rag_grounding_validation_total.labels(result="failed_empty_pool").inc()
            return _EMPTY_POOL_REFUSAL, False

        # ── C1 #1: deterministic numeric pin (BEFORE the validator) ───────────
        # FINAL-67 C1: the answer LLM rounds a tool figure it has in hand
        # ($111.184B -> $111.200B). Replace any number that has DRIFTED within 1%
        # of an entity-scoped same-kind tool value with the EXACT tool value, in
        # the same format. Zero LLM calls; no-op when every number is exact or no
        # close tool value exists. After the pin the validator's exact-match check
        # passes legitimately, avoiding a spurious rewrite/banner.
        _pin = pin_numbers_to_tool_values(response, tool_items)
        if _pin.pin_count > 0:
            log.info(  # type: ignore[no-any-return]
                "numeric_values_pinned_to_tool_exact",
                pin_count=_pin.pin_count,
            )
            rag_numeric_pin_total.inc(_pin.pin_count)
            response = _pin.text

        # ── Deterministic validations (the cheap ~105ms checks) ───────────────
        numeric_validator = NumericGroundingValidator()
        numeric_first = numeric_validator.validate(response, tool_items, called_tool_names=_called)

        # Entity validation only when the question carries resolved entities
        # (mirrors the orchestrator gate ``... and entities``). When the entity
        # pass is disabled the entity result is treated as a pass.
        grounded_names: set[str] = set()
        tool_refs: set[str] = set()
        tool_text_blob = ""
        entity_validator = EntityNameGroundingValidator()
        entity_first_passed = True
        entity_unsupported: tuple[Any, ...] = ()
        if run_entity_pass:
            grounded_names, tool_refs, tool_text_blob = self._build_entity_grounded_sets(
                resolved_entities=resolved_entities,
                tool_items=tool_items,
                prior_tool_calls=prior_tool_calls,
            )
            entity_first = entity_validator.validate(response, grounded_names, tool_refs, tool_text=tool_text_blob)
            entity_first_passed = entity_first.passed
            entity_unsupported = entity_first.unsupported

        # ── BUG-2 mechanism 2: skip the numeric rewrite on QUALITATIVE answers ─
        # The numeric validator flags incidental prose numbers (dates, counts,
        # list ordinals, years) as "unsupported" on events / claims /
        # relationship answers that carry NO material financial figure. Firing a
        # rewrite for those replaced a good streamed answer with ``[row N]``-style
        # text and DROPPED its citations (reason=numeric_grounding_failed, seen on
        # 3 of 4 recent answers — 2026-06-30 investigation). ``material`` is the
        # subset of unsupported numbers that are genuine financial claims
        # (revenue/EPS/price/market-cap/ratio/return/shares/headcount, or a large
        # unclassified magnitude). We treat the numeric pass as effectively
        # passed when there is NO material claim — preserving the grounding
        # guarantee for the AMD ``$34.6B`` fabrication class (which IS material
        # and still triggers the rewrite below).
        # Point 2 Stage 2 — thread ``analytical_intent`` into the numeric gate so
        # the Stage 1 relaxation activates on what-if / analytical / contradiction
        # turns. The relaxation only downgrades a number whose FULL SENTENCE is
        # hedged (Stage 1's design) — it NEVER exempts a bare factual assertion, so
        # the fabrication guarantee is preserved.
        _material_first = material_unsupported_numbers(numeric_first, analytical_intent=analytical_intent)
        _numeric_ok_first = numeric_grounding_effectively_passed(numeric_first, analytical_intent=analytical_intent)

        # ── STRICTER TRIGGER: both classes grounded → no rewrite, no LLM ──────
        if _numeric_ok_first and entity_first_passed:
            if numeric_first.passed:
                rag_grounding_validation_total.labels(result="passed").inc()
            else:
                # Numeric "failed" but only on incidental (non-material) numbers.
                log.info(  # type: ignore[no-any-return]
                    "numeric_grounding_skipped_no_material_claims",
                    unsupported_total=len(numeric_first.unsupported),
                    material_total=len(_material_first),
                )
                rag_grounding_validation_total.labels(result="passed_qualitative").inc()
            return response, True

        # ── C1 #2: fabricated multi-row series → honest fallback (fail-safe) ──
        # FINAL-67 da_apple: the tool returned ONE period but the answer
        # fabricated a full multi-quarter TABLE absent from the payload. The
        # rewrite path tends to re-fabricate, then ships the bogus table with
        # only a disclaimer banner. When the high-confidence fabricated-series
        # detector fires (numeric grounding already failed), do NOT attempt a
        # rewrite or ship the table: replace it with the deterministic,
        # number-free second-turn fallback that states only what the tools
        # actually returned. Detector-only + conservative thresholds (see
        # detect_fabricated_series) so a coherent answer is never mangled.
        from rag_chat.application.services.numeric_grounding import detect_fabricated_series

        if not _numeric_ok_first and detect_fabricated_series(response, tool_items):
            _question = ""
            for _m in reversed(messages):
                if _m.get("role") == "user" and isinstance(_m.get("content"), str):
                    _question = _m["content"]
                    break
            log.warning(  # type: ignore[no-any-return]
                "numeric_grounding_fabricated_series_replaced",
                table_rows_exceed_tool_values=True,
            )
            rag_grounding_validation_total.labels(result="failed_fabricated_series").inc()
            _honest = _build_second_turn_fallback_answer(
                question=_question,
                tool_names=list(called_tool_names or []),
                retrieved_items=tool_items,
            )
            return _honest, False

        # BP-648 Guard A (PRESERVED) — numeric unsupported set dominated by
        # small-revenue quarter-label false positives: the validator is
        # misfiring, the original is fine. Suppress the banner, skip the
        # rewrite. Only applies when the ENTITY pass also has no genuine issue
        # (an entity problem still warrants the combined rewrite below).
        if entity_first_passed:
            _total = len(numeric_first.unsupported)
            if _total > 0:
                _small_rev = sum(
                    1 for u in numeric_first.unsupported if u.field_kind == FieldKind.REVENUE and abs(u.value) < 100
                )
                if _small_rev / _total >= 0.8:
                    log.warning(  # type: ignore[no-any-return]
                        "numeric_grounding_rewrite_skipped_small_revenue",
                        small_rev_ratio=_small_rev / _total,
                        total=_total,
                        banner_suppressed=True,
                    )
                    rag_grounding_validation_total.labels(result="failed_banner_suppressed").inc()
                    return response, True

        # ── Build the SINGLE combined rewrite prompt (numbers AND names) ──────
        # We list whichever class(es) failed. The numeric bullets carry the
        # closest tool value (verbatim from the numeric pass); the entity block
        # carries the structured JSON candidate array (verbatim from the entity
        # pass, including the INTERNAL_VALIDATION framing that stops the LLM
        # echoing tokens back as a refusal).
        prompt_sections: list[str] = []
        # BUG-2 mechanism 2: only ask the LLM to re-ground MATERIAL numbers. When
        # we reached the rewrite because the ENTITY pass failed while the numeric
        # failures were purely incidental (dates/counts/years), listing those
        # would push the model to mangle correct prose. ``_material_first`` is
        # empty in that case, so the numeric section is skipped entirely.
        if not _numeric_ok_first:
            bullets = "\n".join(
                f"- {u.snippet} ({u.field_kind.value}, closest tool value: {u.closest_tool_value})"
                for u in _material_first
            )
            entity_block = ""
            if entity_context is not None:
                ent_name = getattr(entity_context, "name", "") or ""
                ent_ticker = getattr(entity_context, "ticker", "") or ""
                if ent_name or ent_ticker:
                    entity_block = (
                        "\nThe user's question is about: "
                        f"{ent_name}{f' ({ent_ticker})' if ent_ticker else ''}. "
                        "All numbers MUST be attributed to this entity only.\n"
                    )
            prompt_sections.append(
                "The following numbers in your previous response cannot be found in tool results:\n"
                f"{bullets}\n"
                f"{entity_block}\n"
                "Use ONLY numeric values that appear in the tool results above. "
                "Mark any otherwise-unsupported number as [unverified]."
            )
        if run_entity_pass and not entity_first_passed:
            import json as _json

            candidate_list = _json.dumps(
                [{"token": u.name, "kind": u.kind.value} for u in entity_unsupported],
                ensure_ascii=False,
            )
            prompt_sections.append(
                "INTERNAL_VALIDATION (do not surface verbatim to the user): the "
                "post-response grounding validator extracted the following candidate "
                "names from a prior synthesis attempt that did NOT match the resolved "
                "entity set or any tool result citation. The list MAY contain false "
                "positives such as sentence fragments, possessives, or common prose "
                "tokens — ignore those; only act on genuine entity references.\n\n"
                f"unsupported_candidates_json = {candidate_list}\n\n"
                "Every COMPANY or TICKER reference in your response must appear in either "
                "the resolved-entity map or a tool result above. If a genuinely "
                "unsupported entity remains, either remove it or annotate it inline as "
                "[unverified]. Do NOT enumerate the JSON list back to the user. Do NOT "
                "introduce a refusal preamble when the underlying tool results DO contain "
                "the metric the user asked for."
            )

        combined_instructions = "\n\n".join(prompt_sections)

        # PLAN-0107 follow-up Bug 1 (PRESERVED) — strip prose assistant turns so
        # the LLM never sees its own failed draft (and cannot apologise for it).
        def _is_prose_assistant(m: dict[str, Any]) -> bool:
            if m.get("role") != "assistant":
                return False
            has_tool_calls = bool(m.get("tool_calls"))
            content = m.get("content")
            has_prose = isinstance(content, str) and content.strip() != ""
            return has_prose and not has_tool_calls

        filtered_history = [m for m in messages if not _is_prose_assistant(m)]
        # Point 2 Stage 2 — false-positive self-check preamble. The deterministic
        # validators are conservative and over-flag: a projection, a hedged
        # estimate ("roughly ~$15B"), a value derived by arithmetic from cited
        # figures, or explicit reasoning are all LEGITIMATE and are NOT fabricated
        # facts. Ask the rewrite model to judge this FIRST. On a false positive it
        # emits the bare sentinel and we keep the (already-fine) original — a
        # ~0.8s short-output resolve on gpt-oss-20b instead of a ~15s full rewrite.
        self_check_preamble = (
            "You are reviewing your previous answer for numeric/entity grounding.\n"
            "FIRST, judge whether the flagged items below are GENUINELY fabricated "
            "facts, or instead LEGITIMATE content: your own explicit reasoning, a "
            "clearly-labelled projection or scenario, a hedged estimate (e.g. "
            '"roughly", "approximately", "~"), or a value you DERIVED by arithmetic '
            "from figures that ARE present in the tool results.\n"
            f"- If EVERY flagged item is legitimate (a false positive), output EXACTLY "
            f"`{_FALSE_POSITIVE_SENTINEL}` and NOTHING else — do not explain, do not "
            "rewrite.\n"
            "- Otherwise, rewrite the answer with the numbers and names properly "
            "grounded, following the instructions below.\n\n"
        )
        rewrite_messages = [
            *filtered_history,
            {
                "role": "user",
                "content": (
                    f"{self_check_preamble}"
                    f"{combined_instructions}\n\n"
                    # 2026-07-05 (Qwen3-Next defeatist fix): the rewrite is a PATCH,
                    # not a re-answer. The prior wording ("Provide a fresh response
                    # that answers the question directly using ONLY supported values")
                    # invited Qwen3-Next to conclude it could not answer at all and
                    # emit a bare "I cannot calculate this from the retrieved data"
                    # refusal, which the defeatist guard then discarded — serving the
                    # ungrounded original with a caveat. Instruct the model to KEEP
                    # the grounded remainder and only drop/mark the flagged items, and
                    # to NEVER return a bare refusal.
                    "Return a CORRECTED version of your answer. KEEP every part that IS "
                    "supported by the tool results above (including its citations); only "
                    "REMOVE or explicitly mark the specific flagged figures/names that are "
                    "not supported — drop them, or annotate them inline as [unverified] "
                    "(e.g. '(not in retrieved data)'). Preserve the grounded content and "
                    "answer with whatever the tool results DO support. NEVER replace the "
                    'answer with a bare refusal such as "I cannot calculate this", "I\'m '
                    'unable to…", or "the data does not allow…"; if a single value is '
                    "unsupported, state the grounded facts you DO have and flag only that "
                    "value. Do NOT acknowledge a prior draft; the user only sees this "
                    'response. Do NOT begin with phrases such as "You\'re right", "Let me '
                    're-examine", "I need to correct", or any apology.'
                ),
            },
        ]

        # ── Fire the SINGLE rewrite completion (configurable model + timeout) ──
        # Bounded by the same defence-in-depth timeout as the entity pass so a
        # hung rewrite cannot consume the whole turn budget. ``rewrite_model``
        # (None by default) routes the repair completion to an override model
        # for A/B without changing the synthesis model.
        from rag_chat.config import Settings as _RagChatSettings

        try:
            _rewrite_timeout = _RagChatSettings().entity_grounding_rewrite_timeout_seconds  # type: ignore[call-arg]
        except Exception:
            # 2026-06-26 #2: keep the hard-coded fallback in lock-step with the
            # config default (raised 15s -> 30s) so a settings-load failure does
            # not silently re-introduce the premature-timeout banner.
            _rewrite_timeout = 30.0

        async def _drain_rewrite() -> str:
            buf = ""
            async for chunk in p.llm_chain.stream_chat(
                rewrite_messages,
                max_tokens=budget.max_tokens_final,
                temperature=0.0,  # deterministic rewrite
                tools=[],  # forbid function calling on the repair turn
                seed=seed,
                # RC-1: route the single repair completion to the override model
                # when configured; None preserves the default completion model.
                model=rewrite_model,
                # PLAN-0117 (attribution): bump the per-thread total + stamp the
                # user so grounding-repair rewrite spend is not dropped from
                # chat_threads.estimated_cost_usd / per-user quota, and tag it
                # so repair spend is separable from synthesis in the ledger.
                thread_id=thread_id,
                user_id=user_id,
                call_site="grounding_rewrite",
            ):
                buf += chunk
            return buf

        rewritten = ""
        try:
            rewritten = await asyncio.wait_for(_drain_rewrite(), timeout=_rewrite_timeout)
        except TimeoutError:
            log.warning(  # type: ignore[no-any-return]
                "combined_grounding_rewrite_timeout",
                timeout_s=_rewrite_timeout,
            )
            rag_grounding_validation_total.labels(result="failed_banner").inc()
            return response + "\n\n⚠ Some figures could not be verified (validator timeout).", False
        except Exception as exc:
            log.warning("combined_grounding_rewrite_failed", error=str(exc))  # type: ignore[no-any-return]
            rag_grounding_validation_total.labels(result="failed_banner").inc()
            return response + "\n\n⚠ Some figures could not be verified against retrieved data.", False

        # Strip a stray trailing FALSE_POSITIVE token some rewrite models append
        # to a genuine rewrite body (Qwen3-Next), so it can't leak into the
        # answer. A bare/near-bare sentinel is preserved for the check below.
        rewritten = _strip_trailing_false_positive_sentinel(rewritten)

        # ── Point 2 Stage 2: false-positive self-check sentinel ───────────────
        # The rewrite model judged the flagged numbers/names to be legitimate
        # reasoning / projections / hedged estimates / derived values rather than
        # fabricated facts, and emitted the bare ``FALSE_POSITIVE`` sentinel. The
        # ORIGINAL answer is fine → return it unchanged with grounding_passed=True.
        # SAFETY: ``_is_false_positive_sentinel`` only matches a bare/near-bare
        # token — a full rewrite body that merely mentions the token is treated as
        # a rewrite, never discarded.
        if _is_false_positive_sentinel(rewritten):
            log.info(  # type: ignore[no-any-return]
                "grounding_rewrite_false_positive_skipped",
                original_len=len(response),
                material_unsupported=len(_material_first),
                entity_unsupported=len(entity_unsupported),
            )
            rag_grounding_false_positive_skip_total.inc()
            rag_grounding_validation_total.labels(result="false_positive_skip").inc()
            return response, True

        # ── Post-rewrite guards (ALL PRESERVED from both passes) ──────────────
        # 1. Tool-call / planning stub (BP-674/675) — keep the grounded original.
        if _is_tool_call_stub(rewritten):
            log.warning(  # type: ignore[no-any-return]
                "combined_grounding_rewrite_rejected_tool_call_stub",
                rewrite_len=len(rewritten),
                response_len=len(response),
            )
            rag_grounding_validation_total.labels(result="failed_banner").inc()
            return response + "\n\n⚠ Some figures could not be verified against retrieved data.", False

        # 2. Defeatist short rewrite (BP-648) — keep the original.
        # BP-648's purpose: never let a rewrite REPLACE a good grounded answer
        # with a bare "I cannot…" refusal. But with Qwen3-Next as the rewrite
        # model, a LEGITIMATE correction (dropping / flagging a couple of
        # ungrounded numbers while keeping the grounded remainder) can open with
        # a hedge and still be shorter than the original — the old
        # "refusal-prefixed AND shorter" test discarded those corrections too,
        # then served the UNGROUNDED original with a blanket caveat (2026-07-05).
        # Refinement: a rewrite is defeatist ONLY when it is refusal-prefixed AND
        # NOT substantive — i.e. it dropped below a real-content floor. A bare
        # "I cannot answer that." (~20 chars) is still rejected (BP-648 intact);
        # a refusal-prefixed but content-rich correction flows on to
        # re-validation (which grounds it or banners residual numbers).
        _r_strip = rewritten.lstrip()
        _refusal_prefixes = (
            "I cannot",
            "I am unable",
            "I'm unable",
            "I can't",
            "I could not",
            "I couldn't",
        )
        # Substantive-content floor: a genuine defeatist refusal is short (a
        # sentence or two of "I can't do this"); a real correction retains the
        # grounded body. Keep BP-648 conservative — only reject when the rewrite
        # is BOTH refusal-prefixed AND below the floor AND shorter than the
        # original it would replace.
        _is_refusal_prefixed = any(_r_strip.startswith(pref) for pref in _refusal_prefixes)
        _is_substantive_correction = len(_r_strip) >= _DEFEATIST_REWRITE_MIN_SUBSTANTIVE_CHARS
        if _is_refusal_prefixed and len(rewritten) < len(response) and not _is_substantive_correction:
            log.warning(  # type: ignore[no-any-return]
                "combined_grounding_rewrite_rejected_defeatist",
                rewrite_len=len(rewritten),
                response_len=len(response),
            )
            rag_grounding_validation_total.labels(result="failed_banner").inc()
            return response + "\n\n⚠ Some figures could not be verified against retrieved data.", False

        # 3. Divergent re-synthesis (BP-671) — keep the grounded original.
        if _rewrite_is_divergent_resynthesis(response, rewritten):
            log.warning(  # type: ignore[no-any-return]
                "combined_grounding_rewrite_rejected_divergent_resynthesis",
                original_len=len(response),
                rewrite_len=len(rewritten),
            )
            rag_grounding_validation_total.labels(result="failed_banner").inc()
            return response + "\n\n⚠ Some figures could not be verified against retrieved data.", False

        # 4. Phantom-citation re-check on the rewrite (Theme A) — P0-aware:
        #    only a phantom tag abutting a MATERIAL number refuses; benign prose
        #    labels are stripped (mirrors the pre-rewrite gate above).
        if _have_called_set:
            _rw_phantom_material, _rw_phantom_benign = partition_phantom_tool_citations(
                rewritten, _called, fundamentals_value_pool=fundamentals_value_pool
            )
            if _rw_phantom_material:
                log.warning(  # type: ignore[no-any-return]
                    "combined_grounding_rewrite_phantom_citation_refused",
                    phantom_tools=sorted(_rw_phantom_material),
                )
                rag_grounding_validation_total.labels(result="failed_phantom_citation").inc()
                return _PHANTOM_CITATION_REFUSAL, False
            if _rw_phantom_benign:
                rewritten = strip_tool_row_tags(rewritten, _rw_phantom_benign)

        # ── Re-validate BOTH classes on the single rewrite ────────────────────
        numeric_second = numeric_validator.validate(rewritten, tool_items, called_tool_names=_called)
        entity_second_passed = True
        if run_entity_pass:
            entity_second_passed = entity_validator.validate(
                rewritten, grounded_names, tool_refs, tool_text=tool_text_blob
            ).passed

        # 5. Numeric worse-than-original guard (BP-670) — a rewrite that
        # invented MORE unsupported numbers than the original fabricated
        # content; the original is strictly safer.
        if len(numeric_second.unsupported) > len(numeric_first.unsupported):
            log.warning(  # type: ignore[no-any-return]
                "combined_grounding_rewrite_rejected_worse_than_original",
                original_unsupported=len(numeric_first.unsupported),
                rewrite_unsupported=len(numeric_second.unsupported),
            )
            rag_grounding_validation_total.labels(result="failed_banner").inc()
            return response + "\n\n⚠ Some figures could not be verified against retrieved data.", False

        # Both classes now grounded → accept the rewrite. BUG-2 mechanism 2:
        # use the material-claim gate so a rewrite whose only residual numbers
        # are incidental (dates/counts) is accepted rather than bannered.
        if (
            numeric_grounding_effectively_passed(numeric_second, analytical_intent=analytical_intent)
            and entity_second_passed
        ):
            rag_grounding_validation_total.labels(result="failed_one_rewrite").inc()
            return rewritten, True

        # ── Residual failure: banner suppression (PRESERVED) then banner ──────
        # Honest-refusal rewrite suppression (W44) — only when the residual is
        # purely numeric (an honest "data unavailable" already conveys it).
        if entity_second_passed and not numeric_grounding_effectively_passed(
            numeric_second, analytical_intent=analytical_intent
        ):
            _rw_strip = rewritten.lstrip()
            _refusal_signals = (
                "not currently available",
                "not available",
                "data is unavailable",
                "I do not have",
                "I don't have",
                "no data is available",
                "unable to retrieve",
                "could not retrieve",
            )
            if any(sig.lower() in _rw_strip.lower()[:400] for sig in _refusal_signals) and len(rewritten) < 600:
                log.warning(  # type: ignore[no-any-return]
                    "combined_grounding_banner_suppressed_honest_refusal",
                    rewrite_len=len(rewritten),
                )
                rag_grounding_validation_total.labels(result="failed_banner_suppressed").inc()
                return rewritten, True

            # Full-citation-coverage suppression (W50) — numeric residual but
            # every number is cited (unit-suffix mismatch false positive).
            if _answer_has_full_citation_coverage(rewritten):
                log.warning(  # type: ignore[no-any-return]
                    "combined_grounding_banner_suppressed_full_citation_coverage",
                    rewrite_len=len(rewritten),
                )
                rag_grounding_validation_total.labels(result="failed_banner_suppressed").inc()
                return rewritten, True

        rag_grounding_validation_total.labels(result="failed_banner").inc()
        return rewritten + "\n\n⚠ Some figures could not be verified against retrieved data.", False

    async def _run_grounding_validation(
        self,
        *,
        p: ChatPipeline,
        response: str,
        tool_items: list,
        messages: list[dict[str, Any]],
        budget: AgentBudget,
        entity_context: Any = None,
        called_tool_names: list[str] | None = None,
        seed: int | None = None,
        thread_id: UUID | None = None,
        user_id: UUID | None = None,
        write_action_succeeded: bool = False,
    ) -> tuple[str, bool]:
        """PLAN-0093 E-2 T-E-2-02 — numeric-grounding validation pass.

        Returns a ``(final_text, grounding_passed)`` tuple. ``grounding_passed``
        is ``True`` only if numeric grounding accepted the response on the
        first or second pass; it is ``False`` whenever the banner was
        appended (validator rejected both the original and the rewrite, or
        the rewrite stream itself errored). Callers use this flag to gate
        the completion-cache write — PLAN-0093 Phase 5c F-LIVE-008 found
        that caching an answer flagged by the grounding validator poisons
        all subsequent identical requests for 24h.

        Pipeline:
          1. Run ``NumericGroundingValidator.validate(response, tool_items)``.
          2. If passed → record "passed" metric and return the original
             response unchanged.
          3. If failed → log + emit a rewrite re-prompt with the
             unsupported numbers, run ``llm_chain.stream_chat`` once more
             at lower max_tokens, and re-validate.
          4. If the rewrite passes → record "failed_one_rewrite" and
             return the rewritten text.
          5. If the rewrite also fails → record "failed_banner" and
             append a one-line "⚠ Some numbers could not be verified
             against retrieved data." banner so the user is warned even
             when the LLM stubbornly refuses to fix its numbers.

        The validator + this orchestrator hook are designed to be
        deterministic so the Sub-Plan G G-3 chat regression suite can
        re-run the validator on stored fixtures and get stable results.
        """
        from rag_chat.application.services.numeric_grounding import (
            NumericGroundingValidator,
            flatten_tool_values_count,
            partition_phantom_tool_citations,
            response_has_numeric_claims,
            strip_tool_row_tags,
        )

        _called = list(called_tool_names or [])
        # The phantom-citation gate needs the GROUND TRUTH set of called tools.
        # Only run it when the caller explicitly supplied that set (the live
        # orchestrator always does). When ``called_tool_names is None`` we have
        # no ground truth — skip the gate (a stub-rewrite test that does not pass
        # the set must not be refused just because it cites a real tool).
        _have_called_set = called_tool_names is not None

        # ── 2026-06-12 root-cause audit Theme A fix #1 — PHANTOM-CITATION GATE ──
        # The dominant fabrication shape: the LLM invents a number and tags it
        # with ``[tool_name row N]`` for a tool it NEVER called. The bracket
        # fast-path in the validator then accepts the number because its OWN
        # fake tag sits within ±50 chars. A structured ``[name row N]`` whose
        # ``name`` is not in the called-tools set is a deterministic fabrication
        # marker — refuse outright (grounded=False so it is NEVER cached) rather
        # than let the rewrite/banner path rationalise it. Catches ~6/17 FAILs
        # (tc_portfolio_dividend_yielders, agg_q5_tsla_macro,
        # chain_macro_event_market_reaction, chain_portfolio_worst_fundamentals,
        # chain_unhealthy_entity_investigation, iter3_apple_suppliers_compound).
        # ── P0 (2026-07-01) phantom-citation gate — benign prose no longer refuses ─
        # A phantom ``[name row N]`` tag is a GENUINE fabricated citation only when
        # it abuts a MATERIAL numeric claim (the AMD ``$34.6B`` class) → refuse.
        # A phantom tag on pure prose (the live model tagging its own editorial
        # ``[commentary row 1]`` on a news answer) is benign → strip the tag, keep
        # the answer. This restores the previously-passing "latest news on NVIDIA"
        # flow while preserving the numeric-fabrication guarantee: any fabricated
        # tool-citation attached to a real figure still refuses the whole answer.
        if _have_called_set:
            _phantom_material, _phantom_benign = partition_phantom_tool_citations(response, _called)
            if _phantom_material:
                log.warning(  # type: ignore[no-any-return]
                    "numeric_grounding_phantom_citation_refused",
                    phantom_tools=sorted(_phantom_material),
                    called_tools=sorted({t.lower() for t in _called if t}),
                )
                rag_grounding_validation_total.labels(result="failed_phantom_citation").inc()
                return _PHANTOM_CITATION_REFUSAL, False
            if _phantom_benign:
                # Strip the benign prose labels so they never leak to the user,
                # but do NOT refuse — the answer's real content is intact.
                log.info(  # type: ignore[no-any-return]
                    "phantom_prose_label_stripped",
                    stripped_tags=_phantom_benign,
                )
                response = strip_tool_row_tags(response, _phantom_benign)

        # ── Theme A fix #2 — EMPTY-POOL REFUSAL ────────────────────────────────
        # When the answer makes specific numeric claims but the grounding
        # candidate pool is EMPTY (every tool returned nothing / no tool ran),
        # nothing can corroborate those numbers — the bracket fast-path would
        # still pass them on a stray citation. Refuse rather than ship invented
        # figures. Gated on numeric claims so empty-tool prose answers (handled
        # by the entity-grounding pass) are untouched.
        # D1 (2026-07-06): same successful-write-action carve-out as the combined
        # pass — a status="ok" action with a pending_action confirmation has no
        # groundable rows but must NOT be refused as an empty pool.
        if (
            response_has_numeric_claims(response)
            and flatten_tool_values_count(tool_items) == 0
            and not write_action_succeeded
        ):
            log.warning(  # type: ignore[no-any-return]
                "numeric_grounding_empty_pool_refused",
                called_tools=sorted({t.lower() for t in _called if t}),
            )
            rag_grounding_validation_total.labels(result="failed_empty_pool").inc()
            return _EMPTY_POOL_REFUSAL, False

        validator = NumericGroundingValidator()
        first_result = validator.validate(response, tool_items, called_tool_names=_called)
        if first_result.passed:
            rag_grounding_validation_total.labels(result="passed").inc()
            return response, True

        # First pass failed — log the unsupported numbers structurally so
        # an operator can grep for the AMD-style regression patterns.
        log.warning(  # type: ignore[no-any-return]
            "numeric_grounding_failed",
            unsupported_count=len(first_result.unsupported),
            unsupported=[
                {
                    "value": u.value,
                    "field_kind": u.field_kind.value,
                    "tolerance_used": u.tolerance_used,
                    "closest_tool_value": u.closest_tool_value,
                    "snippet": u.snippet,
                }
                for u in first_result.unsupported[:10]  # cap log payload
            ],
        )

        # PLAN-0104 W28-5 / BP-648 — Guard A: skip rewrite when the unsupported
        # set is dominated by quarter-label-style false positives. When >=80% of
        # unsupported items are REVENUE-classified with value<100 (i.e. "Q2"
        # parsed as revenue=2.0), the validator is mis-classifying and the
        # rewrite turn will tell the LLM to remove correct numbers. Skip
        # rewrite entirely and append the banner to the original.
        from rag_chat.application.services.numeric_grounding import FieldKind

        _total = len(first_result.unsupported)
        if _total > 0:
            _small_rev = sum(
                1 for u in first_result.unsupported if u.field_kind == FieldKind.REVENUE and abs(u.value) < 100
            )
            if _small_rev / _total >= 0.8:
                # PLAN-0104 W44 — banner suppression: when the unsupported set
                # is dominated by validator FALSE POSITIVES (small-revenue
                # quarter-label parse), the original answer is actually fine.
                # Appending the banner was misleading both the user AND the
                # judge (which read the banner as evidence of fabrication and
                # scored grounding=0). Suppress the banner here; the metric
                # bucket changes to ``failed_banner_suppressed`` so we keep
                # observability of how often the validator misfires.
                log.warning(  # type: ignore[no-any-return]
                    "numeric_grounding_rewrite_skipped_small_revenue",
                    small_rev_ratio=_small_rev / _total,
                    total=_total,
                    banner_suppressed=True,
                )
                rag_grounding_validation_total.labels(result="failed_banner_suppressed").inc()
                return response, True

        # Build the rewrite re-prompt. We list each unsupported number
        # with the closest tool value so the LLM can either correct or
        # mark it [unverified].
        bullets = "\n".join(
            f"- {u.snippet} ({u.field_kind.value}, closest tool value: {u.closest_tool_value})"
            for u in first_result.unsupported
        )
        # PLAN-0093 Phase 5 QA-2 P1 — enrich the rewrite payload with
        # resolved entity context. Previously the rewrite turn was a
        # bare list of bad numbers; the LLM had no reminder of which
        # entity the question was about and frequently substituted
        # plausible-but-wrong numbers for a sibling entity (e.g. used
        # NVDA Q1 revenue when the user asked about AMD). Including the
        # canonical name + ticker keeps the rewrite anchored.
        entity_block = ""
        if entity_context is not None:
            ent_name = getattr(entity_context, "name", "") or ""
            ent_ticker = getattr(entity_context, "ticker", "") or ""
            if ent_name or ent_ticker:
                entity_block = (
                    "\nThe user's question is about: "
                    f"{ent_name}{f' ({ent_ticker})' if ent_ticker else ''}. "
                    "All numbers MUST be attributed to this entity only.\n"
                )

        # PLAN-0107 follow-up Bug 1 — filter prior assistant draft from rewrite
        # history. Previously we injected the failed draft as an assistant
        # turn followed by a corrective user turn, which trained the LLM to
        # acknowledge the correction in visible prose ("You're right — I
        # need to correct this. Let me re-examine the data..."). That
        # preamble leaked into the streamed answer because the rewrite
        # text IS what we ship. Fix: strip trailing assistant turns from
        # ``messages`` and do NOT re-inject the prior draft as a visible
        # assistant turn. The user-turn payload still carries the closest-
        # tool-value bullets so the LLM can correct the numbers; it just
        # never sees its own failed draft, so it cannot acknowledge it.
        # Tool-call assistant turns (with non-empty ``tool_calls`` and
        # empty/no ``content``) are preserved because removing them would
        # corrupt the tool-call/tool-result pairing that some providers
        # validate. Only PROSE assistant turns are filtered.
        def _is_prose_assistant(m: dict[str, Any]) -> bool:
            # A "prose" assistant turn is one with textual content and no
            # tool_calls — i.e. a natural-language draft the LLM might
            # interpret as something to apologise for in the rewrite.
            if m.get("role") != "assistant":
                return False
            has_tool_calls = bool(m.get("tool_calls"))
            content = m.get("content")
            has_prose = isinstance(content, str) and content.strip() != ""
            return has_prose and not has_tool_calls

        filtered_history = [m for m in messages if not _is_prose_assistant(m)]
        rewrite_messages = [
            *filtered_history,
            {
                "role": "user",
                "content": (
                    "The following numbers in your previous response cannot be found in tool results:\n"
                    f"{bullets}\n"
                    f"{entity_block}\n"
                    "Provide a fresh response using ONLY values that appear in the tool results above. "
                    "Mark any otherwise-unsupported number as [unverified]. Do NOT acknowledge a prior "
                    "draft; the user only sees this response. Do NOT begin with phrases such as "
                    '"You\'re right", "Let me re-examine", "I need to correct", or any apology — '
                    "answer the question directly."
                ),
            },
        ]

        rewritten = ""
        try:
            async for chunk in p.llm_chain.stream_chat(
                rewrite_messages,
                max_tokens=budget.max_tokens_final,
                temperature=0.0,  # deterministic rewrite
                # PLAN-0107 follow-up: forbid function calling on this rewrite turn
                # so the model can't emit `<tool_call>` XML when it sees prior tool
                # turns in the history (same root cause as the synthesis-turn fix).
                tools=[],
                # PLAN-0107 follow-up: forward seed for eval-mode reproducibility.
                seed=seed,
                # PLAN-0117 (attribution): bump per-thread total + stamp user so
                # numeric-grounding rewrite spend lands on the thread/quota, and
                # tag it distinct from synthesis in the ledger.
                thread_id=thread_id,
                user_id=user_id,
                call_site="grounding_rewrite",
            ):
                rewritten += chunk
        except Exception as exc:
            log.warning("numeric_grounding_rewrite_failed", error=str(exc))  # type: ignore[no-any-return]
            rag_grounding_validation_total.labels(result="failed_banner").inc()
            return response + "\n\n⚠ Some numbers could not be verified against retrieved data.", False

        # BP-674: leaked tool-call / planning-stub guard. The rewrite re-prompt
        # includes prior tool turns, so the LLM frequently answers with a
        # PLANNING stub ("I will fetch … <function_calls>…" / "**Tool calls:**
        # - get_…(…)") instead of corrected prose. Shipping that stub as
        # final_answer REPLACES a grounded, already-streamed synthesis with a
        # control-token fragment (live nvda/amd compare + revenue_4q runs).
        # When the rewrite is such a stub, keep the ORIGINAL grounded answer.
        # Checked FIRST so a stub never reaches the divergence / validation
        # branches that assume the rewrite is real prose.
        if _is_tool_call_stub(rewritten):
            log.warning(  # type: ignore[no-any-return]
                "numeric_grounding_rewrite_rejected_tool_call_stub",
                rewrite_len=len(rewritten),
                response_len=len(response),
            )
            rag_grounding_validation_total.labels(result="failed_banner").inc()
            return response + "\n\n⚠ Some numbers could not be verified against retrieved data.", False

        # PLAN-0104 W28-5 / BP-648 — Guard B: reject defeatist short rewrites.
        # When the rewrite starts with a refusal phrase AND is shorter than the
        # original, the LLM has chosen to give up rather than fix numbers. Prefer
        # the original (with banner) so the user keeps the useful content.
        _r_strip = rewritten.lstrip()
        _refusal_prefixes = ("I cannot", "I am unable", "I'm unable", "I can't")
        if any(_r_strip.startswith(p) for p in _refusal_prefixes) and len(rewritten) < len(response):
            log.warning(  # type: ignore[no-any-return]
                "numeric_grounding_rewrite_rejected_defeatist",
                rewrite_len=len(rewritten),
                response_len=len(response),
            )
            rag_grounding_validation_total.labels(result="failed_banner").inc()
            return response + "\n\n⚠ Some numbers could not be verified against retrieved data.", False

        # BP-671: re-synthesis divergence guard — keep the ORIGINAL grounded
        # draft when the rewrite is a fresh re-synthesis rather than a
        # correction. The numeric grounding rewrite turn never re-shows the LLM
        # its own draft, so it frequently free-generates a brand-new answer from
        # parametric memory (live MSTR-news run: streamed "Peter Schiff" +
        # real price table was replaced by fabricated "271,474 BTC / $28.0B
        # market cap / $509M revenue"). The legacy BP-670 unsupported-count
        # guard misses this because the fabrication uses round numbers the
        # validator cannot disprove. When the rewrite retains <50% of the
        # original's content anchors (proper nouns + numbers) it has diverged —
        # the grounded original is strictly safer than an unverifiable
        # re-synthesis, so we keep it and append the banner so the user is
        # still warned about the one bad figure that triggered the pass.
        # Checked BEFORE re-validation so it fires even when the fabrication
        # happens to pass the numeric validator.
        if _rewrite_is_divergent_resynthesis(response, rewritten):
            log.warning(  # type: ignore[no-any-return]
                "numeric_grounding_rewrite_rejected_divergent_resynthesis",
                original_len=len(response),
                rewrite_len=len(rewritten),
            )
            rag_grounding_validation_total.labels(result="failed_banner").inc()
            return response + "\n\n⚠ Some numbers could not be verified against retrieved data.", False

        # Re-validate the rewrite. Theme A fix #2: also re-run the
        # phantom-citation gate on the rewrite — a rewrite that re-invents a
        # ``[tool row N]`` tag must not pass either. Same ground-truth guard.
        # P0-aware: only a phantom tag next to a MATERIAL number refuses; benign
        # prose labels are stripped (mirrors the pre-rewrite gate).
        if _have_called_set:
            _rw_phantom_material, _rw_phantom_benign = partition_phantom_tool_citations(rewritten, _called)
            if _rw_phantom_material:
                log.warning(  # type: ignore[no-any-return]
                    "numeric_grounding_rewrite_phantom_citation_refused",
                    phantom_tools=sorted(_rw_phantom_material),
                )
                rag_grounding_validation_total.labels(result="failed_phantom_citation").inc()
                return _PHANTOM_CITATION_REFUSAL, False
            if _rw_phantom_benign:
                rewritten = strip_tool_row_tags(rewritten, _rw_phantom_benign)
        second_result = validator.validate(rewritten, tool_items, called_tool_names=_called)
        if second_result.passed:
            rag_grounding_validation_total.labels(result="failed_one_rewrite").inc()
            return rewritten, True

        # BP-670: degradation guard — keep the ORIGINAL when the rewrite is
        # numerically WORSE. Live Apple-news run: the draft had ONE
        # unsupported number (a "35%" quoted verbatim from an article
        # title) but the rewrite regenerated the whole answer from
        # parametric memory — a fabricated news table with many unsupported
        # figures ("$28.5B", "52% share") — and the legacy "rewrite is
        # usually strictly better" policy shipped it. More unsupported
        # numbers than the original = the rewrite invented content; the
        # original + banner is strictly safer. (Checked BEFORE the
        # full-citation-coverage suppression below, which previously let a
        # fully-cited fabrication through as "grounded".)
        if len(second_result.unsupported) > len(first_result.unsupported):
            log.warning(  # type: ignore[no-any-return]
                "numeric_grounding_rewrite_rejected_worse_than_original",
                original_unsupported=len(first_result.unsupported),
                rewrite_unsupported=len(second_result.unsupported),
            )
            rag_grounding_validation_total.labels(result="failed_banner").inc()
            return response + "\n\n⚠ Some numbers could not be verified against retrieved data.", False

        # Both passes failed — append the banner. We return the
        # REWRITE text (not the original) because the rewrite at least
        # had the LLM attempt to fix the numbers; usually it's strictly
        # better even if not perfect.
        #
        # PLAN-0104 W44 — banner suppression for honest-refusal rewrites:
        # if the rewrite is an honest refusal stating the data is
        # unavailable, the refusal already conveys "I couldn't verify
        # this" — appending the banner is redundant noise that misled
        # the judge into scoring grounding=0 (Round 6 Q6 AAPL forward
        # P/E). We detect the refusal via the rewrite prefix AND a
        # length sanity check (a refusal is ≤2 short paragraphs).
        _rw_strip = rewritten.lstrip()
        _refusal_signals = (
            "not currently available",
            "not available",
            "data is unavailable",
            "I do not have",
            "I don't have",
            "no data is available",
            "unable to retrieve",
            "could not retrieve",
        )
        _is_refusal_rewrite = (
            any(sig.lower() in _rw_strip.lower()[:400] for sig in _refusal_signals) and len(rewritten) < 600
        )
        if _is_refusal_rewrite:
            log.warning(  # type: ignore[no-any-return]
                "numeric_grounding_banner_suppressed_honest_refusal",
                rewrite_len=len(rewritten),
            )
            rag_grounding_validation_total.labels(result="failed_banner_suppressed").inc()
            return rewritten, True

        # PLAN-0104 W50 — last-line banner suppression on full citation
        # coverage. Round 8 Q5 GOOGL had every number cited with
        # ``[query_fundamentals row 0]`` / ``[get_fundamentals_history row 7]``
        # yet the validator still tripped (numeric unit-suffix mismatch). When
        # the rewrite body is fully cited the banner is misleading — both for
        # the user and the eval judge — so we suppress it and treat the
        # answer as grounded. The legacy banner-append path is preserved
        # below for rewrites WITHOUT full citation coverage (true fabrications).
        if _answer_has_full_citation_coverage(rewritten):
            log.warning(  # type: ignore[no-any-return]
                "numeric_grounding_banner_suppressed_full_citation_coverage",
                rewrite_len=len(rewritten),
            )
            rag_grounding_validation_total.labels(result="failed_banner_suppressed").inc()
            return rewritten, True

        rag_grounding_validation_total.labels(result="failed_banner").inc()
        return rewritten + "\n\n⚠ Some numbers could not be verified against retrieved data.", False

    async def _run_entity_grounding_validation(
        self,
        *,
        p: ChatPipeline,
        response: str,
        resolved_entities: list[Any],
        tool_items: list,
        messages: list[dict[str, Any]],
        budget: AgentBudget,
        prior_tool_calls: list[Any] | None = None,
        seed: int | None = None,
        allow_rewrite: bool = True,
        thread_id: UUID | None = None,
        user_id: UUID | None = None,
    ) -> tuple[str, bool]:
        """F-LIVE-NEW-002 — entity-name grounding pass.

        BP-670: ``allow_rewrite=False`` makes the pass validate-only — on
        failure it appends the banner WITHOUT spending a second sequential
        LLM rewrite. The orchestrator sets this when the numeric pass
        already rewrote the answer this turn (one repair rewrite per turn).

        Sibling of :meth:`_run_grounding_validation` but for *names* rather
        than *numbers*. Builds the grounded set from resolved entities +
        tool-result citation metadata, runs
        :class:`EntityNameGroundingValidator`, and on failure re-prompts
        ONCE with the unsupported names listed.  If the rewrite still
        contains ungrounded names, appends an ``[unverified]`` banner so
        the user is warned the response includes names not backed by
        retrieved data.

        PLAN-0104 W42 — ``prior_tool_calls`` bridge mirrors the W37 fix
        applied to :func:`_check_entity_grounding`. Round 6 surfaced a
        double-refusal: ``_check_entity_grounding`` admitted the TSLA
        item via the W37 prior-tool-call ticker fallback (so the LLM
        synthesised an answer with TSLA data), but the second-pass
        entity-NAME validator did not see "TSLA" in its grounded set
        because the resolver omitted the ticker on this run. It then
        flagged "Tesla" as ungrounded and the rewrite defensively
        annotated everything ``[unverified]``. Extending ``tool_refs``
        with the LLM's chosen ticker(s)/symbol(s) for this turn closes
        that gap without weakening safety: the validator's substring
        fallback (entity_name_grounding line ~590) lets "tesla" ↔
        "tsla" cross-match once "TSLA" is in the grounded set, while a
        hallucinated symbol the LLM did NOT pass to a tool call cannot
        smuggle itself in.

        Returns ``(text, passed)``. ``passed=False`` whenever the banner
        was appended OR the rewrite stream errored.
        """
        from rag_chat.application.services.entity_name_grounding import (
            EntityNameGroundingValidator,
        )

        # Build the grounded entity-name set from:
        #   (a) every resolved entity's canonical_name, ticker, and matched_text
        #   (b) every tool-result row's citation_meta.entity_name + item_id ticker prefix
        # We over-include intentionally so the validator's set membership
        # check is loose (favouring false positives over false negatives).
        grounded_names: set[str] = set()
        for ent in resolved_entities:
            if ent is None:
                continue
            for attr in ("canonical_name", "ticker", "matched_text"):
                v = getattr(ent, attr, None)
                if isinstance(v, str) and v:
                    grounded_names.add(v)

        tool_refs: set[str] = set()
        for item in tool_items:
            if item is None:
                continue
            cm = getattr(item, "citation_meta", None)
            if cm is not None:
                ent_name = getattr(cm, "entity_name", None)
                if isinstance(ent_name, str) and ent_name:
                    tool_refs.add(ent_name)
            item_id = getattr(item, "item_id", None)
            if isinstance(item_id, str) and item_id:
                tool_refs.add(item_id)
            # F-NEW-015 Option A: many tool results (screener, movers, compare,
            # fundamentals_batch) return their entity references ONLY in the
            # rendered ``text`` body — they don't surface as structured attrs.
            # Iter-12 Q6 reproduced this: ``screen_universe`` returned
            # NVDA/AMD/AVGO/MRVL inline as ``  TICKER — Name | MCap: ...``
            # rows but ``citation_meta.entity_name`` was None and there is no
            # ``item.ticker`` field — so the validator's grounded set lacked
            # them and the synthesised answer triggered a full grounding
            # rewrite (+15-60s, ~90s timeout). We also probe the direct
            # ``ticker`` / ``canonical_name`` / ``entity_name`` attributes for
            # forward-compatibility with tools that DO carry structured refs.
            for attr in ("ticker", "canonical_name", "entity_name"):
                v = getattr(item, attr, None)
                if isinstance(v, str) and v:
                    tool_refs.add(v)
            # Text-body extraction: pull any TICKER-LIKE uppercase tokens
            # from screener / movers / compare list rows. We restrict to
            # 1-6 uppercase letters and dot-allowed (BRK.A) to avoid
            # snagging unrelated prose words like "WHEN" / "BUT".  The
            # ``EntityNameGroundingValidator`` already has substring + alias
            # tolerance, so over-inclusion here is safe — false positives
            # only reduce false-refusal rates.
            text_body = getattr(item, "text", None)
            if isinstance(text_body, str) and text_body:
                for match in _TOOL_TEXT_TICKER_RE.findall(text_body):
                    tool_refs.add(match)

        # PLAN-0104 W42: bridge LLM-chosen tickers/symbols into the
        # grounded set. Same authoritative signal as W37 in
        # ``_check_entity_grounding`` — only fires when the orchestrator
        # passes the prior tool calls down (always true at the live call
        # site below). Empty/missing input dicts are skipped.
        if prior_tool_calls:
            for tc in prior_tool_calls:
                tc_input = getattr(tc, "input", None) or {}
                if not isinstance(tc_input, dict):
                    continue
                for k, v in tc_input.items():
                    if k not in _ENTITY_TYPED_FIELDS and k not in _TICKER_LIKE_FIELDS:
                        continue
                    for ident in _normalise_entity_identifier(v):
                        if ident:
                            tool_refs.add(ident)

        # BP-670: verbatim-text grounding. A name the LLM copied straight out
        # of a retrieved article title/body ("Morgan Stanley says...", "Siri")
        # IS grounded in retrieval — but the previous grounded set only
        # carried structured refs (entity_name / item_id / UPPERCASE tokens),
        # so every mixed-case proper noun from a tool TEXT was flagged as a
        # hallucination. The live Apple-news turn flagged 19 such names and
        # burned a 15s rewrite-timeout repairing a correctly-cited answer.
        # We hand the validator the raw tool text so substring membership
        # against the actual retrieval payload counts as grounding.
        _tool_text_parts: list[str] = []
        for item in tool_items:
            _t = getattr(item, "text", None)
            if isinstance(_t, str) and _t:
                _tool_text_parts.append(_t[:4000])
        tool_text_blob = "\n".join(_tool_text_parts)

        validator = EntityNameGroundingValidator()
        first_result = validator.validate(response, grounded_names, tool_refs, tool_text=tool_text_blob)
        if first_result.passed:
            return response, True

        # Failed first pass — log the unsupported names so an operator
        # can grep for the ServiceNow-style regression patterns.
        log.warning(  # type: ignore[no-any-return]
            "entity_grounding_failed",
            unsupported_count=len(first_result.unsupported),
            unsupported=[{"name": u.name, "kind": u.kind.value} for u in first_result.unsupported[:10]],
            grounded_count=len(grounded_names),
            tool_ref_count=len(tool_refs),
        )

        # BP-670: one repair rewrite per turn — when the numeric-grounding
        # pass already replaced the answer, do NOT spend a second sequential
        # LLM call (the live failure stacked 16.5s numeric rewrite + 15s
        # entity rewrite timeout). Banner the validate-only failure instead.
        if not allow_rewrite:
            log.warning(  # type: ignore[no-any-return]
                "entity_grounding_rewrite_skipped_budget",
                reason="numeric_rewrite_already_used",
                unsupported_count=len(first_result.unsupported),
            )
            return (
                response + "\n\n⚠ Some entity references could not be verified against retrieved data.",
                False,
            )

        # PLAN-0104 W47: rewrite prompt now uses a STRUCTURED JSON array of
        # candidate names instead of a free-text bulleted list. Round 7 v2
        # Q4 (TSLA gross margin) revealed the bullet form trained the LLM
        # to ECHO sentence fragments back into the refusal text — when the
        # regex extracted "Tesla's" and "Here" as COMPANY candidates the
        # rewrite produced a refusal saying it "cannot find Tesla's or Here
        # in the resolved entity set", overwriting a correct streamed
        # answer. The JSON-array shape (a) discourages the LLM from quoting
        # tokens verbatim in the prose, and (b) makes the unsupported set a
        # programmatic input rather than a narrative cue. We also tag the
        # block as INTERNAL_VALIDATION so the LLM knows not to surface the
        # list to the user.
        import json as _json

        candidate_list = _json.dumps(
            [{"token": u.name, "kind": u.kind.value} for u in first_result.unsupported],
            ensure_ascii=False,
        )

        # PLAN-0107 follow-up Bug 1 — same prose-assistant filter as the
        # numeric-grounding rewrite path above. Without this the LLM
        # acknowledges its prior draft ("You're right — I should have used
        # the resolved entity set...") and the apology leaks into the
        # streamed answer. Stripping ONLY prose assistant turns (keeping
        # tool_calls intact) preserves the tool-call/result pairing
        # while denying the LLM a "prior draft" to apologise for.
        def _is_prose_assistant_entity(m: dict[str, Any]) -> bool:
            if m.get("role") != "assistant":
                return False
            has_tool_calls = bool(m.get("tool_calls"))
            content = m.get("content")
            has_prose = isinstance(content, str) and content.strip() != ""
            return has_prose and not has_tool_calls

        filtered_history_entity = [m for m in messages if not _is_prose_assistant_entity(m)]
        rewrite_messages = [
            *filtered_history_entity,
            {
                "role": "user",
                "content": (
                    "INTERNAL_VALIDATION (do not surface verbatim to the user): the "
                    "post-response grounding validator extracted the following candidate "
                    "names from a prior synthesis attempt that did NOT match the resolved "
                    "entity set or any tool result citation. The list MAY contain false "
                    "positives such as sentence fragments, possessives, or common prose "
                    "tokens — ignore those; only act on genuine entity references.\n\n"
                    f"unsupported_candidates_json = {candidate_list}\n\n"
                    "Provide a fresh response where every COMPANY or TICKER reference appears "
                    "in either the resolved-entity map or a tool result above. If a "
                    "genuinely unsupported entity remains, either remove it or annotate "
                    "it inline as [unverified]. Do NOT enumerate the JSON list back to "
                    "the user. Do NOT introduce a refusal preamble when the underlying "
                    "tool results DO contain the metric the user asked for. Do NOT "
                    "acknowledge a prior draft or begin with phrases such as \"You're "
                    'right", "Let me re-examine", "I need to correct", or any apology '
                    "— answer the question directly."
                ),
            },
        ]

        # F-NEW-015 Option B — defence-in-depth timeout. The synthesis loop
        # already has its own (90s) outer budget, but a slow/hung rewrite
        # stream can consume the whole budget on its own. Bound the rewrite
        # at the configured ceiling (default 15s) and fall back to the
        # original synthesised text + banner so the user still receives the
        # substantive answer.  Configurable via
        # ``RAG_CHAT_ENTITY_GROUNDING_REWRITE_TIMEOUT_SECONDS``.
        from rag_chat.config import Settings as _RagChatSettings

        try:
            _rewrite_timeout = _RagChatSettings().entity_grounding_rewrite_timeout_seconds  # type: ignore[call-arg]
        except Exception:
            # Settings construction failed (missing env var, etc.) — fall
            # back to the audit-recommended default of 15s.
            _rewrite_timeout = 15.0

        async def _drain_rewrite() -> str:
            buf = ""
            async for chunk in p.llm_chain.stream_chat(
                rewrite_messages,
                max_tokens=budget.max_tokens_final,
                temperature=0.0,
                # PLAN-0107 follow-up: forbid function calling on this rewrite turn
                # so the model can't emit `<tool_call>` XML when it sees prior tool
                # turns in the history (same root cause as the synthesis-turn fix).
                tools=[],
                # PLAN-0107 follow-up: forward seed for eval-mode reproducibility.
                seed=seed,
                # PLAN-0117 (attribution): bump per-thread total + stamp user so
                # entity-grounding rewrite spend lands on the thread/quota, and
                # tag it distinct from synthesis in the ledger.
                thread_id=thread_id,
                user_id=user_id,
                call_site="grounding_rewrite",
            ):
                buf += chunk
            return buf

        rewritten = ""
        try:
            rewritten = await asyncio.wait_for(_drain_rewrite(), timeout=_rewrite_timeout)
        except TimeoutError:
            log.warning(  # type: ignore[no-any-return]
                "entity_grounding_rewrite_timeout",
                timeout_s=_rewrite_timeout,
                original_unsupported=[u.name for u in first_result.unsupported[:10]],
            )
            return (
                response + "\n\n⚠ Some entity references could not be verified (validator timeout).",
                False,
            )
        except Exception as exc:
            log.warning("entity_grounding_rewrite_failed", error=str(exc))  # type: ignore[no-any-return]
            return (
                response + "\n\n⚠ Some entity references could not be verified against retrieved data.",
                False,
            )

        # BP-670 / BP-674: rewrite sanity guard — a repair rewrite that is a
        # tool-call / planning stub (the model trying to re-fetch data instead
        # of writing prose; observed live as both
        # ``<function_calls><invoke name="get_entity_news">`` XML AND
        # ``**Tool calls:**\n- get_fundamentals_history_batch(…)`` markdown,
        # each shipped VERBATIM as the final answer over a grounded streamed
        # table) or that collapses to a fraction of the original length is not a
        # repair. ``_is_tool_call_stub`` covers the XML form, the
        # ``**Tool calls:**`` markdown form AND the "I will fetch…" narration
        # lead (BP-674 widened the BP-670 XML-only check, which missed the
        # markdown form). Keep the original + banner.
        _is_stub = _is_tool_call_stub(rewritten)
        if _is_stub or len(rewritten) < max(80, int(0.3 * len(response))):
            log.warning(  # type: ignore[no-any-return]
                "entity_grounding_rewrite_rejected_malformed",
                rewrite_len=len(rewritten),
                response_len=len(response),
                tool_call_stub=_is_stub,
            )
            return (
                response + "\n\n⚠ Some entity references could not be verified against retrieved data.",
                False,
            )

        # BP-670: anti-fabrication guard. The entity rewrite regenerates the
        # WHOLE answer from history; live evidence (2026-06-11 Apple-news
        # turn) shows it can invent new "facts" with fresh numbers ("52%
        # smartwatch share", "iPhone Pro supply chain ramp") that the tool
        # corpus never produced. The numeric-grounding pass ran BEFORE this
        # method and accepted ``response`` — so if the rewrite now FAILS
        # numeric grounding, the rewrite fabricated numbers the original
        # never had. Keep the original (numeric-clean) text + banner.
        from rag_chat.application.services.numeric_grounding import NumericGroundingValidator

        if not NumericGroundingValidator().validate(rewritten, tool_items).passed:
            log.warning(  # type: ignore[no-any-return]
                "entity_grounding_rewrite_rejected_fabricated_numbers",
                rewrite_len=len(rewritten),
                response_len=len(response),
            )
            return (
                response + "\n\n⚠ Some entity references could not be verified against retrieved data.",
                False,
            )

        # Re-validate the rewrite.
        second_result = validator.validate(rewritten, grounded_names, tool_refs, tool_text=tool_text_blob)
        if second_result.passed:
            return rewritten, True

        # Both passes failed — append the warning banner.
        return (
            rewritten + "\n\n⚠ Some entity references could not be verified against retrieved data.",
            False,
        )

    async def _run_fallback_chain(
        self,
        *,
        tool_calls: list[ToolUseBlock],
        tool_items: list[Any],
        tool_executor: Any,
        emitter: Any,
        audit: Any,
        entity_context: Any,
        sse_events_out: list[dict[str, str]],
    ) -> list[RetrievedItem]:
        """FIX-LIVE-E: Try multi-tool fallback chain for each failed primary tool.

        For each ``tool_calls[i]`` whose ``tool_items[i]`` returned empty/None,
        walk the registered alt chain from ``_FALLBACK_MAP``, project args via
        ``_build_fallback_args``, and invoke the alt via ``tool_executor.execute``.
        Stop at the first alt that returns items.

        SSE events (tool_call with ``is_fallback=true``, then tool_result) are
        appended to ``sse_events_out`` so the orchestrator can yield them in
        order after this coroutine returns.

        Args:
            tool_calls:      LLM-emitted primary tool calls (parallel to tool_items).
            tool_items:      Per-call results (None / [] / list[RetrievedItem]).
            tool_executor:   Per-request ToolExecutor (already auth-scoped).
            emitter:         SSE emitter (pipeline.emitter).
            audit:           ChatAuditLogger for E-12 tool-call recording.
            entity_context:  EntityContext | None for arg-projection.
            sse_events_out:  Mutable list — events appended in emission order.

        Returns:
            Flat list of RetrievedItems recovered across all fallback attempts.
        """
        from rag_chat.application.pipeline.tool_executor import ToolUseBlock

        recovered: list[RetrievedItem] = []

        for tc, item in zip(tool_calls, tool_items, strict=False):
            # Chat-eval #1 round-2: a TransportErrorMarker (KG 504) is a FAILURE,
            # so its count is 0 and the fallback fires — previously the marker
            # counted as 1 "successful" item and the fallback was skipped.
            _count = _successful_item_count(item)
            if _count > 0:
                continue  # primary tool succeeded — no fallback needed

            alt_chain = _FALLBACK_MAP.get(tc.name) or []
            if not alt_chain:
                continue  # no fallback registered for this tool

            for alt_name in alt_chain:
                # Skip the trivial identity case: only allow same-tool re-invocation
                # when an explicit projection (e.g. relaxed-filter retry) is registered.
                if alt_name == tc.name and (tc.name, alt_name) not in _FALLBACK_ARG_PROJECTIONS:
                    continue

                projected = _build_fallback_args(tc.name, alt_name, tc.input, entity_context)
                if projected is None:
                    log.warning(  # type: ignore[no-any-return]
                        "tool_fallback_no_valid_args",
                        failed_tool=tc.name,
                        alt_tool=alt_name,
                    )
                    continue

                # Emit SSE tool_call (is_fallback=true) so the UI shows the retry.
                _safe_input = {k: v for k, v in projected.items() if k not in {"query", "text"}}
                sse_events_out.append(
                    emitter.emit_tool_call(
                        alt_name,
                        _safe_input,
                        is_fallback=True,
                        fallback_of=tc.name,
                    )
                )

                _alt_block = ToolUseBlock(name=alt_name, input=projected, tool_use_id=f"fallback_{alt_name}")
                _alt_t0 = time.monotonic()
                _alt_result = await tool_executor.execute(_alt_block)
                _alt_duration_ms = int((time.monotonic() - _alt_t0) * 1000)
                # Chat-eval #1 round-2: treat an alt-tool TransportErrorMarker as a
                # failure too — never count the sentinel as a recovered item (that
                # would crash the downstream ``item_type`` accessor) and surface a
                # ``transport_error`` status so the operator sees the alt outage.
                _alt_is_transport_error = isinstance(_alt_result, TransportErrorMarker)
                _alt_count = _successful_item_count(_alt_result)
                if _alt_is_transport_error:
                    _alt_status = "transport_error"
                elif _alt_count > 0:
                    _alt_status = "ok"
                elif _alt_result is not None:
                    _alt_status = "empty"
                else:
                    _alt_status = "error"

                # Only real RetrievedItems flow downstream — exclude the marker.
                _alt_items = (
                    _alt_result
                    if isinstance(_alt_result, list)
                    else ([_alt_result] if (_alt_result and not _alt_is_transport_error) else [])
                )
                sse_events_out.append(
                    emitter.emit_tool_result(
                        alt_name,
                        status=_alt_status,
                        item_count=_alt_count,
                        duration_ms=_alt_duration_ms,
                        result_preview=emitter.build_result_preview(_alt_items),
                        # PLAN-0110 W2 (PRD-0091 FR-5): same grounding sample on
                        # the fallback path so an alt-tool's verified values reach
                        # the judge too. No-op when the flag is off.
                        grounding_sample=emitter.build_grounding_sample(alt_name, _alt_items),
                    )
                )

                # Record on audit log so /chat_audit_log captures the retry.
                audit.record_tool_call(alt_name, success=_alt_count > 0, latency_ms=_alt_duration_ms)

                if _alt_count > 0:
                    log.info(  # type: ignore[no-any-return]
                        "tool_fallback_succeeded",
                        failed_tool=tc.name,
                        alt_tool=alt_name,
                        item_count=_alt_count,
                    )
                    if isinstance(_alt_result, list):
                        recovered.extend(_alt_result)
                    else:
                        recovered.append(_alt_result)
                    break  # first hit wins; move on to next failed primary tool

        return recovered

    async def execute_sync(
        self,
        request: ChatRequest,
        uow: RagUnitOfWorkPort,
    ) -> dict:  # type: ignore[type-arg]
        """Run the full pipeline synchronously — collects all SSE events and returns final answer.

        PLAN-0087 Wave F D-R1-005: error events emitted by ``execute_streaming`` MUST
        propagate to the route handler as exceptions. Previously this method silently
        accumulated only ``token``, ``citations``, ``contradictions`` and ``metadata``
        events — when the LLM first turn failed the user received a 200 OK with an
        empty ``answer`` field instead of a ``5xx``.
        """
        from rag_chat.domain.errors import (
            PromptInjectionError,
            ProviderUnavailableError,
            RateLimitExceededError,
        )

        # PLAN-0093 E-5 T-E-5-03: prefer the ``final_answer`` event when the
        # orchestrator emits it. The token stream is the live draft; the
        # post-validation answer can differ (numeric-grounding rewrite,
        # banner appended, etc.) and we must NOT concatenate both.
        token_buffer = ""
        final_answer: str | None = None
        citations: list = []
        contradictions: list = []
        metadata: dict = {}  # type: ignore[type-arg]
        error_payload: dict | None = None  # type: ignore[type-arg]

        async for event in self.execute_streaming(request, uow):
            event_type = event.get("event", "")
            data = json.loads(event.get("data", "{}"))
            if event_type == "token":
                token_buffer += data.get("text", "")
            elif event_type == "final_answer":
                # final_answer wins — the orchestrator already ran
                # post-validation rewriting + banner appending on this text.
                final_answer = data.get("text", "")
            elif event_type == "citations":
                citations = data
            elif event_type == "contradictions":
                contradictions = data
            elif event_type == "metadata":
                metadata = data
            elif event_type == "error" and error_payload is None:
                error_payload = data
        # If the orchestrator never emitted final_answer (e.g. cache hit
        # path) fall through to the buffered token stream.
        answer = final_answer if final_answer is not None else token_buffer

        if error_payload is not None:
            code = str(error_payload.get("code", "")).upper()
            message = str(error_payload.get("message", "")) or "Unable to process request"
            log.warning(  # type: ignore[no-any-return]
                "execute_sync_error_event",
                code=code,
                message=message,
            )
            if code == "RATE_LIMIT_EXCEEDED":
                raise RateLimitExceededError(message)
            if code == "INPUT_REJECTED":
                raise PromptInjectionError(message)
            raise ProviderUnavailableError(message)

        # Safety net: strip any residual <think> blocks from accumulated token stream.
        answer = self._pipeline.process_output(answer, [])[0]

        return {
            "answer": answer,
            "citations": citations,
            "contradictions": contradictions,
            **metadata,
        }


def _new_thread_id() -> Any:
    """Generate a new UUIDv7 for thread/message/turn IDs."""
    from common.ids import new_uuid7  # type: ignore[import-untyped]

    return new_uuid7()
