"use client";

import { useEffect, useState } from "react";

import { getGoal, type GoalResponse, type GoalStatus } from "@/lib/api";
import { Badge, Card, CardHead, EmptyCallout } from "@/components/ui/adp";
import { Input } from "@/components/ui/input";
import { inr, num, pct } from "./format";
import { useAmountsHidden } from "./privacy";

/**
 * Goal (issue #58) — "this target by this year needs this much a month".
 *
 * The card is arithmetic, not advice: the run-rate comes from the backend's
 * projection walk over the reader's stated target, year and contribution, and
 * the corpus is the latest complete snapshot total on the Projection card's
 * basis (excluded holdings off, manual FDs on). Nothing here predicts a
 * return, ranks an instrument, or fills a missing history day.
 *
 * Three honesty rules shape the render:
 *
 * 1. **The corpus is labelled with its date**, and a stale, gappy or partial
 *    history is said out loud (the backend's `note`) rather than smoothed.
 * 2. **No corpus, no plan.** Without a snapshot the card says the corpus is
 *    unknown and shows no run-rate at all.
 * 3. **No contribution, no share.** The run-rate is still stated, but the
 *    "you're at Y%" line waits for a contribution to measure.
 */

const STATUS_LABEL: Record<GoalStatus, string> = {
  reached: "Already covered",
  on_track: "On track",
  short: "Below the run-rate",
  unreachable: "Cannot close in time",
  unknown: "Corpus unknown",
};

const STATUS_BADGE: Record<GoalStatus, "good" | "warn" | "soon"> = {
  reached: "good",
  on_track: "good",
  short: "warn",
  unreachable: "warn",
  unknown: "soon",
};

