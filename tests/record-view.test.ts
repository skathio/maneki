// The Record view's measurement blocks: the control's gate split and matched group, the
// average same-day percentile, the paper grading of exit reviews, the watchlist and avoid
// arms and the account tiles. Each group shows its n and its low-sample flag, and a payload
// written before a field existed hides that block without erroring. Only the synthetic
// fixture and payloads built here are rendered, never real data.
import { strict as assert } from "node:assert";
import { test } from "node:test";
import { createElement, type ComponentType } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { runnerImport } from "vite";

import type { Ledger, LedgerStats, Pick } from "../site/src/lib/types.ts";
import { ledger as fixture } from "./fixtures/demo-dashboard.ts";

const HORIZONS = ["21", "42", "63", "126"] as const;
type Obj = Record<string, unknown>;
type Payload = Obj & { stats: Obj & { all: Obj }; control?: Obj };

// Node strips types but does not compile JSX, so Vite's module runner loads the component.
const RECORD_URL = new URL("../site/src/components/Record.tsx", import.meta.url).pathname;
const { module: recordModule } = await runnerImport<{ default: ComponentType<{ ledger: unknown }> }>(
  RECORD_URL, { configFile: false, logLevel: "silent" });

function render(ledger: unknown, desktop = true): string {
  const g = globalThis as { window?: unknown };
  const media = { matches: desktop, addEventListener() {}, removeEventListener() {} };
  g.window = { matchMedia: () => media };
  try {
    return renderToStaticMarkup(createElement(recordModule.default, { ledger }));
  } finally {
    delete g.window;
  }
}

const text = (html: string): string => html.replace(/<[^>]*>/g, " ").replace(/\s+/g, " ");
const hasNumber = (s: string, n: number): boolean => new RegExp(`(^|[^0-9.])${n}([^0-9]|$)`).test(s);

/** A deep copy of the fixture with every field this view's new blocks read removed: an older payload. */
function older(): Payload {
  const p = structuredClone(fixture) as unknown as Payload;
  delete p.watch;
  delete p.account;
  delete p.stats.reviews;
  for (const h of HORIZONS) {
    delete p.stats.all[`avg_pctile_${h}`];
    delete p.stats.all[`n_pctile_${h}`];
  }
  if (p.control) {
    delete p.control.by_gate;
    delete p.control.matched;
  }
  return p;
}

/** Ledger stats for one group whose every count is `n`. */
function group(n: number, lowSample: boolean, extra: Obj = {}): Obj {
  const out: Obj = { picks: n, filled: n, not_filled: 0, stopped: 0, open: 0, low_sample: lowSample, avg_mfe_r: null,
    avg_mark_pct: null, avg_mark_ex_rsp: null };
  for (const h of HORIZONS) {
    Object.assign(out, { [`n_${h}`]: n, [`weeks_${h}`]: 1, [`avg_pct_${h}`]: null, [`avg_r_${h}`]: null, [`win_rate_${h}`]: null,
      [`avg_ex_rsp_${h}`]: null, [`avg_ex_spy_${h}`]: null, [`beat_rsp_${h}`]: null });
  }
  return { ...out, ...extra };
}

function reviews(n: number, lowSample: boolean): Obj {
  const out: Obj = { n, low_sample: lowSample };
  for (const h of HORIZONS) {
    Object.assign(out, { [`n_${h}`]: n, [`avg_rule_pct_${h}`]: null, [`avg_paper_pct_${h}`]: null, [`avg_paper_vs_rule_${h}`]: null });
  }
  return out;
}

function watchList(n: number, lowSample: boolean): Obj {
  const out: Obj = { n, low_sample: lowSample };
  for (const h of HORIZONS) {
    Object.assign(out, { [`n_${h}`]: n, [`avg_pct_${h}`]: null, [`avg_ex_rsp_${h}`]: null, [`beat_rsp_${h}`]: null });
  }
  return out;
}

type Values = { gross: number; book: number; unscaled: number; rsp: number };
const point = (date: string, v: Values): Obj =>
  ({ date, gross_pct: v.gross, book_pct: v.book, book_unscaled_pct: v.unscaled, rsp_same_weights_pct: v.rsp });

