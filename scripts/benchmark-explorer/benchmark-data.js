"use strict";

const protocols = [
  ["ararat", "Neo4j (Spread)"],
  ["ararat_fifo", "Neo4j (FIFO)"],
  ["pg_skip", "PostgreSQL (SKIP LOCKED)"],
  ["pg_replay", "PostgreSQL (Event Replay)"],
  ["pg_poll", "PostgreSQL (Row-Lock Poll)"],
];
const metrics = ["mean_ms", "p95_ms", "throughput_tasks_s"];

function readResults(file) {
  const rows = file?.concurrency_scaling;
  if (!Array.isArray(rows) || !rows.length) {
    throw new Error("The file has no worker-scaling results.");
  }

  const workers = new Set();
  let hasMeasurements = false;
  for (const row of rows) {
    if (!Number.isSafeInteger(row?.daemons) || row.daemons < 1 || workers.has(row.daemons)) {
      throw new Error("Worker counts must be unique positive integers.");
    }
    workers.add(row.daemons);

    for (const [key] of protocols) {
      for (const metric of metrics) {
        const value = row[`${key}_${metric}`];
        if (value == null) continue;
        if (!Number.isFinite(value) || value < 0) {
          throw new Error("Measurements must be finite, non-negative numbers.");
        }
        hasMeasurements = true;
      }
    }
  }
  if (!hasMeasurements) throw new Error("The file has no recognized measurements.");
  return [...rows].sort((first, second) => first.daemons - second.daemons);
}

if (typeof module !== "undefined") module.exports = { readResults };
