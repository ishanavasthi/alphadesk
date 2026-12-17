"use client";

/**
 * The client half of error tracking (issue #62), with no third-party SDK.
 *
 * `<ErrorReporter>` is mounted once in the root layout. It does two things:
 *
 * 1. installs `window` `error` / `unhandledrejection` listeners (via
 *    `installGlobalErrorReporting`, idempotent and torn down on unmount);
 * 2. wraps the tree in an error boundary, so a render error that would
 *    otherwise blank the page is reported and replaced with a small, safe
 *    fallback.
 *
 * Both paths go through `reportError` in `lib/errorReporter.ts`, which
 * sanitizes before anything leaves the browser, and sends nothing at all unless
 * `NEXT_PUBLIC_ERROR_REPORTING_ENABLED=true` (the boundary's fallback still
 * renders either way). The fallback deliberately
 * shows nothing about the error: no message, no stack, no route.
 */

import { Component, useEffect, type ErrorInfo, type ReactNode } from "react";

import { installGlobalErrorReporting, reportError } from "@/lib/errorReporter";

interface ErrorBoundaryProps {
  children: ReactNode;
  /** Shown instead of the children after a render error. */
  fallback?: ReactNode;
}

interface ErrorBoundaryState {
  failed: boolean;
}

/** Catches render errors below it, reports one sanitized event, shows a fallback. */
export class ErrorBoundary extends Component<ErrorBoundaryProps, ErrorBoundaryState> {
  state: ErrorBoundaryState = { failed: false };

  static getDerivedStateFromError(): ErrorBoundaryState {
    return { failed: true };
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    void reportError({
      message: error.message,
      stack: [error.stack, info.componentStack].filter(Boolean).join("\n"),
      route: typeof window !== "undefined" ? window.location.pathname : undefined,
      source: "boundary",
    });
  }

  render(): ReactNode {
    if (this.state.failed) {
      return (
        this.props.fallback ?? (
          <div role="alert" className="p-6 text-sm">
            Something went wrong. Reload the page to try again.
          </div>
        )
      );
    }
    return this.props.children;
  }
}

/** Mount once, high in the tree: global listeners + an error boundary. */
export function ErrorReporter({ children }: { children: ReactNode }) {
  useEffect(() => installGlobalErrorReporting(), []);
  return <ErrorBoundary>{children}</ErrorBoundary>;
}