export function Goal() {
  const [target, setTarget] = useState("");
  const [year, setYear] = useState(String(new Date().getFullYear() + 10));
  const [monthly, setMonthly] = useState("");
  const [data, setData] = useState<GoalResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  // Re-render when the eye button flips: the formatters mask themselves, but
  // nothing else here is a function of the flag.
  useAmountsHidden();

  const targetValue = num(target);
  const yearValue = year.trim() === "" ? null : Number(year);
  const monthlyValue = monthly.trim() === "" ? null : num(monthly);
  const monthlyInvalid = monthly.trim() !== "" && monthlyValue === null;
  const canAsk =
    targetValue !== null &&
    targetValue > 0 &&
    yearValue !== null &&
    Number.isInteger(yearValue) &&
    !monthlyInvalid;

  useEffect(() => {
    if (!canAsk || targetValue === null || yearValue === null) return;
    const controller = new AbortController();
    setLoading(true);
    setError(null);
    getGoal(
      {
        target_amount: String(targetValue),
        target_year: yearValue,
        ...(monthlyValue !== null
          ? { monthly_contribution: String(monthlyValue) }
          : {}),
      },
      controller.signal,
    )
      .then((payload) => {
        setData(payload);
        setLoading(false);
      })
      .catch((err: Error) => {
        if (err.name === "AbortError") return;
        setError(err.message);
        setLoading(false);
      });
    return () => controller.abort();
  }, [canAsk, targetValue, yearValue, monthlyValue]);

  const corpus = data ? num(data.corpus.value) : null;
  const required = data ? num(data.required_monthly) : null;
  const progress = data ? num(data.progress_pct) : null;
  const runRate = data ? num(data.run_rate_pct) : null;
  const projected = data ? num(data.projected_value) : null;
  const assumedGrowth = data ? num(data.assumptions.cagr_pct) ?? 0 : 0;

  return (
    <Card>
      <div className="flex flex-wrap items-start justify-between gap-3">
        <CardHead
          title="Goal"
          desc="Arithmetic toward a target · not a forecast"
        />
        {loading ? (
          <span className="text-xs text-[var(--adp-faint)]" role="status">
            Updating…
          </span>
        ) : null}
      </div>

      <div className="mb-3 flex flex-wrap items-end gap-x-5 gap-y-3">
        <div>
          <label
            htmlFor="goal-target"
            className="mb-1 block text-[11.5px] font-medium text-muted-foreground"
          >
            Target amount
          </label>
          <Input
            id="goal-target"
            type="number"
            min={0}
            step={1000}
            inputMode="numeric"
            placeholder="e.g. 20000000"
            value={target}
            onChange={(event) => setTarget(event.target.value)}
            className="adp-num h-8 w-36 text-xs"
          />
        </div>
        <div>
          <label
            htmlFor="goal-year"
            className="mb-1 block text-[11.5px] font-medium text-muted-foreground"
          >
            By year
          </label>
          <Input
            id="goal-year"
            type="number"
            min={new Date().getFullYear()}
            max={new Date().getFullYear() + 40}
            step={1}
            inputMode="numeric"
            value={year}
            onChange={(event) => setYear(event.target.value)}
            className="adp-num h-8 w-24 text-xs"
          />
        </div>
        <div>
          <label
            htmlFor="goal-monthly"
            className="mb-1 block text-[11.5px] font-medium text-muted-foreground"
          >
            Monthly contribution (optional)
          </label>
          <Input
            id="goal-monthly"
            type="number"
            min={0}
            step={500}
            inputMode="numeric"
            placeholder="e.g. 10000"
            value={monthly}
            onChange={(event) => setMonthly(event.target.value)}
            className="adp-num h-8 w-32 text-xs"
          />
        </div>
      </div>

      {error ? (
        <EmptyCallout icon="!">{error}</EmptyCallout>
      ) : !canAsk ? (
        <EmptyCallout icon="◎">
          Set a target amount and the year you need it by to see the arithmetic.
        </EmptyCallout>
      ) : !data ? (
        <div className="py-2 text-[13px] text-muted-foreground">Working out the plan…</div>
      ) : (
        <>
          <div className="mb-2 flex flex-wrap items-center gap-2">
            <Badge variant={STATUS_BADGE[data.status]}>{STATUS_LABEL[data.status]}</Badge>
            {data.corpus.partial ? (
              <Badge variant="warn">Latest snapshot partial · skipped</Badge>
            ) : null}
            {data.corpus.as_of ? (
              <span className="text-xs text-[var(--adp-faint)]">
                corpus as of {data.corpus.as_of}
              </span>
            ) : null}
          </div>

          {corpus === null ? (
            <EmptyCallout icon="◌">
              {data.note ??
                "No snapshot has been captured yet, so there is no corpus to measure this goal against."}
            </EmptyCallout>
          ) : (
            <>
              <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
                <span className="adp-num text-2xl font-semibold tracking-[-0.02em]">
                  {required === null ? "No run-rate to state" : `${inr(required)}/month`}
                </span>
                <span className="text-xs text-muted-foreground">
                  to reach {inr(targetValue)} by {data.goal.target_year}
                </span>
              </div>

              <div className="mt-1 text-xs text-muted-foreground">
                {assumedGrowth === 0
                  ? `Assumes 0% growth: the gap to the target spread evenly over the ${data.goal.months} months left.`
                  : `Assumes ${data.assumptions.cagr_pct}% growth a year over the ${data.goal.months} months left.`}
              </div>

              <div className="mt-1 flex flex-wrap gap-x-2 text-xs text-[var(--adp-faint)]">
                <span className="adp-num">{inr(corpus)} corpus</span>
                <span aria-hidden>·</span>
                <span className="adp-num">{pct(progress)} of the target</span>
              </div>

              {progress !== null ? (
                <div
                  className="mt-2 h-1.5 w-full overflow-hidden rounded-full bg-[var(--adp-track)]"
                  aria-hidden
                >
                  <div
                    className="h-full rounded-full bg-[var(--adp-accent)]"
                    style={{ width: `${Math.min(100, Math.max(0, progress))}%` }}
                  />
                </div>
              ) : null}

              <div className="mt-2 text-[13px] leading-relaxed">
                {runRate !== null ? (
                  <>
                    You&apos;re at <b className="adp-num">{pct(runRate)}</b> of that
                    run-rate with {inr(monthlyValue)}/month.
                  </>
                ) : monthlyValue === null ? (
                  <>
                    Add a monthly contribution above to see what share of the
                    run-rate you cover.
                  </>
                ) : (
                  <>Nothing more is needed each month to reach this target.</>
                )}
              </div>

              {projected !== null && required !== null ? (
                <div className="mt-1 text-xs text-[var(--adp-faint)]">
                  {monthlyValue === null
                    ? `Your corpus alone would reach ${inr(projected)} by ${data.goal.target_year}.`
                    : `At ${inr(monthlyValue)}/month, the same walk reaches ${inr(projected)} by ${data.goal.target_year}.`}
                </div>
              ) : null}
            </>
          )}

          {data.note && corpus !== null ? (
            <div className="mt-2 text-[11.5px] leading-relaxed text-[var(--adp-faint)]">
              {data.note}
            </div>
          ) : null}
          <div className="mt-1.5 text-[11.5px] leading-relaxed text-[var(--adp-faint)]">
            {data.label} No return is assumed unless one is stated, and the corpus
            is the latest complete daily snapshot (excluded holdings left out,
            manual FDs added), not a live price.
          </div>
        </>
      )}
    </Card>
  );
}
