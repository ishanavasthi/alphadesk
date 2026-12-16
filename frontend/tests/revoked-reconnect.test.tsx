/**
 * Reconnecting a dead IND Money link (issue #80).
 *
 * A revoked (or unreadable) link is not a link to disconnect: the stored grant
 * is already dead, so the only useful action is a fresh OAuth start that
 * overwrites the row. The dashboard used to open the unlink dialog for every
 * chip state, which forced remove-then-add. These pin that a dead link offers
 * one reconnect press and sends no unlink, that the copy says reconnect rather
 * than disconnect, and that the live-link disconnect (issue #13) is unchanged.
 */

import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { unlinkIndMoney, startAuthLogin } = vi.hoisted(() => ({
  unlinkIndMoney: vi.fn(async () => ({
    status: "unlinked" as const,
    upstream_revoked: true,
  })),
  startAuthLogin: vi.fn(async () => "https://broker.example/authorize"),
}));

vi.mock("@/lib/api", () => ({ unlinkIndMoney, startAuthLogin }));

import { useLinkConsent } from "@/components/consent/LinkConsent";
import { PortfolioTopBar } from "@/components/portfolio/PortfolioTopBar";

type LinkHealth = "linked" | "expiring" | "needs_relink" | "revoked";

function bar(linkHealth: LinkHealth, onReconnect = () => {}) {
  return render(
    <PortfolioTopBar
      linkHealth={linkHealth}
      demo={false}
      onRefresh={() => {}}
      onReconnect={onReconnect}
      refreshing={false}
      cooldown={0}
      onCapture={() => {}}
    />,
  );
}

beforeEach(() => {
  unlinkIndMoney.mockClear();
  unlinkIndMoney.mockResolvedValue({ status: "unlinked", upstream_revoked: true });
});

afterEach(() => {
  vi.clearAllMocks();
});

describe("a dead IND Money link reconnects, it does not disconnect", () => {
  it.each<LinkHealth>(["revoked", "needs_relink"])(
    "%s: one press starts reconnect and sends no unlink",
    (health) => {
      const reconnect = vi.fn();
      bar(health, reconnect);

      fireEvent.click(
        screen.getByRole("button", { name: /IND Money · (reconnect|relink)/ }),
      );

      expect(reconnect).toHaveBeenCalledTimes(1);
      expect(unlinkIndMoney).not.toHaveBeenCalled();
      // The disconnect dialog is for a live link; a dead one must never open it.
      expect(screen.queryByText(/Disconnect IND Money\?/)).toBeNull();
    },
  );

  it("the revoked chip says reconnect and never offers disconnect", () => {
    bar("revoked");

    const chip = screen.getByRole("button", { name: /IND Money · reconnect/ });
    expect(chip.getAttribute("title")).toMatch(/Reconnect IND Money/);
    expect(chip.getAttribute("title")).not.toMatch(/Disconnect/);
  });

  it("a link that is only failing to renew (an outage) still disconnects, never reconnects", () => {
    // The backend reports a transient refresh failure as `expiring`, not as a
    // dead link (issue #80).
    const reconnect = vi.fn();
    bar("expiring", reconnect);

    const chip = screen.getByRole("button", { name: /IND Money · renewing/ });
    expect(chip.getAttribute("title")).toMatch(/Disconnect/);
    fireEvent.click(chip);

    expect(reconnect).not.toHaveBeenCalled();
    expect(screen.getByText(/Disconnect IND Money\?/)).toBeTruthy();
  });

  it("keeps the live link's disconnect dialog unchanged (issue #13)", () => {
    bar("linked");

    fireEvent.click(screen.getByRole("button", { name: /IND Money · linked/ }));

    expect(screen.getByText(/Disconnect IND Money\?/)).toBeTruthy();
    expect(unlinkIndMoney).not.toHaveBeenCalled();
  });
});

describe("the reconnect consent dialog", () => {
  /** A minimal host so the dialog copy can be asserted without the OAuth dance. */
  function Harness({ mode }: { mode?: "connect" | "reconnect" }) {
    const { begin, dialog } = useLinkConsent();
    return (
      <div>
        <button onClick={() => begin(() => {}, mode)}>go</button>
        {dialog}
      </div>
    );
  }

  it("says reconnect, not connect", () => {
    render(<Harness mode="reconnect" />);
    fireEvent.click(screen.getByText("go"));

    expect(screen.getByText("Reconnect IND Money")).toBeTruthy();
    expect(screen.getByText(/Agree & reconnect/)).toBeTruthy();
    expect(screen.queryByText(/Agree & connect/)).toBeNull();
  });

  it("still says connect for a first link", () => {
    render(<Harness />);
    fireEvent.click(screen.getByText("go"));

    expect(screen.getByText(/Before you connect IND Money/)).toBeTruthy();
    expect(screen.getByText(/Agree & connect/)).toBeTruthy();
  });
});
