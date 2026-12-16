/**
 * Projection (issue #57) — the card's framing and its controls.
 *
 * The arithmetic itself is the backend's and is pinned there. What this file
 * pins is the part only the card can get wrong:
 *
 * 1. **The framing is visible.** "Arithmetic on your assumptions, not a
 *    forecast" is on screen with the numbers, not buried in a comment.
 * 2. **The controls are the assumptions.** Each choice re-asks the API with
 *    exactly that value; nothing is recomputed client-side.
 * 3. **No corpus, no invented line.** Without a reported value the card says
 *    so and makes no request.
 *
 * The API is mocked; nothing here talks to a backend.
 */

import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/api", () => ({ getProjection: vi.fn() }));

import { Projection } from "@/components/portfolio/Projection";
import { getProjection, type ProjectionResponse } from "@/lib/api";

const PAYLOAD: ProjectionResponse = {
  currency: "INR",
  basis: "arithmetic",
  label:
    "Scenario arithmetic on the assumptions you chose — not an AI prediction of returns, and not investment advice.",
  assumptions: {
    corpus: "1000000.00",
    cagr_pct: "12",
    monthly_contribution: "10000.00",
    years: 10,
    compounding: "monthly",
    contribution_timing: "end_of_month",
  },
  series: [
    { year: 0, value: "1000000.00", contributed: "0", growth: "0" },
    { year: 5, value: "2000000.00", contributed: "600000.00", growth: "400000.00" },
    { year: 10, value: "3400000.00", contributed: "1200000.00", growth: "1200000.00" },
  ],
  note: "A what-if, not a prediction.",
};

const mocked = vi.mocked(getProjection);

beforeEach(() => {
  mocked.mockReset();
  mocked.mockResolvedValue(PAYLOAD);
});

describe("Projection", () => {
  it("shows the arithmetic framing and the horizon's figure", async () => {
    render(<Projection corpus={1000000} />);

    // Before the request resolves, the card already says what it is.
    expect(screen.getByText(/not a forecast/i)).toBeTruthy();

    await waitFor(() =>
      expect(screen.getByText("in 10 years at 12% a year")).toBeTruthy(),
    );
    expect(screen.getByText("₹34,00,000")).toBeTruthy();
    expect(
      screen.getByText(/not an AI prediction of returns, and not investment advice/i),
    ).toBeTruthy();
    // It never pretends the flat contribution is the reader's real SIP.
    expect(screen.getByText(/not your actual SIP flows/i)).toBeTruthy();

    expect(mocked).toHaveBeenCalledWith(
      { corpus: "1000000", cagr_pct: "12", monthly_contribution: "10000", years: 10 },
      expect.any(AbortSignal),
    );
  });

  it("re-asks the API with exactly the chosen assumption", async () => {
    render(<Projection corpus={1000000} />);
    await waitFor(() => expect(mocked).toHaveBeenCalledTimes(1));

    fireEvent.click(screen.getByRole("button", { name: "15%" }));
    await waitFor(() =>
      expect(mocked).toHaveBeenLastCalledWith(
        expect.objectContaining({ cagr_pct: "15" }),
        expect.any(AbortSignal),
      ),
    );

    fireEvent.change(screen.getByLabelText("Monthly contribution"), {
      target: { value: "25000" },
    });
    await waitFor(() =>
      expect(mocked).toHaveBeenLastCalledWith(
        expect.objectContaining({ monthly_contribution: "25000" }),
        expect.any(AbortSignal),
      ),
    );

    fireEvent.click(screen.getByRole("button", { name: "20y" }));
    await waitFor(() =>
      expect(mocked).toHaveBeenLastCalledWith(
        expect.objectContaining({ years: 20 }),
        expect.any(AbortSignal),
      ),
    );
  });

  it("projects nothing when the summary has no corpus", () => {
    render(<Projection corpus={null} />);
    expect(screen.getByText(/nothing to project from/i)).toBeTruthy();
    expect(mocked).not.toHaveBeenCalled();
  });

  it("renders the API's failure instead of a made-up line", async () => {
    mocked.mockRejectedValue(new Error("Cannot reach AlphaDesk API."));
    render(<Projection corpus={1000000} />);
    expect(await screen.findByText("Cannot reach AlphaDesk API.")).toBeTruthy();
  });
});
