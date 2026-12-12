import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import test from "node:test";

import { shouldUseNamedPipeFallback } from "../../src/transport.ts";

test("timed-out cache cleanup may retry through the idempotent pipe path", () => {
  assert.equal(
    shouldUseNamedPipeFallback("POST", "/diagnostics/cache-cleanup", true),
    true,
  );
});

test("timed-out job creation only retries through pipe with payload idempotency", () => {
  assert.equal(shouldUseNamedPipeFallback("POST", "/jobs", true), false);
  assert.equal(
    shouldUseNamedPipeFallback(
      "POST",
      "/jobs",
      true,
      JSON.stringify({ client_request_id: "request-safe-retry" }),
    ),
    true,
  );
  assert.equal(
    shouldUseNamedPipeFallback(
      "POST",
      "/subtitle-jobs",
      true,
      JSON.stringify({ client_request_id: "subtitle-safe-retry" }),
    ),
    true,
  );
});

test("timed-out non-idempotent account creation does not retry through pipe", () => {
  assert.equal(
    shouldUseNamedPipeFallback(
      "POST",
      "/accounts",
      true,
      JSON.stringify({ display_name: "account" }),
    ),
    false,
  );
  assert.equal(
    shouldUseNamedPipeFallback(
      "POST",
      "/accounts",
      true,
      JSON.stringify({
        display_name: "account",
        client_request_id: "account-request-safe-001",
      }),
    ),
    true,
  );
});

test("timed-out reads may use the pipe fallback", () => {
  assert.equal(shouldUseNamedPipeFallback("GET", "/jobs", true), true);
});

test("read-only bundle preview may retry through pipe without creating a task", () => {
  assert.equal(shouldUseNamedPipeFallback("POST", "/subtitle-imports/preview", true), true);
});

test("named pipe fallback uses null body for 204/205/304 Response construction", () => {
  const apiSource = readFileSync(join(process.cwd(), "src", "api.ts"), "utf-8");
  assert.match(apiSource, /pipeResponse\.status === 204/);
  assert.match(apiSource, /new Response\(nullBodyStatus \? null : pipeResponse\.body/);
  for (const status of [204, 205, 304]) {
    const res = new Response(null, { status });
    assert.equal(res.status, status);
  }
});

test("ambiguous network errors never replay unkeyed mutations", () => {
  for (const path of ["/accounts/a/preview", "/accounts/a/usage-adjustments",
    "/accounts/a/quota-periods/reset", "/jobs", "/subtitle-jobs"]) {
    assert.equal(shouldUseNamedPipeFallback("POST", path, false, "{}"), false);
  }
  assert.equal(shouldUseNamedPipeFallback("DELETE", "/jobs/a", false), false);
});
