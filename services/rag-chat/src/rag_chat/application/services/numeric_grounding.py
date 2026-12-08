"""Post-tool numeric-grounding validator (PLAN-0093 Wave E-2 T-E-2-01).

Rejects LLM responses whose numerical claims do not appear in any tool
result. Built to catch the canonical AMD QA failure: the LLM reported
"$34.6B" for Q2 2026 revenue when no tool returned that number and AMD
had not yet reported Q2 2026 — a pure fabrication.

Design choices:

1. **Per-FieldKind tolerances** (Q3 decision): EPS at $0.45 vs $0.50 is
   11% off and absolutely wrong; headcount 161,000 vs 161,400 is 0.25%
   off and acceptable. A single global tolerance cannot serve both.
   Defaults live in ``libs/contracts/numeric_grounding.py``; the
   orchestrator can override per-kind via the
   ``NUMERIC_GROUNDING_TOLERANCES_JSON`` env var (parsed in
   ``rag_chat.config``).

2. **Classifier-first**: each extracted number is classified into a
   ``FieldKind`` from its surrounding context. We then match it against
   tool-result values **of the same kind** first; only if no same-kind
   match exists do we fall back to a loose any-kind match. This keeps
   tolerance enforcement strict per kind while not blowing up on tools
   that don't yet emit per-row kinds.

3. **Sign sensitivity**: a loss reported as a gain is not a tolerance
   issue, it is an outright lie. Sign mismatches always fail regardless
   of tolerance.

4. **Citation markers + dates are skipped**: ``[N1]`` is handled by the
   citation validator (T-E-5-01). Standalone 4-digit years are still
   classified as YEAR but tolerance 0 means they only pass on exact match.

5. **Deterministic**: no LLM call, no I/O. Same inputs → same outputs.
   This is required so the Sub-Plan G G-3 chat regression suite can
   re-run the validator on stored fixtures and get stable results.
"""

from __future__ import annotations

import difflib
import math
import os
import re
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from contracts.numeric_grounding import DEFAULT_TOLERANCES, FieldKind  # type: ignore[import-untyped]
from rag_chat.application.metrics.prometheus import rag_pipeline_stage_input_size

# ── Number extraction ────────────────────────────────────────────────────────

# Match any signed/unsigned number with optional thousands separators,
# decimal portion, and a trailing B/M/K/T/% suffix. The suffix is captured
# so we can decode magnitude.
#
# WHY this regex: the LLM emits numbers in many shapes — "$34.6B",
# "10.253B", "$0.45", "161,000", "23.7", "50%", "-1.5B". The single
# unified pattern catches all of them and the post-processing decodes
# the suffix. We do NOT try to match dates here (DTZ regexes are noisy)
# — date detection is done in the classifier from the surrounding context.
_NUM_RE = re.compile(
    r"""
    (?P<full>
        [-+]?                                  # optional sign
        \$?                                    # optional currency
        (?P<digits>\d[\d,]*(?:\.\d+)?)         # mantissa with optional decimal
        (?:                                    # optional magnitude/percent suffix
            (?P<suffix>[BMKTbmkt%])(?![A-Za-z])  # must NOT be followed by a letter
        )?
    )
    """,
    re.VERBOSE,
)

# Magnitude multipliers — case-insensitive. "T" = trillion (used for
# mega-cap market cap quotes).
_SUFFIX_MULT: dict[str, float] = {
    "k": 1e3,
    "K": 1e3,
    "m": 1e6,
    "M": 1e6,
    "b": 1e9,
    "B": 1e9,
    "t": 1e12,
    "T": 1e12,
}

# C1 #1 pin extension — SPELLED-OUT magnitude words. Financial answers usually
# say "$111.18 billion", not "$111.18B"; ``_NUM_RE`` captures only the digits
# (suffix=None) and drops the following word, so the decoded value is 1e9x too
# small and never matches the tool's base-unit value. The pin looks ahead for one
# of these words immediately after a number and scales accordingly. Map word →
# (multiplier, canonical single-letter suffix) so the renderer can reuse
# ``_render_in_token_format``'s suffix path.
_WORD_MULT: dict[str, tuple[float, str]] = {
    "thousand": (1e3, "K"),
    "million": (1e6, "M"),
    "billion": (1e9, "B"),
    "trillion": (1e12, "T"),
}
# Matches a magnitude word (optionally preceded by whitespace) anchored at the
# START of the lookahead slice that follows a number token.
_WORD_MAGNITUDE_RE = re.compile(r"^\s+(thousand|million|billion|trillion)\b", re.IGNORECASE)

# Citation markers we must ignore so [N7] does not count as the number 7.
_CITATION_RE = re.compile(r"\[N\d+\]")

# ── BUG-2 (2026-07-01) — fullwidth / CJK bracket variants around citations ────
#
# The live ``gpt-oss-120b`` model emits its ``[tool_name row N]`` provenance tags
# with NON-ASCII brackets almost exclusively (CJK lenticular brackets around the
# tag), and occasionally the fullwidth or tortoise-shell forms. Every citation
# regex in this module (normalize, phantom, out-of-range, and the validator's
# ``_PROSE_CITATION_RE`` / ``_CITED_TOOL_RE`` grounding fast-path) is anchored on
# the ASCII ``[``/``]`` characters, so a CJK-bracketed tag was invisible:
# citations were dropped (the assembler never saw a ``[N]``) AND the fast-path
# could not confirm the cited tool, so a genuinely-grounded number was flagged
# unsupported -> a spurious rewrite that ALSO dropped the citations.
#
# We map every open variant to ASCII ``[`` and every close variant to ``]`` at the
# entry points that matter. Keys are Unicode CODE POINTS (str.translate accepts
# int keys) so no ambiguous literal characters live in the source. O(n),
# allocation-light and idempotent (ASCII brackets are absent -> map to themselves).
_CITATION_BRACKET_TRANSLATION = {
    0xFF3B: "[",  # FULLWIDTH LEFT SQUARE BRACKET
    0x3010: "[",  # LEFT BLACK LENTICULAR BRACKET (the live-model default)
    0x3014: "[",  # LEFT TORTOISE SHELL BRACKET
    0xFF3D: "]",  # FULLWIDTH RIGHT SQUARE BRACKET
    0x3011: "]",  # RIGHT BLACK LENTICULAR BRACKET
    0x3015: "]",  # RIGHT TORTOISE SHELL BRACKET
}


def normalize_citation_brackets(text: str) -> str:
    """Map fullwidth / CJK citation-bracket variants to ASCII ``[ ]``.

    Recognised open variants: fullwidth (U+FF3B), lenticular (U+3010) and
    tortoise-shell (U+3014); close variants U+FF3D / U+3011 / U+3015.

    Deterministic and idempotent. Applied to the answer BEFORE grounding
    validation (so the validator's citation fast-path recognises the tag and does
    not spuriously rewrite) and inside :func:`normalize_tool_row_citations` (so the
    tool-row -> positional citation rewrite fires on CJK-bracketed tags too).
    """
    return text.translate(_CITATION_BRACKET_TRANSLATION)


# ── BP-670 — non-claim number shapes (live Apple-news false positives) ───────
#
# The validator flagged 9 "unsupported numbers" in a correctly-cited news
# summary, triggering a 16.5s LLM rewrite that REPLACED a good answer with a
# hallucinated one. Every flagged value was prose structure, not a financial
# claim:
#
#   * markdown list ordinals       — "1. **Apple Will Run...**"  → 1, 2, ... 5
#   * month-day date fragments     — "*(Jun 9)*", "(Jun 10)"     → 9, 10
#   * relative time windows        — "(Last 14 Days)"            → 14
#
# The three skip-shapes below remove these from extraction entirely. Each is
# deliberately narrow: only BARE integers (no "$", "%", magnitude suffix or
# thousands separator) qualify, so "$14B", "9%" and "1,400" still validate.

# Month token immediately BEFORE the number ("Jun 9", "June 10", "Sept. 5"),
# optionally with a day-range head in between ("June 9-10", en-dash too —
# the second day is the range tail; live BP-670 follow-up: "Top Stories
# (June 9-10, 2026)" flagged the bare "10").
_MONTH_BEFORE_RE = re.compile(
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?"
    r"|aug(?:ust)?|sep(?:t|tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?\s*"
    r"(?:\d{1,2}\s*[-–—]\s*)?$",  # noqa: RUF001 — en/em dash range joiners
    re.IGNORECASE,
)

# Time-unit word immediately AFTER the number ("14 days", "30-day", "2 weeks",
# "5 trading days"). Hyphen and en-dash joiners both appear in LLM output.
_TIME_UNIT_AFTER_RE = re.compile(
    r"^\s*[-–]?\s*(?:trading\s+|calendar\s+)?(?:day|week|month|year|hour|minute|quarter|session)s?\b",  # noqa: RUF001
    re.IGNORECASE,
)

# Markdown ordinal: number begins a line (only whitespace before it on the
# line) and is immediately followed by ". " or ") ".
_ORDINAL_AFTER_RE = re.compile(r"^[.)]\s")


def _is_non_claim_number(cleaned: str, m: re.Match[str]) -> bool:
    """True when the matched number is prose structure, not a financial claim.

    See the BP-670 block comment above for the three shapes. Only bare
    integers are eligible — currency, percent, magnitude suffix or
    thousands separators mark a genuine numeric claim.
    """
    full = m.group("full")
    # The digits group greedily captures a TRAILING comma ("(June 9–10,"  # noqa: RUF003
    # yields digits "10,") — strip it so list/date integers followed by
    # punctuation still qualify as bare.
    digits = (m.group("digits") or "").rstrip(",")
    if "$" in full or "%" in full or m.group("suffix") or "," in digits or "." in digits:
        return False
    before = cleaned[max(0, m.start() - 12) : m.start()]
    after = cleaned[m.end() : m.end() + 24]
    # Shape 1: markdown list ordinal at line start ("1. " / "2) ").
    line_start = cleaned.rfind("\n", 0, m.start()) + 1
    if cleaned[line_start : m.start()].strip() == "" and _ORDINAL_AFTER_RE.match(after):
        return True
    # Shape 2: month-day date fragment ("Jun 9", "June 10"). Day range only.
    try:
        int_value = int(digits)
    except ValueError:
        return False
    if 1 <= int_value <= 31 and _MONTH_BEFORE_RE.search(before):
        return True
    # Shape 3: relative time window ("14 days", "30-day", "2 weeks").
    return bool(_TIME_UNIT_AFTER_RE.match(after))


