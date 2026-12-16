/**
 * Consent-at-link-time is unskippable (card L1), and the IND Money
 * authorization URL is prepared while the screen is open (issue #92).
 *
 * The load-bearing property: **no path from a Connect button reaches
 * `/auth/login` unless the consent screen is open, and nothing navigates unless
 * Agree is pressed.** Proved two ways — the behaviour (Connect opens consent,
 * Cancel never navigates, Agree goes to the prefetched URL) and the structure
 * (every Connect entry point imports the shared consent hook, so a new one
 * cannot quietly skip it).
 */

import { readFileSync } from "node:fs";
import path from "node:path";

import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { startAuthLogin, getAuthStatus, wakeBackend, logoutAuth } = vi.hoisted(() => ({
  startAuthLogin: vi.fn(async () => "https://broker.example/authorize"),
  getAuthStatus: vi.fn(async () => ({ authenticated: false })),
  wakeBackend: vi.fn(async () => true),
  logoutAuth: vi.fn(async () => undefined),
}));

vi.mock("@/lib/api", () => ({ startAuthLogin, getAuthStatus, wakeBackend, logoutAuth }));

import { AuthProvider } from "@/components/AuthProvider";
import { LabTopBar } from "@/components/lab/LabTopBar";
import {
  AUTH_URL_TTL_MS,
  CONSENT_NEVER,
  CONSENT_READS,
  SERVER_STATE_TTL_MS,
  useLinkConsent,
} from "@/components/consent/LinkConsent";

const AUTHORIZE_URL = "https://broker.example/authorize";

beforeEach(() => {
  startAuthLogin.mockReset();
  startAuthLogin.mockResolvedValue(AUTHORIZE_URL);
  // Navigation is a call site's job now; `open` stays stubbed so a regression
  // back to the popup would fail loudly rather than silently open a window.
  vi.stubGlobal("open", vi.fn(() => ({ closed: false, location: { href: "" } })));
});

afterEach(() => {
  vi.unstubAllGlobals();
});

/**
 * The Lab's Connect entry point.
 *
 * It was the standalone `AuthButton` until issue #18 folded it into `LabTopBar`
 * as the bar's one call to action. What is under test is unchanged — the path
 * from a Connect button to `/auth/login` — so this renders the bar that now
 * holds it rather than a component kept alive only for the test.
 */
function renderButton() {
  return render(
    <AuthProvider>
      <LabTopBar />
    </AuthProvider>,
  );
}

describe("consent gates the link flow", () => {
  it("clicking Connect opens consent and prepares the URL", async () => {
    renderButton();
    const connect = await screen.findByText(/Connect IND Money/i);

    fireEvent.click(connect);

    // The consent screen is up…
    expect(screen.getByRole("dialog")).toBeTruthy();
    expect(screen.getByText(/Before you connect IND Money/i)).toBeTruthy();
    // …and the login request is warming in the background, not navigating.
    await waitFor(() => expect(startAuthLogin).toHaveBeenCalledTimes(1));
  });

  it("names exactly what is and is not read", () => {
    render(<Harness onNavigate={() => {}} />);
    fireEvent.click(screen.getByText("open"));
    for (const line of CONSENT_READS) expect(screen.getByText(line)).toBeTruthy();
    for (const line of CONSENT_NEVER) expect(screen.getByText(line)).toBeTruthy();
  });

  it("cancelling closes the screen and re-opening reuses the prepared URL", async () => {
    renderButton();
    fireEvent.click(await screen.findByText(/Connect IND Money/i));
    await waitFor(() => expect(startAuthLogin).toHaveBeenCalledTimes(1));

    fireEvent.click(screen.getByText("Cancel"));
    expect(screen.queryByRole("dialog")).toBeNull();

    fireEvent.click(screen.getByText(/Connect IND Money/i));
    expect(screen.getByRole("dialog")).toBeTruthy();
    // No second registration: the in-flight/cached URL is reused.
    expect(startAuthLogin).toHaveBeenCalledTimes(1);
  });
});

