import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";

/**
 * The instant paint and its revalidation (issue #15).
 *
 * Navigating away from `/portfolio` and back unmounts the layout that holds the
 * provider, so the dashboard used to start from nothing every time: a spinner,
 * then a full walk of every bucket the portfolio has. The provider now keeps the
 * last successful load at module scope and repaints it on mount.
 *
 * Three properties make that safe rather than merely fast, and they are what is
 * pinned here:
 *
 * 1. **The paint is immediate** — the remembered reading is on screen in the
 *    first render, before any request resolves.
 * 2. **It is revalidated, and cheaply.** The summary is re-read; the expensive
 *    bucket walk is skipped only while the source's own `as_of` says nothing has
 *    moved.
 * 3. **A gate beats the memory.** If revalidation says this reader may not see
 *    the portfolio, the store is dropped and the gate renders — a signed-out tab
 *    must never keep showing the previous session's holdings.
 */

vi.mock("@/lib/auth", async () => {
  const actual = await vi.importActual<typeof import("@/lib/auth")>("@/lib/auth");
  return { ...actual, AUTH_ENABLED: true };
});

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return {
    ...actual,
    getPortfolioSummary: vi.fn(),
    getPortfolioHistory: vi.fn(),
    getPortfolioHoldings: vi.fn(),
    getPortfolioHoldingsAll: vi.fn(),
    getPortfolioAllocation: vi.fn(),
    capturePortfolioSnapshot: vi.fn(),
    startAuthLogin: vi.fn(),
    // Card B10's list read. Stubbed empty: these suites are about the source
    // walk, and an unmocked call would reach for a backend that is not there.
    listFds: vi.fn(async () => ({ fds: [], note: null })),
  };
});

import {
  PortfolioProvider,
  resetPortfolioMemory,
  usePortfolio,
} from "@/components/portfolio/PortfolioProvider";
import {
  PortfolioError,
  getPortfolioHistory,
  getPortfolioHoldingsAll,
  getPortfolioSummary,
} from "@/lib/api";
import {
  IDENTITY_TIMEOUT_MS,
  setIdentitySnapshot,
  setSessionTokenGetter,
} from "@/lib/auth";

const slice = (label: string, assetType: string, value: string) => ({
  label,
  asset_type: assetType,
  asset_type_raw: assetType,
  invested_amount: null,
  current_value: value,
  pnl: null,
  pnl_pct: null,
  weight_pct: "100.0",
  us_exposure: false,
  currency: "INR",
});

/** One bucket, so a full walk is a single call and the test stays quick. */
const summaryAt = (asOf: string, netWorth: string) => ({
  user_id: "local",
  source: "stub",
  as_of: asOf,
  currency: "INR",
  net_worth: netWorth,
  current_value: netWorth,
  invested_total: null,
  liabilities_total: "0.0",
  pnl: null,
  pnl_pct: null,
  by_asset_type: [slice("MF", "MF", netWorth)],
  by_asset_class: [],
  by_sector: [],
  by_market_cap: [],
  link_health: "linked" as const,
  last_captured_at: null,
});

const FIRST = summaryAt("2026-08-16T09:30:00+00:00", "1000000.0");

/** What the provider is holding, printed so the DOM can be asserted on. */
function Probe() {
  const { summary, buckets, loadingHoldings, revalidating, refresh } = usePortfolio();
  return (
    <div>
      worth:{summary.net_worth} buckets:{buckets.length}{" "}
      {loadingHoldings ? "walking" : "idle"} {revalidating ? "updating" : "settled"}
      <button type="button" onClick={refresh}>
        refresh
      </button>
    </div>
  );
}

const mount = () =>
  render(
    <PortfolioProvider>
      <Probe />
    </PortfolioProvider>,
  );

/** Mount, and wait until the first load has finished its bucket walk. */
async function loadOnce() {
  const view = mount();
  await waitFor(() => expect(screen.getByText(/buckets:1 idle/)).toBeTruthy());
  return view;
}