# ── PLAN-0107 v2.0 — prose citation patterns (banner-suppression helper) ─────
#
# The numeric-grounding validator and the orchestrator banner-suppression
# helper share a notion of "is this answer prose-cited?". The v2.0 fix
# initially only recognised bracketed forms (``[tool_name row N]``) and the
# parenthesised ``(source: ...)``. Smoke benchmarks (PLAN-0107) revealed the
# DeepSeek/Qwen models actually favour **italic markdown Source: markers**
# in their generated prose (e.g. ``*Source: get_fundamentals_history for
# NVDA, rows 0-3 (most recent quarters)*`` or ``_source: tool_name row N_``)
# — so the banner kept firing on answers whose numbers were, in fact,
# attributable to a retrieved tool result.
#
# This regex is the canonical citation-shape detector used by the
# orchestrator (see ``_W50_CITATION_RE`` in ``chat_orchestrator``, which
# mirrors this alternation list) and is exported here so application-layer
# code can share a single definition.
#
# Alternations (each is independently anchored):
#   1. ``[tool_name]`` or ``[tool_name row N]`` — bare-bracket form
#   2. ``(source: tool_name [row N])`` — parenthesised form
#   3. ``per|from|according to tool_name [row N]`` — preposition form
#   4. ``*Source: tool_name [for ENTITY] [, rows 0-3 (...)]*`` — italic form
#   5. ``_source: tool_name [for ENTITY] [, rows 0-3]_`` — underscore-italic
#   6. ``Source: tool_name [for ENTITY] [, rows 0-3]`` — bare prose form
#      (must not be flanked by ``*``/``_`` to avoid double-matching #4/#5)
#
# Dashes inside the row-range char class: the LLM emits ASCII hyphen,
# EN DASH (U+2013), and EM DASH (U+2014). We accept all three; the
# literal unicode characters live inside the regex string itself. Per-line
# suppresses RUF001/RUF003 (intentional unicode dashes, not typos).
_PROSE_CITATION_RE = re.compile(
    r"""
    (?:
        \[\s*[a-z_][a-z0-9_]*(?:\s+row\s+\d+)?\s*\]
      | \(\s*source\s*:\s*[a-z_][a-z0-9_]*(?:\s+row\s+\d+)?\s*\)
      | (?:per|from|according\s+to)\s+[a-z_][a-z0-9_]*\s*\[\s*row\s+\d+\s*\]
      | \bper\s+[a-z_][a-z0-9_]+(?:\s+row\s+\d+)?
      | \bfrom\s+[a-z_][a-z0-9_]+(?:\s+row\s+\d+)?
      | \baccording\s+to\s+[a-z_][a-z0-9_]+(?:\s+row\s+\d+)?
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

# Year token recognition — used by the classifier ONLY (the number
# extractor already captured the digits; this is a CONTEXT check).
_YEAR_RANGE = range(1900, 2100)

# Quarter labels — exact-match driven (Q1 2026 etc.). Used by the
# classifier and special-handled by the validator (string equality).
#
# PLAN-0093 Phase 5 QA-2 Gap 2: the original pattern only matched
# 4-digit calendar years. LLMs routinely emit fiscal-year forms
# ("Q1 FY26", "Q1 fiscal 2027", "Q1 of fiscal year 2026") and 2-digit
# years ("Q1 FY26"). The verbose pattern below matches every canonical
# variant; ``_normalize_quarter_label`` then canonicalises the captured
# token to ``Q<n> 20YY`` so set comparisons collapse all forms.
_QUARTER_RE = re.compile(
    r"""
    \bQ([1-4])                                   # Q1..Q4 — capture quarter
    \s*                                          # optional whitespace
    (?:
        (?:of\s+)?fiscal\s+year\s+               # "of fiscal year 2026"
      | (?:of\s+)?fiscal\s+                      # "fiscal 2027"
      | FY\s*                                    # "FY26", "FY 2026"
    )?
    \s*[/-]?\s*                                  # optional separator
    (\d{2}|\d{4})                                # 2-digit or 4-digit year
    \b
    """,
    re.VERBOSE | re.IGNORECASE,
)


def _normalize_quarter_label(match: re.Match[str]) -> str:
    """Canonicalise a ``_QUARTER_RE`` match to ``Q<n> 20YY``.

    Two-digit years are expanded by prefixing ``20`` (so ``FY26`` →
    ``2026``). Four-digit years pass through. Quarter digit is taken
    verbatim from group(1).
    """
    quarter = match.group(1)
    year = match.group(2)
    if len(year) == 2:
        year = f"20{year}"
    return f"Q{quarter} {year}"


# Bare quarters (no year at all) appearing near financial keywords are a
# common hallucination shape: "Q3 revenue was $X". Without a year the
# claim cannot be tool-verified, so the validator surfaces them as
# ungrounded with snippet ``"Q<n> (no year)"``.
_BARE_QUARTER_RE = re.compile(r"\bQ([1-4])\b(?!\s*(?:of\s+)?(?:fiscal|FY|/|-|\s*\d))", re.IGNORECASE)

# Financial-context keywords that elevate a bare-quarter mention from
# harmless prose ("Q4 chip launch") to a numeric-grounding concern
# ("Q3 revenue"). Kept short to avoid false positives.
_FINANCIAL_KW_RE = re.compile(
    r"\b(revenue|earnings|eps|net\s+income|sales|guidance|profit|margin|ebit|ebitda|fcf|free\s+cash\s+flow)\b",
    re.IGNORECASE,
)

# ── Rationalisation prose detection (PLAN-0093 Phase 5c F-LIVE-008-RATIONALISATION) ──
#
# The numeric validator caught the canonical AMD QA failure ($34.6B
# hallucinated revenue) but missed the *prose* form of the same problem:
# the LLM emitting unsupported speculative explanations like "may
# reflect", "potential volatility", or "one-time event" to justify
# numbers it was uncertain about. These phrases carry NO number — so
# they slipped through the number-based validator entirely. The
# eval-suite grader (tests/validation/chat_eval/grading.py) flagged
# them, but only as a verdict signal AFTER the answer was rendered; the
# runtime rewrite loop never saw them and never asked the LLM to drop
# them.
#
# Mirror the grader's pattern + 100-char citation window so a
# rationalisation phrase followed by ``[Nk]`` (i.e. the LLM is citing a
# tool result for the speculation) is considered LEGITIMATE — only
# ORPHAN rationalisations are surfaced as unsupported.
_RATIONALISATION_RE = re.compile(
    r"(potential volatility|one-time event|may reflect|likely (?:due|caused))",
    re.IGNORECASE,
)


def _extract_orphan_rationalisations(text: str) -> list[str]:
    """Return rationalisation phrases NOT followed by a citation marker.

    A rationalisation phrase that DOES cite a tool within 100 chars is
    considered grounded (the LLM is speculating *on top of* tool data
    rather than fabricating). Only orphan matches are surfaced for the
    rewrite pipeline to strip.

    Returns a list (not a set) so duplicate phrasings across a response
    each produce their own ``UnsupportedNumber`` entry — the rewrite
    prompt then knows the LLM repeated itself.
    """
    orphans: list[str] = []
    for m in _RATIONALISATION_RE.finditer(text):
        tail = text[m.end() : m.end() + 100]
        if not _CITATION_RE.search(tail):
            orphans.append(m.group(0))
    return orphans


# ── Framing / intent-aware grounding (Point 2 Stage 1, 2026-07-03) ────────────
#
# WHY: the hard material-grounding gate below classifies a number as MATERIAL
# purely by KIND/MAGNITUDE (revenue/market-cap scale = material). It has no
# notion of HYPOTHETICAL / PROJECTION framing, so a legitimately REASONED figure
# — "this **could** add ~$2B to next-quarter revenue" — is a large uncited
# number → MATERIAL → false-positive refusal/rewrite. As users ask more
# analytical / what-if questions these false positives grow.
#
# The fix distinguishes a CLAIMED RETRIEVED FACT ("revenue **was** $34.6B", no
# citation → still refuse — the AMD fabrication class) from a REASONED
# PROJECTION or an explicitly DERIVED figure (allow). A number that already
# failed tool-grounding is DOWNGRADED to non-material — and thus allowed —
# only when its sentence context is:
#   (a) HEDGED / projection-framed BEFORE the number — one of the owner-approved
#       hedge markers (could/would/might/estimate(d)/roughly/approximately/~/
#       about/if/assuming/projected/implies/potential), OR
#   (b) explicitly COMPUTED / DERIVED — a derivation sentence (derived/computed/
#       calculated/sum of/difference/product of…) referencing figures.
#
# ── SAFETY RATIONALE (the fabrication guarantee is fully preserved) ───────────
#   1. This ONLY reclassifies numbers ALREADY in ``result.unsupported`` — i.e.
#      numbers that already failed BOTH the tool-value match AND the ±50-char
#      grounding-citation fast-path. A number with a real citation never reaches
#      here, so cited/grounded numbers are untouched.
#   2. A bare factual assertion with NO hedge before it and NO derivation in its
#      sentence ("revenue was $34.6B") stays MATERIAL → still refuses. The
#      no-fabrication grounding guarantee for FACTUAL claims is intact.
#   3. Hedge markers are matched ONLY in the PRE-window (sentence start → the
#      number) so a trailing hedge on a different clause ("revenue was $34.6B,
#      which could grow") does NOT downgrade the factual figure. Derivation
#      verbs are unambiguous enough to scan the whole sentence.
#   4. "may" is deliberately EXCLUDED from the hedge lexicon (it collides with
#      the month "May" once the context is lower-cased — "May revenue was $X").
#      Only the owner-approved markers are used. Erring toward keeping the guard.
#
# Owner-approved hedge markers + safe morphological variants. Symbols ``~`` /
# ``≈`` are approximation markers the models emit directly before a figure.
_HEDGE_RE = re.compile(
    r"(?:~|≈"
    r"|\bcould\b|\bwould\b|\bmight\b"
    r"|\bestimate[sd]?\b|\broughly\b|\bapproximately\b|\bapprox\.?"
    r"|\babout\b|\bif\b|\bassum(?:e|es|ing|ed)\b"
    r"|\bproject(?:s|ed|ion|ions)?\b|\bimpl(?:y|ies|ied)\b"
    r"|\bpotential(?:ly)?\b)",
    re.IGNORECASE,
)
# Explicit derivation / computation verbs — an uncited figure the model itself
# says it DERIVED/COMPUTED from other figures is reasoned, not a retrieved fact.
_DERIVATION_RE = re.compile(
    r"(?:\bderive[sd]?\b|\bcomput(?:e|es|ed|ing)\b|\bcalculat(?:e|es|ed|ing)\b"
    r"|\bsum of\b|\bdifference\b|\bproduct of\b|\bsubtract(?:ing)?\b|\badding\b"
    r"|\bimpl(?:y|ies|ied)\b)",
    re.IGNORECASE,
)
# Sentence terminators used to bound the pre-window / full-sentence scans. A
# period is a boundary ONLY when it is NOT between two digits — otherwise the
# decimal point inside a number token ($34.6B) would falsely split the sentence
# and hide a derivation clause ("…derived from $34.6B revenue minus $26.6B…").
_SENTENCE_BOUNDARY_RE = re.compile(r"[!?\n]|(?<!\d)\.(?!\d)")


def _sentence_bounds(text: str, start: int, end: int) -> tuple[int, int]:
    """Return (sentence_start, sentence_end) char offsets around ``[start:end]``.

    ``sentence_start`` is just after the last terminator before ``start``;
    ``sentence_end`` is at the first terminator at/after ``end`` (or EOF).
    """
    lo = 0
    for m in _SENTENCE_BOUNDARY_RE.finditer(text, 0, start):
        lo = m.end()
    hi_m = _SENTENCE_BOUNDARY_RE.search(text, end)
    hi = hi_m.start() if hi_m else len(text)
    return lo, hi


def _framing_allows(sentence_pre: str, sentence_full: str) -> bool:
    """True when the number is HEDGED (projection language before it) or DERIVED.

    ``sentence_pre`` is the sentence text BEFORE the number (hedge scope);
    ``sentence_full`` is the whole sentence (derivation scope). See the block
    comment above for the safety rationale — this NEVER allows a bare factual
    assertion, only explicitly reasoned/projected/derived figures.
    """
    if _HEDGE_RE.search(sentence_pre):
        return True
    return bool(_DERIVATION_RE.search(sentence_full))


# ── Public result types ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class UnsupportedNumber:
    """A response number that no tool result can support within tolerance."""

    value: float
    field_kind: FieldKind
    tolerance_used: float
    closest_tool_value: float | None
    # The verbatim text snippet from the response (helpful for re-prompt).
    snippet: str
    # Point 2 Stage 1 (2026-07-03) — framing/intent-aware downgrade signals.
    # ``hedged_or_derived`` is True when this number's sentence hedges it as a
    # projection or explicitly derives it (see :func:`_framing_allows`); such a
    # number is downgraded to non-material in :func:`material_unsupported_numbers`
    # so a reasoned "could add ~$2B" is not treated as a fabricated fact. Default
    # False keeps every existing constructor (quarter/prose/tests) unchanged.
    # ``context`` is the number's lower-cased sentence, retained so the
    # analytical-intent relaxation can re-scan the full sentence for a hedge.
    hedged_or_derived: bool = False
    context: str = ""


@dataclass(frozen=True)
class GroundingResult:
    """Outcome of one validation pass over (response, tool_results)."""

    passed: bool
    total_numbers: int
    unsupported: tuple[UnsupportedNumber, ...]
    # Per-FieldKind (passed, failed) counts — surfaced by metrics.
    per_kind_stats: Mapping[FieldKind, tuple[int, int]] = field(default_factory=dict)


# ── Classifier ───────────────────────────────────────────────────────────────


def _context_around(text: str, start: int, end: int, radius: int = 50) -> str:
    """Return up to ``radius`` chars on each side of [start:end]."""
    lo = max(0, start - radius)
    hi = min(len(text), end + radius)
    return text[lo:hi].lower()


def classify_number(
    value: float,
    raw_token: str,
    context: str,
) -> FieldKind:
    """Heuristically classify a number into a FieldKind.

    Priority order:
      1. Currency-with-suffix ($XB/M/K) → REVENUE-family (then refined by
         magnitude — > 1e11 with cap context → MARKET_CAP).
      2. Percentage → RATIO or RETURN_PCT (context-disambiguated).
      3. Standalone 4-digit number in [1900,2100] with no decimal →
         YEAR. (Quarter labels are matched at the response-scan level —
         see classify_response_quarter_labels.)
      4. Context keywords: "EPS"|"earnings per share" → EPS; "P/E"|
         "ratio" → RATIO; "revenue"|"sales" → REVENUE; "cap" → MARKET_CAP;
         "employees"|"headcount" → HEADCOUNT; "share"|"diluted" → SHARES.
      5. Numeric magnitude heuristics for unclassified-but-large values.
      6. UNKNOWN otherwise.
    """
    has_currency = "$" in raw_token
    has_pct = "%" in raw_token
    suffix = raw_token.strip().lower()[-1] if raw_token and raw_token.strip()[-1].lower() in "bmkt" else ""

    # ── Percentage handling ────────────────────────────────────────────
    # We check context to differentiate RATIO (margins, P/E expressed %)
    # from RETURN_PCT (period returns).
    if has_pct:
        _return_keywords = (
            "return",
            "ytd",
            "month-over-month",
            "mom",
            "yoy",
            "year-over-year",
            "gain",
            "loss",
        )
        if any(k in context for k in _return_keywords):
            return FieldKind.RETURN_PCT
        return FieldKind.RATIO

    # ── Currency + suffix → revenue-family ─────────────────────────────
    if has_currency and suffix in ("b", "m", "k", "t"):
        # > 100B with "cap"/"valuation" → MARKET_CAP, else REVENUE.
        if any(k in context for k in ("market cap", "market-cap", "valuation", "enterprise value", "capitalization")):
            return FieldKind.MARKET_CAP
        return FieldKind.REVENUE

    # ── Year detection ─────────────────────────────────────────────────
    # Only standalone 4-digit integers in the year range, no currency,
    # no suffix.
    if not has_currency and not suffix and value == int(value) and int(value) in _YEAR_RANGE:
        return FieldKind.YEAR

    # ── PLAN-0104 W28-4 / BP-647 — quarter-label guard ─────────────────
    # Bare small integers that look like quarter labels (e.g. "Q2"
    # extracted as the digit "2") must NOT fall through into the
    # REVENUE classifier just because the surrounding context contains
    # the word "revenue" ("Q2 2026 revenue:" hits revenue 7+ times in
    # benchmark traces). If the raw token has no currency / no suffix /
    # no decimal, and the context contains a Q<digit> token matching
    # the integer value, treat it as a quarter label → UNKNOWN.
    if (
        not has_currency
        and not has_pct
        and not suffix
        and "." not in raw_token
        and value == int(value)
        and 1 <= int(value) <= 4
        and re.search(rf"\bq{int(value)}\b", context)
    ):
        return FieldKind.UNKNOWN

    # ── Context keyword routing ────────────────────────────────────────
    # Order matters — "P/E ratio" beats "ratio" alone, "EPS" beats
    # "earnings" so EPS doesn't get classified as REVENUE.
    if "eps" in context or "earnings per share" in context or "diluted earnings" in context:
        return FieldKind.EPS
    if "p/e" in context or "pe ratio" in context or "price-to-earnings" in context:
        return FieldKind.RATIO
    if "ratio" in context or "margin" in context or "roe" in context or "roa" in context or "p/b" in context:
        return FieldKind.RATIO
    if "revenue" in context or "sales" in context or "net income" in context or "ebit" in context or "fcf" in context:
        return FieldKind.REVENUE
    if "market cap" in context or "market-cap" in context or "valuation" in context:
        return FieldKind.MARKET_CAP
    if "employee" in context or "headcount" in context or "workforce" in context or "staff" in context:
        return FieldKind.HEADCOUNT
    if "share" in context or "diluted" in context or "outstanding" in context:
        return FieldKind.SHARES
    if "price" in context or "quote" in context or "trading at" in context or "$" in raw_token:
        # Bare $X — likely a price quote.
        return FieldKind.PRICE

    # ── Magnitude fallbacks ────────────────────────────────────────────
    if value >= 1e11:
        return FieldKind.MARKET_CAP
    if value >= 1e9:
        return FieldKind.REVENUE

    return FieldKind.UNKNOWN


def _decode_token(raw_full: str, digits: str, suffix: str | None) -> float:
    """Convert a captured number token to a float in base units."""
    # Strip thousands separators and currency.
    cleaned = digits.replace(",", "")
    base = float(cleaned)
    # Apply sign.
    if raw_full.strip().startswith("-"):
        base = -base
    # Apply magnitude suffix.
    if suffix and suffix in _SUFFIX_MULT:
        base *= _SUFFIX_MULT[suffix]
    # Percent normalisation: "50%" → 0.5 so fraction tools (0.5) match.
    if raw_full.strip().endswith("%"):
        base = base / 100.0
    return base


# ── Bug 3 fix (PLAN-0099 W4) — Decimal-based unit normalisation ────────────
#
# Although ``_decode_token`` above already converts ``$24.7B`` into
# ``2.47e10`` for float-based comparison, the user-facing fix in this
# wave needed an explicit ``_normalize_numeric`` helper that:
#
#   * uses :class:`decimal.Decimal` so exact equality holds for round
#     financial figures (no binary-float drift on ``$4.97T``),
#   * recognises parenthesised negatives (``(45.2)`` → ``-45.2``)
#     which appear in EODHD / GAAP-formatted statements,
#   * recognises the ratio multiplier suffix ``x`` (``31.5x`` → ``31.5``)
#     used by valuation multiples (P/E, EV/EBITDA) — magnitude unchanged,
#   * returns ``None`` for strings that look numeric-ish but aren't
#     (``"hello"`` → ``None``, used by callers that probe a whole word).
#
# Kept module-level (not a Validator method) so the orchestrator and
# tests can use it directly to compare answer tokens against raw tool
# values without reaching into the validator's internals.
_SUFFIX_MULTIPLIERS: dict[str, Decimal] = {
    "K": Decimal("1000"),
    "M": Decimal("1000000"),
    "B": Decimal("1000000000"),
    "T": Decimal("1000000000000"),
}

# Pattern that strips trailing magnitude / ratio suffix. We accept both
# upper- and lower-case (LLMs are inconsistent). The trailing ``x`` is a
# ratio marker — kept separate from K/M/B/T because it does NOT scale
# the value, it only annotates "this is a multiplier".
_NORMALIZE_RE = re.compile(
    r"""
    ^\s*
    (?P<paren_open>\()?            # optional opening paren → negative
    \s*
    (?P<sign>[-+])?                # optional explicit sign
    \s*
    \$?                            # optional currency symbol
    \s*
    (?P<digits>\d[\d,]*(?:\.\d+)?) # mantissa with optional decimals/commas
    \s*
    (?P<suffix>[KMBTkmbtxX%])?     # optional magnitude / ratio / percent
    \s*
    (?P<paren_close>\))?           # optional closing paren
    \s*$
    """,
    re.VERBOSE,
)


def _normalize_numeric(s: str) -> Decimal | None:
    """Parse a financial number token into a :class:`Decimal` in base units.

    Examples handled (see tests for the canonical list):

      * ``"$24.7B"``            → ``Decimal("24700000000")``
      * ``"$4.97T"``            → ``Decimal("4970000000000")``
      * ``"24,700,000,000"``    → ``Decimal("24700000000")``
      * ``"31.5x"``             → ``Decimal("31.5")``   (ratio, no scale)
      * ``"(45.2)"``            → ``Decimal("-45.2")``  (parens = neg)
      * ``"50%"``               → ``Decimal("50")``     (kept as-is; see WHY)
      * ``"hello"`` / ``""``    → ``None``

    WHY percent values are returned as-is (not divided by 100):
    callers compare a percentage answer token against a percentage tool
    value — both will arrive as the same representation. Mixing
    fraction-vs-percent here would cause double-conversion bugs because
    the existing :func:`_decode_token` already divides by 100. The two
    helpers stay independent so each call site picks the contract it
    needs.

    Returns ``None`` on any parse failure so call sites can treat the
    token as "not a number" without exception handling.
    """
    if not s or not isinstance(s, str):
        return None
    stripped = s.strip()
    if not stripped:
        return None
    m = _NORMALIZE_RE.match(stripped)
    if m is None:
        return None
    digits = m.group("digits")
    if digits is None or not any(ch.isdigit() for ch in digits):
        return None
    cleaned = digits.replace(",", "")
    try:
        value = Decimal(cleaned)
    except (InvalidOperation, ValueError):
        return None
    suffix = m.group("suffix") or ""
    # Magnitude suffixes (K/M/B/T) scale the value.
    if suffix and suffix.upper() in _SUFFIX_MULTIPLIERS:
        value = value * _SUFFIX_MULTIPLIERS[suffix.upper()]
    # 'x' (ratio) and '%' do not change magnitude here — see docstring.
    # Apply parenthesis-negative convention (GAAP statements). We accept
    # parens even when only one side is present (LLMs often omit one).
    paren_neg = bool(m.group("paren_open") or m.group("paren_close"))
    sign = m.group("sign")
    if sign == "-":
        value = -value
    if paren_neg:
        value = -abs(value)
    return value


# ── Bug 3 fix — prose-citation recognition (banner suppression) ────────────
#
# The orchestrator's :func:`_answer_has_full_citation_coverage` already
# recognises bracket citations like ``[query_fundamentals row 0]``. The
# validator needs the same recognition so that an "unsupported" number
# whose token has a prose / bracket citation nearby is NOT flagged when
# the cited tool was actually invoked. We keep the regex permissive on
# purpose: false negatives (banner on a good answer) erode trust far
# more than false positives (no banner on a borderline answer).
#
# Patterns accepted (case-insensitive):
#   * ``[tool_name]`` / ``[tool_name row 3]``    — canonical bracket form
#   * ``(source: tool_name row 0)``              — natural-language source
#   * ``per tool_name row 2``                    — prose attribution
#   * ``from tool_name``                         — prose attribution
#   * ``according to tool_name``                 — prose attribution
# Tool names embedded inside a prose citation. Used to confirm that the
# cited tool was actually called (defence against the LLM inventing a
# tool name to fake a citation).
_CITED_TOOL_RE = re.compile(
    r"(?:\[|\(\s*source\s*:\s*|\bper\s+|\bfrom\s+|\baccording\s+to\s+)" r"([a-z_][a-z0-9_]*)",
    re.IGNORECASE,
)

# Distance (in chars) within which a citation counts as supporting a
# numeric token. 50 chars matches the user's spec; this is tighter than
# the orchestrator's 200-char banner-suppression window because the
# validator runs per-number and we want stronger evidence that THIS
# specific number is grounded.
_VALIDATOR_CITATION_WINDOW = 50


def _cited_tool_names(text: str) -> set[str]:
    """Return the lower-cased tool names referenced anywhere in *text*.

    Used to confirm that a prose citation refers to a tool that was
    actually called — see :func:`_has_grounding_citation`.
    """
    return {m.group(1).lower() for m in _CITED_TOOL_RE.finditer(text)}


def _has_grounding_citation(
    response: str,
    token_start: int,
    token_end: int,
    called_tool_names: frozenset[str] | set[str],
) -> bool:
    """Return ``True`` if a citation within ±window chars references a real tool.

    A citation is "grounding" iff:
      1. The match falls within ±_VALIDATOR_CITATION_WINDOW chars of the
         number, AND
      2. (when ``called_tool_names`` is non-empty) the cited tool name
         appears in the set of tools that were actually invoked for this
         request.

    Passing an empty ``called_tool_names`` set disables the tool-name
    cross-check (used by tests that only care about the pattern match).
    """
    lo = max(0, token_start - _VALIDATOR_CITATION_WINDOW)
    hi = min(len(response), token_end + _VALIDATOR_CITATION_WINDOW)
    window = response[lo:hi]
    for m in _PROSE_CITATION_RE.finditer(window):
        matched_text = m.group(0)
        is_bracket = matched_text.startswith("[")
        tool_match = _CITED_TOOL_RE.search(matched_text)
        if not tool_match:
            # Couldn't pull a tool name out — only honour permissive
            # match when this is a bracket form AND no called-tool
            # constraint was provided.
            if is_bracket and not called_tool_names:
                return True
            continue
        cited = tool_match.group(1).lower()
        # When the caller supplied a list of tools that actually ran,
        # require the cited name to be in that list — defence against
        # both LLM-invented tool names (e.g. ``[made_up_tool]``) and
        # genuinely-hallucinated prose ("according to filings"). When
        # no called-tools set is supplied, only the bracket form is
        # honoured (it's a structured marker from the tool layer).
        if called_tool_names:
            if cited in called_tool_names:
                return True
        elif is_bracket:
            return True
    return False


# ── Phantom-citation gate (2026-06-12 root-cause audit, Theme A) ──────────────
#
# WHY: the dominant fabrication mechanism is the LLM emitting a number (or a
# prose fact) and attaching an INVENTED ``[tool_name row N]`` provenance tag for
# a tool it NEVER called. The validator's ``_has_grounding_citation`` bracket
# fast-path then accepts the number because a bracket citation sits within
# ±50 chars — i.e. the LLM's own fake tag satisfies the grounding check.
#
# Verified disjoint-set cases (run_20260612T183758Z):
#   * tc_portfolio_dividend_yielders — cites ``[query_fundamentals row N]`` but
#     only ``get_portfolio_context`` ran.
#   * agg_q5_tsla_macro — cites ``[query_macro row N]`` but only
#     ``get_economic_calendar`` / ``search_documents`` / ``get_entity_news`` ran.
#   * iter3_apple_suppliers_compound — cites ``[supplier_list row 0]`` /
#     ``[tsmc_business row 0]`` — both invented.
#
# DETECTION: the ``[name row N]`` form (a STRUCTURED tool-row provenance tag) is
# unambiguous — it is the exact shape the tool layer emits and the LLM mimics to
# fake grounding. We deliberately ONLY flag the ``row N`` form: bare ``[name]``
# tags collide with legitimate non-tool markers (``[unverified]``, ``[redacted]``,
# relation types like ``[partner_of]``, ``[N1]`` citation markers, ``[entity:UUID]``
# refs). A ``[name row N]`` whose ``name`` is NOT in the called-tools set is a
# fabrication marker, full stop.
#
# ── 2026-07-01 marker-robustness — NAMESPACE PREFIX TOLERANCE ─────────────────
# The live model sometimes prefixes the tool name with the OpenAI
# function-calling namespace, e.g. ``[functions.get_prediction_markets row 0]``
# (also ``tool.``/``tools.`` and, in principle, any dotted head). Before this fix
# the tag was INVISIBLE to every consumer of this regex: ``functions`` matched
# ``(?P<tool>…)`` but the following ``.get_prediction_markets`` failed the
# ``\s+row`` anchor, so the WHOLE tag did not match and the citation was silently
# dropped. We now accept ONE optional ``<segment>.`` namespace prefix and capture
# only the BARE tool name into ``tool`` (the ``ns`` group is discarded), so every
# downstream lookup keys on the tool-row map's ``tool_name_lower`` key EXACTLY as
# before — no consumer needs to know the prefix existed. Single-segment only
# (``[a-z_][a-z0-9_]*\.``): a real tool name is snake_case and never dotted, so
# any dotted head in a ``[X row N]`` tag is a namespace artifact, not a tool name.
_TOOL_ROW_CITATION_RE = re.compile(
    r"\[\s*(?:(?P<ns>[a-z_][a-z0-9_]*)\.)?(?P<tool>[a-z_][a-z0-9_]*)\s+row\s+\d+\s*\]",
    re.IGNORECASE,
)


# ── (2026-07-08 Track-1 D-a follow-up) informal tool-name resolver ────────────
#
# The live gpt-oss-120b model overwhelmingly emits ``[tool_name row N]`` provenance
# tags, but its ``tool_name`` is frequently an INFORMAL variant of the real
# registered tool that ran this turn:
#   * a dropped verb prefix        — ``[fundamentals_history_batch row 2]`` for the
#                                     tool ``get_fundamentals_history_batch``;
#   * a namespace prefix           — ``[functions.query_fundamentals row 0]``;
#   * a spelling typo              — ``[query_fundmamentals row 0]``.
# Under an EXACT tool-name match these tags look like citations to a NEVER-CALLED
# tool → the phantom-citation gate refuses the WHOLE (otherwise fully-grounded)
# answer (run_20260708T211838Z: chain_top_mover_fundamentals + chain_portfolio_
# worst_fundamentals — grounded drafts DISCARDED). These are LEGITIMATE tool-row
# references, so we resolve the informal name back to the real called tool before
# the gate/normaliser run.
#
# The resolution is deliberately CONSERVATIVE so the numeric-fabrication guarantee
# survives — a genuinely fabricated tool name (``[query_fundamentals row 4]`` when
# only ``get_entity_news`` ran) must NOT resolve to anything and stays phantom:
#   1. exact (lower-cased) match;
#   2. verb-prefix-insensitive equality — stripping a leading ``get_`` / ``query_``
#      / ``search_`` / … verb from BOTH sides and comparing the cores (this is the
#      ``fundamentals_history_batch`` ↔ ``get_fundamentals_history_batch`` case);
#   3. full-containment substring (min core length 4) — one name fully contains the
#      other on a token boundary;
#   4. typo tolerance — difflib ratio on the prefix-stripped cores ≥ 0.85.
# Steps 3/4 only match tightly-related names; unrelated tools score far below the
# threshold (``fundamentals`` vs ``entity_news`` ≈ 0.4), so a fabricated tool name
# never resolves into validity.
_TOOL_VERB_PREFIXES = (
    "get_",
    "query_",
    "fetch_",
    "search_",
    "list_",
    "screen_",
    "lookup_",
    "retrieve_",
    "find_",
)
_RESOLVE_TYPO_RATIO_MIN = 0.85


def _strip_tool_verb_prefix(name: str) -> str:
    """Drop one leading tool verb prefix (``get_`` / ``query_`` / …) if present."""
    for pfx in _TOOL_VERB_PREFIXES:
        if name.startswith(pfx) and len(name) > len(pfx):
            return name[len(pfx) :]
    return name


def resolve_tool_name(name: str, called_tool_names: Iterable[str]) -> str | None:
    """Map an INFORMAL ``[tool row N]`` tool name to the real called tool, or ``None``.

    Returns the lower-cased real tool name (as it appears in *called_tool_names*)
    that *name* references, or ``None`` when *name* does not resolve to any tool
    that actually ran this turn. Conservative by design — see the module comment:
    exact → verb-prefix-insensitive → full-containment substring → difflib typo
    tolerance. Deterministic and side-effect free so the phantom gate, the
    normaliser and the tests share ONE definition.
    """
    name = (name or "").strip().lower()
    if "." in name:  # strip a ``functions.`` / ``tool.`` namespace prefix
        name = name.rsplit(".", 1)[-1]
    called = [str(c).strip().lower() for c in called_tool_names if c and str(c).strip()]
    if not name or not called:
        return None
    # 1. exact.
    if name in called:
        return name
    # 2. verb-prefix-insensitive equality (get_/query_ added or dropped).
    core = _strip_tool_verb_prefix(name)
    prefix_matches = [c for c in called if _strip_tool_verb_prefix(c) == core]
    if prefix_matches:
        # Deterministic: the shortest real name (fewest extra chars) wins a tie.
        return min(prefix_matches, key=len)
    # 3. full-containment substring, both directions, min core length 4 so a tiny
    #    fragment can never latch onto an unrelated tool.
    subs = [c for c in called if (name in c or c in name) and min(len(name), len(c)) >= 4]
    if len(subs) == 1:
        return subs[0]
    if subs:
        return min(subs, key=len)
    # 4. typo tolerance on the prefix-stripped cores.
    best: str | None = None
    best_ratio = 0.0
    for c in called:
        ratio = difflib.SequenceMatcher(None, core, _strip_tool_verb_prefix(c)).ratio()
        if ratio > best_ratio:
            best_ratio, best = ratio, c
    if best is not None and best_ratio >= _RESOLVE_TYPO_RATIO_MIN:
        return best
    return None


def find_phantom_tool_citations(
    response: str,
    called_tool_names: Iterable[str],
) -> set[str]:
    """Return the lower-cased tool names cited as ``[name row N]`` that were NEVER called.

    A non-empty result means the answer fabricated a tool-row provenance tag —
    the single cheapest deterministic fabrication signal (see module comment).
    Only the structured ``[name row N]`` form is considered so legitimate
    non-tool bracket markers (``[unverified]``, ``[entity:UUID]``, ``[N1]``) are
    never misread as phantom tool citations.

    ``called_tool_names`` is the set of tools actually invoked this turn. When
    it is empty EVERY ``[name row N]`` tag is phantom (no tool ran, so any
    tool-row citation is invented) — which is exactly the empty-tool
    fabrication shape we want to reject.
    """
    called = {str(t).strip().lower() for t in called_tool_names if t}
    cited = {m.group("tool").lower() for m in _TOOL_ROW_CITATION_RE.finditer(response)}
    return cited - called


# Like _TOOL_ROW_CITATION_RE but captures the row INDEX too, so the
# out-of-range check below can compare it against the tool's returned row count.
# Same optional ``<segment>.`` namespace-prefix tolerance as above (2026-07-01):
# ``[functions.get_filings row 10]`` captures ``tool=get_filings`` / ``row=10``.
_TOOL_ROW_CITATION_WITH_INDEX_RE = re.compile(
    r"\[\s*(?:(?P<ns>[a-z_][a-z0-9_]*)\.)?(?P<tool>[a-z_][a-z0-9_]*)\s+row\s+(?P<row>\d+)\s*\]",
    re.IGNORECASE,
)


def find_out_of_range_tool_citations(
    response: str,
    tool_row_counts: Mapping[str, int],
) -> set[str]:
    """Return ``[name row N]`` tags whose row index is past what the tool returned.

    2026-06-26 failure-analysis #3 (fabrication beyond results): the LLM cites a
    real tool but a row index that does not exist (e.g. ``screen_universe`` returned
    1 row but the answer cites ``[screen_universe row 4]`` for fabricated entries).
    A ``[name row N]`` is out-of-range when ``N >= tool_row_counts[name]`` — rows are
    0-indexed (the prompt example is ``row 0``), so a tool that returned ``k`` rows
    has valid indices ``0..k-1``.

    Only tools PRESENT in ``tool_row_counts`` are checked: a tool absent from the
    map is left to :func:`find_phantom_tool_citations` (never-called) so the two
    guards do not double-handle the same tag. The returned set holds the exact
    matched citation substrings so the caller can strip/flag them verbatim.
    """
    counts = {str(t).strip().lower(): int(n) for t, n in tool_row_counts.items()}
    out: set[str] = set()
    for m in _TOOL_ROW_CITATION_WITH_INDEX_RE.finditer(response):
        tool = m.group("tool").lower()
        if tool not in counts:
            continue
        row = int(m.group("row"))
        if row >= counts[tool]:
            out.add(m.group(0))
    return out


# ── BUG-2 mechanism 1 — tool-row → positional citation normalisation ──────────
#
# The synthesis prompt (``prompts/chat/synthesis.py``) instructs the model to
# cite tool provenance as ``[tool_name row N]`` (0-indexed within that tool's
# result set) — and the live models overwhelmingly emit THIS shape, not the
# plain ``[N]`` positional marker. But the citation assembler
# (:class:`OutputProcessor`) only recognises ``[N]``, so the structured
# provenance tags were silently dropped and the answer shipped with an EMPTY
# citations array (``citations:[]``). The 2026-06-30 investigation confirmed
# only answers that happened to use ``[1] [2]`` retained their source links.
#
# This helper rewrites each ``[tool_name row N]`` marker to ``[<pos>]`` where
# ``pos`` is the 1-based index of the corresponding retrieved item within the
# prompt-enumerated item list. Markers that map to no retrieved item (a tool
# that returned fewer rows than N, or a never-called tool) are LEFT UNTOUCHED so
# the downstream out-of-range / phantom strip guards can handle them — this
# helper only PROMOTES genuine provenance to real citations, it never invents
# one.


def _clamp_enabled() -> bool:
    """Out-of-range citation clamp toggle — default OFF (chat-citation-pipeline).

    The clamp is retired by default (see edit 1). Set
    ``RAG_CHAT_CITATION_CLAMP_ENABLED`` to a truthy value to restore the legacy
    behaviour during rollout. Read per-call so the flag hot-toggles without a
    restart (mirrors the other per-call env reads in the orchestrator).
    """
    return os.environ.get("RAG_CHAT_CITATION_CLAMP_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}


def normalize_tool_row_citations(
    response: str,
    position_resolver: Callable[[str, int], int | None],
    row_count_resolver: Callable[[str], int | None] | None = None,
    name_resolver: Callable[[str], str | None] | None = None,
) -> str:
    """Rewrite ``[tool_name row N]`` provenance tags to ``[<pos>]`` citation markers.

    ``position_resolver(tool_name_lower, row_index)`` returns the 1-based
    position of the retrieved item that produced ``row_index`` of ``tool_name``
    within the prompt-enumerated item list, or ``None`` when the pair maps to no
    retrieved item (out-of-range / phantom — left verbatim for the strip guards).

    ``row_count_resolver(tool_name_lower)`` (optional, 2026-07-01 marker-robustness)
    returns how many rows the tool actually returned this turn, or ``None`` when the
    tool was NEVER called. NOTE (chat-citation-pipeline edit 1, 2026-08): the
    out-of-range CLAMP described below is now GATED OFF by default
    (``RAG_CHAT_CITATION_CLAMP_ENABLED``) — an unresolvable ``(tool, N)`` is left
    verbatim for the strip guards, because a clamped citation manufactured
    confident-but-wrong provenance. The description is retained for the flag-on
    path. When enabled it performs OUT-OF-RANGE CLAMPING: if the
    primary resolver cannot map ``(tool, N)`` yet the tool WAS called and returned
    ``count`` rows (``count > 0``), the row index is clamped into the valid 0-based
    range ``0..count-1`` (past-the-end ``N → count-1``; negative ``N → 0``) and the
    resolver is retried. This delivers a citation pointing at that tool's result set
    instead of stripping the marker — the observed ``[get_filings row 10]`` on a
    5-row result set now cites the last real filing rather than vanishing. The clamp
    is GATED on ``count > 0``: a genuinely phantom / never-called tool (``None`` or
    ``0``) is left verbatim for :func:`find_phantom_tool_citations` /
    :func:`partition_phantom_tool_citations`, so the phantom-tool refusal guarantee
    is never weakened — a fabricated-tool citation cannot be clamped into validity.

    Deterministic and side-effect free so the orchestrator + tests share one
    definition.

    BUG-2 (2026-07-01): the live model emits full-width / CJK brackets
    (``【search_events row 1】``); we translate every bracket variant to ASCII
    first so the ASCII-anchored ``_TOOL_ROW_CITATION_WITH_INDEX_RE`` matches them.
    The ``_TOOL_ROW_CITATION_WITH_INDEX_RE`` also tolerates a ``functions.`` /
    ``tool.`` namespace prefix on the tool name and captures only the bare name, so
    ``[functions.get_prediction_markets row 0]`` resolves against the tool-row map.
    """
    # Normalise CJK / fullwidth brackets to ASCII so the tag regex sees them.
    response = normalize_citation_brackets(response)

    def _sub(m: re.Match[str]) -> str:
        # ``tool`` is already the BARE name — the regex discards any ``functions.``
        # / ``tool.`` namespace prefix into the (unused) ``ns`` group.
        tool = m.group("tool").lower()
        try:
            row = int(m.group("row"))
        except ValueError:  # pragma: no cover — regex guarantees digits
            return m.group(0)
        pos = position_resolver(tool, row)
        # 2026-07-08: when the exact bare name maps to no item, try the INFORMAL
        # tool-name resolver (dropped ``get_`` prefix / spelling typo). It returns
        # the real called tool name, which the position/count resolvers key on —
        # so ``[fundamentals_history_batch row 2]`` promotes to the real citation
        # for ``get_fundamentals_history_batch`` instead of surviving to the strip
        # guards. A genuinely fabricated tool name resolves to None → left verbatim.
        canon = tool
        if pos is None and name_resolver is not None:
            alt = name_resolver(tool)
            if alt is not None and alt != tool:
                canon = alt
                pos = position_resolver(canon, row)
        if _clamp_enabled() and pos is None and row_count_resolver is not None:
            # ── chat-citation-pipeline edit 1 (2026-08): CLAMP RETIRED ──────────
            # The out-of-range clamp manufactured a CONFIDENT WRONG citation: when
            # ``(tool, N)`` did not resolve it re-pointed N at the tool's last real
            # row, so a mis-numbered ``[tool row 4]`` (the model reusing a merged
            # cross-tool position) resolved to a real-but-wrong object. Wrong
            # provenance is strictly worse than an absent one, so the marker is now
            # left VERBATIM by default → the downstream
            # ``_strip_non_registered_citation_tags`` guard removes it. The clamp
            # is retained only behind ``RAG_CHAT_CITATION_CLAMP_ENABLED`` (default
            # OFF) purely for reversibility during rollout.
            count = row_count_resolver(canon)
            if count is not None and count > 0:
                clamped = 0 if row < 0 else min(row, count - 1)
                if clamped != row:
                    pos = position_resolver(canon, clamped)
        if pos is None:
            return m.group(0)
        return f"[{pos}]"

    return _TOOL_ROW_CITATION_WITH_INDEX_RE.sub(_sub, response)


# ── BUG-2 mechanism 2 — material vs incidental numeric claims ─────────────────
#
# The numeric-grounding rewrite used to fire whenever ANY extracted number was
# not found in a tool value. On a QUALITATIVE answer (events, claims,
# relationships) the only "unsupported" numbers are incidental prose structure —
# list ordinals, month-day dates, counts ("3 partnerships"), calendar years —
# which the validator classifies as YEAR / QUARTER / UNKNOWN. Firing a full
# rewrite turn for those (observed live at up to 16.5 s) replaced a good answer
# with ``[row N]``-style text AND dropped the citations array
# (``reason=numeric_grounding_failed``). The 2026-06-30 investigation measured
# this on 3 of 4 recent answers.
#
# ``FieldKind`` families that represent a MATERIAL financial claim genuinely
# needing tool grounding (the AMD ``$34.6B`` fabrication class). Everything else
# (YEAR / QUARTER / PROSE, and small UNKNOWN integers) is incidental.
_MATERIAL_NUMERIC_KINDS: frozenset[FieldKind] = frozenset(
    {
        FieldKind.REVENUE,
        FieldKind.EPS,
        FieldKind.MARKET_CAP,
        FieldKind.PRICE,
        FieldKind.RATIO,
        FieldKind.RETURN_PCT,
        FieldKind.SHARES,
        FieldKind.HEADCOUNT,
    }
)
# An UNKNOWN-classified number this large is almost certainly a real financial
# magnitude (revenue/market-cap scale) the classifier simply could not bucket —
# treat it as material so the grounding guarantee is never weakened by a
# classification miss. Counts, ordinals and dates are all far below this.
_MATERIAL_UNKNOWN_MIN = 1000.0


def _is_material_kind(u: UnsupportedNumber) -> bool:
    """True when ``u``'s KIND/MAGNITUDE marks it a material financial claim."""
    return u.field_kind in _MATERIAL_NUMERIC_KINDS or (
        u.field_kind == FieldKind.UNKNOWN and abs(u.value) >= _MATERIAL_UNKNOWN_MIN
    )


def material_unsupported_numbers(
    result: GroundingResult,
    *,
    analytical_intent: bool = False,
) -> tuple[UnsupportedNumber, ...]:
    """Return the subset of ``result.unsupported`` that are MATERIAL claims.

    A number is material when its KIND/MAGNITUDE marks it a financial claim
    (see :data:`_MATERIAL_NUMERIC_KINDS`) AND its framing does NOT reveal it as
    a reasoned projection or an explicitly derived figure.

    Point 2 Stage 1 (2026-07-03) — FRAMING/INTENT-AWARE DOWNGRADE. A
    material-by-kind number is downgraded to non-material (i.e. ALLOWED, no
    rewrite) when:
      * ``u.hedged_or_derived`` — its sentence hedges it as a projection
        ("could add ~$2B") or explicitly derives it ("$X, derived from …"); OR
      * ``analytical_intent`` is True AND its full sentence contains a hedge
        marker — the intent classifier flagged an analytical / what-if question,
        so a hedged figure anywhere in the sentence is relaxed.

    The fabrication guarantee is preserved: a bare factual assertion with no
    hedge/derivation ("revenue was $34.6B") is NEVER downgraded (see the
    ``_HEDGE_RE`` / ``_framing_allows`` block comment for the full rationale),
    and only numbers that ALREADY failed tool-grounding + citation checks reach
    this function at all.

    ``analytical_intent`` defaults False so existing callers are unchanged; it
    is the minimal wiring point for the intent signal (read-only, no orchestrator
    edit required to keep current behaviour).
    """
    out: list[UnsupportedNumber] = []
    for u in result.unsupported:
        if not _is_material_kind(u):
            continue  # incidental (year/quarter/prose/small-int) — never material
        # ``getattr`` defaults keep duck-typed test doubles (which may omit the
        # Point-2 fields) working — a fake without framing signals is treated as
        # a bare factual claim, i.e. STAYS material (never weakens the guard).
        if getattr(u, "hedged_or_derived", False):
            continue  # framing-aware downgrade: reasoned projection / derived figure
        context = getattr(u, "context", "")
        if analytical_intent and context and _HEDGE_RE.search(context):
            continue  # intent-relaxed full-sentence hedge on an analytical question
        out.append(u)
    return tuple(out)


def numeric_grounding_effectively_passed(
    result: GroundingResult,
    *,
    analytical_intent: bool = False,
) -> bool:
    """True when the numeric result has NO material unsupported claim.

    Preserves the guarantee for numeric answers: a genuinely unsupported
    revenue / EPS / price / market-cap / ratio / return / share / headcount
    figure (or a large unclassified magnitude) stated as a FACT still returns
    ``False`` (rewrite required). It returns ``True`` for the qualitative case
    (every "unsupported" number is a date/count/ordinal/year) AND for the
    reasoned-projection case (every material number is hedged/derived) — so the
    rewrite is skipped and the streamed answer + its citations survive.

    ``analytical_intent`` is threaded through to :func:`material_unsupported_numbers`.
    """
    return result.passed or not material_unsupported_numbers(result, analytical_intent=analytical_intent)


# ── P0 (2026-07-01) — benign prose bracket labels must NOT refuse the answer ───
#
# WHY: the phantom-citation gate (:func:`find_phantom_tool_citations`) refuses the
# WHOLE answer whenever it sees a ``[name row N]`` tag whose ``name`` was never a
# called tool. That is correct for a GENUINE fabricated numeric citation
# (``[query_fundamentals row 4]`` next to an invented ``$34.6B`` figure). But the
# live ``gpt-oss-120b`` model, on a plain news question, tags its own editorial
# prose as ``[commentary row 1]`` — a NON-tool word in brackets pointing at no
# real retrieval. Refusing the entire "latest news on NVIDIA" answer over that
# benign label is a false positive (regression: that query used to PASS with real
# finnhub/yahoo URLs).
#
# DISCRIMINATOR: a phantom ``[name row N]`` tag is a genuine fabricated citation
# ONLY when it sits next to a MATERIAL numeric claim (revenue/EPS/price/market-cap/
# ratio/return/shares/headcount, or a large unclassified magnitude — the AMD
# ``$34.6B`` class). A phantom tag with NO material number within
# :data:`_PHANTOM_MATERIAL_WINDOW` chars is a benign prose label — it must be
# STRIPPED from the answer (so it never leaks to the user) rather than nuke the
# whole response. This keeps the numeric-fabrication guarantee fully intact: any
# fabricated tool-citation attached to a material figure is still refused.
#
# The window matches :data:`_VALIDATOR_CITATION_WINDOW` (±50 chars) — the exact
# distance the validator uses to decide whether a bracket citation is "citing" a
# number. This is deliberately TIGHT: a material fabrication the early gate misses
# (figure and phantom tag further apart) is still caught by the downstream
# ``NumericGroundingValidator`` (unsupported material number → rewrite/banner), so
# erring toward "benign" here only trades an early deterministic refusal for the
# validator's backstop — it never lets a fabricated figure through unguarded.
_PHANTOM_MATERIAL_WINDOW = _VALIDATOR_CITATION_WINDOW


# ── (2026-07-03) Deterministic backstop for the prediction-market false refusal ─
#
# WHY a proximity-only discriminator is not enough here: prediction-market answers
# are ENTIRELY about odds numbers (``Yes 63%``), so when the model slips and tags
# its own prose ``Yes 63% [commentary row 0]`` the ``[commentary row 0]`` tag lands
# INSIDE ``_PHANTOM_MATERIAL_WINDOW`` of ``63%`` → classified MATERIAL → HARD
# REFUSAL (see audit docs/audits/2026-07-03-prediction-market-refusal.md). The
# v1.11 prompt rule lowers the incidence but is probabilistic on gpt-oss-120b.
#
# This allowlist is the deterministic guarantee. A ``[<name> row N]`` whose ``name``
# is one of these words is UNAMBIGUOUSLY the model mislabeling its own interpretive
# prose — never a fabricated tool citation — because:
#   1. Every REAL tool is a snake_case verb identifier registered in the tool
#      manifest (``get_prediction_markets``, ``query_fundamentals``). None of these
#      plain English nouns can ever be a tool name, so the tag cannot be citing a
#      (real or fabricated) tool row — it is a prose label the model bracketed.
#   2. The fabrication guard is FULLY PRESERVED: a genuinely fabricated tool name
#      (``[query_fundamentals row 9]`` when that tool never ran) stays OUTSIDE this
#      allowlist and is STILL classified material → still refuses.
#   3. The odds/figures themselves stay independently protected by the numeric-
#      substantiation gate (``material_unsupported_numbers`` /
#      ``pin_numbers_to_tool_values``, chat_orchestrator ~4757) and the real
#      ``[get_prediction_markets row N]`` citation. Stripping a mislabeled *tag*
#      never removes the numeric grounding of the value it sat next to.
#
# Kept lower-case; matched against the lower-cased ``tool`` capture group.
_BENIGN_PROSE_TAG_NAMES = frozenset(
    {
        "commentary",
        "analysis",
        "note",
        "notes",
        "interpretation",
        "summary",
        "context",
        "caveat",
        "disclaimer",
        "observation",
    }
)


def _material_number_spans(response: str) -> list[tuple[int, int]]:
    """Return (start, end) char spans of MATERIAL numeric claims in *response*.

    Spans are reported against the citation-marker-cleaned text (the exact text
    :func:`partition_phantom_tool_citations` scans for phantom tags), so span
    offsets line up between the two.
    """
    spans: list[tuple[int, int]] = []
    for value, raw_token, ctx, start, end in _extract_numbers_with_spans(response):
        kind = classify_number(value, raw_token, ctx)
        if kind in _MATERIAL_NUMERIC_KINDS or (kind == FieldKind.UNKNOWN and abs(value) >= _MATERIAL_UNKNOWN_MIN):
            spans.append((start, end))
    return spans


def material_number_spans(response: str) -> list[tuple[int, int]]:
    """Public wrapper over :func:`_material_number_spans`.

    Returns the (start, end) char spans of MATERIAL numeric claims
    (revenue/EPS/price/market-cap/ratio/return/shares/headcount, or a large
    unclassified magnitude) in *response*. Incidental numbers — years, ordinals,
    dates, small counts — are NOT included. Used by the orchestrator's caveat-
    suppression gate so a stray uncited YEAR / ordinal never forces the
    "some figures could not be matched" banner onto a bracket-cited answer.
    """
    return _material_number_spans(response)


# ── (2026-07-09 Area 2 P4) FUNDAMENTALS-FAMILY tool aliasing ──────────────────
#
# WHY the conservative ``resolve_tool_name`` matcher is not enough here: the three
# fundamentals tools are DISTINCT registered tools with distinct names that all
# surface the SAME per-quarter fundamentals rows —
#   * ``query_fundamentals``            (point-in-time snapshot)
#   * ``get_fundamentals_history``      (single-entity history)
#   * ``get_fundamentals_history_batch``(multi-entity history)
# The live gpt-oss-120b model routinely tags a fundamentals figure with
# ``[query_fundamentals row N]`` even when the tool that actually ran (and
# returned that exact figure) was ``get_fundamentals_history_batch``. Those names
# share NO verb-prefix core, NO containment and score far below the difflib typo
# threshold (``fundamentals`` vs ``fundamentals_history_batch`` ≈ 0.67), so
# ``resolve_tool_name`` returns ``None`` → the phantom gate refuses the WHOLE
# grounded answer (run_20260709T064913Z: ``ripple_aapl_shared_suppliers_nvda``
# scored 0 despite a strong, tool-grounded TSMC fundamentals table).
#
# The three names are INTERCHANGEABLE for citation-resolution purposes: a
# ``[<family tool> row N]`` tag is legitimate when ANY family tool ran this turn
# AND the cited figure actually appears in a family tool's result. The alias set
# below is consulted ONLY after every ``resolve_tool_name`` step has already
# failed, and ONLY when value-gated (see :func:`partition_phantom_tool_citations`)
# — a citation to a family tool that NEVER ran, or that ran but did NOT return the
# cited value (empty result / fabricated figure), still resolves to nothing and
# stays phantom. The numeric-fabrication guarantee is fully preserved.
_FUNDAMENTALS_FAMILY_TOOLS: frozenset[str] = frozenset(
    {
        "query_fundamentals",
        "get_fundamentals_history",
        "get_fundamentals_history_batch",
    }
)

# Value-membership tolerance for the family-alias gate. The cited figure is the
# model echoing a fundamentals row value, so it should match up to display
# rounding only ("$839.25B" for 839.25…e9). 1% is tight enough that a materially
# different (fabricated) figure never latches onto an unrelated pool value, while
# absorbing the answer's rounding of the exact tool value.
_FUNDAMENTALS_FAMILY_VALUE_TOLERANCE = 0.01


def fundamentals_family_value_pool(family_tool_results: Iterable[Any]) -> set[float]:
    """Flatten fundamentals-family tool-result rows to a set of base-unit values.

    Pass the RetrievedItem rows produced by tools in :data:`_FUNDAMENTALS_FAMILY_TOOLS`
    (and ONLY those — the caller filters by tool name) so the returned set is the
    exact pool the family-alias gate in :func:`partition_phantom_tool_citations`
    consults. An EMPTY / never-run family tool yields an empty set, which keeps a
    fabricated ``[query_fundamentals row N]`` citation phantom. Deterministic.
    """
    return {tv.value for tv in _flatten_tool_values(family_tool_results)}


def _fundamentals_family_tag_grounded(
    tag: re.Match[str],
    material_values: list[tuple[int, int, float]],
    value_pool: set[float],
) -> bool:
    """True when a MATERIAL number adjacent to *tag* appears in *value_pool*.

    Used only for a fundamentals-family phantom tag: the adjacency window mirrors
    the phantom-material proximity test so the value we check is the one the tag is
    actually citing. Value membership is tolerance-matched (rounding only) against
    the fundamentals-family pool. An empty pool (family tool returned nothing) can
    never match → the tag stays phantom.
    """
    if not value_pool or not material_values:
        return False
    tag_start, tag_end = tag.start(), tag.end()
    candidates = list(value_pool)
    for num_start, num_end, value in material_values:
        # Same proximity test as the phantom-material overlap check below.
        if not (tag_end + _PHANTOM_MATERIAL_WINDOW < num_start or num_end + _PHANTOM_MATERIAL_WINDOW < tag_start):
            matched, _closest = _matches_any(value, candidates, _FUNDAMENTALS_FAMILY_VALUE_TOLERANCE)
            if matched:
                return True
    return False


def partition_phantom_tool_citations(
    response: str,
    called_tool_names: Iterable[str],
    fundamentals_value_pool: set[float] | None = None,
) -> tuple[set[str], list[str]]:
    """Split phantom ``[name row N]`` tags into (material, benign).

    A phantom tag is a ``[name row N]`` whose ``name`` was NEVER called. It is:

      * **material** (genuine fabrication → the caller must REFUSE) when a
        material numeric claim sits within :data:`_PHANTOM_MATERIAL_WINDOW` chars
        of the tag — the fabricated-figure-with-fake-provenance shape;
      * **benign** (prose label → the caller should STRIP the tag, keep the
        answer) otherwise — e.g. the model tagging its own ``[commentary row 1]``.

    Returns ``(material_tool_names, benign_tag_substrings)``. ``material_tool_names``
    is the set of lower-cased phantom tool names that warrant a refusal;
    ``benign_tag_substrings`` is the list of exact ``[name row N]`` substrings that
    should be stripped from the answer.

    :func:`find_phantom_tool_citations` is intentionally left UNCHANGED (the
    strict "any phantom → refuse" behaviour it encodes is still exercised by the
    existing regression suite); this function is the P0-aware refinement the
    orchestrator uses at delivery time.

    ``fundamentals_value_pool`` (optional, 2026-07-09 Area 2 P4) is the set of
    base-unit numeric values returned by fundamentals-family tools this turn (see
    :func:`fundamentals_family_value_pool`). When supplied it enables
    FUNDAMENTALS-FAMILY ALIASING: a ``[<family tool> row N]`` tag whose name is not
    the exact called tool (``[query_fundamentals row 0]`` when
    ``get_fundamentals_history_batch`` ran) is treated as a real citation — NOT
    phantom — provided (a) some fundamentals-family tool actually ran AND (b) the
    material figure the tag cites appears in this pool. The gate is skipped when no
    pool is supplied, when no family tool ran, or when the cited value is absent
    from the pool (family tool returned empty / the figure is fabricated) — so the
    phantom-tool refusal guarantee is never weakened.
    """
    called = {str(t).strip().lower() for t in called_tool_names if t}
    family_ran = bool(called & _FUNDAMENTALS_FAMILY_TOOLS)
    # Clean citation markers the SAME way _extract_numbers_with_spans does, so the
    # phantom-tag offsets and the material-number spans share one coordinate space.
    cleaned = _CITATION_RE.sub("", response)
    tag_matches = list(_TOOL_ROW_CITATION_WITH_INDEX_RE.finditer(cleaned))
    tag_spans = [(m.start(), m.end()) for m in tag_matches]

    # The row INDEX inside a ``[name row N]`` tag is itself a digit; it must NOT be
    # mistaken for a material numeric claim (otherwise EVERY phantom tag would look
    # "material" because it abuts its own ``row 1``). Drop any extracted number
    # whose span falls fully inside a tool-row tag. We keep the VALUE alongside each
    # span so the fundamentals-family gate can test the adjacent figure against the
    # tool-value pool.
    material_values: list[tuple[int, int, float]] = []
    for value, raw_token, ctx, ns, ne in _extract_numbers_with_spans(response):
        kind = classify_number(value, raw_token, ctx)
        is_material = kind in _MATERIAL_NUMERIC_KINDS or (
            kind == FieldKind.UNKNOWN and abs(value) >= _MATERIAL_UNKNOWN_MIN
        )
        if is_material and not any(ts <= ns and ne <= te for ts, te in tag_spans):
            material_values.append((ns, ne, value))
    material_spans = [(ns, ne) for (ns, ne, _v) in material_values]

    material_names: set[str] = set()
    benign_tags: list[str] = []
    for m in tag_matches:
        name = m.group("tool").lower()
        if name in called or resolve_tool_name(name, called) is not None:
            # A real called tool — OR an INFORMAL variant of one (dropped ``get_``
            # prefix / ``functions.`` namespace / spelling typo). Not phantom: the
            # normaliser rewrites it to a real ``[n]`` citation and the out-of-range
            # / D-a guards handle any residual. This is the fix that stops a
            # grounded draft being refused over ``[fundamentals_history_batch row 2]``
            # (the tool ``get_fundamentals_history_batch`` DID run) — see
            # resolve_tool_name for the conservative matching that keeps a genuinely
            # fabricated tool name (never-called) phantom.
            continue
        if (
            name in _FUNDAMENTALS_FAMILY_TOOLS
            and family_ran
            and fundamentals_value_pool is not None
            and _fundamentals_family_tag_grounded(m, material_values, fundamentals_value_pool)
        ):
            # 2026-07-09 Area 2 P4 — fundamentals-family aliasing. The cited family
            # tool (``query_fundamentals``) is not the exact tool that ran, but a
            # SIBLING family tool (``get_fundamentals_history_batch``) DID run and
            # its result contains the material figure this tag cites. The three
            # fundamentals tools surface the same rows, so this is a legitimate
            # provenance tag, not a fabrication — do NOT refuse. Recovers the
            # ripple_aapl_shared_suppliers_nvda phantom-veto. Gated on family-ran +
            # value-in-pool so a never-run / empty-result / fabricated citation
            # still falls through to the phantom classification below.
            continue
        if name in _BENIGN_PROSE_TAG_NAMES:
            # Deterministic backstop (2026-07-03): a known-non-tool prose word can
            # NEVER be a fabricated tool citation, so it is benign REGARDLESS of
            # material-number proximity. This is what stops the prediction-market
            # ``Yes 63% [commentary row 0]`` false refusal without weakening the
            # fabrication guard for real snake_case tool names. See
            # _BENIGN_PROSE_TAG_NAMES for the full safety rationale.
            benign_tags.append(m.group(0))
            continue
        tag_start, tag_end = m.start(), m.end()
        near_material = any(
            # overlap / proximity test: the tag window and the number window touch
            not (tag_end + _PHANTOM_MATERIAL_WINDOW < num_start or num_end + _PHANTOM_MATERIAL_WINDOW < tag_start)
            for num_start, num_end in material_spans
        )
        if near_material:
            material_names.add(name)
        else:
            benign_tags.append(m.group(0))
    return material_names, benign_tags


def strip_tool_row_tags(response: str, tags: Iterable[str]) -> str:
    """Remove each exact ``[name row N]`` *tag* substring from *response*.

    Also collapses a single orphaned space left where the tag sat (so
    ``"news today [commentary row 1] and more"`` → ``"news today and more"``),
    then trims spaces before punctuation. Deterministic and idempotent.
    """
    out = response
    for tag in tags:
        # Drop the tag plus one adjacent (leading) space when present.
        out = out.replace(" " + tag, "").replace(tag, "")
    # Tidy any double spaces / space-before-punctuation the removal introduced.
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"[ \t]+([.,;:!?)])", r"\1", out)
    return out


