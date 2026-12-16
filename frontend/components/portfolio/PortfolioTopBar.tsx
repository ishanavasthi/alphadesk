"use client";

import Link from "next/link";
import { useState } from "react";

import { AppNav } from "@/components/shell/AppNav";
import { UnlinkDialog } from "@/components/portfolio/UnlinkDialog";
import { UserMenu } from "@/components/UserMenu";
import type { PortfolioSummary } from "@/lib/api";
import { PRODUCT_NAV_LINKS } from "./pageLinks";
import { PrivacyToggle } from "./PrivacyToggle";
import { ThemeToggle } from "./ThemeToggle";
import { Button, Chip } from "@/components/ui/adp";

const LINK_LABEL: Record<PortfolioSummary["link_health"], { text: string; ok: boolean }> = {
  linked: { text: "IND Money · linked", ok: true },
  expiring: { text: "IND Money · renewing", ok: false },
  needs_relink: { text: "IND Money · relink needed", ok: false },
  // The chip states the next step, not just the diagnosis: a dead grant has
  // nothing worth disconnecting, so the only useful press is a fresh OAuth
  // start that overwrites it (issue #80).
  revoked: { text: "IND Money · reconnect", ok: false },
};

/**
 * States whose stored grant is dead: pressing the chip reconnects.
 *
 * `needs_relink` (no usable credential, or a row we cannot decrypt) has the
 * same remedy as an explicit revocation, so it gets the same one press.
 */
function isDeadLink(health: PortfolioSummary["link_health"] | null): boolean {
  return health === "revoked" || health === "needs_relink";
}

/** What the Capture button is currently saying. */
export type CaptureState =
  | "idle"
  | "busy"
  | "done"
  | "existing"
  /** Today's earlier reading was replaced with a fresh one. */
  | "replaced"
  /** A capture this page did not start is already running — nothing failed. */
  | "in_flight"
  | "failed";

const CAPTURE_LABEL: Record<CaptureState, string> = {
  idle: "Capture snapshot",
  busy: "Capturing…",
  done: "Captured",
  existing: "Already captured today",
  replaced: "Snapshot replaced",
  in_flight: "Capturing in background…",
  failed: "Capture failed",
};

const CAPTURE_TITLE: Record<CaptureState, string> = {
  idle:
    "Take today's snapshot now. Idempotent — a day that already has one is left alone.",
  busy: "Reading every bucket the snapshot reports, paced against the source's rate limit.",
  done: "Today's snapshot is stored.",
  existing:
    "Today already has a snapshot. You can replace it with a fresh reading — useful after refreshing a stale balance in the IND Money app.",
  replaced: "Today's snapshot now holds the fresh reading.",
  in_flight:
    "A capture for today was already running — opening this page starts one when the day is missing. It will finish on its own.",
  failed: "The source could not be read. Tonight's scheduled run will try again.",
};

/**
 * The surface's own top bar (`a-shadcn.html` / `a2-overview.html`).
 *
 * "Capture snapshot" is live as of S1. It is idempotent by construction — a day
 * that already has a row answers `already_captured` — so the honest label for a
 * second press is "already captured today", not a spinner that pretends to have
 * done something.
 *
 * "Refresh" carries a visible cooldown: one press re-walks every holdings
 * bucket, so the countdown shows the reader why the button is asleep rather than
 * letting them spend the source's rate limit discovering it.
 */
