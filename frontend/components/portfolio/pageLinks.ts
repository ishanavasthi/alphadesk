/**
 * The portfolio surface's destinations, shared by the shell and its loading
 * skeleton (issue #78, phase 2).
 *
 * They live here rather than in `PortfolioShell.tsx` because the skeleton is
 * rendered by the provider, *above* the shell: importing the links back from
 * the shell would make provider → states → shell → provider a cycle.
 */

/** The product surfaces, in the order they are offered everywhere. */
export const PRODUCT_NAV_LINKS = [
  { href: "/portfolio", label: "Portfolio" },
  { href: "/lab", label: "Lab" },
];

/** The dashboard's own pages, in the order they are offered. */
export const PORTFOLIO_PAGE_LINKS = [
  { href: "/portfolio", label: "Overview", exact: true },
  { href: "/portfolio/holdings", label: "Holdings" },
  { href: "/portfolio/performance", label: "Performance" },
];