def flatten_tool_values_count(tool_results: Iterable[Any]) -> int:
    """Return the number of structured numeric values flattened from *tool_results*.

    Public, deterministic wrapper around :func:`_flatten_tool_values` so the
    orchestrator can detect the EMPTY-POOL case (tools returned nothing / were
    not called → no values to ground against) without re-implementing the
    flatten logic. ``0`` means the grounding candidate pool is empty.
    """
    return len(_flatten_tool_values(tool_results))


def response_has_numeric_claims(response: str) -> bool:
    """Return ``True`` when *response* contains at least one extractable number.

    Used by the empty-pool refusal gate: an answer that makes specific numeric
    claims with an EMPTY grounding pool is fabricating (nothing can corroborate
    those numbers). Citation markers (``[N7]``) are stripped first by the
    extractor so they do not count as numbers.
    """
    return bool(_extract_numbers(response))


def _extract_numbers(text: str) -> list[tuple[float, str, str]]:
    """Yield (value, raw_token, surrounding_context) for every number in *text*.

    Citation markers are stripped first so [N7] does not surface as 7.
    """
    # Delegate to the position-aware extractor and discard the spans —
    # legacy callers only need the (value, token, context) triplet.
    return [(v, tok, ctx) for v, tok, ctx, _s, _e in _extract_numbers_with_spans(text)]


