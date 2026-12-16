/**
 * Manual investments (issue #55).
 *
 * The card's claim: **these numbers are the reader's own, dated, and the server's
 * row is the only copy.** So the tests pin the places that claim could quietly
 * stop being true:
 *
 * 1. **Provenance goes missing.** The caption is the only thing separating a
 *    broker's figure from one the reader typed. It must be on screen in every
 *    state, including the empty one.
 * 2. **A stated value is re-priced on screen.** Nothing here accrues: the value
 *    shown is the one in the row, and a return is shown only when a cost basis
 *    exists.
 * 3. **A bad write reaches the API.** The client-side rules mirror the server's.
 * 4. **A write lands and the list is not re-read.** Every write must be followed
 *    by the provider's refresh; no row is patched in place.
 * 5. **A rupee figure survives the privacy toggle.** Amounts mask; the name,
 *    type and date stay.
 *
 * The API is mocked; the card renders in its unconnected form because the
 * provider walks the whole source just to exist.
 */

import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { createInvestment, updateInvestment, deleteInvestment } = vi.hoisted(() => ({
  createInvestment: vi.fn(),
  updateInvestment: vi.fn(),
  deleteInvestment: vi.fn(),
}));

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return { ...actual, createInvestment, updateInvestment, deleteInvestment };
});

import {
  ManualInvestmentsCard,
  validateInvestment,
} from "@/components/portfolio/ManualInvestments";
import { StatCards } from "@/components/portfolio/StatCards";
import { resetPrivacy, toggleAmountsHidden } from "@/components/portfolio/privacy";
import type { ManualInvestment } from "@/lib/api";

const investment = (over: Partial<ManualInvestment> = {}): ManualInvestment => ({
  id: "inv-1",
  kind: "gold",
  asset_type: "UNKNOWN",
  asset_type_raw: "GOLD",
  label: "Family gold",
  invested_amount: "250000.00",
  current_value: "400000.00",
  pnl: "150000.00",
  pnl_pct: "60.00",
  valued_on: "2024-08-01",
  created_at: "2026-08-21T10:00:00+00:00",
  updated_at: "2026-08-21T10:00:00+00:00",
  ...over,
});

const NO_COST = investment({
  id: "inv-2",
  kind: "epf",
  asset_type: "EPF",
  asset_type_raw: null,
  label: "Old employer EPF",
  invested_amount: null,
  current_value: "850000.00",
  pnl: null,
  pnl_pct: null,
  valued_on: "2024-06-01",
});

const DRAFT = {
  kind: "unlisted_equity" as const,
  label: "Chitale Dairy shares",
  invested_amount: "100000",
  current_value: "350000",
  valued_on: "2024-05-01",
};

/** Fill the add form with a valid holding. */
function fillForm(over: Partial<typeof DRAFT> = {}) {
  const values = { ...DRAFT, ...over };
  fireEvent.change(screen.getByLabelText("Type"), { target: { value: values.kind } });
  fireEvent.change(screen.getByLabelText("Name"), { target: { value: values.label } });
  fireEvent.change(screen.getByLabelText("Current value (₹)"), {
    target: { value: values.current_value },
  });
  fireEvent.change(screen.getByLabelText("Valued on"), {
    target: { value: values.valued_on },
  });
  fireEvent.change(screen.getByLabelText("What you paid (₹, optional)"), {
    target: { value: values.invested_amount },
  });
}

function card(over: Partial<Parameters<typeof ManualInvestmentsCard>[0]> = {}) {
  const onChanged = vi.fn(async () => {});
  const view = render(
    <ManualInvestmentsCard
      investments={[investment()]}
      loading={false}
      note={null}
      error={null}
      onChanged={onChanged}
      {...over}
    />,
  );
  return { ...view, onChanged };
}

beforeEach(() => resetPrivacy());
afterEach(() => {
  cleanup();
  resetPrivacy();
  vi.clearAllMocks();
});

