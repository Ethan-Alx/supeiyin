import assert from "node:assert/strict";
import test from "node:test";

import {
  isAmbiguousSubmissionError,
  reconcileSubmittedJob,
} from "../../src/submission.ts";
import type { TtsJob } from "../../src/types.ts";

function queuedJob(): TtsJob {
  const now = "2026-07-30T07:00:00Z";
  return {
    id: "job_request_confirmed",
    display_name: "confirmed",
    mode: "batch",
    language: "en-US",
    account_id: "account-1",
    region: "southeastasia",
    voice: {
      short_name: "en-US-JennyNeural",
      output_format: "audio-24khz-160kbitrate-mono-mp3",
      rate: 1,
      pitch_hz: 0,
      volume: 1,
      style: "default",
      style_degree: 1,
    },
    input_path: "story.docx",
    output_dir: "out",
    status: "queued",
    total_chunks: 0,
    completed_chunks: 0,
    failed_chunks: 0,
    input_characters: 0,
    subtitle_status: "pending",
    created_at: now,
    updated_at: now,
  };
}

test("ambiguous local timeout is distinguished from a rejected submission", () => {
  assert.equal(
    isAmbiguousSubmissionError(
      new Error("本地服务请求超时（30 秒）。任务可能已经被服务接收，请先刷新任务列表对账"),
    ),
    true,
  );
  assert.equal(isAmbiguousSubmissionError(new Error("账号已停用")), false);
});

test("submission reconciliation polls the idempotency record until the job appears", async () => {
  let calls = 0;
  const job = queuedJob();

  const result = await reconcileSubmittedJob(
    async () => {
      calls += 1;
      return calls < 3 ? { found: false, job: null } : { found: true, job };
    },
    { attempts: 4, delayMs: 0 },
  );

  assert.equal(calls, 3);
  assert.equal(result?.id, job.id);
});