beforeEach(() => {
  resetPortfolioMemory();
  // Identity is module state too: a case that signs a user in must not leak
  // into the next one. `null` is "no Clerk bridge", the default in these tests.
  setIdentitySnapshot(null);
  setSessionTokenGetter(null);
  vi.mocked(getPortfolioSummary).mockResolvedValue(FIRST as never);
  vi.mocked(getPortfolioHistory).mockResolvedValue({
    points: [],
    last_captured_at: null,
    days: 365,
    currency: "INR",
  } as never);
  vi.mocked(getPortfolioHoldingsAll).mockResolvedValue({
    buckets: [{ asset_type: "MF", status: "ok", holdings: [], retry_after: null }],
  } as never);
});

describe("instant paint from the last known load", () => {
  it("renders the remembered portfolio before anything resolves", async () => {
    (await loadOnce()).unmount();

    // The remount's summary never settles, so anything on screen can only have
    // come from the store.
    vi.mocked(getPortfolioSummary).mockReturnValue(new Promise(() => {}) as never);
    mount();

    expect(screen.getByText(/worth:1000000.0/)).toBeTruthy();
    expect(screen.queryByText("Reading your portfolio…")).toBeNull();
  });

  it("revalidates the summary but does not re-walk an unchanged one", async () => {
    (await loadOnce()).unmount();
    const walkedOnce = vi.mocked(getPortfolioHoldingsAll).mock.calls.length;

    await act(async () => {
      mount();
    });

    // The summary was re-read...
    expect(vi.mocked(getPortfolioSummary).mock.calls.length).toBe(2);
    // ...and it said nothing had moved, so the buckets were not fetched again.
    expect(vi.mocked(getPortfolioHoldingsAll).mock.calls.length).toBe(walkedOnce);
    expect(screen.getByText(/buckets:1/)).toBeTruthy();
  });

  it("re-walks the buckets when the source's reading has moved", async () => {
    (await loadOnce()).unmount();
    const walkedOnce = vi.mocked(getPortfolioHoldingsAll).mock.calls.length;

    vi.mocked(getPortfolioSummary).mockResolvedValue(
      summaryAt("2026-08-16T15:30:00+00:00", "1100000.0") as never,
    );
    mount();

    await waitFor(() =>
      expect(vi.mocked(getPortfolioHoldingsAll).mock.calls.length).toBe(walkedOnce + 1),
    );
    await waitFor(() => expect(screen.getByText(/worth:1100000.0/)).toBeTruthy());
  });

  it("drops the memory and renders the gate when revalidation is refused", async () => {
    (await loadOnce()).unmount();

    vi.mocked(getPortfolioSummary).mockRejectedValue(
      new PortfolioError(409, "not_linked", "No usable IND Money link."),
    );
    const gated = mount();
    await waitFor(() =>
      expect(screen.getByText("Link your IND Money account")).toBeTruthy(),
    );
    gated.unmount();

    // And the store really is gone: the next mount starts from the spinner, not
    // from holdings this reader is no longer entitled to.
    vi.mocked(getPortfolioSummary).mockReturnValue(new Promise(() => {}) as never);
    mount();
    expect(screen.getByText("Reading your portfolio…")).toBeTruthy();
  });
});

/**
 * The cold-load fixes (issue #78).
 *
 * A sign-out/sign-in round trip is a full page load, so module memory is gone.
 * What must not happen is that the *auth race* makes it worse: a fetch fired
 * before Clerk can mint a token used to get a 401 that wiped the memory and
 * retried nothing. These pin the three properties the fix is built on.
 */