describe("the list of holdings", () => {
  it("states the value, the class and where the numbers come from", () => {
    card({ investments: [investment(), NO_COST] });

    // Provenance, in the header, unconditionally.
    expect(screen.getByText(/AlphaDesk does not re-price them/)).toBeTruthy();

    // The reader's own figures…
    expect(screen.getByText("Family gold")).toBeTruthy();
    expect(screen.getByText("Physical gold")).toBeTruthy();
    expect(screen.getByText("₹4,00,000")).toBeTruthy();
    expect(screen.getByText(/\+₹1,50,000 \(\+60\.00%\)/)).toBeTruthy();
    expect(screen.getByText(/valued 1 Aug 2024 · paid ₹2,50,000/)).toBeTruthy();

    // …and no invented return where no cost basis exists.
    expect(screen.getByText(/cost not recorded/)).toBeTruthy();
    expect(screen.getByText(/no return without a cost/)).toBeTruthy();

    // The card's own total is the sum of the rows in hand.
    expect(screen.getByText(/2 holdings tracked here, added to your net worth/)).toBeTruthy();
    expect(screen.getByText("₹12,50,000")).toBeTruthy();
  });

  it("answers the double-counting question next to the rows", () => {
    card();
    expect(screen.getByText(/exclude that row in Holdings/)).toBeTruthy();
  });

  it("invites the first holding instead of implying there are none to have", () => {
    card({ investments: [] });
    expect(screen.getByText(/Nothing tracked by hand yet/)).toBeTruthy();
    // Still the header caption, with no rows on screen at all.
    expect(screen.getByText(/AlphaDesk does not re-price them/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Add investment" }).hasAttribute("disabled")).toBe(
      false,
    );
  });

  it("repeats the backend's note and refuses to take a write it cannot store", () => {
    card({ investments: [], note: "No database is configured, so nothing can be saved." });
    expect(screen.getByText(/No database is configured/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Add investment" }).hasAttribute("disabled")).toBe(
      true,
    );
  });

  it("surfaces a failed read rather than an empty list", () => {
    card({ investments: [], error: "Cannot reach AlphaDesk API at http://127.0.0.1:8000." });
    expect(screen.getByText(/Cannot reach AlphaDesk API/)).toBeTruthy();
    expect(screen.queryByText(/Nothing tracked by hand yet/)).toBeNull();
  });
});

describe("adding a holding", () => {
  it("answers a bad value, cost or date without calling the API", () => {
    card({ investments: [] });
    fireEvent.click(screen.getByRole("button", { name: "Add investment" }));

    // Nothing filled in at all.
    fireEvent.click(screen.getByRole("button", { name: "Add holding" }));
    expect(screen.getByText("Give this holding a name.")).toBeTruthy();
    expect(screen.getByText("Enter what it is worth today.")).toBeTruthy();
    expect(createInvestment).not.toHaveBeenCalled();

    fillForm({ current_value: "0", invested_amount: "0", valued_on: "2999-01-01" });
    fireEvent.click(screen.getByRole("button", { name: "Add holding" }));
    expect(screen.getByText("The value must be more than ₹0.")).toBeTruthy();
    expect(screen.getByText("Leave it blank when you don't know the cost.")).toBeTruthy();
    expect(screen.getByText("A value cannot be from the future.")).toBeTruthy();
    expect(createInvestment).not.toHaveBeenCalled();
  });

  it("sends the fields and re-reads the list rather than patching one in", async () => {
    createInvestment.mockResolvedValue(investment({ id: "inv-3" }));
    const { onChanged } = card({ investments: [] });

    fireEvent.click(screen.getByRole("button", { name: "Add investment" }));
    fillForm();
    fireEvent.click(screen.getByRole("button", { name: "Add holding" }));

    await waitFor(() => expect(createInvestment).toHaveBeenCalledTimes(1));
    expect(createInvestment.mock.calls[0][0]).toEqual({
      kind: "unlisted_equity",
      label: "Chitale Dairy shares",
      invested_amount: "100000",
      current_value: "350000",
      valued_on: "2024-05-01",
    });
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
  });

  it("sends a blank cost basis as null, not as zero", async () => {
    createInvestment.mockResolvedValue(investment({ id: "inv-4" }));
    card({ investments: [] });

    fireEvent.click(screen.getByRole("button", { name: "Add investment" }));
    fillForm({ invested_amount: "" });
    fireEvent.click(screen.getByRole("button", { name: "Add holding" }));

    await waitFor(() => expect(createInvestment).toHaveBeenCalledTimes(1));
    expect(createInvestment.mock.calls[0][0].invested_amount).toBeNull();
  });

  it("keeps the dialog open and shows the server's refusal", async () => {
    createInvestment.mockRejectedValue(
      Object.assign(new Error("No database is configured."), { code: "no_database" }),
    );
    const { onChanged } = card({ investments: [] });

    fireEvent.click(screen.getByRole("button", { name: "Add investment" }));
    fillForm();
    fireEvent.click(screen.getByRole("button", { name: "Add holding" }));

    await screen.findByText("No database is configured.");
    expect(onChanged).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Add holding" })).toBeTruthy();
  });
});

describe("editing and removing", () => {
  it("opens on the stored row and patches only that holding", async () => {
    updateInvestment.mockResolvedValue(investment({ current_value: "450000.00" }));
    const { onChanged } = card();

    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    expect((screen.getByLabelText("Name") as HTMLInputElement).value).toBe("Family gold");
    expect((screen.getByLabelText("Current value (₹)") as HTMLInputElement).value).toBe(
      "400000.00",
    );

    fireEvent.change(screen.getByLabelText("Current value (₹)"), {
      target: { value: "450000" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));

    await waitFor(() => expect(updateInvestment).toHaveBeenCalledTimes(1));
    expect(updateInvestment.mock.calls[0][0]).toBe("inv-1");
    expect(updateInvestment.mock.calls[0][1]).toMatchObject({
      current_value: "450000",
      label: "Family gold",
    });
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
  });

  it("asks before removing, and names what it is about to remove", async () => {
    deleteInvestment.mockResolvedValue(undefined);
    const { onChanged } = card();

    // Held onto: while the dialog is open Radix hides the rest of the card from
    // the accessibility tree, so the row's button is not queryable again.
    const rowRemove = screen.getByRole("button", { name: "Remove Family gold" });
    fireEvent.click(rowRemove);
    expect(screen.getByText(/Remove “Family gold”\?/)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(deleteInvestment).not.toHaveBeenCalled();

    fireEvent.click(rowRemove);
    fireEvent.click(screen.getByRole("button", { name: "Remove" }));
    await waitFor(() => expect(deleteInvestment).toHaveBeenCalledWith("inv-1"));
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
  });
});

describe("the privacy toggle", () => {
  it("masks every rupee figure and keeps the class, name and date", () => {
    card();
    expect(screen.getAllByText("₹4,00,000").length).toBe(2);

    act(() => toggleAmountsHidden());

    expect(screen.queryByText("₹4,00,000")).toBeNull();
    expect(screen.queryByText(/₹2,50,000/)).toBeNull();
    expect(screen.getByText("+₹•••••• (+60.00%)")).toBeTruthy();
    // A class and a valuation date are facts about the asset, not balances.
    expect(screen.getByText("Physical gold")).toBeTruthy();
    expect(screen.getByText(/valued 1 Aug 2024/)).toBeTruthy();
    expect(screen.getByText("Family gold")).toBeTruthy();
  });
});

describe("the net-worth stat", () => {
  const summary = {
    user_id: "local",
    source: "ind_money",
    as_of: "2026-08-21T09:30:00+00:00",
    currency: "INR",
    net_worth: "1000000.00",
    current_value: "1000000.00",
    invested_total: null,
    liabilities_total: "0.00",
    pnl: null,
    pnl_pct: null,
    by_asset_type: [],
    by_asset_class: [],
    by_sector: [],
    by_market_cap: [],
    link_health: "linked" as const,
    last_captured_at: null,
  };

  it("adds deposits and other manual holdings, naming each", () => {
    render(
      <StatCards
        summary={summary}
        holdingsCount={3}
        countIsPartial={false}
        manual={{ total: 587412, count: 1 }}
        manualInvestments={{ total: 850000, count: 1 }}
      />,
    );

    expect(screen.getByText("₹24,37,412")).toBeTruthy();
    expect(screen.getByText(/incl\. ₹5,87,412 in 1 manual FD/)).toBeTruthy();
    expect(screen.getByText(/incl\. ₹8,50,000 in 1 manual investment/)).toBeTruthy();
    expect(screen.getByText(/source reports ₹10,00,000/)).toBeTruthy();
  });

  it("is untouched when there is nothing manual to add", () => {
    render(<StatCards summary={summary} holdingsCount={3} countIsPartial={false} />);
    expect(screen.getAllByText("₹10,00,000").length).toBe(2);
    expect(screen.queryByText(/manual/)).toBeNull();
  });
});

describe("the pure helpers", () => {
  it("mirrors the API's limits", () => {
    expect(validateInvestment({ ...DRAFT })).toEqual({});
    expect(validateInvestment({ ...DRAFT, label: "" }).label).toBeTruthy();
    expect(validateInvestment({ ...DRAFT, label: "x".repeat(121) }).label).toBeTruthy();
    expect(validateInvestment({ ...DRAFT, current_value: "-5" }).current_value).toBeTruthy();
    expect(validateInvestment({ ...DRAFT, invested_amount: "0" }).invested_amount).toBeTruthy();
    expect(validateInvestment({ ...DRAFT, valued_on: "2999-01-01" }).valued_on).toBeTruthy();
    // The cost basis is optional; the value and the date are not.
    expect(validateInvestment({ ...DRAFT, invested_amount: "" }).invested_amount).toBeUndefined();
  });
});
