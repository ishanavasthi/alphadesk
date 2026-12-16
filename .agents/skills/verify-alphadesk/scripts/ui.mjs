#!/usr/bin/env node
import { writeFileSync } from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";

const [page, base, outDir, frontend] = process.argv.slice(2);
const routes = { landing: "/", demo: "/demo", lab: "/lab", "portfolio-locked": "/portfolio" };
if (!routes[page]) {
  console.error(`unknown page ${page}; choose from ${Object.keys(routes).join(", ")}`);
  process.exit(2);
}

const playwright = await import(
  pathToFileURL(path.join(frontend, "node_modules/@playwright/test/index.mjs")).href
);
const browser = await playwright.chromium.launch();
try {
  const tab = await browser.newPage({ viewport: { width: 1280, height: 900 } });
  await tab.goto(base + routes[page], { waitUntil: "networkidle" });
  const text = await tab.locator("body").innerText();
  const aria = await tab.locator("body").ariaSnapshot();
  const title = await tab.title();
  await tab.screenshot({ path: path.join(outDir, `ui-${page}.png`), fullPage: true });
  writeFileSync(path.join(outDir, `ui-${page}.aria.txt`), aria);
  console.log(JSON.stringify({ page, url: base + routes[page], title, text }));
} finally {
  await browser.close();
}