describe("identity-aware cold load (issue #78)", () => {
  it("keeps the remembered portfolio when a pre-token 401 arrives", async () => {
    setIdentitySnapshot({ isLoaded: true, isSignedIn: true, userId: "user-1" });
    (await loadOnce()).unmount();

    // Clerk is loaded but cannot mint a token yet (the bridge effect that
    // registers the getter has not run), so the read goes out unauthenticated
    // and the backend answers 401. The read is held open so the assertion can
    // see the revalidating state before the 401 lands.
    setSessionTokenGetter(async () => null);
    let rejectSummary: (err: unknown) => void = () => {};
    vi.mocked(getPortfolioSummary).mockReturnValueOnce(
      new Promise((_, reject) => {
        rejectSummary = reject;
      }) as never,
    );

    const view = mount();
    await waitFor(() => expect(screen.getByText(/updating/)).toBeTruthy());
    await act(async () => {
      rejectSummary(new PortfolioError(401, "unauthorized", "Not signed in."));
    });
    await waitFor(() => expect(screen.getByText(/settled/)).toBeTruthy());

    // The 401 did not replace the dashboard with the gate...
    expect(screen.queryByText("Not signed in")).toBeNull();
    expect(screen.getByText(/worth:1000000.0/)).toBeTruthy();
    view.unmount();

    // ...and it did not wipe the memory either: the next mount paints it.
    vi.mocked(getPortfolioSummary).mockReturnValue(new Promise(() => {}) as never);
    mount();
    expect(screen.getByText(/worth:1000000.0/)).toBeTruthy();
  });

  it("waits for identity and retries once the token arrives", async () => {
    setIdentitySnapshot({ isLoaded: true, isSignedIn: true, userId: "user-1" });
    (await loadOnce()).unmount();

    // A remount while Clerk is still hydrating: no identity answer, no token.
    setIdentitySnapshot({ isLoaded: false, isSignedIn: false, userId: null });
    setSessionTokenGetter(async () => null);
    vi.mocked(getPortfolioSummary).mockClear();

    mount();
    // Nothing was asked of the backend on a guess...
    expect(vi.mocked(getPortfolioSummary)).not.toHaveBeenCalled();
    // ...and the remembered values are already on screen while we wait.
    expect(screen.getByText(/worth:1000000.0/)).toBeTruthy();

    // Clerk lands. The same effect re-runs, now with a token, and reads.
    setSessionTokenGetter(async () => "session-token");
    await act(async () => {
      setIdentitySnapshot({ isLoaded: true, isSignedIn: true, userId: "user-1" });
    });

    await waitFor(() =>
      expect(vi.mocked(getPortfolioSummary)).toHaveBeenCalledTimes(1),
    );
    // Let the retried load finish before the test ends.
    await waitFor(() => expect(screen.getByText(/settled/)).toBeTruthy());
  });

  it("gates on a confirmed sign-out without asking the backend", async () => {
    setIdentitySnapshot({ isLoaded: true, isSignedIn: true, userId: "user-1" });
    (await loadOnce()).unmount();

    vi.mocked(getPortfolioSummary).mockClear();
    setIdentitySnapshot({ isLoaded: true, isSignedIn: false, userId: null });
    mount();

    await waitFor(() => expect(screen.getByText("Not signed in")).toBeTruthy());
    // No request that could only fail: identity already answered.
    expect(vi.mocked(getPortfolioSummary)).not.toHaveBeenCalled();
    expect(screen.queryByText(/worth:1000000.0/)).toBeNull();
  });

  it("keeps the shell around the first-load skeleton", async () => {
    vi.mocked(getPortfolioSummary).mockReturnValue(new Promise(() => {}) as never);
    mount();

    // Not the bare centered line: the tabs and the status are both there.
    expect(screen.getByRole("link", { name: "Holdings" })).toBeTruthy();
    expect(screen.getByText("Reading your portfolio…")).toBeTruthy();
  });

  it("never sends fresh=1 on a remount", async () => {
    setIdentitySnapshot({ isLoaded: true, isSignedIn: true, userId: "user-1" });
    (await loadOnce()).unmount();

    await act(async () => {
      mount();
    });
    await waitFor(() => expect(screen.getByText(/settled/)).toBeTruthy());

    // A return to the surface re-reads normally; only Refresh bypasses the
    // backend's cache. And an unchanged `as_of` skips the holdings walk.
    const summaryCalls = vi.mocked(getPortfolioSummary).mock.calls;
    expect(summaryCalls).toHaveLength(2);
    expect(summaryCalls[1][1]).toBe(false);
    expect(vi.mocked(getPortfolioHoldingsAll)).toHaveBeenCalledTimes(1);
    expect(vi.mocked(getPortfolioHoldingsAll).mock.calls[0][1]).toBe(false);

    // The one action that may ask for `fresh=1` still does.
    fireEvent.click(screen.getByRole("button", { name: "refresh" }));
    await waitFor(() =>
      expect(vi.mocked(getPortfolioSummary).mock.calls.length).toBe(3),
    );
    expect(vi.mocked(getPortfolioSummary).mock.calls[2][1]).toBe(true);
    // Let the deliberate re-read finish before the test ends.
    await waitFor(() => expect(screen.getByText(/settled/)).toBeTruthy());
  });
});

