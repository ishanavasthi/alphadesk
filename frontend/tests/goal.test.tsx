/**
 * Goal (issue #58) — the card's framing, its controls and its unknown states.
 *
 * The arithmetic is the backend's and is pinned there. What this file pins is
 * what only the card can get wrong:
 *
 * 1. **The framing is visible** with the numbers, and the corpus carries its
 *    date rather than implying it is today's.
 * 2. **No corpus, no plan** — the card says what is unknown instead of
 *    rendering a run-rate computed from an invented zero.
 * 3. **No contribution, no share** — the "you're at Y%" line waits for one.
 * 4. **The controls are the assumptions** — each field re-asks the API with
 *    exactly that value; nothing is recomputed client-side.
 *
 * The API is mocked; nothing here talks to a backend.
 */

import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/api", () => ({ getGoal: vi.fn() }));

import { Goal } from "@/components/portfolio/Goal";
import { getGoal, type GoalResponse } from "@/lib/api";

function payload(overrides: Partial<GoalResponse> = {}): GoalResponse {
  return {
    currency: "INR",
    basis: "arithmetic",
    label:
      "Goal arithmetic on the assumptions you chose — not a forecast of returns, and not investment advice.",
    goal: { target_amount: "20000000", target_year: 2050, years: 24, months: 288 },
    assumptions: {
      cagr_pct: "0",
      monthly_contribution: "10000.00",
      compounding: "monthly",
      contribution_timing: "end_of_month",
    },
    corpus: {
      value: "1234567.00",
      as_of: "2026-12-10",
      source: "latest_complete_snapshot",
      history_days: 30,
      first_captured_on: "2026-11-10",
      has_gaps: false,
      age_days: 6,
      partial: false,
      buckets_failed: [],
      skipped_partial_on: null,
    },
    required_monthly: "65147.22",
    progress_pct: "6.2",
    run_rate_pct: "15.3",
    projected_value: "4123456.00",
    status: "short",
    note: "The latest snapshot is 6 days old; the corpus may have moved since.",
    ...overrides,
  };
}

const mocked = vi.mocked(getGoal);

beforeEach(() => {
  mocked.mockReset();
  mocked.mockResolvedValue(payload());
});

