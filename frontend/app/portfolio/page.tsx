"use client";

import { AiOverview } from "@/components/portfolio/AiOverview";
import { AllocationBars, AllocationBarsSkeleton } from "@/components/portfolio/AllocationBars";
import { AllocationTargets } from "@/components/portfolio/AllocationTargets";
import { CapStrip } from "@/components/portfolio/CapStrip";
import { Greeting } from "@/components/portfolio/Greeting";
import { Goal } from "@/components/portfolio/Goal";
import { ManualFds } from "@/components/portfolio/ManualFds";
import { ManualInvestments } from "@/components/portfolio/ManualInvestments";
import { NetWorthTrend } from "@/components/portfolio/NetWorthTrend";
import { Projection } from "@/components/portfolio/Projection";
import { TopMovers } from "@/components/portfolio/TopMovers";
import { usePortfolio } from "@/components/portfolio/PortfolioProvider";
import { StalenessBanner } from "@/components/portfolio/StalenessBanner";
import { StatCards } from "@/components/portfolio/StatCards";
import { adjustedNetWorth } from "@/components/portfolio/exclusions";
import { num, typeLabel } from "@/components/portfolio/format";
import { Badge, Button, Card, CardHead, SurfaceFooter } from "@/components/ui/adp";
import { RateLimitedNotice } from "@/components/portfolio/states";

/**
 * `/portfolio` — Overview, the dashboard's landing page.
 *
 * Implements `docs/design/a-shadcn.html` (with the top-bar actions from
 * `a2-overview.html`). Everything it draws comes from `usePortfolio()`: the load,
 * the gates and the refresh/capture actions all live in the route layout, which
 * survives navigation to Holdings and Performance. This file is the answer to
 * "what does the reader see first" and nothing else.
 */
