"use client";

import { useEffect, useMemo, useState, type ReactNode } from "react";
import {
  ComposedChart,
  Line,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

import { getProjection, type ProjectionResponse } from "@/lib/api";
import { Button, Card, CardHead, EmptyCallout } from "@/components/ui/adp";
import { Input } from "@/components/ui/input";
import { inr, inrSigned, lakh, num } from "./format";
import { useAmountsHidden } from "./privacy";

/**
 * Projection (issue #57) — scenario arithmetic on the reader's assumptions.
 *
 * The card exists to answer "what if?" without ever pretending to know. Every
 * number it draws is the backend's deterministic computation from three inputs
 * the reader chose (an annual assumption, a monthly contribution, a horizon)
 * and the corpus the summary already reported. There is no model in this loop,
 * no instrument is named, and the framing line stays on the card whether or not
 * the request has come back.
 *
 * The dashed line is the honest baseline: what the same corpus plus the same
 * contributions would be with **no** return at all. The gap between the two is
 * the entire assumed growth, which is exactly the part a reader should treat
 * as a what-if rather than a plan.
 *
 * Contributions are a flat monthly amount for now. They are not yet wired to
 * the reader's actual SIP flows (that needs the flow series from the flow-aware
 * work), and the card says so rather than implying they are.
 */

const CAGR_CHOICES = [8, 12, 15] as const;
const HORIZONS = [5, 10, 20, 30] as const;

interface Row {
  year: number;
  /** Projected corpus at the end of the year. */
  value: number;
  /** Corpus + contributions by then: the no-return baseline. */
  putIn: number;
}

function toRows(payload: ProjectionResponse | null, corpus: number): Row[] {
  if (!payload) return [];
  const rows: Row[] = [];
  for (const point of payload.series) {
    const value = num(point.value);
    const contributed = num(point.contributed);
    if (value === null || contributed === null) continue;
    rows.push({ year: point.year, value, putIn: corpus + contributed });
  }
  return rows;
}

function ProjectionTooltip({
  active,
  payload,
}: {
  active?: boolean;
  payload?: Array<{ payload: Row }>;
}) {
  if (!active || !payload?.length) return null;
  const row = payload[0].payload;
  return (
    <div className="adp-num rounded-md bg-[var(--adp-tooltip-bg)] px-2.5 py-1.5 text-xs text-[var(--adp-tooltip-ink)]">
      <div>{row.year === 0 ? "Today" : `Year ${row.year}`}</div>
      <div>
        Projected <b>{inr(row.value)}</b>
      </div>
      <div className="opacity-80">Put in {inr(row.putIn)}</div>
    </div>
  );
}

function ChoiceButton({
  active,
  onClick,
  children,
}: {
  active: boolean;
  onClick: () => void;
  children: ReactNode;
}) {
  return (
    <Button
      variant={active ? "primary" : "outline"}
      size="sm"
      aria-pressed={active}
      onClick={onClick}
    >
      {children}
    </Button>
  );
}

export function Projection({ corpus }: { corpus: number | null }) {
  const [cagr, setCagr] = useState<number>(12);
  const [monthly, setMonthly] = useState<string>("10000");
  const [years, setYears] = useState<number>(10);
  const [data, setData] = useState<ProjectionResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  // Re-render when the eye button flips: the formatters mask themselves, but
  // nothing here is otherwise a function of the flag.
  useAmountsHidden();

  const monthlyValue = num(monthly);

  useEffect(() => {
    if (corpus === null || monthlyValue === null) return;
    const controller = new AbortController();
    setLoading(true);
    setError(null);
    getProjection(
      {
        corpus: String(corpus),
        cagr_pct: String(cagr),
        monthly_contribution: String(monthlyValue),
        years,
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
  }, [corpus, cagr, monthlyValue, years]);

  const rows = useMemo(() => toRows(data, corpus ?? 0), [data, corpus]);
  const last = rows.length ? rows[rows.length - 1] : null;

  return (
    <Card>
      <div className="flex flex-wrap items-start justify-between gap-3">
        <CardHead
          title="Projection"
          desc="Scenario arithmetic on your assumptions · not a forecast"
        />
        {loading ? (
          <span className="text-xs text-[var(--adp-faint)]" role="status">
            Updating…
          </span>
        ) : null}
      </div>

      {corpus === null ? (
        <EmptyCallout icon="◌">
          No current value has been reported yet, so there is nothing to project
          from. The card fills in once the summary has a corpus.
        </EmptyCallout>
      ) : (
        <>
          <div className="mb-3 flex flex-wrap items-end gap-x-5 gap-y-3">
            <div>
              <div className="mb-1 text-[11.5px] font-medium text-muted-foreground">
                Assumed return, per year
              </div>
              <div className="flex gap-1.5">
                {CAGR_CHOICES.map((choice) => (
                  <ChoiceButton
                    key={choice}
                    active={cagr === choice}
                    onClick={() => setCagr(choice)}
                  >
                    {choice}%
                  </ChoiceButton>
                ))}
              </div>
            </div>
            <div>
              <label
                htmlFor="projection-monthly"
                className="mb-1 block text-[11.5px] font-medium text-muted-foreground"
              >
                Monthly contribution
              </label>
              <Input
                id="projection-monthly"
                type="number"
                min={0}
                step={500}
                inputMode="numeric"
                value={monthly}
                onChange={(event) => setMonthly(event.target.value)}
                className="adp-num h-8 w-32 text-xs"
              />
            </div>
            <div>
              <div className="mb-1 text-[11.5px] font-medium text-muted-foreground">
                Horizon
              </div>
              <div className="flex gap-1.5">
                {HORIZONS.map((choice) => (
                  <ChoiceButton
                    key={choice}
                    active={years === choice}
                    onClick={() => setYears(choice)}
                  >
                    {choice}y
                  </ChoiceButton>
                ))}
              </div>
            </div>
          </div>

          {error ? (
            <EmptyCallout icon="!">{error}</EmptyCallout>
          ) : last ? (
            <>
              <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
                <span className="adp-num text-2xl font-semibold tracking-[-0.02em]">
                  {inr(last.value)}
                </span>
                <span className="text-xs text-muted-foreground">
                  in {last.year} year{last.year === 1 ? "" : "s"} at {cagr}% a year
                </span>
              </div>
              <div className="mt-0.5 flex flex-wrap gap-x-2 text-xs text-[var(--adp-faint)]">
                <span className="adp-num">{inr(last.putIn)} put in</span>
                <span aria-hidden>·</span>
                <span className="adp-num">
                  {inrSigned(last.value - last.putIn)} assumed growth
                </span>
              </div>

              <div className="mt-3 h-[180px] w-full">
                <ResponsiveContainer width="100%" height="100%">
                  <ComposedChart
                    data={rows}
                    margin={{ top: 8, right: 10, bottom: 0, left: 0 }}
                  >
                    <XAxis
                      dataKey="year"
                      tickLine={false}
                      axisLine={false}
                      tick={{ fontSize: 11 }}
                      tickFormatter={(year: number) => (year === 0 ? "now" : `${year}y`)}
                    />
                    <YAxis
                      width={54}
                      tickLine={false}
                      axisLine={false}
                      tick={{ fontSize: 11 }}
                      tickFormatter={(value: number) => lakh(value)}
                    />
                    <Tooltip
                      content={<ProjectionTooltip />}
                      cursor={{ stroke: "var(--adp-faint)", strokeDasharray: "3 3" }}
                    />
                    {/* What was put in, at no return at all. */}
                    <Line
                      type="linear"
                      dataKey="putIn"
                      stroke="var(--adp-faint)"
                      strokeWidth={1.5}
                      strokeDasharray="4 3"
                      dot={false}
                      isAnimationActive={false}
                    />
                    {/* The assumed-growth line: the same walk plus the return. */}
                    <Line
                      type="linear"
                      dataKey="value"
                      stroke="var(--adp-accent)"
                      strokeWidth={2}
                      dot={false}
                      isAnimationActive={false}
                    />
                  </ComposedChart>
                </ResponsiveContainer>
              </div>

              <div className="mt-2 text-[11.5px] leading-relaxed text-[var(--adp-faint)]">
                <span className="mr-2 inline-flex items-center gap-1.5">
                  <span
                    className="inline-block h-0.5 w-4 rounded bg-[var(--adp-accent)]"
                    aria-hidden
                  />
                  with the assumed return
                </span>
                <span className="inline-flex items-center gap-1.5">
                  <span
                    className="inline-block h-0.5 w-4 rounded border-t border-dashed border-[var(--adp-faint)]"
                    aria-hidden
                  />
                  contributions only
                </span>
              </div>
              <div className="mt-1.5 text-[11.5px] leading-relaxed text-[var(--adp-faint)]">
                {data?.label ??
                  "Scenario arithmetic on the assumptions you chose — not an AI prediction of returns, and not investment advice."}{" "}
                Contributions are a flat monthly amount for now, not your actual
                SIP flows.
              </div>
            </>
          ) : (
            <div className="py-2 text-[13px] text-muted-foreground">
              Working out the series…
            </div>
          )}
        </>
      )}
    </Card>
  );
}