def _extract_numbers_with_spans(
    text: str,
) -> list[tuple[float, str, str, int, int]]:
    """Like :func:`_extract_numbers` but also returns char spans of each match.

    Spans are reported against the CLEANED text (citation markers
    stripped). The validator uses them to test whether a prose-citation
    is within :data:`_VALIDATOR_CITATION_WINDOW` of the token. We do the
    citation-window check against the same cleaned text so window
    offsets stay aligned.
    """
    cleaned = _CITATION_RE.sub("", text)
    out: list[tuple[float, str, str, int, int]] = []
    for m in _NUM_RE.finditer(cleaned):
        digits = m.group("digits") or ""
        if not digits or digits == ".":
            continue
        suffix = m.group("suffix")
        # Skip 1-character matches like a bare "$" that captured nothing.
        if not any(ch.isdigit() for ch in digits):
            continue
        # BP-670: list ordinals, month-day dates and relative time windows
        # are prose structure, not financial claims — never extract them.
        if _is_non_claim_number(cleaned, m):
            continue
        try:
            value = _decode_token(m.group("full"), digits, suffix)
        except ValueError:
            continue
        ctx = _context_around(cleaned, m.start(), m.end())
        out.append((value, m.group("full").strip(), ctx, m.start(), m.end()))
    return out


