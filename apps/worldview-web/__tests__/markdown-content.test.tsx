/**
 * __tests__/markdown-content.test.tsx — Unit tests for MarkdownContent
 *
 * WHY THIS EXISTS: MarkdownContent centralises markdown rendering for every
 * surface that displays LLM output. Regressions in its custom element overrides
 * (table borders, code-block styling, link safety) would silently degrade the
 * morning brief, instrument intelligence, and AI chat surfaces all at once.
 * Tests pin the contract.
 *
 * COVERAGE:
 *   - Renders headings, paragraphs, lists
 *   - Tables get border-collapse + zebra styling
 *   - Code blocks get bg-muted/30 + font-mono
 *   - External links get target=_blank + rel=noopener noreferrer
 *   - "compact" vs "comfortable" size variants apply different base-text classes
 */

import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import { MarkdownContent } from "@/components/ui/markdown-content";

describe("MarkdownContent", () => {
  it("renders headings with size-appropriate classes", () => {
    render(<MarkdownContent>{"## Hello"}</MarkdownContent>);
    const h2 = screen.getByRole("heading", { level: 2, name: "Hello" });
    // Comfortable variant uses text-[13px]; the actual class string is the
    // contract, not the rendered font-size at runtime.
    expect(h2.className).toContain("text-[13px]");
    expect(h2.className).toContain("uppercase");
  });

  it("renders paragraphs with muted-foreground colour", () => {
    render(<MarkdownContent>This is a paragraph.</MarkdownContent>);
    const p = screen.getByText("This is a paragraph.");
    expect(p.tagName).toBe("P");
    expect(p.className).toContain("text-muted-foreground");
  });

  it("renders unordered lists with disc markers", () => {
    render(<MarkdownContent>{"- item one\n- item two"}</MarkdownContent>);
    expect(screen.getByText("item one").className).toContain("list-disc");
    expect(screen.getByText("item two").className).toContain("list-disc");
  });

  it("renders tables with border-collapse + bordered cells", () => {
    const md = `| h1 | h2 |\n| --- | --- |\n| a | b |`;
    const { container } = render(<MarkdownContent>{md}</MarkdownContent>);

    const table = container.querySelector("table");
    expect(table).not.toBeNull();
    expect(table?.className).toContain("border-collapse");
    expect(table?.className).toContain("border-border/40");

    // Zebra: tr should carry odd:bg-muted/20
    const tr = container.querySelector("tbody tr");
    expect(tr?.className).toContain("odd:bg-muted/20");
  });

  it("styles inline code with bg-muted/30 + font-mono", () => {
    render(<MarkdownContent>{"This is `inline code` here."}</MarkdownContent>);
    const code = screen.getByText("inline code");
    expect(code.tagName).toBe("CODE");
    expect(code.className).toContain("bg-muted/30");
    expect(code.className).toContain("font-mono");
    expect(code.className).toContain("rounded-[2px]");
  });

  it("renders code blocks inside <pre> with border + bg-muted/30", () => {
    const md = "```\nconst x = 1;\n```";
    const { container } = render(<MarkdownContent>{md}</MarkdownContent>);
    const pre = container.querySelector("pre");
    expect(pre).not.toBeNull();
    expect(pre?.className).toContain("bg-muted/30");
    expect(pre?.className).toContain("rounded-[2px]");
  });

  it("renders external links with target=_blank + rel=noopener noreferrer", () => {
    render(<MarkdownContent>{"[link](https://example.com)"}</MarkdownContent>);
    const a = screen.getByRole("link", { name: "link" });
    expect(a.getAttribute("target")).toBe("_blank");
    expect(a.getAttribute("rel")).toBe("noopener noreferrer");
    expect(a.className).toContain("text-primary");
  });

  it("does not add target=_blank to relative links", () => {
    render(<MarkdownContent>{"[home](/dashboard)"}</MarkdownContent>);
    const a = screen.getByRole("link", { name: "home" });
    expect(a.getAttribute("target")).toBeNull();
  });

  it("compact variant uses 10px base font", () => {
    const { container } = render(
      <MarkdownContent size="compact">paragraph</MarkdownContent>,
    );
    expect(container.firstChild).not.toBeNull();
    expect((container.firstChild as HTMLElement).className).toContain("text-[10px]");
  });

  it("comfortable variant uses 12px base font", () => {
    const { container } = render(
      <MarkdownContent size="comfortable">paragraph</MarkdownContent>,
    );
    expect((container.firstChild as HTMLElement).className).toContain("text-[12px]");
  });

  it("renders blockquotes with left-rule + italic muted text", () => {
    render(<MarkdownContent>{"> quoted thought"}</MarkdownContent>);
    const bq = screen.getByText("quoted thought").closest("blockquote");
    expect(bq).not.toBeNull();
    expect(bq?.className).toContain("italic");
    expect(bq?.className).toContain("text-muted-foreground");
  });
});

