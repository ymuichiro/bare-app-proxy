import assert from "node:assert/strict";
import test from "node:test";
import { ApiError, listFiles, request, session } from "../src/api.ts";

const validSession = {
  authenticated: true,
  principalId: "synthetic-user",
  displayName: "Sample User",
  csrfToken: "synthetic-csrf",
  sessionExpiresAt: "2026-12-29T12:00:00Z",
  refreshAvailable: true,
};

test("invalid session expiry fails before a timer can use it, and retry recovers", async (context) => {
  const responses = [
    Response.json({ ...validSession, sessionExpiresAt: "invalid timestamp" }),
    Response.json(validSession),
  ];
  context.mock.method(globalThis, "fetch", async () => responses.shift());
  await assert.rejects(session(), /Invalid session expiry/);
  assert.equal((await session()).principalId, validSession.principalId);
});

test("a malformed error payload still preserves the response status", async (context) => {
  context.mock.method(globalThis, "fetch", async () => Response.json({ error: null }, { status: 401 }));
  await assert.rejects(request("/auth/me"), (error: unknown) => error instanceof ApiError && error.status === 401);
});

test("an invalid returned file ID cannot become a download path", async (context) => {
  const responses = [
    Response.json({ files: [{ id: "../other", filename: "sample.txt", size: 12, status: "ready" }] }),
    Response.json({ files: [{ id: "sample-id", filename: "sample.txt", size: 12, status: "ready" }] }),
  ];
  context.mock.method(globalThis, "fetch", async () => responses.shift());
  await assert.rejects(listFiles(), /Invalid file ID/);
  assert.equal((await listFiles())[0]?.id, "sample-id");
});
