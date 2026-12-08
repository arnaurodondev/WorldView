/**
 * components/chat/__tests__/CitationBar.test.tsx
 *
 * Pins the citation-anchor contract fixed in fix/chat-frontend-citations:
 *   1. each segment's anchor target + label uses the AUTHORITATIVE wire `ref`
 *      (so a bar segment links to the inline `[ref]` marker the LLM wrote),
 *   2. a citation MISSING `ref` falls back to the positional `i + 1` — the
 *      SAME fallback CitationList/markdown use, keeping the three in lockstep,
 *   3. the score→band threshold mapping (unchanged) still holds.
 *
 * NOTE on types: fixtures are plain object literals (no `Citation` import) —
 * the `no-legacy-citation` architecture gate forbids the bare legacy type name
 * in NEW files under components/chat/**, and the structural shape is all the
 * component needs.
 */

import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { CitationBar, scoreBand } from "../CitationBar";

const CITE_A = {
  article_id: "a-1",
  title: "NVDA Q4 Earnings Beat",
  url: "https://news.example.com/nvda",
  source: "Reuters",
  relevance_score: 0.91,
};

const CITE_B = {
  article_id: "a-2",
  title: "Apple supplier note",
  url: "",
  source: "knowledge_graph",
  relevance_score: 0.5,
};

describe("CitationBar — authoritative `ref` anchoring", () => {
  it("renders nothing for an empty citation array", () => {
    const { container } = render(
      <CitationBar citations={[]} anchorPrefix="cite-msg1" />,
    );
    expect(container.firstChild).toBeNull();
  });

  it("builds each segment's href + label from the wire `ref`, not the index", () => {
    // Refs [3, 8] deliberately differ from positional labels [1, 2]: the
    // hrefs MUST target #cite-msg1-3 / #cite-msg1-8 so a click scrolls to the
    // inline [3]/[8] markers the LLM wrote.
    render(
      <CitationBar
        citations={[
          { ...CITE_A, ref: 3 },
          { ...CITE_B, ref: 8 },
        ]}
        anchorPrefix="cite-msg1"
      />,
    );

    const links = screen.getAllByRole("link");
    expect(links[0].getAttribute("href")).toBe("#cite-msg1-3");
    expect(links[1].getAttribute("href")).toBe("#cite-msg1-8");
    // The human-readable marker in the tooltip + data attr follows the ref too.
    expect(links[0].getAttribute("title")).toContain("[3]");
    expect(links[0].getAttribute("data-citation-index")).toBe("3");
    expect(links[1].getAttribute("data-citation-index")).toBe("8");
  });

  it("falls back to the positional #prefix-{i+1} href when `ref` is absent", () => {
    render(
      <CitationBar citations={[CITE_A, CITE_B]} anchorPrefix="cite-msg2" />,
    );
    const links = screen.getAllByRole("link");
    expect(links[0].getAttribute("href")).toBe("#cite-msg2-1");
    expect(links[1].getAttribute("href")).toBe("#cite-msg2-2");
  });

  it("keeps the score→band thresholds (unchanged behaviour)", () => {
    expect(scoreBand(0.9)).toBe("high");
    expect(scoreBand(0.5)).toBe("medium");
    expect(scoreBand(0.1)).toBe("low");
  });
});

// ── Null relevance (reranker degradation) → suppress the percentage ──────────
//
// ROOT CAUSE this pins: null relevance means "unknown", not "irrelevant". The
// bar must NOT paint a red "low" segment (the 0-coercion outcome) or claim a
// fake "0%" — it renders a neutral "unknown" band and drops the number from
// the tooltip / SR text.

describe("CitationBar — null relevance suppression", () => {
  it("marks a null-relevance segment as the neutral 'unknown' band (no fake 0%)", () => {
    render(
      <CitationBar
        citations={[{ ...CITE_A, relevance_score: null, ref: 1 }]}
        anchorPrefix="cite-msgN"
      />,
    );
    const link = screen.getByRole("link");
    // Band attribute is "unknown" and the raw score attr is "unknown", never
    // "0.00" — the test reads these instead of the colour class.
    expect(link.getAttribute("data-citation-band")).toBe("unknown");
    expect(link.getAttribute("data-citation-score")).toBe("unknown");
  });

  it("omits the percentage from the tooltip when relevance is null", () => {
    render(
      <CitationBar
        citations={[{ ...CITE_A, relevance_score: null, ref: 1 }]}
        anchorPrefix="cite-msgN"
      />,
    );
    const title = screen.getByRole("link").getAttribute("title") ?? "";
    // Honest "relevance unknown" wording, never a fabricated "0%".
    expect(title).toContain("relevance unknown");
    expect(title).not.toContain("%");
    // The segment is still a valid anchor target (citation not dropped).
    expect(screen.getByRole("link").getAttribute("href")).toBe("#cite-msgN-1");
  });

  it("still renders the % in the tooltip for a present numeric score", () => {
    render(
      <CitationBar
        citations={[{ ...CITE_A, relevance_score: 0.91, ref: 1 }]}
        anchorPrefix="cite-msgP"
      />,
    );
    const title = screen.getByRole("link").getAttribute("title") ?? "";
    expect(title).toContain("91%");
    expect(title).not.toContain("relevance unknown");
  });
});
