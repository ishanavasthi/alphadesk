/**
 * The Lab agrees with the dashboard about a dead link (issue #80).
 *
 * `/auth/status` reports `revoked` (the source rejected the grant) or
 * `undecryptable` (the stored row cannot be read). Both have the same remedy as
 * the dashboard's revoked/needs_relink chip, so the Lab must offer the same one
 * press to reconnect instead of a generic "Connect" that pretends nothing was
 * ever linked. A user who never linked anything is a different story: no
 * "revoked", no reconnect.
 */

import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { startAuthLogin, getAuthStatus, wakeBackend, logoutAuth } = vi.hoisted(() => ({
  startAuthLogin: vi.fn(async () => "https://broker.example/authorize"),
  getAuthStatus: vi.fn(),
  wakeBackend: vi.fn(async () => true),
  logoutAuth: vi.fn(async () => undefined),
}));

vi.mock("@/lib/api", () => ({
  startAuthLogin,
  getAuthStatus,
  wakeBackend,
  logoutAuth,
}));

import { AuthProvider } from "@/components/AuthProvider";
import { LabTopBar } from "@/components/lab/LabTopBar";

function renderBar() {
  return render(
    <AuthProvider>
      <LabTopBar />
    </AuthProvider>,
  );
}

beforeEach(() => {
  startAuthLogin.mockClear();
  getAuthStatus.mockResolvedValue({ authenticated: false, revoked: true });
  // `runConnect` navigates the current tab; jsdom logs "Not implemented" and
  // carries on, which is fine — these assert that `/auth/login` was reached.
  vi.stubGlobal("open", vi.fn(() => ({ closed: false, location: { href: "" } })));
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

describe("the Lab's dead-link state", () => {
  it("offers reconnect for a revoked link, not a plain Connect", async () => {
    renderBar();

    const chip = await screen.findByRole("button", { name: /IND Money · reconnect/ });
    expect(screen.queryByRole("button", { name: /^Connect IND Money$/ })).toBeNull();
    expect(chip.getAttribute("title")).toMatch(/Reconnect/);

    fireEvent.click(chip);
    fireEvent.click(await screen.findByText(/Agree & reconnect/));

    await waitFor(() => expect(startAuthLogin).toHaveBeenCalledTimes(1));
  });

  it("treats an undecryptable link as a reconnect too", async () => {
    getAuthStatus.mockResolvedValue({ authenticated: false, undecryptable: true });

    renderBar();

    expect(
      await screen.findByRole("button", { name: /IND Money · reconnect/ }),
    ).toBeTruthy();
  });

  it("still offers plain Connect when nothing was ever linked", async () => {
    getAuthStatus.mockResolvedValue({ authenticated: false, revoked: false });

    renderBar();

    expect(await screen.findByText(/Connect IND Money/)).toBeTruthy();
    expect(screen.queryByText(/IND Money · reconnect/)).toBeNull();
  });
});

describe("after Disconnect, and through an IND Money outage", () => {
  it("a disconnected user sees plain Connect, not Reconnect", async () => {
    getAuthStatus.mockResolvedValue({ authenticated: true, revoked: false });
    const view = renderBar();

    fireEvent.click(await screen.findByRole("button", { name: /IND Money · linked/ }));
    await waitFor(() => expect(logoutAuth).toHaveBeenCalledTimes(1));

    expect(await screen.findByText(/Connect IND Money/)).toBeTruthy();
    expect(screen.queryByText(/IND Money · reconnect/)).toBeNull();

    // The next status check (a reload) answers what the backend now says
    // after an unlink: nothing linked, nothing revoked.
    getAuthStatus.mockResolvedValue({ authenticated: false, revoked: false });
    view.unmount();
    renderBar();
    expect(await screen.findByText(/Connect IND Money/)).toBeTruthy();
    expect(screen.queryByText(/IND Money · reconnect/)).toBeNull();
  });

  it("an unverified (transiently failing) link keeps Disconnect and offers no Reconnect", async () => {
    getAuthStatus.mockResolvedValue({
      authenticated: true,
      revoked: false,
      unverified: true,
    });

    renderBar();

    const chip = await screen.findByRole("button", { name: /IND Money · linked/ });
    expect(chip.getAttribute("title")).toMatch(/Disconnect/);
    expect(screen.queryByText(/IND Money · reconnect/)).toBeNull();
  });

  it("never lets a stray revoked flag hide Disconnect on a working link", async () => {
    getAuthStatus.mockResolvedValue({ authenticated: true, revoked: true });

    renderBar();

    expect(await screen.findByRole("button", { name: /IND Money · linked/ })).toBeTruthy();
    expect(screen.queryByText(/IND Money · reconnect/)).toBeNull();
  });
});
