/**
 * The Lab asks for IND Money once (issue #77).
 *
 * #18 gave the Lab's top bar a real accent Connect button, but the query desk
 * kept the one it had below the query card, so an unlinked visitor saw the same
 * CTA twice on one screen. The bar is where the link status lives on both
 * surfaces (the dashboard puts its chip there too), so it keeps the button and
 * the page's callout is explanation only.
 *
 * These pin the acceptance shape: at most one Connect CTA in any state, the
 * explanation survives, and the checking state is said once rather than by both
 * the bar and the body. `useIndMoney` is mocked because the thing under test is
 * what each state renders, not the provider's fetch.
 */

import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import LabHome from "@/app/lab/page";
import { LabTopBar } from "@/components/lab/LabTopBar";

interface IndMoneyState {
  authed: boolean | null;
  waking: boolean;
  busy: boolean;
  error: string | null;
  connect: () => Promise<void>;
  disconnect: () => Promise<void>;
  refresh: () => Promise<boolean>;
}

let indMoney: IndMoneyState;

vi.mock("@/components/AuthProvider", () => ({
  useIndMoney: () => indMoney,
}));

/** Set one link state; everything else is the quiet default. */
function setLinkState(state: Partial<IndMoneyState>) {
  indMoney = {
    authed: false,
    waking: false,
    busy: false,
    error: null,
    connect: vi.fn(async () => {}),
    disconnect: vi.fn(async () => {}),
    refresh: vi.fn(async () => false),
    ...state,
  };
}

/** The whole desk as `/lab` renders it: the bar and the page in one tree. */
function renderDesk() {
  return render(
    <>
      <LabTopBar />
      <LabHome />
    </>,
  );
}

const connectCtas = () => screen.queryAllByRole("button", { name: /connect/i });

describe("the Lab's IND Money gate", () => {
  it("unlinked: exactly one Connect CTA, and the callout keeps the explanation", () => {
    setLinkState({ authed: false });

    renderDesk();

    expect(screen.queryAllByRole("button", { name: /connect ind money/i })).toHaveLength(1);
    expect(connectCtas()).toHaveLength(1);
    expect(screen.getByText(/without a link the scan returns 0 candidates/i)).toBeTruthy();
  });

  it("checking: no Connect CTA, and the state is said once", () => {
    setLinkState({ authed: null });

    renderDesk();

    expect(connectCtas()).toHaveLength(0);
    expect(screen.getAllByText(/checking/i)).toHaveLength(1);
  });

  it("waking backend: still no duplicate of the state", () => {
    setLinkState({ authed: null, waking: true });

    renderDesk();

    expect(connectCtas()).toHaveLength(0);
    expect(screen.getAllByText(/waking backend/i)).toHaveLength(1);
  });

  it("error: still at most one Connect CTA", () => {
    setLinkState({ authed: false, error: "Backend unreachable" });

    renderDesk();

    expect(connectCtas()).toHaveLength(1);
    expect(screen.getByRole("button", { name: /connect failed/i })).toBeTruthy();
  });
});
