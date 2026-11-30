import assert from "node:assert/strict";
import test from "node:test";

import { queueAgeSeconds, queueSummary, jobStatusLabel, progressOf } from "../../src/features/tasks/taskUtils.ts";
import { isActiveJob } from "../../src/jobs.ts";
import type { TtsJob } from "../../src/types.ts";

test("terminal subtitles end stale queues and retain last progress", () => {
  const job = { account_id: "local-subtitle", status: "completed", subtitle_status: "needs_repair",
    subtitle_quality: { quality_level: "cancelled", alignment_progress: { stage: "waiting_subtitle_slot", progress_percent: 39 } },
    queue: { queue_reason: "accepted", queue_since: "2026-01-01T00:00:00Z" } } as TtsJob;
  assert.equal(jobStatusLabel(job), "字幕已取消");
  assert.doesNotMatch(queueSummary(job), /已等待/);
  assert.equal(progressOf(job), 39);
  assert.equal(isActiveJob(job), false);
  assert.equal(isActiveJob({ ...job, subtitle_status: "generating" }), true);
});

test("queue summary explains age, gate, position and stage in user language", () => {
  const job = {
    status: "queued",
    queue: {
      accepted_at: "2026-08-24T12:00:00.000Z",
      queue_since: "2026-08-24T12:00:10.000Z",
      queue_reason: "waiting_scheduler",
      waiting_gate: "account_job_limit",
      position_hint: 3,
      current_stage: "awaiting_scheduler"
    }
  } as TtsJob;
  const now = Date.parse("2026-08-24T12:01:10.000Z");

  assert.equal(queueAgeSeconds(job, now), 60);
  assert.equal(
    queueSummary(job, now),
    "等待调度名额 · 已等待 1m0s · 等待 当前账号任务并发 · 位置 3 · 阶段 等待调度"
  );
});

test("terminal queue summary does not keep reporting a growing wait", () => {
  const job = {
    status: "completed",
    queue: {
      queue_since: "2026-08-24T12:00:00.000Z",
      queue_reason: "completed",
      current_stage: "artifact_published"
    }
  } as TtsJob;

  assert.equal(
    queueSummary(job, Date.parse("2026-08-24T13:00:00.000Z")),
    "已完成 · 阶段 产物已发布"
  );
});
