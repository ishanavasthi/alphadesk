"use client";

import { useState } from "react";

import {
  createInvestment,
  deleteInvestment,
  updateInvestment,
  type ManualInvestment,
  type ManualInvestmentInput,
  type ManualInvestmentKind,
  type PortfolioError,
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
import {
  formatDay,
  inr,
  inrSigned,
  num,
  pctSigned,
} from "@/components/portfolio/format";
import { useAmountsHidden } from "@/components/portfolio/privacy";
import { usePortfolio } from "@/components/portfolio/PortfolioProvider";

/**
 * Manual investments that are not fixed deposits (issue #55).
 *
 * The card for holdings no connector can see and no formula can value: physical
 * gold, unlisted shares, property, an EPF account held elsewhere. Its numbers
 * are the reader's own, dated by them, and the caption says so in the header in
 * every state — AlphaDesk does not re-price these, and a screen that let them
 * wonder whose number they were looking at would be worse than one with fewer
 * numbers.
 *
 * Fixed deposits are deliberately not here: B10's card owns them, because their
 * value is computed from terms rather than stated. Two ways to enter one thing
 * is two ways to count it.
 *
 * Nothing is patched in place on write: the API is called and then the
 * provider's list is re-read. An optimistic row would be a number this app made
 * up, which is the one thing this card must never show.
 */

/** The manual classes, in the API's own terms. */
export const KINDS: Array<{ value: ManualInvestmentKind; label: string }> = [
  { value: "gold", label: "Physical gold" },
  { value: "unlisted_equity", label: "Unlisted equity" },
  { value: "real_estate", label: "Real estate" },
  { value: "epf", label: "EPF held elsewhere" },
  { value: "ppf", label: "PPF" },
  { value: "nps", label: "NPS" },
  { value: "bond", label: "Bonds / debentures" },
  { value: "other", label: "Other" },
];

export const kindLabel = (value: string): string =>
  KINDS.find((option) => option.value === value)?.label ?? value;

/** The provenance line. Stated in the header, so it is on screen in every state. */
export const PROVENANCE =
  "Your own figures, dated by you — AlphaDesk does not re-price them.";

/**
 * The double-counting answer, next to the list it is about.
 *
 * Manual rows can never collide with broker rows by identity
 * (`source="manual"`), but the *same asset* can still be reported twice. The
 * exclusions feature is how the broker half is dropped, and saying so here is
 * cheaper than a reader discovering it in their net worth.
 */
export const DOUBLE_COUNT_HINT =
  "If IND Money already reports one of these, exclude that row in Holdings so it is not counted twice.";

/** The IST calendar day, as `YYYY-MM-DD`. The API's day is IST too. */
function todayIso(): string {
  return new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Kolkata" }).format(new Date());
}

/** The fields, as the form holds them: strings, exactly as they will be sent. */
export interface InvestmentDraft {
  kind: ManualInvestmentKind;
  label: string;
  invested_amount: string;
  current_value: string;
  valued_on: string;
}

export type InvestmentErrors = Partial<Record<keyof InvestmentDraft, string>>;

const EMPTY_DRAFT = (): InvestmentDraft => ({
  kind: "gold",
  label: "",
  invested_amount: "",
  current_value: "",
  valued_on: todayIso(),
});

/**
 * The API's own limits, checked here first.
 *
 * Every rule below exists on the server too and the server is the authority;
 * this is about the answer arriving while the field is still under the cursor.
 * A write that passes here and fails there surfaces the server's message in the
 * dialog rather than being swallowed.
 */
export function validateInvestment(draft: InvestmentDraft): InvestmentErrors {
  const errors: InvestmentErrors = {};

  const label = draft.label.trim();
  if (!label) errors.label = "Give this holding a name.";
  else if (label.length > 120) errors.label = "Keep the name under 120 characters.";

  const value = Number(draft.current_value);
  if (!draft.current_value.trim() || !Number.isFinite(value)) {
    errors.current_value = "Enter what it is worth today.";
  } else if (value <= 0) {
    errors.current_value = "The value must be more than ₹0.";
  }

  // Optional, but not zero: 0 means "unknown" and unknown is the empty input.
  if (draft.invested_amount.trim()) {
    const invested = Number(draft.invested_amount);
    if (!Number.isFinite(invested)) errors.invested_amount = "Enter a number, or leave it blank.";
    else if (invested <= 0) errors.invested_amount = "Leave it blank when you don't know the cost.";
  }

  if (!draft.valued_on) errors.valued_on = "Enter the day this value was true.";
  else if (draft.valued_on > todayIso()) {
    errors.valued_on = "A value cannot be from the future.";
  }

  return errors;
}

/** The trimmed draft, as the API takes it. */
function payloadOf(draft: InvestmentDraft): ManualInvestmentInput {
  const invested = draft.invested_amount.trim();
  return {
    kind: draft.kind,
    label: draft.label.trim(),
    invested_amount: invested ? invested : null,
    current_value: draft.current_value.trim(),
    valued_on: draft.valued_on,
  };
}

/** An existing row, back in form shape. */
function draftOf(row: ManualInvestment): InvestmentDraft {
  return {
    kind: row.kind,
    label: row.label,
    invested_amount: row.invested_amount ?? "",
    current_value: row.current_value,
    valued_on: row.valued_on,
  };
}

function Field({
  id,
  label,
  hint,
  error,
  children,
}: {
  id: string;
  label: string;
  hint?: string;
  error?: string;
  children: React.ReactNode;
}) {
  return (
    <div className="grid gap-1.5">
      <label htmlFor={id} className="text-[13px] font-medium">
        {label}
      </label>
      {children}
      {error ? (
        <p className="text-xs text-[var(--adp-bad)]">{error}</p>
      ) : hint ? (
        <p className="text-xs text-muted-foreground">{hint}</p>
      ) : null}
    </div>
  );
}

/** Add / Edit, one form. `existing` being null is "Add". */
export function InvestmentFormDialog({
  open,
  existing,
  onOpenChange,
  onSaved,
}: {
  open: boolean;
  existing: ManualInvestment | null;
  onOpenChange: (open: boolean) => void;
  onSaved: () => Promise<void> | void;
}) {
  const [draft, setDraft] = useState<InvestmentDraft>(
    existing ? draftOf(existing) : EMPTY_DRAFT(),
  );
  const [errors, setErrors] = useState<InvestmentErrors>({});
  const [failure, setFailure] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const set = (key: keyof InvestmentDraft) => (value: string) =>
    setDraft((current) => ({ ...current, [key]: value }) as InvestmentDraft);

  const close = () => {
    setErrors({});
    setFailure(null);
    onOpenChange(false);
  };

  const save = async () => {
    const found = validateInvestment(draft);
    setErrors(found);
    if (Object.keys(found).length) return;

    setBusy(true);
    setFailure(null);
    try {
      const payload = payloadOf(draft);
      if (existing) await updateInvestment(existing.id, payload);
      else await createInvestment(payload);
      await onSaved();
      setBusy(false);
      close();
    } catch (err) {
      // The server is the authority on its own rules — including "there is no
      // database to write to" (503 `no_database`), which must never be
      // swallowed as a save.
      setFailure(
        (err as PortfolioError).message || "That holding could not be saved.",
      );
      setBusy(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={(next) => (next ? onOpenChange(true) : close())}>
      <DialogContent className="max-w-md">
        <DialogHeader>
          <DialogTitle>{existing ? "Edit investment" : "Add an investment"}</DialogTitle>
          <DialogDescription>{PROVENANCE}</DialogDescription>
        </DialogHeader>

        <div className="grid gap-3">
          <Field id="inv-kind" label="Type">
            <select
              id="inv-kind"
              value={draft.kind}
              onChange={(event) => set("kind")(event.target.value)}
              className="flex h-10 w-full rounded-md border border-input bg-transparent px-3 py-2 text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background"
            >
              {KINDS.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
          </Field>

          <Field id="inv-label" label="Name" error={errors.label}>
            <Input
              id="inv-label"
              value={draft.label}
              maxLength={120}
              onChange={(event) => set("label")(event.target.value)}
            />
          </Field>

          <div className="grid gap-3 sm:grid-cols-2">
            <Field
              id="inv-value"
              label="Current value (₹)"
              hint="What it is worth, as you state it."
              error={errors.current_value}
            >
              <Input
                id="inv-value"
                type="number"
                inputMode="decimal"
                className="adp-num"
                value={draft.current_value}
                onChange={(event) => set("current_value")(event.target.value)}
              />
            </Field>
            <Field id="inv-date" label="Valued on" error={errors.valued_on}>
              <Input
                id="inv-date"
                type="date"
                className="adp-num"
                max={todayIso()}
                value={draft.valued_on}
                onChange={(event) => set("valued_on")(event.target.value)}
              />
            </Field>
          </div>

          <Field
            id="inv-invested"
            label="What you paid (₹, optional)"
            hint="Leave blank if you don't know — no return is shown rather than a made-up one."
            error={errors.invested_amount}
          >
            <Input
              id="inv-invested"
              type="number"
              inputMode="decimal"
              className="adp-num"
              value={draft.invested_amount}
              onChange={(event) => set("invested_amount")(event.target.value)}
            />
          </Field>
        </div>

        {failure ? <p className="text-[13px] text-[var(--adp-bad)]">{failure}</p> : null}

        <DialogFooter>
          <Button type="button" variant="ghost" onClick={close} disabled={busy}>
            Cancel
          </Button>
          <Button type="button" variant="accent" onClick={() => void save()} disabled={busy}>
            {busy ? "Saving…" : existing ? "Save changes" : "Add holding"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

/** Delete confirm. Names the holding, because "Delete?" names nothing. */
export function DeleteInvestmentDialog({
  investment,
  onOpenChange,
  onDeleted,
}: {
  investment: ManualInvestment | null;
  onOpenChange: (open: boolean) => void;
  onDeleted: () => Promise<void> | void;
}) {
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);

  if (!investment) return null;

  const close = () => {
    setFailure(null);
    onOpenChange(false);
  };

  const remove = async () => {
    setBusy(true);
    setFailure(null);
    try {
      await deleteInvestment(investment.id);
      await onDeleted();
      setBusy(false);
      close();
    } catch (err) {
      setFailure(
        (err as PortfolioError).message || "That holding could not be removed.",
      );
      setBusy(false);
    }
  };

  return (
    <Dialog open onOpenChange={(next) => (next ? onOpenChange(true) : close())}>
      <DialogContent className="max-w-md">
        <DialogHeader>
          <DialogTitle>Remove “{investment.label}”?</DialogTitle>
          <DialogDescription>
            AlphaDesk stops counting this holding and it leaves your net worth. The asset
            itself is untouched — this record only ever existed here.
          </DialogDescription>
        </DialogHeader>
        {failure ? <p className="text-[13px] text-[var(--adp-bad)]">{failure}</p> : null}
        <DialogFooter>
          <Button type="button" variant="ghost" onClick={close} disabled={busy}>
            Cancel
          </Button>
          <Button
            type="button"
            variant="destructive"
            onClick={() => void remove()}
            disabled={busy}
          >
            {busy ? "Removing…" : "Remove"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

/** One holding: what it is on the left, what it is worth on the right. */
function InvestmentRow({
  investment,
  onEdit,
  onDelete,
}: {
  investment: ManualInvestment;
  onEdit: () => void;
  onDelete: () => void;
}) {
  const pnl = num(investment.pnl);
  const pnlPct = num(investment.pnl_pct);
  return (
    <li className="flex flex-wrap items-start justify-between gap-3 border-b border-[var(--adp-hairline)] py-2.5 last:border-b-0">
      <div className="min-w-0 flex-1">
        <div className="flex flex-wrap items-center gap-2">
          <span className="truncate text-[13px] font-medium">{investment.label}</span>
          <Badge variant="type">{kindLabel(investment.kind)}</Badge>
        </div>
        <div className="adp-num mt-0.5 text-[11.5px] text-muted-foreground">
          valued {formatDay(investment.valued_on)}
          {investment.invested_amount ? (
            <> · paid {inr(num(investment.invested_amount))}</>
          ) : (
            <> · cost not recorded</>
          )}
        </div>
      </div>

      <div className="shrink-0 text-right">
        <div className="adp-num text-[13px] font-semibold">
          {inr(num(investment.current_value))}
        </div>
        {pnl !== null && pnlPct !== null ? (
          <div
            className={`adp-num text-[11.5px] ${
              pnl >= 0 ? "text-[var(--adp-good)]" : "text-[var(--adp-bad)]"
            }`}
          >
            {inrSigned(pnl)} ({pctSigned(pnlPct, 2)})
          </div>
        ) : (
          <div className="text-[11.5px] text-[var(--adp-faint)]">no return without a cost</div>
        )}
      </div>

      <div className="flex shrink-0 gap-1.5">
        <Button size="sm" variant="outline" onClick={onEdit}>
          Edit
        </Button>
        <Button
          size="sm"
          variant="destructive"
          onClick={onDelete}
          aria-label={`Remove ${investment.label}`}
        >
          Remove
        </Button>
      </div>
    </li>
  );
}

/**
 * The card itself, given its data.
 *
 * Split from the connected component so it can be rendered against a fixed
 * list: the provider walks the whole source just to exist, and this card's
 * behaviour has nothing to do with that.
 */
export function ManualInvestmentsCard({
  investments,
  loading,
  note,
  error,
  onChanged,
}: {
  investments: ManualInvestment[];
  loading: boolean;
  /** The backend's own reason the list is empty (no database). Disables writes. */
  note: string | null;
  error: string | null;
  onChanged: () => Promise<void> | void;
}) {
  const [adding, setAdding] = useState(false);
  const [editing, setEditing] = useState<ManualInvestment | null>(null);
  const [removing, setRemoving] = useState<ManualInvestment | null>(null);

  // The formatters read the privacy flag at module scope; this tells React to
  // paint again when it flips.
  useAmountsHidden();

  // A backend with no database answers the read with a note and refuses the
  // write with a 503: an enabled Add button would invite a dialog that cannot
  // accept anything.
  const writable = note === null;
  const total = investments.reduce(
    (sum, investment) => sum + (num(investment.current_value) ?? 0),
    0,
  );

  return (
    <Card>
      <div className="flex flex-wrap items-start justify-between gap-3">
        <CardHead title="Other investments — manual" desc={PROVENANCE} />
        <Button
          size="sm"
          variant="accent"
          onClick={() => setAdding(true)}
          disabled={!writable}
          title={writable ? undefined : note ?? undefined}
        >
          Add investment
        </Button>
      </div>

      {note ? (
        <div className="mb-3 text-xs text-muted-foreground">
          {note} Adding one is switched off until then — a record of your money must be
          saved somewhere durable or not accepted at all.
        </div>
      ) : null}

      {error ? (
        <EmptyCallout icon="!">{error}</EmptyCallout>
      ) : loading && investments.length === 0 ? (
        <div className="py-1.5 text-[13px] text-muted-foreground">
          Reading your investments…
        </div>
      ) : investments.length === 0 ? (
        <EmptyCallout icon="₹">
          <b className="font-semibold text-foreground">Nothing tracked by hand yet.</b> Got
          gold in a locker, shares nobody lists, a flat, an old EPF account? Add what IND
          Money cannot see and it counts beside everything else.
        </EmptyCallout>
      ) : (
        <>
          <ul className="m-0 list-none p-0">
            {investments.map((investment) => (
              <InvestmentRow
                key={investment.id}
                investment={investment}
                onEdit={() => setEditing(investment)}
                onDelete={() => setRemoving(investment)}
              />
            ))}
          </ul>
          <p className="mt-2 text-[11.5px] text-muted-foreground">{DOUBLE_COUNT_HINT}</p>
          <div className="mt-1.5 flex items-baseline justify-between gap-3 text-xs text-muted-foreground">
            <span>
              {investments.length} holding{investments.length === 1 ? "" : "s"} tracked here,
              added to your net worth
            </span>
            <span className="adp-num font-semibold text-foreground">{inr(total)}</span>
          </div>
        </>
      )}

      {adding ? (
        <InvestmentFormDialog
          open
          existing={null}
          onOpenChange={(next) => setAdding(next)}
          onSaved={onChanged}
        />
      ) : null}
      {editing ? (
        <InvestmentFormDialog
          open
          existing={editing}
          onOpenChange={(next) => (next ? undefined : setEditing(null))}
          onSaved={onChanged}
        />
      ) : null}
      <DeleteInvestmentDialog
        investment={removing}
        onOpenChange={(next) => (next ? undefined : setRemoving(null))}
        onDeleted={onChanged}
      />
    </Card>
  );
}

/** The card as the page uses it: everything from the provider, nothing fetched here. */
export function ManualInvestments() {
  const {
    investments,
    investmentsLoading,
    investmentsNote,
    investmentsError,
    refreshInvestments,
  } = usePortfolio();
  return (
    <ManualInvestmentsCard
      investments={investments}
      loading={investmentsLoading}
      note={investmentsNote}
      error={investmentsError}
      onChanged={refreshInvestments}
    />
  );
}