describe("the screen prepares the authorization URL (#92)", () => {
  /** Renders the hook with a recording navigate callback. */
  function renderHarness() {
    const navigated: string[] = [];
    render(<Harness onNavigate={(url) => navigated.push(url)} />);
    return navigated;
  }

  it("Cancel never navigates", async () => {
    const navigated = renderHarness();
    fireEvent.click(screen.getByText("open"));
    await waitFor(() => expect(startAuthLogin).toHaveBeenCalledTimes(1));

    fireEvent.click(screen.getByText("Cancel"));

    expect(navigated).toEqual([]);
  });

  it("Agree navigates to the prefetched URL without another request", async () => {
    const navigated = renderHarness();
    fireEvent.click(screen.getByText("open"));
    await waitFor(() => expect(startAuthLogin).toHaveBeenCalledTimes(1));

    fireEvent.click(screen.getByText(/Agree & connect/i));

    await waitFor(() => expect(navigated).toEqual([AUTHORIZE_URL]));
    expect(startAuthLogin).toHaveBeenCalledTimes(1);
  });

  it("a failed prefetch is retried on Agree, and Agree still navigates", async () => {
    startAuthLogin.mockRejectedValueOnce(new Error("prefetch failed"));
    const navigated = renderHarness();
    fireEvent.click(screen.getByText("open"));
    await waitFor(() => expect(startAuthLogin).toHaveBeenCalledTimes(1));

    fireEvent.click(screen.getByText(/Agree & connect/i));

    await waitFor(() => expect(navigated).toEqual([AUTHORIZE_URL]));
    expect(startAuthLogin).toHaveBeenCalledTimes(2);
  });

  it("waits for an in-flight prefetch instead of firing a second request", async () => {
    let resolve!: (url: string) => void;
    startAuthLogin.mockReturnValueOnce(new Promise((r) => (resolve = r)));
    const navigated = renderHarness();
    fireEvent.click(screen.getByText("open"));

    fireEvent.click(screen.getByText(/Agree & connect/i));
    expect(screen.getByText(/Connecting…/i)).toBeTruthy();
    expect(navigated).toEqual([]);

    resolve(AUTHORIZE_URL);
    await waitFor(() => expect(navigated).toEqual([AUTHORIZE_URL]));
    expect(startAuthLogin).toHaveBeenCalledTimes(1);
  });

  it("fetches again on Agree once the URL is older than the state TTL", async () => {
    const realNow = Date.now.bind(Date);
    let offset = 0;
    vi.spyOn(Date, "now").mockImplementation(() => realNow() + offset);

    const navigated = renderHarness();
    fireEvent.click(screen.getByText("open"));
    await waitFor(() => expect(startAuthLogin).toHaveBeenCalledTimes(1));

    offset = AUTH_URL_TTL_MS + 1;
    fireEvent.click(screen.getByText(/Agree & connect/i));

    await waitFor(() => expect(navigated).toEqual([AUTHORIZE_URL]));
    expect(startAuthLogin).toHaveBeenCalledTimes(2);
  });
});

describe("a prepared URL is not reused past its usefulness", () => {
  function renderHarness() {
    const navigated: string[] = [];
    render(<Harness onNavigate={(url) => navigated.push(url)} />);
    return navigated;
  }

  it("expires well before the server's state TTL, leaving time to log in", () => {
    expect(AUTH_URL_TTL_MS).toBeLessThan(SERVER_STATE_TTL_MS);
    expect(SERVER_STATE_TTL_MS - AUTH_URL_TTL_MS).toBeGreaterThanOrEqual(60_000);
  });

  it("reuses the URL just inside the client TTL", async () => {
    const realNow = Date.now.bind(Date);
    let offset = 0;
    vi.spyOn(Date, "now").mockImplementation(() => realNow() + offset);

    const navigated = renderHarness();
    fireEvent.click(screen.getByText("open"));
    await waitFor(() => expect(startAuthLogin).toHaveBeenCalledTimes(1));

    offset = AUTH_URL_TTL_MS - 1000;
    fireEvent.click(screen.getByText(/Agree & connect/i));

    await waitFor(() => expect(navigated).toEqual([AUTHORIZE_URL]));
    expect(startAuthLogin).toHaveBeenCalledTimes(1);
  });

  it("is single use: after Agree, the next open fetches a fresh URL", async () => {
    startAuthLogin
      .mockResolvedValueOnce("https://broker.example/authorize?state=one")
      .mockResolvedValueOnce("https://broker.example/authorize?state=two");
    const navigated = renderHarness();

    fireEvent.click(screen.getByText("open"));
    await waitFor(() => expect(startAuthLogin).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByText(/Agree & connect/i));
    await waitFor(() =>
      expect(navigated).toEqual(["https://broker.example/authorize?state=one"]),
    );

    // The user came back without finishing and pressed Connect again.
    fireEvent.click(screen.getByText("open"));
    await waitFor(() => expect(startAuthLogin).toHaveBeenCalledTimes(2));
    fireEvent.click(screen.getByText(/Agree & connect/i));
    await waitFor(() =>
      expect(navigated).toEqual([
        "https://broker.example/authorize?state=one",
        "https://broker.example/authorize?state=two",
      ]),
    );
  });
});

describe("every Connect entry point routes through the shared consent hook", () => {
  const ROOT = path.resolve(__dirname, "..");
  const ENTRY_POINTS = [
    "components/AuthProvider.tsx",
    "components/portfolio/PortfolioProvider.tsx",
    "components/clerk/ClerkLanding.tsx",
  ];

  it("each imports useLinkConsent", () => {
    for (const file of ENTRY_POINTS) {
      const src = readFileSync(path.join(ROOT, file), "utf8");
      expect(src, file).toMatch(/useLinkConsent/);
    }
  });
});

/** A minimal host so the dialog can be driven without a full page. */
function Harness({ onNavigate }: { onNavigate: (url: string) => void }) {
  const { begin, dialog } = useLinkConsent();
  return (
    <div>
      <button onClick={() => begin(onNavigate)}>open</button>
      {dialog}
    </div>
  );
}