export function PortfolioTopBar({
  linkHealth,
  demo,
  onRefresh,
  refreshing,
  updating = false,
  cooldown,
  onCapture,
  captureState = "idle",
  onReconnect,
}: {
  linkHealth: PortfolioSummary["link_health"] | null;
  demo: boolean;
  onRefresh: () => void;
  refreshing: boolean;
  /** Replace a revoked / unreadable link; starts OAuth, never unlinks first. */
  onReconnect: () => void;
  /**
   * A revalidation is in flight behind the painted values (issue #78, phase 2).
   * Subtle on purpose: the numbers on screen are real, they are just being
   * re-read, and a spinner over them would say "empty" when nothing is.
   */
  updating?: boolean;
  /** Seconds left before another refresh is allowed; 0 means ready. */
  cooldown: number;
  onCapture: () => void;
  captureState?: CaptureState;
}) {
  const link = linkHealth ? LINK_LABEL[linkHealth] : null;
  const dead = isDeadLink(linkHealth);
  const [unlinking, setUnlinking] = useState(false);
  // min-height, not height: the actions wrap to a second row at 375px, and a
  // fixed 56px header would let them spill over the page title.
  return (
    <header className="mb-6 flex min-h-14 flex-wrap items-center gap-x-3 gap-y-2 border-b border-border py-2">
      {/* The dashboard overview *is* this surface's home, so the wordmark walks
          back to it from a drill-down rather than leaving the app. */}
      <Link href="/portfolio" className="font-semibold tracking-[-0.01em]">
        alpha<b className="text-[var(--adp-accent)]">Desk</b>
      </Link>
      {/* Replaces the static "/ Portfolio" breadcrumb: the same "you are here",
          but the Lab is one click away instead of a typed URL. */}
      <AppNav links={PRODUCT_NAV_LINKS} className="text-[13px]" />
      <span className="flex-1" />
      {updating && !refreshing ? (
        <span
          className="flex items-center gap-1.5 text-xs text-muted-foreground"
          aria-live="polite"
        >
          <span
            className="h-1.5 w-1.5 animate-pulse rounded-full bg-[var(--adp-accent)]"
            aria-hidden
          />
          updating…
        </span>
      ) : null}
      <PrivacyToggle />
      <ThemeToggle />
      <Button
        variant="outline"
        size="sm"
        onClick={onRefresh}
        disabled={refreshing || cooldown > 0}
        title={
          cooldown > 0 && !refreshing
            ? "A refresh re-reads every bucket from the source, which rate-limits per minute. Ready again shortly."
            : undefined
        }
      >
        ↺{" "}
        {refreshing ? "Refreshing…" : cooldown > 0 ? `Refresh · ${cooldown}s` : "Refresh"}
      </Button>
      <Button
        variant="outline"
        size="sm"
        onClick={onCapture}
        disabled={captureState === "busy"}
        title={CAPTURE_TITLE[captureState]}
      >
        ◫ {CAPTURE_LABEL[captureState]}
      </Button>
      {/* The link chip is also where the link is acted on. A live link is
          *ended* there (issue #13) — the status the reader is already looking at
          is the obvious place to press to disconnect. A dead link is the
          opposite: there is nothing to disconnect, so the same press starts a
          fresh authorization and the callback overwrites the row (issue #80),
          instead of forcing remove-then-add. */}
      {link ? (
        <button
          type="button"
          onClick={() => (dead ? onReconnect() : setUnlinking(true))}
          title={
            dead
              ? "Reconnect IND Money"
              : "Disconnect IND Money from AlphaDesk"
          }
          className="rounded-full focus:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          <Chip tone={link.ok ? "ok" : "warn"}>{link.text}</Chip>
        </button>
      ) : null}
      {/* Only a live link can be disconnected here; a dead one never opens the
          unlink dialog, whose copy would be asking to remove what is gone. */}
      <UnlinkDialog
        open={unlinking && !dead}
        onOpenChange={setUnlinking}
        // The next summary read answers `not_linked`, which is what puts the
        // Connect gate back up in place of the dashboard.
        onUnlinked={onRefresh}
      />
      {demo ? <Chip>Demo data</Chip> : null}
      {/* "Who are you" — the same flag-gated Clerk slot the Lab bar carries, so
          signing out and "Delete my data" are reachable without leaving the
          dashboard. Renders (and downloads) nothing when the flag is off. */}
      <UserMenu />
    </header>
  );
}
