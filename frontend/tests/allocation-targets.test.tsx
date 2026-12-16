/**
 * Allocation targets and drift (issue #59).
 *
 * The card's whole claim is that it never overstates what it knows, so the
 * tests pin the places that could quietly break it:
 *
 * 1. **An unreadable bucket is unknown, not 0%.** A partial day renders the
 *    reason and no alert badge; a 0 would look like a dramatic drift.
 * 2. **The band decides the badge.** Alert only when outside, and the count
 *    follows.
 * 3. **Cause is never guessed.** The attribution line is the API's own and is
 *    printed when something is outside its band.
 * 4. **The empty state is honest** -- no targets, or no database, never a
 *    fabricated row.
 * 5. **The editor mirrors the API's bounds** and sends the whole set: blank
 *    rows are omissions (they clear), zero is a real target.
 */

import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import {
  AllocationTargetsCard,
  TargetsEditorDialog,
} from "@/components/portfolio/AllocationTargets";
import {
  alertCount,
  draftRows,
  draftToPayload,
  targetTotal,
  totalError,
  validateDraft,
} from "@/components/portfolio/allocationTargets";
import type {
  AllocationTarget,
  DriftBucket,
  DriftResponse,
} from "@/lib/api";

const bucket = (over: Partial<DriftBucket> = {}): DriftBucket => ({
  bucket_key: "MF",
  target_pct: "40.00",
  band_pct: "5",
  current_pct: "50.00",
  current_value: "500000.00",
  drift_pct: "10.00",
  status: "alert",
  partial_reason: null,
  cause: "unattributed",
  ...over,
});

const drift = (over: Partial<DriftResponse> = {}): DriftResponse => ({
  as_of: "2026-12-01",
  buckets: [
    bucket(),
    bucket({
      bucket_key: "FD",
      target_pct: "30.00",
      current_pct: "32.00",
      drift_pct: "2.00",
      status: "within",
    }),
  ],
  partial: [],
  note: null,
  attribution_note: "Transfer vs market attribution arrives with flow-aware net worth.",
  ...over,
});

const target = (over: Partial<AllocationTarget> = {}): AllocationTarget => ({
  bucket_key: "MF",
  target_pct: "40.00",
  band_pct: "5.00",
  effective_band_pct: "5.00",
  updated_at: "2026-12-01T00:00:00+00:00",
  ...over,
});

function card(over: Partial<Parameters<typeof AllocationTargetsCard>[0]> = {}) {
  return render(
    <AllocationTargetsCard
      drift={drift()}
      targets={[target()]}
      loading={false}
      note={null}
      error={null}
      onEdit={vi.fn()}
      onRetry={vi.fn()}
      {...over}
    />,
  );
}