describe("Goal", () => {
  it("asks for nothing until a target is set, and says what it needs", () => {
    render(<Goal />);
    expect(
      screen.getByText(/Set a target amount and the year you need it by/i),
    ).toBeTruthy();
    expect(mocked).not.toHaveBeenCalled();
    // The framing is on the card from the first paint.
    expect(screen.getByText(/not a forecast/i)).toBeTruthy();
  });

  it("states the run-rate, the share of it, and the corpus's date", async () => {
    render(<Goal />);
    fireEvent.change(screen.getByLabelText("Target amount"), {
      target: { value: "20000000" },
    });
    fireEvent.change(screen.getByLabelText("By year"), {
      target: { value: "2050" },
    });
    fireEvent.change(screen.getByLabelText("Monthly contribution (optional)"), {
      target: { value: "10000" },
    });

    expect(await screen.findByText("₹65,147/month")).toBeTruthy();
    expect(screen.getByText(/to reach ₹2,00,00,000 by 2050/)).toBeTruthy();
    expect(screen.getByText("corpus as of 2026-12-10")).toBeTruthy();
    expect(screen.getByText(/6\.2%/)).toBeTruthy();
    expect(screen.getByText(/15\.3%/)).toBeTruthy();
    expect(
      screen.getByText(/not an AI prediction|not a forecast of returns/i),
    ).toBeTruthy();

    await waitFor(() =>
      expect(mocked).toHaveBeenLastCalledWith(
        {
          target_amount: "20000000",
          target_year: 2050,
          monthly_contribution: "10000",
        },
        expect.any(AbortSignal),
      ),
    );
  });

  it("sends no contribution field when none was typed", async () => {
    render(<Goal />);
    fireEvent.change(screen.getByLabelText("Target amount"), {
      target: { value: "500000" },
    });
    await waitFor(() => expect(mocked).toHaveBeenCalled());
    const [input] = mocked.mock.calls[mocked.mock.calls.length - 1];
    expect(input).toMatchObject({ target_amount: "500000" });
    expect(input).not.toHaveProperty("monthly_contribution");
  });

  it("with no corpus it says what is unknown instead of planning from zero", async () => {
    mocked.mockResolvedValue(
      payload({
        corpus: {
          value: null,
          as_of: null,
          source: "latest_complete_snapshot",
          history_days: 0,
          first_captured_on: null,
          has_gaps: false,
          age_days: null,
          partial: false,
          buckets_failed: [],
          skipped_partial_on: null,
        },
        required_monthly: null,
        progress_pct: null,
        run_rate_pct: null,
        projected_value: null,
        status: "unknown",
        note:
          "No daily snapshot has been captured yet, so there is no corpus to measure the goal against. The first snapshot starts it.",
      }),
    );
    render(<Goal />);
    fireEvent.change(screen.getByLabelText("Target amount"), {
      target: { value: "20000000" },
    });

    expect(await screen.findByText(/No daily snapshot has been captured yet/i)).toBeTruthy();
    expect(screen.getByText("Corpus unknown")).toBeTruthy();
    expect(screen.queryByText(/\/month$/)).toBeNull();
    expect(screen.queryByText(/corpus as of/)).toBeNull();
  });

  it("waits for a contribution before claiming a share of the run-rate", async () => {
    mocked.mockResolvedValue(
      payload({ assumptions: { ...payload().assumptions, monthly_contribution: null }, run_rate_pct: null }),
    );
    render(<Goal />);
    fireEvent.change(screen.getByLabelText("Target amount"), {
      target: { value: "20000000" },
    });

    expect(
      await screen.findByText(/Add a monthly contribution above/i),
    ).toBeTruthy();
    // The run-rate itself is still stated.
    expect(screen.getByText("₹65,147/month")).toBeTruthy();
  });

  it("flags a partial latest snapshot", async () => {
    mocked.mockResolvedValue(
      payload({
        corpus: {
          ...payload().corpus,
          partial: true,
          buckets_failed: [{ asset_type: "MF", reason: "throttled" }],
          skipped_partial_on: "2026-12-11",
        },
      }),
    );
    render(<Goal />);
    fireEvent.change(screen.getByLabelText("Target amount"), {
      target: { value: "20000000" },
    });

    expect(await screen.findByText("Latest snapshot partial · skipped")).toBeTruthy();
  });

  it("says out loud that no growth is assumed, and over how many months", async () => {
    render(<Goal />);
    fireEvent.change(screen.getByLabelText("Target amount"), {
      target: { value: "20000000" },
    });

    expect(
      await screen.findByText(/Assumes 0% growth: .* over the 288 months left/),
    ).toBeTruthy();
  });

  it("names a stated growth assumption instead of the zero default", async () => {
    mocked.mockResolvedValue(
      payload({ assumptions: { ...payload().assumptions, cagr_pct: "8" } }),
    );
    render(<Goal />);
    fireEvent.change(screen.getByLabelText("Target amount"), {
      target: { value: "20000000" },
    });

    expect(await screen.findByText(/Assumes 8% growth a year/)).toBeTruthy();
    expect(screen.queryByText(/Assumes 0% growth/)).toBeNull();
  });

  it("renders the API's failure instead of a made-up plan", async () => {
    mocked.mockRejectedValue(new Error("Cannot reach AlphaDesk API."));
    render(<Goal />);
    fireEvent.change(screen.getByLabelText("Target amount"), {
      target: { value: "20000000" },
    });

    expect(await screen.findByText("Cannot reach AlphaDesk API.")).toBeTruthy();
    expect(screen.queryByText(/\/month$/)).toBeNull();
  });
});
