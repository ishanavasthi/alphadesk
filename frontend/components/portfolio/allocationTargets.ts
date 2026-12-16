/**
 * Pure logic for the allocation-targets card (issue #59).
 *
 * Kept out of the component for the usual reason: the draft/validate/payload
 * cycle is where a percentage bug would live, and it is testable without a DOM.
 *
 * Two rules worth stating:
 *
 * - **A row with a blank target is not a target of 0.** Blank means "drop this
 *   bucket from the set"; 0 means "I want none of it", which is a real wish and
 *   is sent as 0. The PUT replaces the whole set, so the distinction decides
 *   whether a bucket disappears or stays with a zero.
 * - **Unknown is not zero.** A bucket the snapshot could not read carries
 *   `currentPct: null`, and every helper here keeps it null rather than
 *   coercing it to 0 -- the exact mistake the backend suppresses alerts for.
 */

import type {
  AllocationTarget,
  AllocationTargetInput,
  DriftBucket,
  DriftStatus,
} from "@/lib/api";
import { typeLabel } from "./format";

/** One editable line: a bucket and the two numbers the reader typed. */
export interface TargetDraftRow {
  bucketKey: string;
  /** As typed; "" means no target for this bucket. */
  target: string;
  /** As typed; "" means the default band. */
  band: string;
  /** The bucket's share on the latest readable snapshot, or null if unknown. */
  currentPct: number | null;
  status: DriftStatus | null;
}

export type TargetDraft = TargetDraftRow[];

/** Field errors, keyed by bucket. */
export type TargetDraftErrors = Record<string, { target?: string; band?: string }>;

/** The human label for a bucket key -- the same mapping the allocation bars use. */
export function bucketLabel(key: string): string {
  return typeLabel(key, key === "UNKNOWN" ? "Unknown" : null);
}

/** Badge variant for a row's standing. `null` (no drift data) reads as neutral. */
export function driftBadge(
  status: DriftStatus | null,
): { variant: "bad" | "good" | "warn" | "type"; label: string } {
  switch (status) {
    case "alert":
      return { variant: "bad", label: "Outside band" };
    case "within":
      return { variant: "good", label: "Within band" };
    case "unknown":
      return { variant: "warn", label: "Unknown" };
    default:
      return { variant: "type", label: "No target" };
  }
}

/** How many buckets are outside their band. The card's one count. */
export function alertCount(buckets: DriftBucket[]): number {
  return buckets.filter((bucket) => bucket.status === "alert").length;
}

/** How many buckets have a target at all. */
export function targetedCount(buckets: DriftBucket[]): number {
  return buckets.filter((bucket) => bucket.target_pct !== null).length;
}

const toNumber = (value: string | null): number | null => {
  if (value === null || value === "") return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
};

/**
 * The editor's rows: every bucket in the drift reading, plus any stored target
 * the latest snapshot no longer reports (a bucket that went to zero still has
 * a target to edit).
 *
 * Order is "act on this first": alerts, then unknowns, then within-band, then
 * untargeted buckets by size. A stable order matters because the rows are
 * re-built after every save.
 */
export function draftRows(
  targets: AllocationTarget[],
  buckets: DriftBucket[],
): TargetDraft {
  const byKey = new Map<string, DriftBucket>();
  for (const bucket of buckets) byKey.set(bucket.bucket_key, bucket);
  const targetByKey = new Map(targets.map((target) => [target.bucket_key, target]));

  const keys = new Set<string>([...targetByKey.keys(), ...byKey.keys()]);
  const rank = (key: string): number => {
    const status = byKey.get(key)?.status;
    switch (status) {
      case "alert":
        return 0;
      case "unknown":
        return 1;
      case "within":
        return 2;
      default:
        return targetByKey.has(key) ? 3 : 4;
    }
  };

  return [...keys]
    .sort((a, b) => {
      const byRank = rank(a) - rank(b);
      if (byRank !== 0) return byRank;
      const currentA = toNumber(byKey.get(a)?.current_pct ?? null) ?? -1;
      const currentB = toNumber(byKey.get(b)?.current_pct ?? null) ?? -1;
      return currentB - currentA || a.localeCompare(b);
    })
    .map((key) => {
      const target = targetByKey.get(key);
      const bucket = byKey.get(key);
      return {
        bucketKey: key,
        target: target?.target_pct ?? "",
        band: target?.band_pct ?? "",
        currentPct: toNumber(bucket?.current_pct ?? null),
        status: bucket?.status ?? null,
      };
    });
}

/**
 * Check the draft against the API's own limits, before it is sent.
 *
 * The server is the authority (and re-checks everything); this exists so a
 * mistyped 400 is answered while the field is still under the cursor. Only rows
 * with a target are checked -- a blank row is not being written at all.
 */
export function validateDraft(draft: TargetDraft): TargetDraftErrors {
  const errors: TargetDraftErrors = {};
  for (const row of draft) {
    const field: { target?: string; band?: string } = {};
    if (row.target.trim() !== "") {
      const target = Number(row.target);
      if (!Number.isFinite(target)) field.target = "Enter a number.";
      else if (target < 0 || target > 100) field.target = "Must be between 0 and 100.";
    }
    if (row.band.trim() !== "") {
      const band = Number(row.band);
      if (!Number.isFinite(band)) field.band = "Enter a number.";
      else if (band < 0 || band > 100) field.band = "Must be between 0 and 100.";
    }
    if (Object.keys(field).length) errors[row.bucketKey] = field;
  }
  return errors;
}

/** The PUT payload: every row with a target, blank rows omitted (they clear). */
export function draftToPayload(draft: TargetDraft): AllocationTargetInput[] {
  return draft
    .filter((row) => row.target.trim() !== "")
    .map((row) => ({
      bucket_key: row.bucketKey,
      target_pct: row.target.trim(),
      band_pct: row.band.trim() === "" ? null : row.band.trim(),
    }));
}

/**
 * The set-level rule the API enforces (422 otherwise): a non-empty set must
 * add up to exactly 100%, because it describes the whole portfolio. An empty
 * set clears the targets and is exempt. Compared in hundredths, the precision
 * a target is stored at, so 33.33 + 33.33 + 33.34 is exactly 100.
 */
export function totalError(draft: TargetDraft): string | null {
  const written = draft.filter((row) => row.target.trim() !== "");
  if (!written.length) return null;
  const total = targetTotal(draft);
  if (Math.round(total * 100) === 10000) return null;
  return `Targets must add up to 100% (they add up to ${Math.round(total * 100) / 100}%).`;
}

/** Plain words for why a bucket's reading is unknown. */
export function unknownReason(reason: string | null): string | null {
  switch (reason) {
    case null:
      return null;
    case "partial_day":
      return "the latest day could not read every bucket";
    case "nothing_to_measure":
      return "nothing to measure";
    case "no_snapshot":
      return "no snapshot yet";
    default:
      return reason;
  }
}

/** Whether any targeted bucket has a drift figure at all. */
export function hasMeasuredDrift(buckets: DriftBucket[]): boolean {
  return buckets.some((bucket) => bucket.target_pct !== null && bucket.drift_pct !== null);
}

/** The sum of the targets being written, for the editor's running total. */
export function targetTotal(draft: TargetDraft): number {
  return draft.reduce((sum, row) => {
    const value = Number(row.target);
    return row.target.trim() !== "" && Number.isFinite(value) ? sum + value : sum;
  }, 0);
}