// ── Wave 3 — dead citation markers (chat hardening) ───────────────────────────
//
// LIVE EVIDENCE (2026-06-11 screenshot): the backend emitted inline markers
// [5][6][8] over a 4-item citations list (a known S8 bug owned by the
// backend team). The frontend contract: a marker with no matching citation
// must render as a MUTED dead badge with a "Source not available" tooltip —
// never as a live primary chip that implies a verifiable source exists.

describe("MarkdownContent — dead citation markers (Wave 3)", () => {
  it("renders markers within range as live citation sups", () => {
    render(
      <MarkdownContent withCitationSups citationCount={4}>
        {"Apple beat estimates [2]."}
      </MarkdownContent>,
    );
    const sup = screen.getByText("[2]");
    expect(sup.tagName).toBe("SUP");
    // Live chip: primary tint + per-citation tooltip.
    expect(sup.className).toContain("text-primary");
    expect(sup.getAttribute("title")).toBe("Citation 2");
  });

  it("renders markers BEYOND the citation list as muted dead badges with tooltip", () => {
    render(
      <MarkdownContent withCitationSups citationCount={4}>
        {"Sales rose 30% [5] and margins improved [8]."}
      </MarkdownContent>,
    );
    for (const marker of ["[5]", "[8]"]) {
      const sup = screen.getByText(marker);
      expect(sup.tagName).toBe("SUP");
      expect(sup.getAttribute("title")).toBe("Source not available");
      // Muted, struck-through — visually "this reference is broken upstream".
      expect(sup.className).toContain("line-through");
      expect(sup.className).not.toContain("text-primary");
    }
  });

  it("citationCount=0 turns EVERY marker into a dead badge (no citations delivered)", () => {
    render(
      <MarkdownContent withCitationSups citationCount={0}>
        {"Claim [1] and claim [2]."}
      </MarkdownContent>,
    );
    expect(screen.getAllByTestId("dead-citation-marker")).toHaveLength(2);
  });

  it("omitting citationCount preserves the legacy behaviour (all markers live)", () => {
    // Callers that don't know the citation list (AskAiPanel today) keep the
    // pre-Wave-3 rendering — every marker styled as a live chip.
    render(
      <MarkdownContent withCitationSups>
        {"Far out of range [29]."}
      </MarkdownContent>,
    );
    const sup = screen.getByText("[29]");
    expect(sup.getAttribute("title")).toBe("Citation 29");
    expect(sup.className).toContain("text-primary");
  });
});

// ── Inline [N] anchor targets (citation scroll-to) ────────────────────────────
//
// ROOT CAUSE this pins: CitationBar renders each segment as
// `<a href="#${anchorPrefix}-${ref}">`, but the inline `[N]` markers used to
// carry NO id — so every citation click was a no-op (no scroll target existed).
// MarkdownContent now stamps `id="${citationAnchorPrefix}-${N}"` on each marker
// so the bar's href resolves to a real element. The id scheme is shared with
// CitationBar: prefix + the marker number (= the citation's wire `ref`).

describe("MarkdownContent — inline citation anchor ids (scroll target)", () => {
  it("stamps id=`${prefix}-${N}` on live inline markers so CitationBar links resolve", () => {
    const { container } = render(
      <MarkdownContent
        withCitationSups
        citationCount={4}
        citationAnchorPrefix="cite-msg42"
      >
        {"Apple beat estimates [2] and margins improved [3]."}
      </MarkdownContent>,
    );
    // The exact ids CitationBar's `href="#cite-msg42-2"` / `-3` target. Using
    // getElementById mirrors the browser's native hash-scroll resolution.
    const target2 = container.querySelector("#cite-msg42-2");
    const target3 = container.querySelector("#cite-msg42-3");
    expect(target2).not.toBeNull();
    expect(target2?.tagName).toBe("SUP");
    expect(target2?.textContent).toBe("[2]");
    expect(target3).not.toBeNull();
    expect(target3?.textContent).toBe("[3]");
  });

  it("also stamps the id on a dead (out-of-range) marker so any ref still resolves", () => {
    const { container } = render(
      <MarkdownContent
        withCitationSups
        citationCount={2}
        citationAnchorPrefix="cite-msg7"
      >
        {"Out of range [5]."}
      </MarkdownContent>,
    );
    // Even the muted "Source not available" badge is a valid scroll target —
    // a harmless destination that keeps the click resolving under numbering
    // mismatches instead of silently doing nothing.
    const target = container.querySelector("#cite-msg7-5");
    expect(target).not.toBeNull();
    expect(target?.getAttribute("data-testid")).toBe("dead-citation-marker");
  });

  it("emits NO id when citationAnchorPrefix is absent (streaming / non-chat callers)", () => {
    const { container } = render(
      <MarkdownContent withCitationSups citationCount={4}>
        {"No prefix here [1]."}
      </MarkdownContent>,
    );
    const sup = screen.getByText("[1]");
    // Without a prefix there is no anchor scheme to join — the marker must not
    // invent an id (would churn mid-stream and could duplicate across bubbles).
    expect(sup.getAttribute("id")).toBeNull();
    expect(container.querySelector("sup[id]")).toBeNull();
  });
});