# ── Tool result flattening ───────────────────────────────────────────────────


@dataclass(frozen=True)
class ToolValue:
    """A numeric value extracted from a tool result, tagged with entity scope.

    PLAN-0093 Phase 5 QA-2 Gap 3: the previous flat ``(value, kind)``
    tuple let validator candidate pools mix entities — e.g. an AMD vs
    NVDA comparison query had both vendors' revenue numbers in one pool,
    so an LLM could write "AMD Q4 revenue $68B" and pass validation
    because $68B existed in NVDA's tool corpus. Tagging each value with
    an ``entity_tag`` (ticker or UUID short-prefix) lets the validator
    restrict the candidate pool to the entity actually mentioned near
    the response number.

    ``entity_tag`` is best-effort:
      - ``""`` (empty) when no entity could be inferred from the row.
      - A short ticker string when ``item_id`` matches ``<ticker>_<...>``.
      - The first 8 chars of ``entity_id`` UUID when only the ID is known.
      - ``citation_meta.entity_name`` lower-cased when present.
    """

    value: float
    field_kind: FieldKind
    entity_tag: str  # may be "" when no entity is known


# Matches the leading ticker portion of an ``item_id`` like
# ``AAPL_2026Q1`` or ``NVDA-fundamentals-0``. Captures 1-5 uppercase
# letters, optionally followed by a dot+letter exchange suffix.
_ITEM_ID_TICKER_RE = re.compile(r"^([A-Z]{1,5}(?:\.[A-Z]{1,2})?)[_\-]")

# PLAN-0104 W28-3 / BP-646 — match the trailing ticker of namespaced
# tool item_ids like ``tool:fundamentals:AMZN`` or
# ``tool:price_history:NVDA``. Without this matcher the entity-tag
# falls through to "" and the validator's per-entity candidate pool
# bleeds across questions in the same conversation.
_TOOL_PREFIX_TICKER_RE = re.compile(r"^tool:[a-z_]+:([A-Z]{1,5}(?:\.[A-Z]{1,2})?)\b")


def _entity_tag_for(raw: Any) -> str:
    """Extract an entity tag from a tool-result row, best-effort.

    Resolution order (each step is wrapped in ``getattr`` so duck-typed
    mocks and dicts both work):

      1. ``raw.citation_meta.entity_name`` — lower-cased (usually a ticker).
      2. ``raw.item_id`` — strip a leading ``<TICKER>_`` if present.
      3. ``raw.entity_id`` — first 8 chars of UUID string.
      4. ``""`` when nothing matches.

    BP-670 (2026-06-11): the order used to prefer ``entity_id``, but the
    response-side scope extractor (:func:`_nearest_entity_tag`) only yields
    TICKER-shaped tokens — a UUID-prefix tag can NEVER match it, so any
    item carrying both ``entity_id`` and a ticker ``entity_name`` had its
    candidate pool permanently empty (live failure: "2026" failed YEAR
    validation against Apple-tagged news items because the items' tag was
    "01900000", not "aapl"). Ticker-style sources now win.

    Returns a lower-cased string so comparisons are case-insensitive.
    """
    # 1. citation_meta.entity_name — ticker-style, matches the response-side
    #    scope extractor; preferred when present (BP-670).
    citation_meta = getattr(raw, "citation_meta", None)
    if citation_meta is None and isinstance(raw, dict):
        citation_meta = raw.get("citation_meta")
    if citation_meta is not None:
        ent_name = getattr(citation_meta, "entity_name", None)
        if ent_name is None and isinstance(citation_meta, dict):
            ent_name = citation_meta.get("entity_name")
        if isinstance(ent_name, str) and ent_name:
            return ent_name.lower()
    # 2. item_id (often "<TICKER>_<period>").
    item_id = getattr(raw, "item_id", None)
    if item_id is None and isinstance(raw, dict):
        item_id = raw.get("item_id")
    if isinstance(item_id, str) and item_id:
        # PLAN-0104 W28-3: namespaced "tool:<name>:<TICKER>" form first,
        # because the bare _ITEM_ID_TICKER_RE expects an underscore/dash
        # separator and would not match the colon-separated form.
        m_tool = _TOOL_PREFIX_TICKER_RE.match(item_id)
        if m_tool:
            return m_tool.group(1).lower()
        m = _ITEM_ID_TICKER_RE.match(item_id)
        if m:
            return m.group(1).lower()
    # 3. entity_id (UUID) — last resort; UUID tags only help when the
    #    response side also derives a UUID scope (it currently never does,
    #    but cross-checking against question ids may use this later).
    entity_id = getattr(raw, "entity_id", None)
    if entity_id is None and isinstance(raw, dict):
        entity_id = raw.get("entity_id")
    if entity_id:
        return str(entity_id)[:8].lower()
    return ""


