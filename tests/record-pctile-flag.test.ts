// The percentile block next to the headline is a group like the others: it shows its own
// low-sample flag, by the ledger's rule (under 30 results at the 63-session headline horizon),
// and a payload without percentiles shows neither the block nor a flag for it. Only the
// synthetic fixture is rendered, never real data.
import { strict as assert } from "node:assert";
import { test } from "node:test";
import { createElement, type ComponentType } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { runnerImport } from "vite";

import { ledger as fixture } from "./fixtures/demo-dashboard.ts";

const HORIZONS = ["21", "42", "63", "126"] as const;
type Stats = Record<string, unknown>;

// Node strips types but does not compile JSX, so Vite's module runner loads the component.
const RECORD_URL = new URL("../site/src/components/Record.tsx", import.meta.url).pathname;
const { module: recordModule } = await runnerImport<{ default: ComponentType<{ ledger: unknown }> }>(
  RECORD_URL, { configFile: false, logLevel: "silent" });

function render(ledger: unknown, desktop: boolean): string {
  const g = globalThis as { window?: unknown };
  const media = { matches: desktop, addEventListener() {}, removeEventListener() {} };
  g.window = { matchMedia: () => media };
  try {
    return renderToStaticMarkup(createElement(recordModule.default, { ledger }));
  } finally {
    delete g.window;
  }
}

/** How many low-sample flags the page shows when the headline stats are edited by `edit`. */
function flags(edit: (all: Stats) => void, desktop = true): number {
  const p = structuredClone(fixture) as unknown as { stats: { all: Stats } };
  for (const h of HORIZONS) Object.assign(p.stats.all, { [`avg_pctile_${h}`]: 55.5, [`n_pctile_${h}`]: 30 });
  edit(p.stats.all);
  return render(p, desktop).split("low sample").length - 1;
}

const enough = flags(() => {});
const headlineN = (n: unknown) => (all: Stats) => { all.n_pctile_63 = n; };

test("29 percentiles at the headline horizon flag the block, at phone and desktop width", () => {
  for (const desktop of [true, false]) {
    assert.equal(flags(headlineN(29), desktop) - flags(() => {}, desktop), 1, `desktop ${desktop}`);
  }
});

test("30 percentiles at the headline horizon do not flag it", () => {
  assert.equal(flags(headlineN(30)), enough);
  assert.equal(flags(headlineN(31)), enough);
});

test("no percentile yet at the headline horizon flags it", () => {
  assert.equal(flags(headlineN(0)) - enough, 1);
});

test("the flag follows the headline horizon, not the others", () => {
  assert.equal(flags((all) => Object.assign(all, { n_pctile_21: 1, n_pctile_42: 1, n_pctile_126: 1 })), enough);
});

test("a count that is missing or not a number flags the block", () => {
  for (const bad of [undefined, null, "30", true]) {
    assert.equal(flags(headlineN(bad)) - enough, 1, `n ${String(bad)}`);
  }
  assert.equal(flags((all) => { delete all.n_pctile_63; }) - enough, 1);
});

test("a payload without percentiles has no block and no flag for it", () => {
  const without = flags((all) => {
    for (const h of HORIZONS) { delete all[`avg_pctile_${h}`]; delete all[`n_pctile_${h}`]; }
  });
  assert.equal(without, enough);
});
