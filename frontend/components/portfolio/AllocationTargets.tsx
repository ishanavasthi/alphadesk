"use client";

import { useCallback, useEffect, useState } from "react";

import {
  PortfolioError,
  getAllocationDrift,
  listAllocationTargets,
  putAllocationTargets,
  type AllocationTarget,
  type AllocationTargetInput,
  type DriftBucket,
  type DriftResponse,
} from "@/lib/api";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Badge, Button, Card, CardHead, EmptyCallout } from "@/components/ui/adp";
import { pct, pctSigned } from "@/components/portfolio/format";
import {
  alertCount,
  bucketLabel,
  draftRows,
  draftToPayload,
  driftBadge,
  hasMeasuredDrift,
  targetTotal,
  totalError,
  unknownReason,
  validateDraft,
  type TargetDraft,
  type TargetDraftErrors,
} from "@/components/portfolio/allocationTargets";

/**
 * Allocation targets and drift (issue #59).
 *
 * The card answers one question: "am I still holding the mix I decided on?"
 * Every number is a percentage of the readable portfolio, so the reader's
 * targets (which they think of as shares summing to 100) compare directly
 * with what the snapshot read.
 *
 * Three things it refuses to do, each matching the backend:
 *
 * - **Call an unreadable bucket 0%.** A bucket in the day's `buckets_failed`
 *   renders "unknown" with its reason and never an alert badge -- a throttle
 *   would otherwise look like a dramatic drift.
 * - **Guess a cause.** Every alert says `unattributed`, and the card prints the
 *   API's one line about when flow-aware attribution arrives. A transfer and a
 *   market move are indistinguishable from snapshot levels alone.
 * - **Patch one row in place.** The editor sends the whole set (PUT replaces
 *   it), then re-reads targets *and* drift, because a target change changes
 *   every drift figure, not just its own row.
 *
 * The API calls live in this component rather than the portfolio provider: the
 * card is self-contained, costs no source call, and nothing else on the page
 * reads its state. The presentational half is exported so it can be rendered
 * against fixed data.
 */

/** Percentages are never masked: the privacy toggle hides rupee amounts. */
const share = (value: string | null): string => {
  const parsed = value === null ? null : Number(value);
  return parsed === null || !Number.isFinite(parsed) ? "unknown" : pct(parsed, 2);
};

const signedShare = (value: string | null): string => {
  const parsed = value === null ? null : Number(value);
  return parsed === null || !Number.isFinite(parsed) ? "—" : pctSigned(parsed, 2);
};

/** One bucket on the card: where it is, where it was meant to be, the gap. */
function DriftRow({ bucket }: { bucket: DriftBucket }) {
  const badge = driftBadge(bucket.status);
  const unknown = bucket.status === "unknown";
  return (
    <li className="flex flex-wrap items-start justify-between gap-3 border-b border-[var(--adp-hairline)] py-2.5 last:border-b-0">
      <div className="min-w-0 flex-1">
        <div className="flex flex-wrap items-center gap-2">
          <span className="truncate text-[13px] font-medium">
            {bucketLabel(bucket.bucket_key)}
          </span>
          <Badge variant={badge.variant}>{badge.label}</Badge>
        </div>
        <div className="adp-num mt-0.5 text-[11.5px] text-muted-foreground">
          {unknown
            ? `current share unknown${
                bucket.partial_reason ? ` (${unknownReason(bucket.partial_reason)})` : ""
              }`
            : `current ${share(bucket.current_pct)}`}{" "}
          · target {share(bucket.target_pct)} · band ±{pct(Number(bucket.band_pct), 1)}
        </div>
      </div>
      <div className="shrink-0 text-right">
        <div
          className={`adp-num text-[13px] font-semibold ${
            bucket.status === "alert" ? "text-[var(--adp-bad)]" : ""
          }`}
        >
          {unknown ? "—" : signedShare(bucket.drift_pct)}
        </div>
        <div className="text-[11.5px] text-muted-foreground">drift</div>
      </div>
    </li>
  );
}

