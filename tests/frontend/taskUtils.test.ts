import assert from "node:assert/strict";
import test from "node:test";

import {
  jobStatusLabel,
  progressOf,
  subtitleRecoveryNextStep
} from "../../src/features/tasks/taskUtils.ts";
import type { SubtitleRecoveryPlan, TtsJob } from "../../src/types.ts";

function subtitleOnlyJob(subtitleStatus: NonNullable<TtsJob["subtitle_status"]>): TtsJob {
  return {
    id: "local-subtitle-job",
    display_name: "日本語字幕",
    job_kind: "subtitle_only",
    mode: "rest",
    language: "ja-JP",
    account_id: "local-subtitle",
    region: "local",
    voice: {
      short_name: "local-subtitle-only",
      output_format: "audio-24khz-160kbitrate-mono-mp3",
      rate: 1,
      pitch_hz: 0,
      volume: 1,
      style: "default",
      style_degree: 1
    },
    input_path: "story.txt",
    output_dir: "out",
    status: "completed",
    total_chunks: 1,
    completed_chunks: 1,
    failed_chunks: 0,
    subtitle_status: subtitleStatus,
    created_at: "2026-07-21T00:00:00Z",
    updated_at: "2026-07-21T00:00:00Z"
  };
}

test("subtitle-only task status follows subtitle work instead of imported audio", () => {
  assert.equal(jobStatusLabel(subtitleOnlyJob("pending")), "字幕等待匹配");
  assert.equal(jobStatusLabel(subtitleOnlyJob("generating")), "字幕匹配中");
  assert.equal(jobStatusLabel(subtitleOnlyJob("needs_repair")), "字幕待修复");
  assert.equal(jobStatusLabel(subtitleOnlyJob("completed")), "字幕已完成");
  assert.equal(progressOf(subtitleOnlyJob("generating")), 0);
  assert.equal(progressOf(subtitleOnlyJob("completed")), 100);
});

function recoveryPlan(
  overrides: Partial<SubtitleRecoveryPlan> = {}
): SubtitleRecoveryPlan {
  return {
    failure_class: "layout_boundary",
    provider_strategy: "reuse_trusted_timing",
    mapping_strategy: "reuse",
    layout_strategy: "relayout",
    changed_dimensions: ["layout"],
    estimated_scope: "仅重新排版字幕",
    retry_sequences: [],
    fingerprint: "plan-1",
    executable: true,
    required_action: "none",
    relayout_only: true,
    ...overrides
  };
}

test("subtitle recovery executes a valid cause-driven plan", () => {
  assert.deepEqual(subtitleRecoveryNextStep(recoveryPlan()), {
    kind: "execute"
  });
});

test("subtitle recovery repairs runtime before forcing local alignment", () => {
  assert.deepEqual(
    subtitleRecoveryNextStep(
      recoveryPlan({
        executable: false,
        required_action: "repair_runtime",
        relayout_only: false
      })
    ),
    { kind: "repair_runtime" }
  );
});

test("subtitle recovery refuses probability retry for mismatched source and audio", () => {
  assert.deepEqual(
    subtitleRecoveryNextStep(
      recoveryPlan({
        executable: false,
        required_action: "replace_source_or_audio",
        estimated_scope: "更换匹配的文稿或音频后重新创建仅匹配字幕任务",
        relayout_only: false
      })
    ),
    {
      kind: "replace_input",
      message: "检测到文稿与音频不一致，请使用正确文稿和音频新建“仅匹配字幕”任务。"
    }
  );
});
