/**
 * The privacy and terms pages carry the real L1 content (card L1).
 *
 * Acceptance: the policy pages name **both LLM providers** (Groq + OpenAI) and
 * the other subprocessors, state the no-orders / not-advice framing, and the
 * footer that links them renders Privacy + Terms on every page that uses it.
 */

import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import PrivacyPage from "@/app/(marketing)/privacy/page";
import TermsPage from "@/app/(marketing)/terms/page";
import { SurfaceFooter } from "@/components/ui/adp";

describe("privacy policy", () => {
  it("names every subprocessor the code actually calls", () => {
    render(<PrivacyPage />);
    // The full roster: both LLM providers (Groq + OpenAI), the LangSmith tracer
    // the Lab graph traces to, and the infra vendors. A vendor the code reaches
    // but this list omits is an undisclosed subprocessor.
    for (const name of [
      "Groq",
      "OpenAI",
      "LangSmith",
      "Sentry",
      "Clerk",
      "Neon",
      "Hugging Face",
      "Vercel",
    ]) {
      expect(screen.getAllByText(new RegExp(name)).length).toBeGreaterThan(0);
    }
  });

  it("discloses that LangSmith tracing is conditional on an API key", () => {
    render(<PrivacyPage />);
    expect(screen.getByText(/only when a LangSmith API key is configured/i)).toBeTruthy();
  });

  it("discloses Sentry error tracking that never receives holdings or tokens", () => {
    const { container } = render(<PrivacyPage />);
    expect(container.textContent).toMatch(/Sentry/);
    expect(container.textContent).toMatch(/error tracking/i);
    expect(container.textContent).toMatch(
      /never receives your holdings, net worth, broker tokens, cookies, query\s+strings or request bodies/i,
    );
  });

  it("states retention: snapshots kept, raw payloads pruned at 90 days", () => {
    render(<PrivacyPage />);
    expect(screen.getByText(/pruned after 90 days/i)).toBeTruthy();
  });

  it("describes deleting data: revoke upstream first, then cascade", () => {
    render(<PrivacyPage />);
    expect(screen.getByText(/revokes your broker token upstream/i)).toBeTruthy();
  });
});

describe("terms", () => {
  it("states no orders are ever placed and it is not advice", () => {
    render(<TermsPage />);
    expect(screen.getAllByText(/No real orders are ever placed/i).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/not investment advice/i).length).toBeGreaterThan(0);
  });

  it("names Sentry as the error-tracking subprocessor", () => {
    const { container } = render(<TermsPage />);
    expect(container.textContent).toMatch(/Sentry/);
    expect(container.textContent).toMatch(/error-tracking/i);
  });
});

describe("footer", () => {
  it("links Privacy and Terms", () => {
    const { container } = render(<SurfaceFooter demo={false} />);
    const footer = within(container);
    expect(footer.getByText("Privacy").getAttribute("href")).toBe("/privacy");
    expect(footer.getByText("Terms").getAttribute("href")).toBe("/terms");
  });
});
