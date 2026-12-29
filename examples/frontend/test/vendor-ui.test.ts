import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import test from "node:test";

const repository = new URL("../../../", import.meta.url);

test("the demo and standalone entry use the fixed, original UI sources", () => {
  const sums = readFileSync(new URL("vendor/notelligent-ui/SHA256SUMS", repository), "utf8").trim().split("\n");
  assert.deepEqual(sums.map((line) => line.split(/\s+/)[1]), [
    "public/vendor/notelligent-ui/notelligent-ui.css",
    "vendor/notelligent-ui/notelligent-ui.mjs",
    "vendor/notelligent-ui/notelligent-ui.d.mts",
  ]);
  for (const line of sums) {
    const [digest, filename] = line.split(/\s+/);
    assert.ok(digest && filename);
    const bytes = readFileSync(new URL(filename, repository));
    assert.equal(createHash("sha256").update(bytes).digest("hex"), digest);
  }
});

test("shared CSS is loaded before the demo component overrides", () => {
  const entry = readFileSync(new URL("examples/frontend/src/main.tsx", repository), "utf8");
  assert.ok(entry.startsWith('import "../../../public/vendor/notelligent-ui/notelligent-ui.css";'));
});