/** The older payload plus one new block. */
function withBlock(add: (p: Payload) => void): Payload {
  const p = older();
  add(p);
  return p;
}

const control = (p: Payload): Obj => {
  assert.ok(p.control, "the fixture carries a control block");
  return p.control;
};

// One distinctive count per block, so a number on the page can only come from that block.
const BLOCKS: { name: string; n: number; add: (p: Payload, n: number, low: boolean) => void }[] = [
  { name: "gate on", n: 417, add: (p, n, low) => { control(p).by_gate = { "gate on": group(n, low), "gate off": group(0, true) }; } },
  { name: "gate off", n: 523, add: (p, n, low) => { control(p).by_gate = { "gate on": group(0, true), "gate off": group(n, low) }; } },
  { name: "matched", n: 641, add: (p, n, low) => { control(p).matched = group(n, low); } },
  { name: "reviews", n: 758, add: (p, n, low) => { p.stats.reviews = reviews(n, low); } },
  { name: "watchlist", n: 869, add: (p, n, low) => { p.watch = { watchlist: watchList(n, low), avoid: watchList(0, true) }; } },
  { name: "avoid", n: 932, add: (p, n, low) => { p.watch = { watchlist: watchList(0, true), avoid: watchList(n, low) }; } },
];

test("the older-payload baseline renders and carries none of the distinctive counts", () => {
  for (const desktop of [true, false]) {
    const page = text(render(older(), desktop));
    for (const b of BLOCKS) assert.equal(hasNumber(page, b.n), false, `${b.n} already on the page`);
  }
});

for (const b of BLOCKS) {
  test(`${b.name}: the group shows its n, at phone and desktop width`, () => {
    for (const desktop of [true, false]) {
      const page = text(render(withBlock((p) => b.add(p, b.n, true)), desktop));
      assert.ok(hasNumber(page, b.n), `n = ${b.n} not shown (desktop ${desktop})`);
    }
  });

  test(`${b.name}: the group shows its low-sample flag`, () => {
    for (const desktop of [true, false]) {
      const low = render(withBlock((p) => b.add(p, b.n, true)), desktop);
      const enough = render(withBlock((p) => b.add(p, b.n, false)), desktop);
      assert.notEqual(low, enough, `low_sample makes no difference (desktop ${desktop})`);
    }
  });

  test(`${b.name}: a group with none in it renders without erroring`, () => {
    const page = text(render(withBlock((p) => b.add(p, 0, true))));
    assert.equal(hasNumber(page, b.n), false);
  });
}

test("a payload without by_gate, matched, reviews, watch, account or percentiles renders without erroring", () => {
  for (const desktop of [true, false]) assert.ok(render(older(), desktop).length > 0);
});

test("a payload with no control block at all still renders", () => {
  const p = older();
  delete p.control;
  assert.ok(render(p).length > 0);
});

test("by_gate alone, without matched, shows the gate split and hides the matched group", () => {
  const p = withBlock((q) => { control(q).by_gate = { "gate on": group(417, true), "gate off": group(523, true) }; });
  const page = text(render(p));
  assert.ok(hasNumber(page, 417));
  assert.ok(hasNumber(page, 523));
  assert.equal(hasNumber(page, 641), false);
});

test("matched alone, without by_gate, shows the matched group and hides the gate split", () => {
  const page = text(render(withBlock((q) => { control(q).matched = group(641, true); })));
  assert.ok(hasNumber(page, 641));
  assert.equal(hasNumber(page, 417), false);
  assert.equal(hasNumber(page, 523), false);
});

test("a watch block with only one of its two lists renders the one it has", () => {
  const onlyWatch = text(render(withBlock((q) => { q.watch = { watchlist: watchList(869, true) }; })));
  assert.ok(hasNumber(onlyWatch, 869));
  const onlyAvoid = text(render(withBlock((q) => { q.watch = { avoid: watchList(932, true) }; })));
  assert.ok(hasNumber(onlyAvoid, 932));
});

test("dropping a block's field hides it: the page with the field differs from the page without", () => {
  for (const b of BLOCKS) {
    assert.notEqual(render(withBlock((p) => b.add(p, b.n, true))), render(older()), b.name);
  }
});

