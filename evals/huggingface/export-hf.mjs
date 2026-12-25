#!/usr/bin/env node
// Writes data/train.jsonl for the Hugging Face dataset sandboxapis/olympus-labs-evals.
//
//     node evals/huggingface/export-hf.mjs
//
// Node 22, no dependencies. `expected` and `tool_calls` are JSON-encoded strings
// because `expected.value` is a string, an integer or a boolean depending on the
// item, and Arrow, which `datasets` loads into, needs one type per column.
//
// The first ten columns are the ones published on 2026-10-10 and keep their names
// and meaning, so `row["expected"]` and `split="train"` go on working. The columns
// after `pin_host` were added on 2026-12-25 for a harness that wants plain values:
// `expected_answer` is the value as text, typed by `answer_type`, and a row that
// reads two providers lists both in `providers` and `base_urls`.
import { readFileSync, statSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { here as evals, pack, rows, writeJsonl } from "../rows.mjs";

const out = join(evals, "huggingface", "data", "train.jsonl");
const providerOf = Object.fromEntries(Object.entries(pack.hosts).map(([provider, host]) => [host, provider]));
const unique = (xs) => [...new Set(xs)];
const answerType = (e) => (e.match === "count" || Number.isInteger(e.value) ? "integer" : typeof e.value === "boolean" ? "boolean" : "string");
const n = writeJsonl(out, rows().map((r) => ({
  id: r.id,
  provider: r.provider,
  question: r.question,
  expected: JSON.stringify(r.expected),
  request_url: r.request_url,
  request_method: r.request_method,
  tool_calls: JSON.stringify(r.tool_calls),
  difficulty: r.difficulty,
  guarded_by: r.guarded_by,
  pin_host: r.pin_host,
  providers: unique(r.tool_calls.map((c) => providerOf[new URL(c.url).host])),
  base_urls: unique(r.tool_calls.map((c) => new URL(c.url).origin)),
  expected_answer: String(r.expected.value),
  answer_type: answerType(r.expected),
  match: r.expected.match,
  answer_path: r.expected.path,
  request_paths: r.tool_calls.map((c) => `${c.method} ${c.url}`),
  request_bodies: r.tool_calls.map((c) => c.body ?? ""),
  pack_version: r.pack_version,
})));
if (n !== pack.items.length) throw new Error(`wrote ${n} rows for ${pack.items.length} items`);

// Keep the card's dataset_info split note in step with the file just written. num_bytes is
// the JSONL file's size; `datasets` reports the Arrow size instead, and only the count is checked.
const card = join(evals, "huggingface", "README.md"), bytes = statSync(out).size;
writeFileSync(card, readFileSync(card, "utf8")
  .replace(/(- name: train\n\s+num_bytes: )\d+(\n\s+num_examples: )\d+/, `$1${bytes}$2${n}`));
console.log(`${n} rows, ${bytes} bytes -> ${out} (split: train, ${pack.version})`);
