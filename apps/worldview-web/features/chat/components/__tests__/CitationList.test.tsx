/**
 * features/chat/components/__tests__/CitationList.test.tsx
 *
 * Round 1 Foundation — citation badge behaviour:
 *   1. tooltip (title attr) leads with the SOURCE TITLE,
 *   2. badges with a URL render as external links (new tab, safe rel),
 *   3. knowledge-graph citations WITHOUT a URL render as plain badges —
 *      never a dead <a href="#"> that scrolls the page to the top. This is
 *      the contract useChatStream's citations handler documents.
 *
 * NOTE on types: citation fixtures are written as plain object literals (no
 * type import) — the architecture gate `no-legacy-citation.test.ts` forbids
 * the bare legacy type name in NEW files under features/chat/**, and the
 * structural shape is all the component needs.
 */

import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { CitationList } from "../CitationList";

const LINKED_CITE = {
  article_id: "a-1",
  title: "NVDA Q4 Earnings Beat Expectations",
  url: "https://news.example.com/nvda-q4",
  source: "Reuters",
  relevance_score: 0.91,
};

const KG_CITE = {
  article_id: "kg-1",
  title: "Apple — supplier relations",
  // Knowledge-graph citations reference in-platform graph data: no URL.
  url: "",
  source: "knowledge_graph",
  relevance_score: 0.66,
};

