// Validates the TypeScript fossil-search port against fixtures dumped
// from the Python reference (scripts/dump_fossil_fixtures.py).
//
// This is the gate for the client-side search: app/fossils.py's math is
// independently cross-checked against poedb.tw and Craft of Exile, and a
// translation bug here would undo that validation silently -- plans
// would just start quoting slightly wrong fossil costs with no visible
// symptom. So the port must reproduce the reference answers exactly.
//
// Run with:  node --experimental-strip-types validate.mjs
// (or after `npx tsc` compiles the .ts files, point it at the output)

import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

const here = dirname(fileURLToPath(import.meta.url));
const { searchBestCombo } = await import("./search.ts");

const fixtures = JSON.parse(
  readFileSync(join(here, "__fixtures__", "fossil_search_fixtures.json"), "utf8"),
);

// Probabilities and costs are floats produced by long chains of
// multiplication/summation, so bit-exactness isn't a fair bar across
// languages; anything above this is a real behavioural difference, not
// float noise.
const REL_TOL = 1e-9;

function close(a, b) {
  if (a === b) return true;
  if (!Number.isFinite(a) || !Number.isFinite(b)) return a === b;
  return Math.abs(a - b) <= REL_TOL * Math.max(Math.abs(a), Math.abs(b), 1);
}

let checked = 0;
let failed = 0;
const t0 = performance.now();

for (const fx of fixtures) {
  for (const { job, expected } of fx.jobs) {
    checked++;
    const got = searchBestCombo(job, fx.client_data);
    const label = `${fx.name} job#${job.job_id}`;

    if (expected === null || got === null) {
      if (expected !== got) {
        failed++;
        console.log(`FAIL ${label}: expected ${expected === null ? "no combo" : "a combo"}, got ${got === null ? "no combo" : "a combo"}`);
      } else {
        console.log(`ok   ${label}: no viable combo (matches reference)`);
      }
      continue;
    }

    const problems = [];
    const gotIds = got.fossil_ids.join("+");
    const expIds = expected.fossil_ids.join("+");
    if (gotIds !== expIds) problems.push(`fossils ${gotIds} != ${expIds}`);
    if (got.resonator_id !== expected.resonator_id) problems.push(`resonator ${got.resonator_id} != ${expected.resonator_id}`);
    if (!close(got.probability, expected.probability)) problems.push(`p ${got.probability} != ${expected.probability}`);
    if (!close(got.per_attempt_cost_chaos, expected.per_attempt_cost_chaos)) problems.push(`per-attempt ${got.per_attempt_cost_chaos} != ${expected.per_attempt_cost_chaos}`);
    if (!close(got.total_cost_chaos, expected.total_cost_chaos)) problems.push(`total ${got.total_cost_chaos} != ${expected.total_cost_chaos}`);

    if (problems.length) {
      failed++;
      console.log(`FAIL ${label}: ${problems.join("; ")}`);
    } else {
      console.log(`ok   ${label}: ${expIds} -> ${expected.total_cost_chaos.toFixed(2)}c`);
    }
  }
}

const secs = (performance.now() - t0) / 1000;
console.log(`\n${checked - failed}/${checked} jobs match the Python reference  (${secs.toFixed(1)}s)`);
process.exit(failed === 0 ? 0 : 1);