def _flatten_tool_values(tool_results: Iterable[Any]) -> list[ToolValue]:
    """Extract ``ToolValue`` rows from tool results, entity-tagged.

    Each tool result is duck-typed. We look for:
      - ``.value`` + ``.field_kind`` (structured row — preferred path).
      - dict rows with ``value`` and optional ``field_kind`` keys.
      - ``.text`` (string) — scan it with the same number extractor +
        classifier as the response so we have a uniform pipeline.

    Every emitted ``ToolValue`` carries the same ``entity_tag`` derived
    from the source row via :func:`_entity_tag_for`. Values are in base
    units (same scale as the response extractor).
    """
    out: list[ToolValue] = []
    for raw in tool_results:
        if raw is None:
            continue
        entity_tag = _entity_tag_for(raw)
        # Structured row with explicit field_kind — preferred path.
        explicit_value = getattr(raw, "value", None)
        explicit_kind_obj = getattr(raw, "field_kind", None)
        if explicit_value is not None and explicit_kind_obj is not None:
            try:
                fv = float(explicit_value)
                kind = (
                    explicit_kind_obj if isinstance(explicit_kind_obj, FieldKind) else FieldKind(str(explicit_kind_obj))
                )
                out.append(ToolValue(value=fv, field_kind=kind, entity_tag=entity_tag))
                continue
            except (ValueError, TypeError):
                pass
        # Dict row.
        if isinstance(raw, dict) and "value" in raw:
            try:
                fv = float(raw["value"])
                kind_v = raw.get("field_kind", FieldKind.UNKNOWN)
                kind = kind_v if isinstance(kind_v, FieldKind) else FieldKind(str(kind_v))
                out.append(ToolValue(value=fv, field_kind=kind, entity_tag=entity_tag))
                continue
            except (ValueError, TypeError):
                pass
        # Text fallback — extract numbers + classify from context. We
        # only scan when .text is a real str (mocks in unit tests may
        # leave it as a MagicMock attribute; ignore those).
        if isinstance(raw, str):
            for value, raw_tok, ctx in _extract_numbers(raw):
                kind = classify_number(value, raw_tok, ctx)
                out.append(ToolValue(value=value, field_kind=kind, entity_tag=entity_tag))
        else:
            text = getattr(raw, "text", None)
            if isinstance(text, str) and text:
                for value, raw_tok, ctx in _extract_numbers(text):
                    kind = classify_number(value, raw_tok, ctx)
                    out.append(ToolValue(value=value, field_kind=kind, entity_tag=entity_tag))
    return out


def _extract_quarter_labels(text: str) -> set[str]:
    """Return the set of canonical ``Q<n> 20YY`` labels appearing in *text*.

    Used to enforce exact-label match for quarter references. All
    canonical variants — ``Q1 2026``, ``Q1 FY26``, ``Q1 fiscal 2027``,
    ``Q1 FY 2026``, ``Q1 of fiscal year 2026``, two-digit years — are
    collapsed to ``Q<n> 20YY`` via :func:`_normalize_quarter_label` so
    set comparisons treat all forms as equivalent.
    """
    return {_normalize_quarter_label(m) for m in _QUARTER_RE.finditer(text)}


def _extract_bare_quarters(text: str) -> set[str]:
    """Return bare-quarter mentions (``Q<n>`` with no year) near financial keywords.

    A bare quarter on its own ("Q4 chip launch") is harmless prose, but
    one within close proximity of a financial keyword ("Q3 revenue") is
    an ungroundable numeric claim — the validator surfaces it with the
    snippet ``"Q<n> (no year)"`` so the rewrite prompt can ask the LLM
    to either add the year or remove the claim.

    Proximity window: 60 chars on either side of the bare-quarter match
    (matches the ``_context_around`` radius used elsewhere).
    """
    out: set[str] = set()
    for m in _BARE_QUARTER_RE.finditer(text):
        lo = max(0, m.start() - 60)
        hi = min(len(text), m.end() + 60)
        window = text[lo:hi]
        if _FINANCIAL_KW_RE.search(window):
            out.add(f"Q{m.group(1)} (no year)")
    return out


# Common all-caps tokens that LOOK like tickers but aren't — we must
# not treat these as entity scope. EPS, P/E, GAAP, USD, etc.
_NON_TICKER_TOKENS = frozenset(
    {
        "EPS",
        "GAAP",
        "USD",
        "EUR",
        "GBP",
        "ETF",
        "REIT",
        "IPO",
        "CEO",
        "CFO",
        "COO",
        "CTO",
        "Q1",
        "Q2",
        "Q3",
        "Q4",
        "FY",
        "YOY",
        "YTD",
        "MOM",
        "ROE",
        "ROA",
        "EBIT",
        "EBITDA",
        "FCF",
        "SEC",
        "NYSE",
        "NASDAQ",
        "S&P",
        "GDP",
        "CPI",
        "API",
        "CAGR",
        "VAR",
        # ── BP-670: prose acronyms misread as entity scopes (2026-06-11) ──
        # "(likely WWDC or AI-related developments)" preceded "35% Return"
        # in a live Apple-news answer; _nearest_entity_tag picked "AI" as
        # the ticker scope → empty candidate pool → guaranteed validation
        # failure → 13s fabricating rewrite of a correct answer. These are
        # everyday tech/finance acronyms, not entity scopes. (Accepted
        # trade-off: C3.ai's literal ticker "AI" loses entity scoping.)
        "AI",
        "ML",
        "AR",
        "VR",
        "EU",
        "US",
        "UK",
        "UN",
        "WWDC",
        "GPU",
        "GPUS",
        "CPU",
        "CPUS",
        "LLM",
        "LLMS",
        "IOS",
        "APP",
        "DMA",
        "ESG",
    }
)


def _nearest_entity_tag(response: str, raw_token: str) -> str:
    """Return the entity tag (ticker) mentioned within 100 chars BEFORE *raw_token*.

    Used by the validator to entity-scope the candidate pool. We scan
    backwards from the response number for any 2-5 uppercase-letter
    ticker token, skipping known non-ticker acronyms (EPS, USD, GAAP,
    etc.). If found, return it lower-cased; otherwise ``""``.

    A 100-char window is wide enough to catch "AMD's Q4 revenue was
    $68B" patterns and narrow enough to avoid bleeding into the
    previous entity in a comparison response.
    """
    idx = response.find(raw_token)
    if idx == -1:
        return ""
    lo = max(0, idx - 100)
    window = response[lo:idx]
    # Last occurrence is closest — search from the right.
    candidates = list(re.finditer(r"\b([A-Z]{2,5})\b", window))
    for m in reversed(candidates):
        tok = m.group(1)
        if tok in _NON_TICKER_TOKENS:
            continue
        return tok.lower()
    return ""


# ── Validator ────────────────────────────────────────────────────────────────


class NumericGroundingValidator:
    """Validate that every number in *response* appears in *tool_results*.

    Stateless — one validator instance can serve many requests. The
    ``tolerances`` mapping is captured at construction so a hot config
    reload (in a long-running worker) requires building a new validator.

    Usage::

        validator = NumericGroundingValidator()
        result = validator.validate(response_text, tool_results)
        if not result.passed:
            # Re-prompt the LLM with result.unsupported.
            ...
    """

    def __init__(
        self,
        tolerances: Mapping[FieldKind, float] | None = None,
        *,
        skip_kinds: Iterable[FieldKind] = (),
    ) -> None:
        self._tolerances: dict[FieldKind, float] = dict(tolerances) if tolerances else dict(DEFAULT_TOLERANCES)
        # Backfill any missing kinds with the default to keep look-up safe.
        for kind, tol in DEFAULT_TOLERANCES.items():
            self._tolerances.setdefault(kind, tol)
        self._skip_kinds = frozenset(skip_kinds)

    # Property accessor for tests + config inspection.
    @property
    def tolerances(self) -> Mapping[FieldKind, float]:
        return self._tolerances

    def validate(
        self,
        response: str,
        tool_results: Iterable[Any],
        called_tool_names: Iterable[str] | None = None,
    ) -> GroundingResult:
        """Return a ``GroundingResult`` for *response* against *tool_results*.

        Algorithm:
          1. Extract every number from *response*.
          2. Flatten every tool result into (value, kind) pairs.
          3. Special-case quarter labels: each "Q<n> <yyyy>" mentioned
             in the response must also appear verbatim in at least one
             tool result's text (or in a flattened structured row tagged
             QUARTER). Mismatch → UnsupportedNumber with FieldKind.QUARTER.
          4. For each response number, find the best same-kind match;
             if none, try any-kind. Pass if rel_diff ≤ tolerance AND
             sign matches.
        """
        tool_results_list = list(tool_results)
        rag_pipeline_stage_input_size.labels(stage="numeric_grounding").observe(len(tool_results_list))
        # Bug 3 fix: capture char spans alongside (value, token, ctx) so
        # the per-number loop below can ask whether a prose / bracket
        # citation sits within ±_VALIDATOR_CITATION_WINDOW chars of THIS
        # token. The legacy ``_extract_numbers`` is still used by other
        # call sites (orphan checks etc.) — see the helper docstring.
        response_numbers_with_spans = _extract_numbers_with_spans(response)
        response_numbers = [(v, tok, ctx) for v, tok, ctx, _s, _e in response_numbers_with_spans]
        # Pre-compute the cleaned response text (citation markers
        # stripped) so window arithmetic matches the spans returned
        # above. Frozen set of called tool names enables the prose
        # citation check to validate the cited tool was actually called.
        cleaned_response = _CITATION_RE.sub("", response)
        called_tools_frozen: frozenset[str] = (
            frozenset(t.lower() for t in called_tool_names) if called_tool_names else frozenset()
        )
        tool_values = _flatten_tool_values(tool_results_list)
        # Materialise the source tool texts for quarter-label matching.
        # We coerce the .text attribute to str defensively — production
        # RetrievedItem has a str ``text`` field, but unit-test mocks can
        # leave ``text`` as a default MagicMock. A non-str here would crash
        # the validator and silently disable grounding.
        tool_text_parts: list[str] = []
        for r in tool_results_list:
            if r is None:
                continue
            if isinstance(r, str):
                tool_text_parts.append(r)
            elif isinstance(r, dict):
                # dict rows are handled by _flatten_tool_values; skip.
                continue
            else:
                t = getattr(r, "text", "")
                if isinstance(t, str):
                    tool_text_parts.append(t)
        tool_text_blob = " ".join(tool_text_parts)

        unsupported: list[UnsupportedNumber] = []
        per_kind_passed: Counter[FieldKind] = Counter()
        per_kind_failed: Counter[FieldKind] = Counter()

        # ── Step 3: Quarter labels — exact match required ──────────────
        # We surface unsupported quarter labels as synthetic
        # UnsupportedNumber entries with value=0.0 so the orchestrator's
        # rewrite prompt can list them like any other failure.
        response_quarters = _extract_quarter_labels(response)
        tool_quarters = _extract_quarter_labels(tool_text_blob)
        if FieldKind.QUARTER not in self._skip_kinds:
            for q_label in response_quarters - tool_quarters:
                unsupported.append(
                    UnsupportedNumber(
                        value=0.0,
                        field_kind=FieldKind.QUARTER,
                        tolerance_used=0.0,
                        closest_tool_value=None,
                        snippet=q_label,
                    )
                )
                per_kind_failed[FieldKind.QUARTER] += 1

            # ── PLAN-0093 Phase 5 QA-2 Gap 2 bare-quarter check ─────────
            # A bare "Q3 revenue" with no year is ungroundable. Surface
            # any bare-quarter mention near a financial keyword that is
            # NOT supported by:
            #   (a) a year-bearing quarter for the same digit in the
            #       response (already validated against tool_quarters), OR
            #   (b) the same bare-quarter+financial-keyword pattern in
            #       the tool corpus (tool itself says "Q3 revenue"), OR
            #   (c) any explicit "Q<digit> <year>" in the tool corpus
            #       (tool talks about Q3 by name).
            response_bare = _extract_bare_quarters(response)
            tool_bare = _extract_bare_quarters(tool_text_blob)
            response_quarter_digits = {q.split()[0] for q in response_quarters}
            tool_quarter_digits = {q.split()[0] for q in tool_quarters}
            for bare in response_bare:
                digit = bare.split()[0]  # "Q3"
                if digit in response_quarter_digits:
                    continue
                if bare in tool_bare:
                    continue
                if digit in tool_quarter_digits:
                    continue
                unsupported.append(
                    UnsupportedNumber(
                        value=0.0,
                        field_kind=FieldKind.QUARTER,
                        tolerance_used=0.0,
                        closest_tool_value=None,
                        snippet=bare,
                    )
                )
                per_kind_failed[FieldKind.QUARTER] += 1

        # ── Step 3b: Rationalisation prose detection ───────────────────
        # PLAN-0093 Phase 5c F-LIVE-008-RATIONALISATION: the LLM may
        # surface ungrounded speculation ("may reflect", "potential
        # volatility") with no numeric value attached — the number-based
        # validator above can't catch this. Emit a synthetic
        # UnsupportedNumber per orphan rationalisation so the rewrite
        # pipeline asks the LLM to drop them. A phrase followed by a
        # citation within 100 chars is treated as legitimate (the LLM is
        # speculating on top of tool data, not from thin air).
        if FieldKind.PROSE not in self._skip_kinds:
            orphans = _extract_orphan_rationalisations(response)
            for phrase in orphans:
                unsupported.append(
                    UnsupportedNumber(
                        value=0.0,
                        field_kind=FieldKind.PROSE,
                        tolerance_used=0.0,
                        closest_tool_value=None,
                        snippet=phrase,
                    )
                )
                per_kind_failed[FieldKind.PROSE] += 1

        # ── Step 4: Per-number validation ──────────────────────────────
        # PLAN-0093 Phase 5 QA-2 Gap 3: entity-scope the candidate pool
        # so AMD's tool values can't ground an NVDA-attributed number.
        # When the response mentions a ticker within 100 chars BEFORE the
        # number, restrict candidates to tool values tagged with the same
        # entity. When no entity can be inferred, fall back to the legacy
        # any-kind pool — but the legacy fall-back is exact-match only
        # (tol=0) so we don't silently accept cross-entity collisions.
        total_numbers = len(response_numbers)
        # Point 3 (2026-07-05): the derivation fast-path (below) draws only on
        # MEANINGFUL financial operands — a tool value that is itself a material
        # kind (revenue/EPS/price/…) or a large unclassified magnitude. Incidental
        # tool numbers (a quarter digit "2" from "Q2", a calendar year, a small
        # count) must NEVER seed a derivation: dividing a real revenue by a stray
        # "2" would coincidentally "ground" a fabricated half-sized figure and
        # weaken the guard. Precomputed once so the per-number loop stays cheap.
        _operand_tool_values = [
            tv
            for tv in tool_values
            if tv.field_kind in _MATERIAL_NUMERIC_KINDS
            or (tv.field_kind == FieldKind.UNKNOWN and abs(tv.value) >= _MATERIAL_UNKNOWN_MIN)
        ]
        for value, raw_tok, ctx, span_start, span_end in response_numbers_with_spans:
            kind = classify_number(value, raw_tok, ctx)
            if kind in self._skip_kinds:
                continue
            tol = self._tolerances.get(kind, DEFAULT_TOLERANCES[FieldKind.UNKNOWN])

            # Find entity nearest to this number in the response.
            entity_tag = _nearest_entity_tag(response, raw_tok)

            # Pool selection:
            #  1. Entity-scoped + same-kind  (strictest, preferred)
            #  2. Entity-scoped + any-kind   (fallback if no same-kind hit)
            #  3. Any-entity + same-kind     (last resort when entity_tag="")
            if entity_tag:
                scoped = [tv for tv in tool_values if tv.entity_tag and entity_tag in tv.entity_tag]
                scoped_same = [tv.value for tv in scoped if tv.field_kind is kind]
                scoped_any = [tv.value for tv in scoped]
                candidate_pool = scoped_same or scoped_any
                effective_tol = tol
                # NEW-3 / over-fire fix (2026-07-06,
                # docs/audits/2026-07-06-r1-final-exhaustive-qa.md): the response
                # scoped a number to an entity (e.g. "Apple") but NO tool value
                # carries a matching entity_tag. This is the sec_edgar-filing case
                # — the filer name lives only in the chunk TEXT, not a structured
                # tag, so a correct figure quoted verbatim from the filing chunk
                # was flagged as ungrounded (false positive), which suppressed the
                # answer / dropped its citation. Fall back to UNTAGGED same-kind
                # tool values at EXACT tolerance (tol=0), mirroring the no-entity
                # branch's cross-entity safeguard: a fabricated number matches
                # nothing, a real figure present verbatim in the untagged filing
                # text matches. Only UNTAGGED values (not other tagged entities)
                # are eligible, so this can never launder one company's figure
                # onto another.
                if not candidate_pool:
                    untagged_same = [tv.value for tv in tool_values if not tv.entity_tag and tv.field_kind is kind]
                    if untagged_same:
                        candidate_pool = untagged_same
                        effective_tol = 0.0
            else:
                # No entity context — keep legacy same-kind > any-kind
                # ordering, but tighten tolerance for any-kind fallback
                # to exact match (tol=0) to prevent cross-entity leakage.
                same_kind = [tv.value for tv in tool_values if tv.field_kind is kind]
                if same_kind:
                    candidate_pool = same_kind
                    effective_tol = tol
                else:
                    candidate_pool = [tv.value for tv in tool_values]
                    effective_tol = 0.0

            matched, closest = _matches_any(value, candidate_pool, effective_tol)
            if matched:
                per_kind_passed[kind] += 1
            else:
                # Bug 3 fix (PLAN-0099 W4): before flagging this number
                # as unsupported, check whether a prose / bracket
                # citation sits within ±50 chars and references a tool
                # that was actually called. If so, treat the number as
                # grounded — false positives here cause the dreaded
                # "⚠ Some numbers could not be verified" banner on
                # answers whose cited tool DID return the value (the
                # validator just couldn't match across formats such as
                # ``$24.7B`` vs raw ``24700000000``). Permissive on
                # purpose: see _has_grounding_citation docstring.
                if _has_grounding_citation(
                    cleaned_response,
                    span_start,
                    span_end,
                    called_tools_frozen,
                ):
                    per_kind_passed[kind] += 1
                    continue
                # Point 3 (2026-07-05): grounded-by-DERIVATION fast-path. A
                # material number the model DERIVED from grounded figures — a
                # full-year SUM of cited quarters, a YoY growth %, a P/E from a
                # cited price & EPS — has a real grounded basis even though the
                # derived result appears verbatim in no tool value. Recognise it
                # so the over-eager "unmatched source" caveat no longer fires on
                # legitimate deep answers (consistent with synthesis v1.9/v1.10's
                # hedged/derived permission). Only MATERIAL numbers take this path
                # (incidental years/counts are non-material anyway), and every
                # derivation input is itself grounded, so a truly invented figure
                # with no grounded basis matches nothing and stays flagged.
                _is_material_here = kind in _MATERIAL_NUMERIC_KINDS or (
                    kind == FieldKind.UNKNOWN and abs(value) >= _MATERIAL_UNKNOWN_MIN
                )
                if _is_material_here:
                    if entity_tag:
                        _deriv_pool = [
                            tv.value for tv in _operand_tool_values if tv.entity_tag and entity_tag in tv.entity_tag
                        ]
                    else:
                        _deriv_pool = [tv.value for tv in _operand_tool_values]
                    if _is_derivable_from_grounded(value, _deriv_pool):
                        per_kind_passed[kind] += 1
                        continue
                per_kind_failed[kind] += 1
                # Point 2 Stage 1: capture the number's SENTENCE framing so the
                # material gate can downgrade a reasoned projection / derived
                # figure. Hedge markers are scanned ONLY in the pre-window
                # (sentence start → this number) so a trailing hedge on another
                # clause never excuses a bare factual assertion; derivation verbs
                # are scanned over the whole sentence. Uses the cleaned response +
                # this token's spans so offsets line up.
                _sent_lo, _sent_hi = _sentence_bounds(cleaned_response, span_start, span_end)
                _pre = cleaned_response[_sent_lo:span_start]
                _full = cleaned_response[_sent_lo:_sent_hi]
                _hedged_or_derived = _framing_allows(_pre, _full)
                unsupported.append(
                    UnsupportedNumber(
                        value=value,
                        field_kind=kind,
                        tolerance_used=tol,
                        closest_tool_value=closest,
                        snippet=raw_tok,
                        hedged_or_derived=_hedged_or_derived,
                        context=_full.lower(),
                    )
                )

        # Build per-kind stats dict — only kinds touched in this pass.
        per_kind_stats: dict[FieldKind, tuple[int, int]] = {}
        for kind in set(per_kind_passed) | set(per_kind_failed):
            per_kind_stats[kind] = (per_kind_passed[kind], per_kind_failed[kind])

        # Quarter mismatches count toward total_numbers for stats purposes
        # so the metric reflects the real number of items we judged. Bare
        # quarters near financial keywords are counted alongside year-bearing
        # mismatches (PLAN-0093 Phase 5 QA-2 Gap 2).
        if FieldKind.QUARTER not in self._skip_kinds:
            _quarter_misses = len(response_quarters - tool_quarters)
            _response_quarter_digits = {q.split()[0] for q in response_quarters}
            _tool_quarter_digits = {q.split()[0] for q in tool_quarters}
            _tool_bare = _extract_bare_quarters(tool_text_blob)
            _bare_misses = sum(
                1
                for bare in _extract_bare_quarters(response)
                if bare.split()[0] not in _response_quarter_digits
                and bare not in _tool_bare
                and bare.split()[0] not in _tool_quarter_digits
            )
        else:
            _quarter_misses = 0
            _bare_misses = 0
        # PROSE orphans count toward total_numbers so the metric reflects
        # the real number of items the validator judged (PLAN-0093
        # F-LIVE-008-RATIONALISATION).
        if FieldKind.PROSE not in self._skip_kinds:
            _prose_misses = len(_extract_orphan_rationalisations(response))
        else:
            _prose_misses = 0
        total_numbers_with_quarters = total_numbers + _quarter_misses + _bare_misses + _prose_misses

        return GroundingResult(
            passed=not unsupported,
            total_numbers=total_numbers_with_quarters,
            unsupported=tuple(unsupported),
            per_kind_stats=per_kind_stats,
        )