describe("AllocationTargetsCard", () => {
  it("badges a bucket outside its band and states the attribution limit", () => {
    card();
    expect(screen.getByText("Mutual funds")).toBeTruthy();
    expect(screen.getByText("Outside band")).toBeTruthy();
    expect(screen.getByText("Within band")).toBeTruthy();
    expect(screen.getByText("+10.00%")).toBeTruthy();
    expect(screen.getByText("+2.00%")).toBeTruthy();
    expect(
      screen.getByText(
        "Transfer vs market attribution arrives with flow-aware net worth.",
      ),
    ).toBeTruthy();
    expect(screen.getByText("1 bucket outside band")).toBeTruthy();
    expect(screen.getByText("Compared with the snapshot of 2026-12-01")).toBeTruthy();
  });

  it("renders a failed bucket as unknown with its reason, never as 0%", () => {
    card({
      drift: drift({
        buckets: [
          bucket({
            bucket_key: "FD",
            current_pct: null,
            drift_pct: null,
            status: "unknown",
            partial_reason: "throttled",
          }),
        ],
        partial: [{ asset_type: "FD", reason: "throttled" }],
      }),
    });
    expect(screen.getByText("Unknown")).toBeTruthy();
    expect(screen.queryByText("Outside band")).toBeNull();
    expect(screen.getByText(/current share unknown \(throttled\)/)).toBeTruthy();
    expect(screen.getByText(/Fixed deposits \(throttled\)/)).toBeTruthy();
    // Nothing measured is not "every target within its band".
    expect(screen.getByText("No drift to measure")).toBeTruthy();
    expect(screen.queryByText("Every target within its band")).toBeNull();
    // The attribution line is about alerts; there are none.
    expect(
      screen.queryByText(
        "Transfer vs market attribution arrives with flow-aware net worth.",
      ),
    ).toBeNull();
  });

  it("shows no drift, not minus the target, when there is nothing to measure", () => {
    card({
      drift: drift({
        buckets: [
          bucket({
            current_pct: null,
            drift_pct: null,
            status: "unknown",
            partial_reason: "nothing_to_measure",
          }),
        ],
      }),
    });
    expect(screen.getByText(/current share unknown \(nothing to measure\)/)).toBeTruthy();
    expect(screen.queryByText("-40.00%")).toBeNull();
    expect(screen.queryByText("−40.00%")).toBeNull();
    expect(screen.getByText("No drift to measure")).toBeTruthy();
  });

  it("names the complete day it fell back to when the latest was partial", () => {
    card({
      drift: drift({
        as_of: "2026-11-30",
        partial: [{ asset_type: "FD", reason: "throttled" }],
        note: "The snapshot of 2026-12-01 could not read every bucket, so this compares the latest complete day, 2026-11-30.",
      }),
    });
    expect(screen.getByText(/compares the latest complete day, 2026-11-30/)).toBeTruthy();
    expect(screen.getByText("Compared with the snapshot of 2026-11-30")).toBeTruthy();
  });

  it("shows an honest empty state when no targets are set", () => {
    card({ drift: drift({ buckets: [] }), targets: [] });
    expect(screen.getByText(/No targets set yet/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Set targets" })).toBeTruthy();
  });

  it("disables editing when the backend has no database to write to", () => {
    card({ drift: null, targets: [], note: "No database is configured." });
    expect(screen.getByText(/No database is configured/)).toBeTruthy();
    expect(
      (screen.getByRole("button", { name: "Set targets" }) as HTMLButtonElement)
        .disabled,
    ).toBe(true);
  });

  it("reports a read failure and offers a retry", () => {
    const onRetry = vi.fn();
    card({ drift: null, targets: [], error: "Allocation targets could not be read.", onRetry });
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(onRetry).toHaveBeenCalledTimes(1);
  });
});

describe("TargetsEditorDialog", () => {
  it("refuses out-of-bounds numbers before they reach the API", () => {
    const onSave = vi.fn();
    render(
      <TargetsEditorDialog
        rows={[
          { bucketKey: "MF", target: "140", band: "", currentPct: 50, status: "alert" },
        ]}
        busy={false}
        failure={null}
        onClose={vi.fn()}
        onSave={onSave}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Save targets" }));
    expect(onSave).not.toHaveBeenCalled();
    expect(screen.getByText("Must be between 0 and 100.")).toBeTruthy();
  });

  it("sends the whole set: blank rows clear, zero is a real target", async () => {
    const onSave = vi.fn();
    render(
      <TargetsEditorDialog
        rows={[
          { bucketKey: "MF", target: "100", band: "3", currentPct: 50, status: "alert" },
          { bucketKey: "FD", target: "0", band: "", currentPct: 10, status: "within" },
          { bucketKey: "SA", target: "", band: "", currentPct: 20, status: "no_target" },
        ]}
        busy={false}
        failure={null}
        onClose={vi.fn()}
        onSave={onSave}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Save targets" }));
    await waitFor(() => expect(onSave).toHaveBeenCalledTimes(1));
    expect(onSave).toHaveBeenCalledWith([
      { bucket_key: "MF", target_pct: "100", band_pct: "3" },
      { bucket_key: "FD", target_pct: "0", band_pct: null },
    ]);
  });

  it("refuses a set that does not add up to 100%", () => {
    const onSave = vi.fn();
    render(
      <TargetsEditorDialog
        rows={[
          { bucketKey: "MF", target: "40", band: "", currentPct: 50, status: "alert" },
          { bucketKey: "FD", target: "50", band: "", currentPct: 10, status: "within" },
        ]}
        busy={false}
        failure={null}
        onClose={vi.fn()}
        onSave={onSave}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Save targets" }));
    expect(onSave).not.toHaveBeenCalled();
    expect(screen.getByText(/Targets must add up to 100%/)).toBeTruthy();
  });

  it("shows the server's refusal instead of closing as if it saved", () => {
    render(
      <TargetsEditorDialog
        rows={[{ bucketKey: "MF", target: "40", band: "", currentPct: 50, status: "alert" }]}
        busy={false}
        failure="This deployment has no database configured."
        onClose={vi.fn()}
        onSave={vi.fn()}
      />,
    );
    expect(
      screen.getByText("This deployment has no database configured."),
    ).toBeTruthy();
  });
});

describe("allocationTargets helpers", () => {
  it("orders the editor alerts first and keeps target-only buckets", () => {
    const rows = draftRows(
      [target({ bucket_key: "SA", target_pct: "10.00" })],
      [
        bucket({ bucket_key: "MF", status: "alert" }),
        bucket({ bucket_key: "FD", status: "within", target_pct: "30.00" }),
      ],
    );
    expect(rows.map((row) => row.bucketKey)).toEqual(["MF", "FD", "SA"]);
    // The stored target wins for a bucket the latest day no longer reports.
    expect(rows[2]).toMatchObject({ target: "10.00", currentPct: null, status: null });
  });

  it("counts only alerts, treats an empty target as an omission, and totals the set", () => {
    expect(alertCount(drift().buckets)).toBe(1);
    const draft = [
      { bucketKey: "MF", target: "40", band: "3", currentPct: 50, status: "alert" as const },
      { bucketKey: "FD", target: "", band: "", currentPct: null, status: null },
    ];
    expect(draftToPayload(draft)).toEqual([
      { bucket_key: "MF", target_pct: "40", band_pct: "3" },
    ]);
    expect(targetTotal(draft)).toBe(40);
    expect(validateDraft(draft)).toEqual({});
    expect(totalError(draft)).toMatch(/add up to 100%/);
    // Hundredths are exact: 33.33 + 33.33 + 33.34 is the whole portfolio.
    expect(
      totalError(
        ["33.33", "33.33", "33.34"].map((target, i) => ({
          bucketKey: String(i),
          target,
          band: "",
          currentPct: null,
          status: null,
        })),
      ),
    ).toBeNull();
    // An empty set clears the targets and is allowed.
    expect(totalError([{ ...draft[1] }])).toBeNull();
  });
});