describe("CitationList", () => {
  it("renders nothing for an empty citation array", () => {
    const { container } = render(<CitationList citations={[]} />);
    expect(container.firstChild).toBeNull();
  });

  it("renders a clickable badge that opens the source URL in a new tab", () => {
    render(<CitationList citations={[LINKED_CITE]} />);

    const link = screen.getByRole("link");
    expect(link.getAttribute("href")).toBe("https://news.example.com/nvda-q4");
    expect(link.getAttribute("target")).toBe("_blank");
    // noopener prevents the target page from accessing window.opener.
    expect(link.getAttribute("rel")).toContain("noopener");
  });

  it("puts the source title first in the hover tooltip", () => {
    render(<CitationList citations={[LINKED_CITE]} />);

    const link = screen.getByRole("link");
    const tooltip = link.getAttribute("title") ?? "";
    // Tooltip leads with the article title, then source + relevance context.
    expect(tooltip.startsWith("NVDA Q4 Earnings Beat Expectations")).toBe(true);
    expect(tooltip).toContain("Reuters");
    expect(tooltip).toContain("91%");
  });

  it("renders URL-less (knowledge-graph) citations as plain badges, not links", () => {
    render(<CitationList citations={[KG_CITE]} />);

    // No anchor at all — the old behaviour was <a href="#"> which navigated
    // to the page top on click (a dead link masquerading as a source).
    expect(screen.queryByRole("link")).toBeNull();
    // The badge content still renders (title + source visible).
    expect(screen.getByText("Apple — supplier relations")).toBeDefined();
    expect(screen.getByText("knowledge_graph")).toBeDefined();
  });

  it("blocks javascript: URLs (renders a plain badge instead of a link)", () => {
    render(
      <CitationList
        citations={[{ ...LINKED_CITE, url: "javascript:alert(1)" }]}
      />,
    );
    // safeExternalUrl maps the unsafe scheme to "#", which we treat as
    // "no usable URL" → plain badge. The XSS vector never becomes an href.
    expect(screen.queryByRole("link")).toBeNull();
  });

  it("renders one badge per citation with its [N] index", () => {
    render(<CitationList citations={[LINKED_CITE, KG_CITE]} />);
    expect(screen.getByText("[1]")).toBeDefined();
    expect(screen.getByText("[2]")).toBeDefined();
  });

  // ── Authoritative wire `ref` labelling ─────────────────────────────────────
  //
  // ROOT CAUSE this pins: the pill used to be labelled by array position
  // (`i + 1`). The backend emits a stable `ref` (the number the LLM wrote
  // inline as `[N]`), so a positional label could show a citation under the
  // WRONG number. These tests lock the pill to `ref`, with a `i + 1` fallback
  // only when `ref` is absent.

  it("labels a pill by its authoritative wire `ref`, not the array index", () => {
    // Single citation whose ref (7) differs from its index-based label (1):
    // the label MUST be [7], proving we render the wire value.
    render(<CitationList citations={[{ ...LINKED_CITE, ref: 7 }]} />);
    expect(screen.getByText("[7]")).toBeDefined();
    expect(screen.queryByText("[1]")).toBeNull();
  });

  it("preserves backend ref numbering even when it skips values (visible gap, not relabel)", () => {
    // Backend delivered refs [2, 5] — a gap the operator should SEE, rather
    // than a silent renumber to [1, 2] that would hide the backend bug.
    render(
      <CitationList
        citations={[
          { ...LINKED_CITE, ref: 2 },
          { ...KG_CITE, ref: 5 },
        ]}
      />,
    );
    expect(screen.getByText("[2]")).toBeDefined();
    expect(screen.getByText("[5]")).toBeDefined();
  });

  it("falls back to the positional [i+1] label when `ref` is absent", () => {
    // No `ref` on either citation → legacy positional numbering [1], [2].
    render(<CitationList citations={[LINKED_CITE, KG_CITE]} />);
    expect(screen.getByText("[1]")).toBeDefined();
    expect(screen.getByText("[2]")).toBeDefined();
  });

  it("renders the publish date (UTC) when published_at is present", () => {
    render(
      <CitationList
        citations={[{ ...LINKED_CITE, published_at: "2026-06-30T08:00:00Z" }]}
      />,
    );
    // Compact "Mon D, YYYY" label, fixed to UTC so the day never drifts by TZ.
    expect(screen.getByText("Jun 30, 2026")).toBeDefined();
    // The date is also appended to the hover tooltip.
    const link = screen.getByRole("link");
    expect(link.getAttribute("title")).toContain("Jun 30, 2026");
  });

  it("omits the date for citations without a published_at", () => {
    render(<CitationList citations={[LINKED_CITE]} />);
    // No date label leaks in when the source has no publish timestamp.
    expect(screen.queryByText(/\d{4}$/)).toBeNull();
  });

  it("renders the source name alongside every citation", () => {
    render(<CitationList citations={[LINKED_CITE]} />);
    // source_name (mapped to `source`) is always shown so the analyst sees
    // WHERE the claim came from even before clicking through.
    expect(screen.getByText("Reuters")).toBeDefined();
  });

  // ── Null relevance (reranker degradation) → suppress, don't fake ───────────
  //
  // ROOT CAUSE this pins: the reranker now returns null on degradation to mean
  // "relevance UNKNOWN" (explicitly NOT "irrelevant"). The old wire mapping
  // coerced null→0, so every citation rendered "0% relevance" during a blip.
  // Product decision: SUPPRESS the percentage badge entirely when relevance is
  // null — show no number rather than a fabricated 0%.

  it("suppresses the % badge entirely when relevance_score is null", () => {
    render(
      <CitationList
        citations={[{ ...LINKED_CITE, relevance_score: null }]}
      />,
    );
    // No percentage anywhere in the chip — NOT "0%", NOT "NaN%".
    expect(screen.queryByText(/%$/)).toBeNull();
    expect(screen.queryByText("0%")).toBeNull();
    // The chip itself still renders (title + source intact) — only the number
    // is suppressed, the citation is not dropped.
    expect(screen.getByText("NVDA Q4 Earnings Beat Expectations")).toBeDefined();
  });

  it("omits the relevance clause from the tooltip when the score is null", () => {
    render(
      <CitationList
        citations={[{ ...LINKED_CITE, relevance_score: null }]}
      />,
    );
    const tooltip = screen.getByRole("link").getAttribute("title") ?? "";
    // Tooltip still names the source, but asserts NO fabricated relevance.
    expect(tooltip).toContain("Reuters");
    expect(tooltip).not.toContain("relevance");
    expect(tooltip).not.toContain("%");
  });

  it("still renders the % badge for a present numeric score (including 0)", () => {
    // A genuine numeric score renders as before — only NULL is suppressed. A
    // real 0 is a valid score and MUST still show "0%".
    render(
      <CitationList citations={[{ ...LINKED_CITE, relevance_score: 0 }]} />,
    );
    expect(screen.getByText("0%")).toBeDefined();
  });

  it("ignores a malformed published_at instead of printing 'Invalid Date'", () => {
    render(
      <CitationList
        citations={[{ ...LINKED_CITE, published_at: "not-a-date" }]}
      />,
    );
    expect(screen.queryByText(/Invalid Date/)).toBeNull();
    // The chip itself still renders fine.
    expect(screen.getByRole("link")).toBeDefined();
  });
});