def _matches_any(
    value: float,
    candidates: list[float],
    tolerance: float,
) -> tuple[bool, float | None]:
    """Return (matched, closest_candidate_or_None) for *value* in *candidates*.

    Match rule:
      - Sign must match (loss vs gain is never a tolerance issue).
      - If tolerance == 0.0 → exact match required.
      - Else → ``abs(value - cand) / abs(cand) <= tolerance``.

    The closest candidate (by absolute diff) is always returned so the
    caller can show "you said X, the data has Y" in the re-prompt.
    """
    if not candidates:
        return False, None
    closest = min(candidates, key=lambda c: abs(c - value))
    if tolerance == 0.0:
        return (math.isclose(value, closest, rel_tol=0.0, abs_tol=1e-9), closest)
    for cand in candidates:
        # Sign check first — silent sign flip is never a rounding issue.
        if (cand >= 0) != (value >= 0):
            continue
        denom = abs(cand) if cand != 0 else 1.0
        if abs(value - cand) / denom <= tolerance:
            return True, closest
    return False, closest


# ── Point 3 (2026-07-05) — grounded-by-DERIVATION recognition ──────────────────
#
# WHY (root cause of the over-eager "unmatched source" caveat): deep answers
# legitimately DERIVE numbers from cited figures — a full-year revenue is the SUM
# of the four cited quarters, a YoY growth % is ``(this - prior) / prior`` of two
# cited revenues, a P/E is ``price / EPS`` of two cited values. None of those
# derived results appears VERBATIM in any tool value, so the direct
# :func:`_matches_any` check fails, the ±50-char citation fast-path fails, and the
# number is flagged as "unsupported" → the validator emits the
# ``⚠ Some numbers could not be verified`` banner (collapsed to the canonical
# "…could not be matched to a retrieved source" disclaimer by the orchestrator).
# The pre-existing framing gate (:func:`_framing_allows`) only rescues these when
# the sentence carries an explicit hedge/derivation VERB — but good answers state
# the derived figure plainly ("Full-year revenue totalled $86B"), so the caveat
# fired on nearly every deep answer. This is in direct tension with synthesis
# v1.9/v1.10 which deliberately PERMIT hedged/derived numbers.
#
# FIX: before flagging a MATERIAL number as unsupported, test whether it is
# arithmetically DERIVABLE from the entity-scoped pool of GROUNDED tool values.
# A match means the number has a real grounded basis — it is derived, not
# fabricated — so it is treated as grounded.
#
# FABRICATION GUARANTEE (preserved): every input to the derivation is itself a
# grounded tool value, so a number with NO grounded basis (a truly invented P/E
# with no cited price/EPS, an invented revenue with no cited components) matches
# no combination and STAYS flagged. The pool is entity-scoped and bounded, and
# the derivation tolerance is tight (rounding-only), so the path cannot silently
# ground a materially-off figure.
#
# Tolerance: a derived value should equal its computed result up to display
# rounding only. 1% is looser than the tight direct-match field tolerances on
# purpose — the answer rounds ("$86B" for 86.0000…, "8.1%" for 0.081081) — but far
# tighter than any material claim gap.
_DERIVATION_TOLERANCE = 0.01
# Cap the combinatorial work (and the coincidence surface): only attempt
# derivation when the entity-scoped pool is bounded. A DEEP answer legitimately
# draws on many cited figures — several quarters x several segments, plus totals
# and margins — so 12 was too small and caused good answers to be flagged. Raised
# to 40, which comfortably covers a multi-quarter/multi-segment deep answer while
# staying bounded (the subset-sum below is a PRUNED DFS with a hard node budget,
# NOT the old brute-force ``itertools.combinations`` — see ``_subset_sum_within``;
# C(40, 8) ≈ 76M would have been prohibitive, the pruned walk is not).
_MAX_DERIVATION_POOL = 40
# Maximum number of terms summed together. A FY total is 4 quarters; a two-year
# trailing sum is 8, and a combined multi-segment total can reach a similar count.
# Raised 4 → 8. Enumeration stays bounded because the subset walk is pruned by
# reachable-range bounds and a node budget, not by term-count alone.
_MAX_SUM_TERMS = 8
# Hard ceiling on subset-sum DFS node expansions. The pruned walk visits far fewer
# nodes than this on real (large, positive) financial pools; the budget is a
# safety valve that guarantees bounded runtime even on a pathological pool. On
# exhaustion the SUM shape returns "not derivable" — the CONSERVATIVE direction
# (the figure stays flagged), so the fabrication guarantee is never weakened by
# the cutoff, only the over-eager-caveat relief is (rarely) forgone.
_DERIVATION_NODE_BUDGET = 60_000
# Upper bound on the "multiplier" operand in the two-step product form. A real
# margin/ratio applied to a figure is ≤ ~100 (a fraction like 0.749 or a percent
# like 74.9). Requiring one operand to be this small forbids multiplying two
# billion-scale figures together, which could otherwise coincidentally land on a
# fabricated large number.
_PRODUCT_MULTIPLIER_MAX = 100.0


def _approx_eq(a: float, b: float, tol: float) -> bool:
    """Relative-tolerance equality; ``b == 0`` falls back to absolute ``tol``."""
    if b == 0:
        return abs(a) <= tol
    return abs(a - b) / abs(b) <= tol


def _subset_sum_within(
    value: float,
    operands: list[float],
    *,
    max_terms: int,
    tol: float,
) -> bool:
    """True when some 2..``max_terms``-element subset of *operands* sums to *value*.

    Replaces the old ``itertools.combinations`` brute force (which was
    ``Σ_{r=2..max_terms} C(N, r)`` — e.g. C(40, 8) ≈ 76M subsets — and became
    unusable once the caps were raised) with a **pruned depth-first walk**:

      * operands are sorted ascending so the include/skip recursion can bound the
        still-reachable sum range at every node using precomputed suffix sums of
        the remaining positive / negative operands;
      * a branch is abandoned as soon as *value* falls outside
        ``[current + reachable_negative, current + reachable_positive]`` widened by
        the match tolerance — for the common all-positive financial pool this
        prunes the walk to a small fraction of the full subset lattice;
      * a hard ``_DERIVATION_NODE_BUDGET`` on node expansions guarantees bounded
        runtime; on exhaustion we return ``False`` (conservative: the figure stays
        flagged, so the fabrication guarantee is never weakened by the cutoff).

    Only subsets of size ≥ 2 count as a derivation — a single value is a direct
    match handled elsewhere, and admitting it here would broaden the coincidence
    surface.
    """
    n = len(operands)
    if n < 2:
        return False
    # DESCENDING sort so the include-first walk tries the LARGEST operands first.
    # A real total (FY = Σ quarters, trailing sum) is the sum of the largest,
    # comparable-magnitude figures, so this reaches it within a handful of node
    # expansions — well inside the budget — instead of churning through tiny
    # filler values first.
    ops = sorted(operands, reverse=True)
    # Suffix bounds: suf_pos[i] / suf_neg[i] = sum of the positive / negative
    # operands in ops[i:]. current + suf_neg[i] .. current + suf_pos[i] is the
    # widest sum still reachable from position i (ignoring the term cap, which
    # only makes the true reachable set SMALLER — a safe over-approximation, so
    # pruning never discards a genuinely reachable target).
    suf_pos = [0.0] * (n + 1)
    suf_neg = [0.0] * (n + 1)
    for i in range(n - 1, -1, -1):
        suf_pos[i] = suf_pos[i + 1] + (ops[i] if ops[i] > 0 else 0.0)
        suf_neg[i] = suf_neg[i + 1] + (ops[i] if ops[i] < 0 else 0.0)
    band = tol * abs(value) + 1e-9
    budget = _DERIVATION_NODE_BUDGET
    # Explicit stack: (index, running_sum, terms_used). Recursion depth would be
    # bounded by n anyway, but the stack keeps the node-budget accounting simple.
    stack: list[tuple[int, float, int]] = [(0, 0.0, 0)]
    while stack:
        i, current, terms = stack.pop()
        budget -= 1
        if budget < 0:
            return False
        if terms >= 2 and _approx_eq(value, current, tol):
            return True
        if i >= n or terms >= max_terms:
            continue
        # Reachability prune: if the target cannot be hit from here even using all
        # remaining positive/negative mass, abandon this branch.
        if value > current + suf_pos[i] + band:
            continue
        if value < current + suf_neg[i] - band:
            continue
        # Branch: skip ops[i], or include it.
        stack.append((i + 1, current, terms))
        stack.append((i + 1, current + ops[i], terms + 1))
    return False


