const assert = require("node:assert/strict");
const test = require("node:test");
const { readResults } = require("../scripts/benchmark-explorer/benchmark-data.js");
const bundled = require("../scripts/benchmark_results.json");

test("reads the bundled measurements and sorts sparse results without changing them", () => {
  assert.deepEqual(readResults(bundled).map(row => row.daemons), [1, 2, 4, 8, 16]);
  const sparse = [{ daemons: 2 }, { daemons: 1, ararat_mean_ms: 0 }];
  assert.deepEqual(readResults({ concurrency_scaling: sparse }), [sparse[1], sparse[0]]);
  assert.equal(sparse[0].daemons, 2);
});

test("rejects missing results, duplicate workers, and invalid measurements", () => {
  assert.throws(() => readResults({}), /no worker-scaling results/);
  const row = { daemons: 1, ararat_mean_ms: 2 };
  assert.throws(() => readResults({ concurrency_scaling: [row, row] }), /unique positive integers/);
  assert.throws(() => readResults({ concurrency_scaling: [{ ...row, ararat_mean_ms: "2" }] }), /finite/);
});
