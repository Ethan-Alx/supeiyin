import assert from "node:assert/strict";
import test from "node:test";

import { selectVisibleJobs } from "../../src/jobs.ts";
import type { TtsJob } from "../../src/types.ts";

function job(id: string, status: TtsJob["status"], createdAt: string): TtsJob {
  return {
    id,
    display_name: id,
    mode: "rest",
    language: "en-US",
    account_id: "account-1",
    region: "southeastasia",
    voice: {
      short_name: "en-US-JennyMultilingualNeural",
      output_format: "audio-24khz-160kbitrate-mono-mp3",
      rate: 1,
      pitch_hz: 0,
      volume: 1,
      style: "default",
      style_degree: 1
    },
    input_path: "story.txt",
    output_dir: "out",
    status,
    total_chunks: 1,
    completed_chunks: status === "completed" ? 1 : 0,
    failed_chunks: 0,
    input_characters: 100,
    subtitle_status: status === "completed" ? "completed" : "pending",
    created_at: createdAt,
    updated_at: createdAt
  };
}

test("task list keeps active jobs visible ahead of recent history", () => {
  const jobs = [
    job("old-running", "running", "2026-01-01T00:00:00Z"),
    ...Array.from({ length: 60 }, (_, index) =>
      job(`completed-${index}`, "completed", `2026-02-${String(index + 1).padStart(2, "0")}T00:00:00Z`)
    )
  ];

  const visible = selectVisibleJobs(jobs, { limit: 50 });

  assert.equal(visible[0].id, "old-running");
  assert.equal(visible.length, 51);
  assert.equal(visible.some((item) => item.id === "completed-59"), true);
  assert.equal(visible.some((item) => item.id === "completed-0"), false);
});

test("task list can filter by search and subtitle repair state", () => {
  const needsRepair = job("repair-me", "completed", "2026-03-02T00:00:00Z");
  needsRepair.subtitle_status = "needs_repair";
  const jobs = [
    job("normal", "completed", "2026-03-01T00:00:00Z"),
    needsRepair,
    job("another", "running", "2026-03-03T00:00:00Z")
  ];

  assert.deepEqual(
    selectVisibleJobs(jobs, { query: "repair" }).map((item) => item.id),
    ["repair-me"]
  );
  assert.deepEqual(
    selectVisibleJobs(jobs, { status: "needs_repair" }).map((item) => item.id),
    ["repair-me"]
  );
});