export function AllocationTargetsCard({
  drift,
  targets,
  loading,
  note,
  error,
  onEdit,
  onRetry,
}: {
  drift: DriftResponse | null;
  targets: AllocationTarget[];
  loading: boolean;
  /** The backend's own reason the read is empty (no database). */
  note: string | null;
  error: string | null;
  onEdit: () => void;
  onRetry: () => void;
}) {
  const buckets = drift?.buckets ?? [];
  const withTarget = buckets.filter((bucket) => bucket.target_pct !== null);
  const alerts = alertCount(buckets);
  const editable = drift !== null || targets.length > 0;

  return (
    <Card>
      <div className="flex flex-wrap items-start justify-between gap-3">
        <CardHead
          title="Allocation targets"
          desc="The mix you decided on, and how far the latest snapshot has drifted from it."
        />
        <Button size="sm" variant="accent" onClick={onEdit} disabled={!editable || loading}>
          {targets.length ? "Edit targets" : "Set targets"}
        </Button>
      </div>

      {note ? (
        <div className="mb-3 text-xs text-muted-foreground">
          {note} Targets are switched off until there is somewhere durable to keep them.
        </div>
      ) : null}

      {error ? (
        <div className="grid gap-2">
          <EmptyCallout icon="!">{error}</EmptyCallout>
          <div>
            <Button size="sm" variant="outline" onClick={onRetry}>
              Try again
            </Button>
          </div>
        </div>
      ) : loading && drift === null ? (
        <div className="py-1.5 text-[13px] text-muted-foreground">
          Reading your targets…
        </div>
      ) : targets.length === 0 ? (
        <EmptyCallout icon="◎">
          <b className="font-semibold text-foreground">No targets set yet.</b> Give each
          bucket the share you want it to hold, and this card compares that with your latest
          daily snapshot and flags anything that drifts outside its band. A drift alert needs
          at least one captured day.
        </EmptyCallout>
      ) : (
        <ul className="m-0 list-none p-0">
          {withTarget.map((bucket) => (
            <DriftRow key={bucket.bucket_key} bucket={bucket} />
          ))}
        </ul>
      )}

      {drift && drift.partial.length > 0 ? (
        <p className="mt-2 text-[11.5px] text-muted-foreground">
          The latest day could not read{" "}
          {drift.partial.map((row) => `${bucketLabel(row.asset_type)} (${row.reason})`).join(", ")}
          . A partial day inflates every other bucket&apos;s share, so it is never
          compared.
        </p>
      ) : null}

      {drift?.as_of && drift.note ? (
        <p className="mt-2 text-[11.5px] text-muted-foreground">{drift.note}</p>
      ) : null}

      {drift ? (
        <div className="mt-2.5 flex flex-wrap items-baseline justify-between gap-2 text-xs text-muted-foreground">
          <span>
            {drift.as_of
              ? `Compared with the snapshot of ${drift.as_of}`
              : drift.note ?? "No captured day yet."}
          </span>
          <span className="adp-num">
            {!hasMeasuredDrift(buckets)
              ? "No drift to measure"
              : alerts === 0
              ? "Every target within its band"
              : `${alerts} bucket${alerts === 1 ? "" : "s"} outside band`}
          </span>
        </div>
      ) : null}

      {alerts > 0 && drift ? (
        <p className="mt-2 text-[11.5px] text-muted-foreground">
          {drift.attribution_note}
        </p>
      ) : null}
    </Card>
  );
}

