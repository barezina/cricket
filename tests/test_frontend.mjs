// Exercise app.js the way a browser would: fake localStorage, real WebCrypto,
// and a fetch that echoes back what the client actually sent.
import { readFileSync } from "node:fs";
import { createHash } from "node:crypto";

const store = new Map();
globalThis.localStorage = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => store.set(k, String(v)),
};
let lastRequest = null;
globalThis.fetch = async (url, opts) => {
  lastRequest = { url, ...opts };
  return { ok: true, json: async () => ({ echoed: true }) };
};

const src = readFileSync(new URL("../web/app.js", import.meta.url), "utf8");
const { api, mine } = await import(
  "data:text/javascript," + encodeURIComponent(src + "\nexport { api, mine };")
);

let fails = 0;
const check = (label, a, b) => {
  const norm = (v) => (v && typeof v === "object" && !Array.isArray(v))
    ? Object.fromEntries(Object.keys(v).sort().map((k) => [k, norm(v[k])]))
    : v;
  const ok = JSON.stringify(norm(a)) === JSON.stringify(norm(b));
  console.log(`${ok ? "  ok" : "FAIL"}  ${label}${ok ? "" : `  (${JSON.stringify(a)} != ${JSON.stringify(b)})`}`);
  if (!ok) fails++;
};

// --- payload hashing: the thing CloudFront/Lambda will reject if wrong ------
await api("/list", { mine: {} });
const body = lastRequest.body;
check("POST used for a body", lastRequest.method, "POST");
check("same-origin /api prefix", lastRequest.url, "/api/list");
check("payload hash matches sha256 of the exact bytes sent",
  lastRequest.headers["x-amz-content-sha256"],
  createHash("sha256").update(body).digest("hex"));
check("content-type set", lastRequest.headers["content-type"], "application/json");

await api("/admin/session");
check("bodyless call is a GET", lastRequest.method, "GET");
check("no payload hash on GET", lastRequest.headers["x-amz-content-sha256"], undefined);

// --- localStorage bookkeeping ----------------------------------------------
mine.add("listA", "e1", "t1");
mine.add("listA", "e2", "t2");
mine.add("listB", "e3", "t3");
check("tokens recalled per list", mine.tokenFor("listA", "e2"), "t2");
check("no cross-list bleed", mine.tokenFor("listB", "e1"), undefined);
check("map shape sent to server", mine.all(), {
  listA: [{ entryId: "e1", token: "t1" }, { entryId: "e2", token: "t2" }],
  listB: [{ entryId: "e3", token: "t3" }],
});
mine.remove("listA", "e1");
check("removal forgets the token", mine.tokenFor("listA", "e1"), undefined);
check("siblings survive removal", mine.tokenFor("listA", "e2"), "t2");

// --- pruning keeps storage bounded ------------------------------------------
for (const n of [1, 2, 3, 4, 5, 6, 7]) mine.add(`2026${n}`, `x${n}`, `k${n}`);
const keys = Object.keys(mine.all()).sort();
check("keeps only the 5 most recent lists", keys.length, 5);
check("oldest pruned first", keys.includes("20261"), false);
check("newest retained", keys.includes("20267"), true);

console.log();
console.log(fails ? `${fails} FAILED` : "all frontend checks passed");
process.exit(fails ? 1 : 0);