// Percentile 0-100: shown rounded or to one decimal. Values chosen so each horizon is distinct.
const PCTILE: Record<(typeof HORIZONS)[number], number> = { "21": 81.4, "42": 27.6, "63": 64.2, "126": 38.8 };
const pctileShown = (page: string, v: number): boolean => hasNumber(page, Math.round(v)) || page.includes(v.toFixed(1));

test("the headline shows the average percentile at each horizon", () => {
  const base = text(render(older()));
  for (const v of Object.values(PCTILE)) assert.equal(pctileShown(base, v), false, `${v} already on the page`);
  const p = withBlock((q) => {
    for (const h of HORIZONS) Object.assign(q.stats.all, { [`avg_pctile_${h}`]: PCTILE[h], [`n_pctile_${h}`]: 3 });
  });
  for (const desktop of [true, false]) {
    const page = text(render(p, desktop));
    for (const h of HORIZONS) assert.ok(pctileShown(page, PCTILE[h]), `${h}: ${PCTILE[h]} not shown (desktop ${desktop})`);
  }
});

test("a null average percentile at some horizons still shows the horizon that has one", () => {
  const p = withBlock((q) => {
    for (const h of HORIZONS) Object.assign(q.stats.all, { [`avg_pctile_${h}`]: h === "21" ? PCTILE["21"] : null, [`n_pctile_${h}`]: h === "21" ? 1 : 0 });
  });
  assert.ok(pctileShown(text(render(p)), PCTILE["21"]));
});

// Account tiles: the latest point's values. One decimal, so either 1- or 2-decimal formatting shows them.
const LATEST_POINT: Values = { gross: 17.3, book: -2.9, unscaled: -13.7, rsp: 4.3 };
const accountShown = (page: string, v: number): boolean => page.includes(Math.abs(v).toFixed(1));

test("the account tiles show the latest point's gross, book, unscaled book and RSP values", () => {
  const base = text(render(older()));
  for (const v of Object.values(LATEST_POINT)) assert.equal(accountShown(base, v), false, `${v} already on the page`);
  const p = withBlock((q) => {
    q.account = [point("2026-11-02", { gross: 2.0, book: 0.1, unscaled: 0.4, rsp: 0.2 }), point(String(q.updated), LATEST_POINT)];
  });
  for (const desktop of [true, false]) {
    const page = text(render(p, desktop));
    for (const v of Object.values(LATEST_POINT)) assert.ok(accountShown(page, v), `${v} not shown (desktop ${desktop})`);
  }
});

test("an account series of a single point shows that point", () => {
  const page = text(render(withBlock((q) => { q.account = [point(String(q.updated), LATEST_POINT)]; })));
  for (const v of Object.values(LATEST_POINT)) assert.ok(accountShown(page, v), `${v} not shown`);
});

test("an empty account series renders without erroring and shows no account values", () => {
  const page = text(render(withBlock((q) => { q.account = []; })));
  for (const v of Object.values(LATEST_POINT)) assert.equal(accountShown(page, v), false);
});

test("without an account field the account values are hidden", () => {
  const page = text(render(older()));
  for (const v of Object.values(LATEST_POINT)) assert.equal(accountShown(page, v), false);
});

test("the synthetic fixture renders every block at phone and desktop width", () => {
  for (const desktop of [true, false]) assert.notEqual(render(fixture, desktop), render(older(), desktop));
});

// The fixture carries every field the earlier pipeline changes added, in the writers' shapes.
const loose = fixture as unknown as Payload;

test("fixture: control has by_gate with gate on and gate off, and a matched summary", () => {
  const c = control(loose);
  assert.deepEqual(Object.keys(c.by_gate as Obj).sort(), ["gate off", "gate on"]);
  for (const g of Object.values(c.by_gate as Obj)) assert.equal(typeof (g as Obj).low_sample, "boolean");
  assert.equal(typeof (c.matched as Obj).picks, "number");
  assert.equal(typeof (c.matched as Obj).low_sample, "boolean");
});

test("fixture: the headline stats carry avg_pctile and n_pctile at each horizon", () => {
  for (const h of HORIZONS) {
    assert.ok(`avg_pctile_${h}` in loose.stats.all, h);
    assert.equal(typeof loose.stats.all[`n_pctile_${h}`], "number", h);
  }
});