export default function PortfolioOverviewPage() {
  const {
    summary,
    demo,
    history,
    lastCapturedAt,
    holdings,
    loadingHoldings,
    throttle,
    sectorType,
    sectorSource,
    sectorError,
    sectorLoading,
    chooseSector,
    drillTypes,
    overview,
    setOverview,
    manual,
    manualInvestments,
    adjusted,
    exclusionsVersion,
  } = usePortfolio();

  // Issue #79: the whole-portfolio sector aggregate rides the snapshot, and the
  // source can report none for it while the per-asset-type breakdown tool has
  // plenty. Saying "No buckets reported." there reads as "you own nothing
  // sectorable", so the card names the limitation instead when it can.
  const wholeSectorMissing =
    sectorType === null && sectorSource.length === 0 && drillTypes.length > 0;

  return (
    <>
      <Greeting asOf={summary.as_of} pnl={num(adjusted.summary.pnl)} demo={demo} />

      {/* Above the numbers on purpose: if the history has stopped accruing, the
          reader needs to know that before they read a trend line drawn from it. */}
      <StalenessBanner lastCapturedAt={lastCapturedAt} />

      {throttle !== null ? (
        <div className="mb-4">
          <RateLimitedNotice retryAfter={throttle} />
        </div>
      ) : null}

      <StatCards
        summary={summary}
        holdingsCount={holdings.length}
        countIsPartial={loadingHoldings}
        holdingsHref="/portfolio/holdings"
        manual={manual}
        manualInvestments={manualInvestments}
        excluded={adjusted}
      />

      {/* AI overview (card A1). Streams its own metrics + narrative and degrades
          to "AI overview unavailable" on its own — it never blocks the rest of
          the dashboard, and every number here renders with or without the model.
          A completed run is kept in the layout's state and handed back as
          `cached`, so walking to Holdings and back re-reads it instead of paying
          five agents to re-say it. Regenerate still runs a fresh one. */}
      <AiOverview cached={overview} onComplete={setOverview} />

      <div className="mt-4 grid gap-4 lg:grid-cols-[2fr_1fr]">
        <NetWorthTrend
          points={history}
          lastCapturedAt={lastCapturedAt}
          headLink={{ href: "/portfolio/performance", label: "Full history →" }}
        />
        <Card>
          <CardHead title="Market cap mix" desc="Equity holdings by cap band" />
          <CapStrip slices={summary.by_market_cap} />
        </Card>
      </div>

      {/* Directly under the trend line, per card B8: the line says the total
          moved, this says which holdings moved it. It reads the same captured
          snapshots and makes no fresh source call. */}
      <div className="mt-4">
        <TopMovers refreshKey={exclusionsVersion} />
      </div>

      {/* Scenario arithmetic, below the measured history: the trend says what
          happened, this says what the reader's own assumptions would do next.
          It is labelled as arithmetic on the card, names no instrument, and
          its contributions are a flat monthly input until the flow series
          exists. */}
      <div className="mt-4">
        <Projection corpus={adjustedNetWorth(adjusted, manual, manualInvestments)} />
      </div>

      {/* The same walk pointed at a target and a year instead of a horizon:
          the projection says what the assumptions produce, this says what a
          goal needs. Its corpus is the latest complete snapshot total on the
          same basis as the projection's (exclusions off, manual FDs and investments on),
          dated on the card, and it says `unknown` rather than planning from
          nothing. */}
      <div className="mt-4">
        <Goal />
      </div>

      {/* Below the movers, per card B10: everything above this line is the
          source's reading of your accounts, and everything in this card is a
          deposit you told AlphaDesk about yourself. The caption in its header
          keeps that distinction visible wherever the card is read. */}
      <div className="mt-4">
        <ManualFds />
      </div>

      {/* The rest of the user-supplied holdings (issue #55): same rule as the
          FD card above it, same caption in the header. */}
      <div className="mt-4">
        <ManualInvestments />
      </div>

      <div className="mt-4 grid gap-4 lg:grid-cols-2">
        <Card>
          <CardHead
            title="Allocation by asset type"
            desc={
              adjusted.removedCount > 0
                ? "Share of current value · excluded holdings left out"
                : "Share of current value"
            }
          />
          <AllocationBars slices={adjusted.summary.by_asset_type} labelMode="type" />
        </Card>
        <Card>
          <CardHead
            title="Allocation by sector"
            desc={
              sectorType
                ? `Within ${typeLabel(sectorType)} · fetched on demand`
                : wholeSectorMissing
                  ? "Whole portfolio · no sector breakdown reported"
                  : "Whole portfolio, as the snapshot reports it"
            }
          />
          <div className="mb-3 flex flex-wrap gap-1.5">
            <Button
              variant={sectorType === null ? "primary" : "outline"}
              size="sm"
              onClick={() => chooseSector(null)}
            >
              Whole portfolio
            </Button>
            {drillTypes.map((type) => (
              <Button
                key={type}
                variant={sectorType === type ? "primary" : "outline"}
                size="sm"
                onClick={() => chooseSector(type)}
              >
                {typeLabel(type)}
              </Button>
            ))}
          </div>
          {sectorError ? (
            <div className="mb-2 text-xs text-muted-foreground">{sectorError}</div>
          ) : null}
          {sectorLoading ? (
            <AllocationBarsSkeleton />
          ) : (
            <AllocationBars
              slices={sectorSource}
              empty={
                wholeSectorMissing
                  ? "The source reports no whole-portfolio sector breakdown. Pick an asset type above to see its sectors."
                  : undefined
              }
            />
          )}
        </Card>
      </div>

      {/* Right under the allocation it talks about: the mix the reader chose,
          compared with the latest captured day. Reads only Postgres -- no
          source call -- and a partial day is never alerted on. */}
      <div className="mt-4">
        <AllocationTargets />
      </div>

      {demo ? (
        <div className="mt-4">
          <Badge variant="warn">
            Synthetic data — every name, value and identifier below is invented.
          </Badge>
        </div>
      ) : null}

      <SurfaceFooter demo={demo} />
    </>
  );
}
