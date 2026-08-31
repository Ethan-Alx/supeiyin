import assert from "node:assert/strict";
import test from "node:test";

import { copyableJobDetails } from "../../src/jobForm.ts";

test("copyable subtitle-only details identify imported audio without claiming synthesis", () => {
  const text = copyableJobDetails({
    id: "job_local",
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
    subtitle_status: "generating",
    audio_artifact: {
      status: "completed",
      duration_ms: 4_767_200
    },
    created_at: "2026-07-21T00:00:00Z",
    updated_at: "2026-07-21T00:00:00Z"
  });

  assert.match(text, /任务类型: 仅匹配字幕/);
  assert.match(text, /导入音频状态: 已就绪/);
  assert.match(text, /导入音频时长: 4767\.2s/);
  assert.doesNotMatch(text, /音频产物状态/);
});

test("copyable REST job details label chunks and highlight retried chunks", () => {
  const text = copyableJobDetails(
    {
      id: "job_rest",
      display_name: "rest story",
      mode: "rest",
      language: "en-US",
      account_id: "account_1",
      region: "westus3",
      voice: {
        short_name: "en-US-Iris:MAI-Voice-2",
        output_format: "audio-24khz-160kbitrate-mono-mp3",
        rate: 1,
        pitch_hz: 0,
        volume: 1,
        style: "default",
        style_degree: 1
      },
      input_path: "C:\\secret\\story.txt",
      output_dir: "D:\\out",
      status: "completed",
      total_chunks: 11,
      completed_chunks: 11,
      failed_chunks: 0,
      input_characters: 45900,
      subtitle_source: "local_forced_alignment",
      subtitle_status: "completed",
      subtitle_pipeline_version: "2.4.1",
      voice_family: "MAI-Voice-2",
      batch_state: "experimental",
      input_count: 11,
      audio_duration_seconds: 3025.1,
      request_attempts: 31,
      chunk_summaries: [
        {
          sequence: 3,
          status: "completed",
          attempt: 5,
          duration_ms: 581000,
          request_id: "request-retried",
          error_code: null
        },
        {
          sequence: 4,
          status: "completed",
          attempt: 1,
          duration_ms: 260000,
          request_id: null,
          error_code: null
        }
      ],
      created_at: "2026-06-26T00:00:00Z",
      updated_at: "2026-06-26T00:10:00Z"
    },
    { appVersion: "2.4.1", accountName: "FFFashion" }
  );

  assert.match(text, /分段数: 11/);
  assert.doesNotMatch(text, /Batch 输入: 11/);
  assert.match(text, /#3 x5/);
  assert.match(text, /581s/);
  assert.match(text, /request-retried/);
});

test("copyable job details include active REST request telemetry", () => {
  const text = copyableJobDetails(
    {
      id: "job_running",
      display_name: "running story",
      mode: "rest",
      language: "en-US",
      account_id: "account_1",
      region: "westus3",
      voice: {
        short_name: "en-US-Iris:MAI-Voice-2",
        output_format: "audio-24khz-160kbitrate-mono-mp3",
        rate: 1,
        pitch_hz: 0,
        volume: 1,
        style: "default",
        style_degree: 1
      },
      input_path: "C:\\secret\\story.txt",
      output_dir: "D:\\out",
      status: "running",
      total_chunks: 11,
      completed_chunks: 3,
      failed_chunks: 0,
      input_characters: 45900,
      subtitle_status: "pending",
      voice_family: "MAI-Voice-2",
      batch_state: "experimental",
      request_attempts: 5,
      chunk_summaries: [
        {
          sequence: 5,
          status: "running",
          attempt: 1,
          duration_ms: null,
          request_id: "request-active",
          request_started_at: "2026-06-30T03:10:00+00:00",
          last_byte_at: "2026-06-30T03:12:38+00:00",
          received_bytes: 2_097_152,
          active_elapsed_seconds: 180.5,
          error_code: null
        }
      ],
      created_at: "2026-06-26T00:00:00Z",
      updated_at: "2026-06-26T00:10:00Z"
    },
    { appVersion: "2.4.4", accountName: "FFFashion" }
  );

  assert.match(text, /#5 180\.5s/);
  assert.match(text, /2\.0MB/);
  assert.match(text, /request-active/);
});
