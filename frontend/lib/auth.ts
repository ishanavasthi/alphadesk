/**
 * The auth feature flag, and the one place the app can ask for a Clerk token.
 *
 * Card F2 lands Clerk with the whole thing switched off. `NEXT_PUBLIC_AUTH_ENABLED`
 * is the switch, and it is read here and only here so that "is sign-in on?" has
 * exactly one answer everywhere in the bundle.
 *
 * **The flag is a build-time constant, not a runtime setting.** Next inlines
 * every `NEXT_PUBLIC_*` value into the JavaScript at build time, so flipping it
 * means a rebuild and redeploy — which is the intent: L1 is a deliberate
 * release, not a dashboard toggle.
 *
 * ## Why a token *getter* rather than a token
 *
 * Clerk session tokens are short-lived (about a minute) and Clerk refreshes them
 * in the background. Caching one here would mean serving a stale token minutes
 * later; `getToken()` hands back a fresh one on every call. So the React tree
 * registers Clerk's `getToken` here once (see `ClerkIdentityProvider`), and
 * `lib/api.ts` — which is a plain module with no hooks available — asks for it
 * per request.
 *
 * With the flag off nothing ever registers a getter, `sessionToken()` returns
 * `null` without touching Clerk, and `withAuth()` returns the caller's headers
 * unchanged. That is what keeps every request byte-identical to today.
 */

/** Is Clerk sign-in compiled into this build? Inlined by Next at build time. */
export const AUTH_ENABLED = process.env.NEXT_PUBLIC_AUTH_ENABLED === "true";

/** Resolves to a fresh Clerk session token, or `null` when signed out. */
export type SessionTokenGetter = () => Promise<string | null>;

let getter: SessionTokenGetter | null = null;

/**
 * Register (or clear, with `null`) the function that mints session tokens.
 *
 * Called from inside `<ClerkProvider>`, which is the only place Clerk's
 * `getToken` exists. Exported for tests too — a test can register a stub and
 * assert on the header without a Clerk instance.
 */
export function setSessionTokenGetter(next: SessionTokenGetter | null): void {
  getter = next;
}

/**
 * The current Clerk session token, or `null`.
 *
 * Never throws. A failure to mint a token means "this request goes out
 * unauthenticated and the backend decides" — not "the UI explodes". Clerk Core
 * 3's `getToken` throws `clerk_runtime_not_browser` when called outside the
 * browser, which is a normal thing to hit during SSR and must not surface.
 */
export async function sessionToken(): Promise<string | null> {
  if (!AUTH_ENABLED || !getter) return null;
  const mint = getter;
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    // A Clerk that never answers must not hold every request hostage: past the
    // timeout the request goes out unauthenticated and the caller decides.
    return await Promise.race([
      mint(),
      new Promise<null>((resolve) => {
        timer = setTimeout(() => resolve(null), SESSION_TOKEN_TIMEOUT_MS);
      }),
    ]);
  } catch {
    return null;
  } finally {
    if (timer !== undefined) clearTimeout(timer);
  }
}

/** How long `sessionToken()` waits on Clerk's `getToken` before answering `null`. */
export const SESSION_TOKEN_TIMEOUT_MS = 10_000;

/**
 * How long a consumer waits for Clerk to report `isLoaded` before giving up and
 * offering a Retry (issue #78). Clerk normally answers in well under a second;
 * past this its script most likely failed to load (blocked, offline, CDN
 * outage), and an endless skeleton is the worst possible answer to that.
 */
export const IDENTITY_TIMEOUT_MS = 12_000;

/**
 * What Clerk currently knows about the visitor, mirrored into plain modules.
 *
 * Issue #78: the portfolio provider used to fetch the moment it mounted, while
 * Clerk was still hydrating and `sessionToken()` had to answer `null` — the
 * backend's `401` then wiped the instant-paint memory. Knowing *whether the
 * identity question has an answer yet* is what lets it wait instead of asking
 * too early. `null` means "no Clerk in this build" (flag off, tests), which is
 * not the same as "signed out": it is "there is no identity to wait for".
 */
export interface IdentitySnapshot {
  /** Clerk has finished loading and can answer the rest of this. */
  isLoaded: boolean;
  isSignedIn: boolean;
  userId: string | null;
}

let identity: IdentitySnapshot | null = null;
const identityListeners = new Set<() => void>();

/**
 * Publish Clerk's current answer (or `null` when there is no Clerk bridge).
 *
 * Called from `ClerkIdentityProvider`, which is the only place `useAuth`
 * exists. A snapshot equal to the one already held is dropped rather than
 * replaced: subscribers compare by reference, and a new object with the same
 * values would abort and restart the portfolio load for nothing.
 */
export function setIdentitySnapshot(next: IdentitySnapshot | null): void {
  if (
    identity === next ||
    (identity !== null &&
      next !== null &&
      identity.isLoaded === next.isLoaded &&
      identity.isSignedIn === next.isSignedIn &&
      identity.userId === next.userId)
  ) {
    return;
  }
  identity = next;
  for (const listener of identityListeners) listener();
}

/** The latest snapshot. Stable between changes, as `useSyncExternalStore` needs. */
export function getIdentitySnapshot(): IdentitySnapshot | null {
  return identity;
}

/** Subscribe to identity changes. Returns the unsubscribe function. */
export function subscribeIdentity(listener: () => void): () => void {
  identityListeners.add(listener);
  return () => {
    identityListeners.delete(listener);
  };
}

/**
 * `init.headers` plus `Authorization: Bearer <token>` when there is a session.
 *
 * Returns the input untouched when the flag is off or nobody is signed in, so a
 * caller cannot tell the difference between this build and the pre-F2 one.
 */
export async function withAuth(headers?: HeadersInit): Promise<HeadersInit | undefined> {
  const token = await sessionToken();
  if (!token) return headers;
  const merged = new Headers(headers);
  merged.set("Authorization", `Bearer ${token}`);
  return merged;
}