def _is_derivable_from_grounded(
    value: float,
    candidates: list[float],
    *,
    tol: float = _DERIVATION_TOLERANCE,
) -> bool:
    """True when ``value`` is arithmetically derivable from grounded tool values.

    Recognises the derivation shapes deep answers legitimately produce from cited
    figures (consistent with synthesis v1.9/v1.10 which PERMIT hedged/derived
    numbers), using ONLY grounded ``candidates``:

      * SUM of 2..``_MAX_SUM_TERMS`` grounded values — FY revenue = Σ quarters,
        multi-year trailing sums, combined-segment totals;
      * PERCENT-CHANGE / growth of an ordered pair — ``(a - b) / b`` in both the
        fraction form (``0.081``) and the whole-number form (``8.1``); this is the
        YoY-growth case;
      * RATIO of an ordered pair — ``a / b`` (a P/E from grounded price & EPS, a
        margin from grounded profit & revenue), in both the fraction and the
        ``x100`` percent form;
      * PRODUCT of an ordered pair where one operand is a ratio/percent-scale
        multiplier — ``margin x revenue`` (the two-step "apply a cited margin to a
        cited revenue" case). Gated tightly: at least one operand must be small
        (|op| ≤ ``_PRODUCT_MULTIPLIER_MAX``, i.e. a fraction or a percent), so two
        large figures can NEVER be multiplied into a coincidental match.

    Because every candidate is a GROUNDED tool value, a match means the number has
    a genuine grounded basis — it is derived, not fabricated. A number with NO
    grounded basis matches nothing and stays flagged, so the fabrication guarantee
    is fully preserved. Plain single-value ``a`` and pairwise ``a - b`` differences
    are DELIBERATELY excluded: they are broad enough that a fabricated large figure
    could coincidentally equal one, which would weaken the guard.
    """
    if value == 0 or not candidates:
        return False
    # Deduplicate + drop zeros (a zero candidate makes ratios/percent-change
    # undefined and adds nothing to a sum).
    uniq: list[float] = []
    seen: set[float] = set()
    for c in candidates:
        if c is None or c == 0:
            continue
        key = round(float(c), 6)
        if key in seen:
            continue
        seen.add(key)
        uniq.append(float(c))
    if not uniq or len(uniq) > _MAX_DERIVATION_POOL:
        return False

    # 1. SUM of subsets (2..``_MAX_SUM_TERMS`` terms) — FY = Σ quarters, trailing
    #    multi-year sums, combined-segment totals. Uses the pruned, node-budgeted
    #    subset-sum walk (NOT brute-force combinations) so it stays fast at the
    #    raised caps.
    if _subset_sum_within(value, uniq, max_terms=_MAX_SUM_TERMS, tol=tol):
        return True

    # 2. Pairwise ratio / percent-change / gated product (ordered pairs). O(N^2),
    #    trivial at N ≤ _MAX_DERIVATION_POOL.
    for a in uniq:
        for b in uniq:
            if a is b or b == 0:
                continue
            ratio = a / b
            # P/E, EV/EBITDA multiple, margin fraction, or its x100 percent form.
            if _approx_eq(value, ratio, tol) or _approx_eq(value, ratio * 100.0, tol):
                return True
            # YoY / period-over-period growth, fraction and whole-number forms.
            pct = (a - b) / b
            if _approx_eq(value, pct, tol) or _approx_eq(value, pct * 100.0, tol):
                return True
            # Two-step product: apply a cited margin/ratio to a cited figure
            # (margin x revenue → segment/adjusted figure). Gated so at least one
            # operand is a small multiplier (a fraction or percent) — two large
            # figures can never be multiplied into a coincidental large match.
            if abs(a) <= _PRODUCT_MULTIPLIER_MAX or abs(b) <= _PRODUCT_MULTIPLIER_MAX:
                product = a * b
                # margin as a fraction (a in 0..1) → a*b directly; margin as a
                # percent (a in 0..100) → a*b/100.
                if _approx_eq(value, product, tol) or _approx_eq(value, product / 100.0, tol):
                    return True
    return False


# ── C1 #1: deterministic exact-value substitution (numeric pin) ───────────────
#
# FINAL-67 C1: the answer LLM's dominant grounding-floor failure is altering a
# number it has in hand — rounding $111.184B -> $111.200B. The TRANSCRIBE prompt
# rule (synthesis v1.3) reduces but does not eliminate it. This deterministic,
# zero-LLM pass runs BEFORE the grounding validator: when a response number is
# CLOSE (within ``_PIN_DRIFT_TOL``) to a tool value but NOT exact, it is a
# transcription drift, and we replace the response token in-place with the exact
# tool value re-rendered in the SAME format (currency, magnitude suffix, decimal
# places). After the pin, the validator's exact-match check passes legitimately
# because the figure is now the tool's figure.
#
# Conservative by construction:
#   * Only fires when there IS a close tool value — never invents or removes a
#     number, only corrects drift toward a value the tool actually returned.
#   * The drift band is tight (1%): a 30%-off "number" is a different claim, not
#     a transcription slip, and is left for the validator to flag.
#   * Same entity-scoping + same-kind pool ordering as the validator, so AMD's
#     value never pins an NVDA-attributed number.
#   * Exact matches are skipped (no-op), so a correct answer is never touched.
_PIN_DRIFT_TOL = 0.01  # 1% — drift band for "same figure, transcribed loosely"


@dataclass(frozen=True)
class NumericPinResult:
    """Outcome of :func:`pin_numbers_to_tool_values`."""

    text: str
    pin_count: int


def _render_in_token_format(raw_token: str, suffix: str | None, exact_value: float) -> str | None:
    """Re-render *exact_value* in the same shape as *raw_token*.

    *raw_token* is the matched token verbatim (e.g. ``$111.200 B`` captured as
    ``$111.200B`` or ``111.200B``); *suffix* is its magnitude letter (B/M/K/T)
    or None; *exact_value* is the tool's base-unit value. We scale the exact
    value down by the token's magnitude and format it with the SAME number of
    decimal places the token used, preserving a leading ``$`` and the suffix.

    Returns None when the token has no decimal/format we can safely mirror (the
    caller then skips the pin rather than guess).
    """
    # Preserve currency + sign prefix exactly as written.
    prefix = "$" if "$" in raw_token else ""
    # Scale the exact value into the token's magnitude.
    mult = _SUFFIX_MULT.get(suffix, 1.0) if suffix else 1.0
    scaled = exact_value / mult
    # Mirror the token's decimal precision so we don't add/drop digits
    # gratuitously (e.g. "111.200" -> 3 dp; "489.7" -> 1 dp; "35" -> 0 dp).
    digits_part = raw_token.lstrip("+-$").rstrip("BMKTbmkt%").strip()
    decimals = len(digits_part.split(".", 1)[1]) if "." in digits_part else 0
    rendered_num = f"{scaled:.{decimals}f}"
    suffix_str = suffix if suffix else ""
    return f"{prefix}{rendered_num}{suffix_str}"


def pin_numbers_to_tool_values(
    response: str,
    tool_results: Iterable[Any],
    *,
    skip_kinds: Iterable[FieldKind] | None = None,
) -> NumericPinResult:
    """Replace transcription-drifted numbers with the EXACT tool value.

    Deterministic, no LLM. For each number in *response* that is within
    ``_PIN_DRIFT_TOL`` of an entity-scoped same-kind tool value but not exactly
    equal, rewrite it in-place to the tool's exact value (same format). Returns
    the corrected text plus the count of substitutions. A no-op (pin_count == 0)
    when every number is exact or no close tool value exists.
    """
    skip = set(skip_kinds or ())
    tool_values = _flatten_tool_values(list(tool_results))
    if not tool_values:
        return NumericPinResult(text=response, pin_count=0)

    # Work on the original text; skip tokens inside [N\d] citation markers so a
    # marker digit is never treated as a claim. We rebuild the string from
    # non-overlapping replacement spans computed against the ORIGINAL text.
    pin_count = 0
    out_parts: list[str] = []
    last_end = 0
    for m in _NUM_RE.finditer(response):
        digits = m.group("digits") or ""
        if not any(ch.isdigit() for ch in digits):
            continue
        # Ignore a token that is actually a [N\d] citation marker body.
        lead = response[max(0, m.start() - 1) : m.start()]
        if lead == "N" and m.start() >= 1 and response[max(0, m.start() - 2) : m.start() - 1] == "[":
            continue
        if _is_non_claim_number(response, m):
            continue
        raw_tok = m.group("full").strip()
        suffix = m.group("suffix")
        try:
            value = _decode_token(raw_tok, digits, suffix)
        except ValueError:
            continue

        # C1 #1 pin extension — fold a trailing spelled-out magnitude word into
        # this token. When the inline suffix is absent and the text right after
        # the number is " billion"/" million"/etc., scale the value and EXTEND
        # the replacement span to cover the word so the rewrite stays in the same
        # "$X billion" shape. ``word_mult`` stays 1.0 (and ``replace_end`` =
        # m.end()) for the plain-suffix / no-word case, preserving prior behaviour.
        word_mult = 1.0
        word_suffix: str | None = None
        replace_end = m.end()
        if suffix is None:
            _wm = _WORD_MAGNITUDE_RE.match(response[m.end() :])
            if _wm is not None:
                word_mult, word_suffix = _WORD_MULT[_wm.group(1).lower()]
                value *= word_mult
                replace_end = m.end() + _wm.end()

        ctx = _context_around(response, m.start(), m.end())
        kind = classify_number(value, raw_tok, ctx)
        if kind in skip:
            continue

        # Same pool ordering as the validator: entity-scoped same-kind first.
        entity_tag = _nearest_entity_tag(response, raw_tok)
        if entity_tag:
            scoped = [tv for tv in tool_values if tv.entity_tag and entity_tag in tv.entity_tag]
            pool = [tv.value for tv in scoped if tv.field_kind is kind] or [tv.value for tv in scoped]
        else:
            pool = [tv.value for tv in tool_values if tv.field_kind is kind]
        if not pool:
            continue

        closest = min(pool, key=lambda c: abs(c - value))
        # Sign must match — a sign flip is a real error, not a transcription slip.
        if (closest >= 0) != (value >= 0):
            continue
        denom = abs(closest) if closest != 0 else 1.0
        rel_diff = abs(value - closest) / denom
        # Already exact (within float noise) → nothing to pin.
        if rel_diff <= 1e-9:
            continue
        # Outside the drift band → a different claim; leave for the validator.
        if rel_diff > _PIN_DRIFT_TOL:
            continue

        original_span = response[m.start() : replace_end]
        if word_suffix is not None:
            # Spelled-out form: render the digit core in the word's magnitude,
            # then re-attach the ORIGINAL word verbatim (keeps the writer's
            # casing/spacing, e.g. " billion"). We render against a synthetic
            # single-letter-suffix token so the digit core scales correctly, then
            # strip that letter and substitute the word span.
            digit_core = _render_in_token_format(f"{raw_tok}{word_suffix}", word_suffix, closest)
            if digit_core is None:
                continue
            digit_core = digit_core.rstrip(word_suffix)
            word_text = response[m.end() : replace_end]  # e.g. " billion"
            replacement: str | None = f"{digit_core}{word_text}"
        else:
            replacement = _render_in_token_format(raw_tok, suffix, closest)
        if replacement is None or replacement == original_span:
            continue
        out_parts.append(response[last_end : m.start()])
        out_parts.append(replacement)
        last_end = replace_end
        pin_count += 1

    if pin_count == 0:
        return NumericPinResult(text=response, pin_count=0)
    out_parts.append(response[last_end:])
    return NumericPinResult(text="".join(out_parts), pin_count=pin_count)


# ── C1 #2: fabricated-series detector (fail-safe, no mutation) ─────────────────
#
# FINAL-67 C1 (da_apple_revenue_fy2024q4_precision): the tool returned ONE
# period but the answer fabricated a full multi-quarter table (Q1 FY25=124.3,
# Q2=95.4, Q3=94.0 …) absent from the payload. The validator flags the bad
# numbers but the rewrite often re-fabricates, and the fabricated table then
# ships with only a disclaimer banner.
#
# This detector is a DETECTOR ONLY — it never edits the answer. It returns True
# ONLY under a high-confidence fabrication signature so the orchestrator can
# route to the honest "only N period(s) available" fallback instead of shipping
# the table. Per the C1 #2 fail-safe mandate: prefer failing to the honest
# disclaimer over silently mangling a coherent answer, and never fire on an
# answer we are not confident is fabricated.
#
# Fires ONLY when ALL hold:
#   * the answer contains a Markdown table with >= _FAB_MIN_TABLE_ROWS data rows
#     that each carry a number (a genuine multi-row series, not prose),
#   * the tool corpus flattened to FEWER numeric values than the table has
#     number-bearing rows (the answer claims more rows than the tool returned),
#   * AND a strict majority of the table's row-numbers match NO tool value
#     (within REVENUE-grade tolerance) — i.e. the surplus is invented, not a
#     reformatting of real rows.
_FAB_MIN_TABLE_ROWS = 3  # need a real series before we call it fabricated
_FAB_UNMATCHED_MAJORITY = 0.6  # >60% of row-numbers unmatched → invented series
_MARKDOWN_TABLE_ROW_RE = re.compile(r"^\s*\|.*\|\s*$")
# A leading table cell that names a PERIOD: Q1 / Q1 2025 / FY2024 / a bare
# 4-digit year / a month name. Anchors the fabricated-series gate to time-series
# tables only, so metric/entity comparison rows never trip it.
_PERIOD_LABEL_RE = re.compile(
    r"(?:\bQ[1-4]\b|\bFY\s?\d{2,4}\b|\b(?:19|20)\d{2}\b"
    r"|\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\b)",
    re.IGNORECASE,
)


def detect_fabricated_series(response: str, tool_results: Iterable[Any]) -> bool:
    """Return True when *response* presents a multi-row table the tools can't back.

    Detector only — does NOT mutate *response*. See the section comment for the
    exact (conservative) firing conditions. Returns False on any prose answer, a
    single-row answer, or a table whose numbers mostly match tool values.
    """
    tool_values = _flatten_tool_values(list(tool_results))
    if not tool_values:
        # No tool numbers at all is the EMPTY-POOL case, handled elsewhere; do
        # not also fire here (would double-handle and risk false positives).
        return False
    tool_floats = [tv.value for tv in tool_values]

    # Collect number-bearing Markdown table rows whose FIRST cell is a PERIOD
    # label (Q<n>, FY<year>, a bare 4-digit year, or a month name). We require a
    # period series specifically — that is the da_apple fabrication signature
    # (inventing quarters the tool never returned). A metric-comparison table
    # (rows = Revenue / EPS / Gross Profit) is NOT a period series and must never
    # trip this gate, even when a sparse tool fixture under-populates its values.
    row_numbers: list[float] = []
    number_bearing_rows = 0
    for line in response.splitlines():
        if not _MARKDOWN_TABLE_ROW_RE.match(line):
            continue
        if set(line.strip()) <= {"|", "-", ":", " "}:
            continue  # separator row
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if not cells:
            continue
        first_cell = cells[0]
        # The row's leading cell must name a period — else it is not a time
        # series (it is a metric/entity/category row) and we skip it.
        if not _PERIOD_LABEL_RE.search(first_cell):
            continue
        nums_in_row = [
            _decode_token(m.group("full").strip(), m.group("digits") or "", m.group("suffix"))
            for m in _NUM_RE.finditer(line)
            if (m.group("digits") or "") and any(ch.isdigit() for ch in (m.group("digits") or ""))
        ]
        if not nums_in_row:
            continue
        number_bearing_rows += 1
        row_numbers.extend(nums_in_row)

    if number_bearing_rows < _FAB_MIN_TABLE_ROWS:
        return False
    # The answer must claim MORE rows than the tool returned distinct values.
    if number_bearing_rows <= len(tool_floats):
        return False
    if not row_numbers:
        return False

    # How many of the table's numbers match SOME tool value (revenue-grade tol)?
    unmatched = 0
    for n in row_numbers:
        matched, _ = _matches_any(n, tool_floats, DEFAULT_TOLERANCES[FieldKind.REVENUE])
        if not matched:
            unmatched += 1
    return (unmatched / len(row_numbers)) > _FAB_UNMATCHED_MAJORITY


__all__ = [
    "GroundingResult",
    "NumericGroundingValidator",
    "NumericPinResult",
    "ToolValue",
    "UnsupportedNumber",
    "classify_number",
    "detect_fabricated_series",
    "find_phantom_tool_citations",
    "flatten_tool_values_count",
    "fundamentals_family_value_pool",
    "material_number_spans",
    "normalize_citation_brackets",
    "normalize_tool_row_citations",
    "partition_phantom_tool_citations",
    "pin_numbers_to_tool_values",
    "resolve_tool_name",
    "response_has_numeric_claims",
    "strip_tool_row_tags",
]


# Re-exported by name only (kept out of __all__ so they're private API
# but discoverable from tests + the orchestrator):
#   _normalize_numeric        — Decimal-based token normaliser (Bug 3)
#   _has_grounding_citation   — prose-citation window check (Bug 3)