test("fixture: stats.reviews has n, the rule, paper and difference averages at each horizon, and low_sample", () => {
  const r = loose.stats.reviews as Obj;
  assert.equal(typeof r.n, "number");
  assert.equal(typeof r.low_sample, "boolean");
  for (const h of HORIZONS) {
    for (const k of ["n", "avg_rule_pct", "avg_paper_pct", "avg_paper_vs_rule"]) assert.ok(`${k}_${h}` in r, `${k}_${h}`);
  }
});

test("fixture: watch has a watchlist and an avoid summary with n, averages, beat RSP and low_sample", () => {
  const w = loose.watch as Obj;
  assert.deepEqual(Object.keys(w).sort(), ["avoid", "watchlist"]);
  for (const s of Object.values(w) as Obj[]) {
    assert.equal(typeof s.n, "number");
    assert.equal(typeof s.low_sample, "boolean");
    for (const h of HORIZONS) {
      for (const k of ["n", "avg_pct", "avg_ex_rsp", "beat_rsp"]) assert.ok(`${k}_${h}` in s, `${k}_${h}`);
    }
  }
});

test("fixture: account is a daily series ending at updated, each point with the five fields", () => {
  const a = loose.account as Obj[];
  assert.ok(Array.isArray(a) && a.length > 0);
  for (const pt of a) {
    assert.deepEqual(Object.keys(pt).sort(), ["book_pct", "book_unscaled_pct", "date", "gross_pct", "rsp_same_weights_pct"]);
  }
  assert.equal(a.at(-1)?.date, loose.updated);
});

test("fixture: picks carry pctile by horizon and a paper outcome in the writer's shape", () => {
  const picks = loose.picks as Obj[];
  assert.ok(picks.some((p) => p.pctile != null && typeof p.pctile === "object"));
  const graded = picks.find((p) => p.paper != null);
  assert.ok(graded, "no pick with a paper outcome");
  assert.deepEqual(Object.keys(graded.paper as Obj).sort(), ["exit_date", "exit_pct", "pct", "review_date", "rsp_pct"]);
});

// Compile-time: the types accept a payload written before these fields existed, and one in the writers' shapes.
test("types: an older payload without the new fields is still a Ledger", () => {
  const all = fixture.stats.all;
  const old: Ledger = { updated: "2026-11-13", picks: [],
    stats: { all, by_conviction: {}, by_setup: {}, cost_assumption: "x" },
    control: { all, picked: all, unpicked: all, by_setup: {}, rule: "x" } };
  assert.equal(old.picks.length, 0);
});

test("types: the new fields type-check in the writers' shapes", () => {
  const stats: LedgerStats = { ...fixture.stats.all, avg_pctile_21: 50, n_pctile_21: 20, avg_pctile_126: null, n_pctile_126: 0 };
  const pick: Pick = { ...(fixture.picks[0] as Pick), pctile: { "21": 50, "42": null },
    paper: { review_date: "2026-11-02", exit_date: "2026-11-03", exit_pct: -1.2, pct: { "21": -1.2 }, rsp_pct: { "21": 0.4 } } };
  const ledger: Ledger = { ...fixture,
    stats: { ...fixture.stats, all: stats,
      reviews: { n: 1, low_sample: true, n_21: 1, avg_rule_pct_21: -3.1, avg_paper_pct_21: -1.2, avg_paper_vs_rule_21: 1.9,
        n_126: 0, avg_rule_pct_126: null, avg_paper_pct_126: null, avg_paper_vs_rule_126: null } },
    control: { all: stats, picked: stats, unpicked: stats, by_setup: {}, rule: "x",
      by_gate: { "gate on": stats, "gate off": stats }, matched: stats },
    watch: { watchlist: { n: 0, low_sample: true, n_21: 0, avg_pct_21: null, avg_ex_rsp_21: null, beat_rsp_21: null },
      avoid: { n: 1, low_sample: true, n_21: 1, avg_pct_21: 2.0, avg_ex_rsp_21: 1.0, beat_rsp_21: 100 } },
    account: [{ date: "2026-01-15", gross_pct: 12.0, book_pct: 1.25, book_unscaled_pct: 2.5, rsp_same_weights_pct: 0.8 }],
    picks: [pick] };
  assert.equal(ledger.picks.length, 1);
});