/**
 * A cold load that cannot proceed must not wait forever (issue #78 follow-up).
 *
 * Two dead ends used to leave the skeleton up indefinitely: Clerk never
 * reporting `isLoaded` (script blocked, network gone), and a signed-in Clerk
 * handing back no token (the 401 then waited for an identity change that
 * would never come). Both now end in a visible Retry.
 */
describe("a stalled cold load offers Retry", () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it("shows Retry when Clerk never loads, and Retry waits again", async () => {
    vi.useFakeTimers();
    setIdentitySnapshot({ isLoaded: false, isSignedIn: false, userId: null });
    mount();
    expect(screen.getByText("Reading your portfolio…")).toBeTruthy();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(IDENTITY_TIMEOUT_MS - 1);
    });
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(screen.getByRole("button", { name: "Retry" })).toBeTruthy();
    expect(screen.getByText(/Sign-in hasn't finished loading/)).toBeTruthy();
    expect(vi.mocked(getPortfolioSummary)).not.toHaveBeenCalled();

    // Retry goes back to waiting, with a fresh timeout...
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    });
    expect(screen.getByText("Reading your portfolio…")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();

    // ...and Clerk landing late still completes the load.
    vi.useRealTimers();
    setSessionTokenGetter(async () => "session-token");
    await act(async () => {
      setIdentitySnapshot({ isLoaded: true, isSignedIn: true, userId: "user-1" });
    });
    await waitFor(() => expect(screen.getByText(/buckets:1 idle/)).toBeTruthy());
  });

  it("keeps a painted reading rather than replacing it with Retry", async () => {
    setIdentitySnapshot({ isLoaded: true, isSignedIn: true, userId: "user-1" });
    (await loadOnce()).unmount();

    vi.useFakeTimers();
    setIdentitySnapshot({ isLoaded: false, isSignedIn: false, userId: null });
    mount();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(IDENTITY_TIMEOUT_MS * 2);
    });
    expect(screen.getByText(/worth:1000000.0/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  it("shows Retry when a signed-in session yields no token, and Retry reads again", async () => {
    setIdentitySnapshot({ isLoaded: true, isSignedIn: true, userId: "user-1" });
    setSessionTokenGetter(async () => null);
    vi.mocked(getPortfolioSummary).mockRejectedValueOnce(
      new PortfolioError(401, "unauthorized", "Not signed in."),
    );

    mount();
    await waitFor(() => expect(screen.getByRole("button", { name: "Retry" })).toBeTruthy());
    expect(screen.getByText(/didn't return a token/)).toBeTruthy();
    // Not the signed-out gate: a missing token is not proof of anything.
    // (`sessionToken()` answers null here regardless of the getter: the real
    // module's flag is off in tests, which is exactly the "no token" case.)
    expect(screen.queryByText("Not signed in")).toBeNull();

    setSessionTokenGetter(async () => "session-token");
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(screen.getByText(/buckets:1 idle/)).toBeTruthy());
    expect(vi.mocked(getPortfolioSummary)).toHaveBeenCalledTimes(2);
  });
});
