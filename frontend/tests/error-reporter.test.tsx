/**
 * Client-side error reporting (issue #62) — the no-SDK reporter.
 *
 * Acceptance: the reporter sanitizes before it sends, sends exactly one POST
 * per distinct error (a render loop must not become a request loop), strips
 * query strings from the route, and the boundary renders a safe fallback.
 * `fetch` is stubbed throughout; nothing leaves jsdom.
 */

import { render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ErrorReporter } from "@/components/ErrorReporter";
import { API_BASE } from "@/lib/api";
import {
  buildReport,
  installGlobalErrorReporting,
  reportError,
  resetErrorReporterForTests,
  sanitizeText,
  toRoute,
} from "@/lib/errorReporter";

const fetchMock = vi.fn();

beforeEach(() => {
  vi.stubEnv("NEXT_PUBLIC_ERROR_REPORTING_ENABLED", "true");
  resetErrorReporterForTests();
  fetchMock.mockReset();
  fetchMock.mockResolvedValue({ ok: true });
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

const TOKEN =
  "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ1c2VyXzEyMyJ9.c2lnbmF0dXJlLXZhbHVl";

describe("sanitizeText", () => {
  it("strips credentials, query strings and money", () => {
    const dirty = [
      `Authorization: Bearer ${TOKEN}`,
      "GET /portfolio/summary?fresh=1&token=abc",
      "cookie: session=deadbeef",
      "net worth ₹12,34,567.89",
      "token = 'raw-secret'",
    ].join(" ");
    const clean = sanitizeText(dirty, 2000);

    expect(clean).not.toContain(TOKEN);
    expect(clean).not.toContain("token=abc");
    expect(clean).not.toContain("deadbeef");
    expect(clean).not.toContain("12,34,567.89");
    expect(clean).not.toContain("raw-secret");
    // The useful part of the path survives.
    expect(clean).toContain("/portfolio/summary");
  });

  it("truncates to the requested limit", () => {
    expect(sanitizeText("x".repeat(100), 10)).toHaveLength(10);
  });
});

describe("toRoute", () => {
  it("keeps only the pathname", () => {
    expect(toRoute("/portfolio/holdings?asset_type=FD&token=abc")).toBe(
      "/portfolio/holdings",
    );
    expect(toRoute("https://app.test/lab/a/123?run=456#frag")).toBe("/lab/a/123");
    expect(toRoute(undefined)).toBeUndefined();
  });
});

describe("buildReport", () => {
  it("sanitizes every field and drops an absent stack", () => {
    const report = buildReport({
      message: `boom Bearer ${TOKEN}`,
      route: "/portfolio?token=abc",
      source: "error",
    });
    expect(report.route).toBe("/portfolio");
    expect(report.stack).toBeUndefined();
    expect(JSON.stringify(report)).not.toContain(TOKEN);
  });
});

describe("reportError", () => {
  it("sends exactly one sanitized POST per distinct error", async () => {
    const input = {
      message: `Failed for Bearer ${TOKEN} at ₹1,23,456.78`,
      stack: "Error: boom\n    at handler (https://app.test/x.js?token=abc:1:2)",
      route: "/portfolio?token=abc",
      source: "error" as const,
    };

    await expect(reportError(input)).resolves.toBe(true);
    // Same error again: de-duplicated, no second request.
    await expect(reportError(input)).resolves.toBe(false);

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe(`${API_BASE}/internal/client-error`);
    expect(init.method).toBe("POST");
    // No cookies and no Clerk token may ride along with a crash report.
    expect(init.credentials).toBe("omit");

    const body = JSON.parse(String(init.body)) as Record<string, unknown>;
    expect(body.route).toBe("/portfolio");
    expect(body.source).toBe("error");
    const serialized = JSON.stringify(body);
    expect(serialized).not.toContain(TOKEN);
    expect(serialized).not.toContain("token=abc");
    expect(serialized).not.toContain("1,23,456.78");
  });

  it("caps how many reports one page load can send", async () => {
    for (let i = 0; i < 10; i += 1) {
      await reportError({ message: `distinct error ${i}`, source: "error" });
    }
    expect(fetchMock).toHaveBeenCalledTimes(5);
  });

  it("never rejects when the network fails", async () => {
    fetchMock.mockRejectedValue(new Error("offline"));
    await expect(reportError({ message: "boom", source: "error" })).resolves.toBe(
      false,
    );
  });
});

describe("global listeners", () => {
  it("report window errors and unhandled rejections, and stop after teardown", () => {
    const teardown = installGlobalErrorReporting();

    window.dispatchEvent(
      new ErrorEvent("error", {
        message: `boom Bearer ${TOKEN}`,
        error: new Error(`boom Bearer ${TOKEN}`),
      }),
    );

    const rejection = new Event("unhandledrejection") as Event & {
      reason?: unknown;
    };
    Object.defineProperty(rejection, "reason", {
      value: new Error(`rejected ₹9,99,999.00`),
    });
    window.dispatchEvent(rejection);

    expect(fetchMock).toHaveBeenCalledTimes(2);
    const bodies = fetchMock.mock.calls.map((call) =>
      String((call[1] as RequestInit).body),
    );
    expect(bodies.join(" ")).not.toContain(TOKEN);
    expect(bodies.join(" ")).not.toContain("9,99,999");

    teardown();
    window.dispatchEvent(new ErrorEvent("error", { message: "after teardown" }));
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
});

describe("ErrorReporter", () => {
  it("reports a render error once and shows a safe fallback", async () => {
    // React logs caught render errors; silence that, not our reporter.
    vi.spyOn(console, "error").mockImplementation(() => {});

    function Boom(): never {
      throw new Error(`render failed with Bearer ${TOKEN}`);
    }

    render(
      <ErrorReporter>
        <Boom />
      </ErrorReporter>,
    );

    expect(await screen.findByRole("alert")).toBeTruthy();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const body = String((fetchMock.mock.calls[0][1] as RequestInit).body);
    expect(body).not.toContain(TOKEN);
    expect(JSON.parse(body).source).toBe("boundary");
  });
});

describe("when error tracking is not configured", () => {
  it.each([undefined, "", "false", "1"])(
    "NEXT_PUBLIC_ERROR_REPORTING_ENABLED=%s sends nothing from any path",
    async (value) => {
      vi.stubEnv("NEXT_PUBLIC_ERROR_REPORTING_ENABLED", value as string);
      vi.spyOn(console, "error").mockImplementation(() => {});

      await expect(reportError({ message: "boom", source: "error" })).resolves.toBe(
        false,
      );

      const teardown = installGlobalErrorReporting();
      // Message only: an `error` payload with no listener would surface as a
      // real uncaught exception in the test runner.
      window.dispatchEvent(new ErrorEvent("error", { message: "boom" }));
      teardown();

      function Boom(): never {
        throw new Error("render failed");
      }
      render(
        <ErrorReporter>
          <Boom />
        </ErrorReporter>,
      );
      // The safe fallback still renders; only the report is suppressed.
      expect(await screen.findByRole("alert")).toBeTruthy();

      expect(fetchMock).not.toHaveBeenCalled();
    },
  );
});
