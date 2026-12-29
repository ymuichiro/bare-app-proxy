import assert from "node:assert/strict";
import test from "node:test";
import type { FileItem } from "../src/api.ts";
import { observeCompletion } from "../src/features/file-transfer/completion.ts";

const pending: FileItem = { id: "sample", filename: "sample.txt", size: 12, status: "pending" };
const ready: FileItem = { ...pending, status: "ready" };
const immediate = async (milliseconds: number): Promise<void> => { assert.equal(milliseconds, 350); };

test("completion reflects pending then ready, without another upload", async () => {
  const responses = [[pending], [ready]];
  const seen: FileItem[][] = [];
  const result = await observeCompletion("sample", async () => responses.shift() ?? [], list => seen.push(list), () => true, immediate);
  assert.equal(result, "ready");
  assert.deepEqual(seen, [[pending], [ready]]);
});

test("missing completion stops after the existing read budget", async () => {
  let reads = 0;
  const result = await observeCompletion("sample", async () => { reads += 1; return [pending]; }, () => {}, () => true, immediate);
  assert.equal(result, "pending");
  assert.equal(reads, 12);
});

test("a reply arriving after leaving the workspace cannot update a new workspace", async () => {
  let active = true;
  let updated = false;
  const result = await observeCompletion("sample", async () => { active = false; return [ready]; }, () => { updated = true; }, () => active, immediate);
  assert.equal(result, "cancelled");
  assert.equal(updated, false);
});