/** The editor: one row per bucket, target and band, blank clears. */
export function TargetsEditorDialog({
  rows,
  busy,
  failure,
  onClose,
  onSave,
}: {
  rows: TargetDraft;
  busy: boolean;
  failure: string | null;
  onClose: () => void;
  onSave: (targets: AllocationTargetInput[]) => Promise<void> | void;
}) {
  const [draft, setDraft] = useState<TargetDraft>(rows);
  const [errors, setErrors] = useState<TargetDraftErrors>({});
  const [sumError, setSumError] = useState<string | null>(null);

  const set = (bucketKey: string, field: "target" | "band") => (value: string) =>
    setDraft((current) =>
      current.map((row) =>
        row.bucketKey === bucketKey ? { ...row, [field]: value } : row,
      ),
    );

  const save = async () => {
    const found = validateDraft(draft);
    setErrors(found);
    const sum = Object.keys(found).length ? null : totalError(draft);
    setSumError(sum);
    if (Object.keys(found).length || sum) return;
    await onSave(draftToPayload(draft));
  };

  const total = targetTotal(draft);

  return (
    <Dialog open onOpenChange={(next) => (next ? undefined : onClose())}>
      <DialogContent className="max-h-[85vh] max-w-lg overflow-y-auto">
        <DialogHeader>
          <DialogTitle>Allocation targets</DialogTitle>
          <DialogDescription>
            The share each bucket should hold. Saving replaces your whole set; a blank
            target removes that bucket&apos;s target.
          </DialogDescription>
        </DialogHeader>

        <div className="grid gap-2">
          {draft.length === 0 ? (
            <p className="text-[13px] text-muted-foreground">
              No buckets to target yet. A captured snapshot is what names them.
            </p>
          ) : null}
          {draft.map((row) => {
            const field = errors[row.bucketKey] ?? {};
            return (
              <div
                key={row.bucketKey}
                className="grid gap-1.5 rounded-md border border-border p-2.5 sm:grid-cols-[1fr_90px_90px] sm:items-center"
              >
                <div className="min-w-0">
                  <div className="truncate text-[13px] font-medium">
                    {bucketLabel(row.bucketKey)}
                  </div>
                  <div className="adp-num text-[11.5px] text-muted-foreground">
                    now {row.currentPct === null ? "unknown" : pct(row.currentPct, 2)}
                  </div>
                </div>
                <div className="grid gap-1">
                  <label
                    htmlFor={`target-${row.bucketKey}`}
                    className="text-[11px] text-muted-foreground"
                  >
                    Target %
                  </label>
                  <Input
                    id={`target-${row.bucketKey}`}
                    type="number"
                    inputMode="decimal"
                    min={0}
                    max={100}
                    step="0.01"
                    className="adp-num h-8"
                    value={row.target}
                    aria-label={`Target % for ${bucketLabel(row.bucketKey)}`}
                    onChange={(event) => set(row.bucketKey, "target")(event.target.value)}
                  />
                  {field.target ? (
                    <p className="text-[11px] text-[var(--adp-bad)]">{field.target}</p>
                  ) : null}
                </div>
                <div className="grid gap-1">
                  <label
                    htmlFor={`band-${row.bucketKey}`}
                    className="text-[11px] text-muted-foreground"
                  >
                    Band ±
                  </label>
                  <Input
                    id={`band-${row.bucketKey}`}
                    type="number"
                    inputMode="decimal"
                    min={0}
                    max={100}
                    step="0.01"
                    className="adp-num h-8"
                    value={row.band}
                    placeholder="5"
                    aria-label={`Band for ${bucketLabel(row.bucketKey)}`}
                    onChange={(event) => set(row.bucketKey, "band")(event.target.value)}
                  />
                  {field.band ? (
                    <p className="text-[11px] text-[var(--adp-bad)]">{field.band}</p>
                  ) : null}
                </div>
              </div>
            );
          })}
        </div>

        <div className="text-xs text-muted-foreground">
          Targets total {pct(total, 0)}
          {total > 100 ? " — more than the whole portfolio, which cannot be right." : "."}
        </div>
        {sumError ? <p className="text-[13px] text-[var(--adp-bad)]">{sumError}</p> : null}

        {failure ? <p className="text-[13px] text-[var(--adp-bad)]">{failure}</p> : null}

        <DialogFooter>
          <Button type="button" variant="ghost" onClick={onClose} disabled={busy}>
            Cancel
          </Button>
          <Button
            type="button"
            variant="accent"
            onClick={() => void save()}
            disabled={busy}
          >
            {busy ? "Saving…" : "Save targets"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

/** The connected card the page uses: reads, edits and re-reads its own state. */
export function AllocationTargets() {
  const [targets, setTargets] = useState<AllocationTarget[]>([]);
  const [drift, setDrift] = useState<DriftResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [note, setNote] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [editing, setEditing] = useState(false);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);

  const load = useCallback(async (signal?: AbortSignal) => {
    setLoading(true);
    try {
      const [targetList, driftResponse] = await Promise.all([
        listAllocationTargets(signal),
        getAllocationDrift(signal),
      ]);
      if (signal?.aborted) return;
      setTargets(targetList.targets ?? []);
      setNote(targetList.note ?? null);
      setDrift(driftResponse);
      setError(null);
    } catch (err) {
      if (signal?.aborted) return;
      const failure = err as PortfolioError;
      // A backend older than issue #59 has no such route: that is "no targets
      // here", not a fault worth alarming the reader about.
      if (failure.status === 404) {
        setTargets([]);
        setDrift(null);
        setNote(null);
        setError(null);
      } else {
        setError(failure.message || "Allocation targets could not be read.");
      }
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load]);

  const save = useCallback(
    async (entries: AllocationTargetInput[]) => {
      setSaving(true);
      setSaveError(null);
      try {
        await putAllocationTargets(entries);
        await load();
        setEditing(false);
      } catch (err) {
        // The server is the authority -- including "no database", which must
        // never be swallowed as a save.
        setSaveError(
          (err as PortfolioError).message || "Those targets could not be saved.",
        );
      } finally {
        setSaving(false);
      }
    },
    [load],
  );

  return (
    <>
      <AllocationTargetsCard
        drift={drift}
        targets={targets}
        loading={loading}
        note={note}
        error={error}
        onEdit={() => {
          setSaveError(null);
          setEditing(true);
        }}
        onRetry={() => void load()}
      />
      {editing ? (
        <TargetsEditorDialog
          rows={draftRows(targets, drift?.buckets ?? [])}
          busy={saving}
          failure={saveError}
          onClose={() => setEditing(false)}
          onSave={save}
        />
      ) : null}
    </>
  );
}
