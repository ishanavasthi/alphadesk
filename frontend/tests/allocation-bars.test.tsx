import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";

import { AllocationBars } from "@/components/portfolio/AllocationBars";

/**
 * The empty state of every allocation card (issue #79).
 *
 * `No buckets reported.` is the neutral default and stays correct where a caller
 * has nothing more to say. A caller that *knows why* the list is empty must be
 * able to say so instead: under a whole-portfolio heading the neutral sentence
 * reads as "you own nothing sectorable" even when a drill-down one click away
 * has bars.
 */
describe("AllocationBars empty state", () => {
  it("keeps the neutral sentence by default", () => {
    render(<AllocationBars slices={[]} />);
    expect(screen.getByText("No buckets reported.")).toBeTruthy();
  });

  it("renders the caller's explanation when it knows why the list is empty", () => {
    render(
      <AllocationBars
        slices={[]}
        empty="The source reports no whole-portfolio sector breakdown."
      />,
    );
    expect(
      screen.getByText("The source reports no whole-portfolio sector breakdown."),
    ).toBeTruthy();
    expect(screen.queryByText("No buckets reported.")).toBeNull();
  });
});
