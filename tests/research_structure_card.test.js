"use strict";
// Research trade-plan tab: live-chain option structure card renders legs/numbers, escapes markup, and vanishes when empty.
const assert = require("assert");
const fs = require("fs");
const path = require("path");

const s = fs.readFileSync(path.join(__dirname, "..", "web", "research.html"), "utf8");
const a = s.indexOf("function renderStructureCandidatesCard");
const b = s.indexOf("function renderTradePlanTab");
assert.ok(a > 0 && b > a, "card function not found");
const escapeHtml = (v) => String(v).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const fn = new Function("escapeHtml", s.slice(a, b) + "; return renderStructureCandidatesCard;")(escapeHtml);

assert.strictEqual(fn(undefined), "");
assert.strictEqual(fn([]), "");
const html = fn([
  { structure: "BEAR_PUT_SPREAD<x>", expiry: "2026-12-18", kind: "DEBIT", net_debit: 1.92, max_profit: 4.08, max_loss: 1.92, reward_risk: 2.12,
    breakevens: [738.08], legs: [{ side: "P", strike: 740, qty: 1 }, { side: "P", strike: 734, qty: -1 }], measurement: { status: "UNMEASURED", n: 0 } },
  { structure: "X", net_debit: null },
]);
assert.ok(html.includes("+1×740P") && html.includes("−1×734P") && html.includes("$192") && html.includes("$408") && html.includes("2.12R"));
assert.ok(html.includes("738.08") && html.includes("2026-12-18") && html.includes("UNMEASURED n=0"));
assert.ok(!html.includes("<x>") && html.includes("∞") && html.includes("n/a"), "hostile candidate must be escaped / null-safe");
console.log("research structure card ok");
