import assert from "node:assert/strict";
import test from "node:test";
import type { TtsJob } from "../../src/types.ts";

import {
  accountHealthPresentation,
  copyableJobDetails,
  jobControlPolicy,
  jobRowPrimaryAction,
  manuscriptSourcePayload,
  subtitleQualityPresentation,
  subtitleRebuildInProgressMessage,
  safeStyleForVoice,
  styleOptionsForVoice,
  taskNameForSelectedFile,
  voiceCapabilities
} from "../../src/jobForm.ts";

test("cancelled and unmeasured subtitle quality never claims publication", () => {
  for (const quality of [{ quality_level: "cancelled" }, { quality_level: "interrupted" }, {}]) {
    const result = subtitleQualityPresentation(quality as TtsJob["subtitle_quality"]);
    assert.notEqual(result.level, "publishable");
    assert.doesNotMatch(result.detail, /原稿覆盖完整/);
  }
});

test("task artifact state overrides clean but stale quality", () => {
  const quality = { quality_level: "publishable" as const, source_coverage: 1,
    word_split_count: 0, overlap_count: 0, flash_count: 0, hard_issue_count: 0 };
  const job = { subtitle_status: "needs_repair", srt_path: null,
    subtitle_quality: quality } as TtsJob;
  assert.equal(subtitleQualityPresentation(quality, job).level, "repair");
  assert.doesNotMatch(copyableJobDetails({ ...job, voice: {}, chunk_summaries: [] } as TtsJob), /质量分级: 可发布/);
  assert.notEqual(subtitleQualityPresentation(quality, { ...job, subtitle_status: "completed" }).level, "publishable");
  assert.equal(subtitleQualityPresentation(quality, { ...job, subtitle_status: "completed", srt_path: "ok.srt" }).level, "publishable");
});

test("selecting another manuscript always replaces the previous task name", () => {
  assert.equal(taskNameForSelectedFile("C:\\stories\\new-story.docx"), "new-story");
});

test("DragonHD voices are blocked from Batch in the desktop form", () => {
  const capabilities = voiceCapabilities("en-US-Jenny:DragonHDLatestNeural");

  assert.equal(capabilities.supportsBatch, false);
  assert.equal(capabilities.recommendedMode, "rest");
});

test("MAI voices expose Batch as an experimental probe", () => {
  const voiceOne = voiceCapabilities("en-US-Iris:MAI-Voice-1");
  const voiceTwo = voiceCapabilities("en-US-Harper:MAI-Voice-2");

  assert.equal(voiceOne.supportsBatch, true);
  assert.equal(voiceOne.recommendedMode, "rest");
  assert.equal(voiceOne.voiceFamily, "MAI-Voice-1");
  assert.equal(voiceOne.batchState, "experimental");
  assert.equal(voiceTwo.supportsBatch, true);
  assert.equal(voiceTwo.recommendedMode, "rest");
  assert.equal(voiceTwo.voiceFamily, "MAI-Voice-2");
  assert.equal(voiceTwo.batchState, "experimental");
});

test("submitted Batch jobs cannot be paused or cancelled locally", () => {
  const policy = jobControlPolicy("batch", true, "running");

  assert.equal(policy.canPause, false);
  assert.equal(policy.canCancel, false);
  assert.match(policy.reason, /Azure Batch .*提交/);
});

test("running REST jobs pause and cancel only at chunk boundaries", () => {
  const policy = jobControlPolicy("rest", false, "running");

  assert.equal(policy.canPause, true);
  assert.equal(policy.canCancel, true);
  assert.equal(policy.pauseLabel, "当前段完成后暂停");
  assert.equal(policy.cancelLabel, "取消后续段落");
});

test("task rows expose one status-aware primary action before the more menu", () => {
  assert.equal(
    jobRowPrimaryAction({
      mode: "rest",
      batchSubmitted: false,
      status: "running",
      canRecover: false,
      canRebuildSubtitles: false
    }),
    "pause"
  );
  assert.equal(
    jobRowPrimaryAction({
      mode: "rest",
      batchSubmitted: false,
      status: "recoverable_failed",
      canRecover: true,
      canRebuildSubtitles: false
    }),
    "recover"
  );
  assert.equal(
    jobRowPrimaryAction({
      mode: "batch",
      batchSubmitted: true,
      status: "completed",
      canRecover: false,
      canRebuildSubtitles: true
    }),
    "subtitles"
  );
});

test("subtitle rebuild actions explain when alignment is already running", () => {
  assert.equal(
    subtitleRebuildInProgressMessage({
      status: "subtitling",
      subtitle_status: "generating",
      display_name: "story"
    }),
    "story 正在对齐字幕，请等待当前任务完成。"
  );
  assert.equal(
    subtitleRebuildInProgressMessage({
      status: "completed",
      subtitle_status: "needs_repair",
      display_name: "story"
    }),
    ""
  );
});

test("styled voices still expose default as the universal style option", () => {
  assert.deepEqual(styleOptionsForVoice(["angry", "happy", "default", "angry"]), [
    "default",
    "angry",
    "happy"
  ]);
});

test("unsupported voice style falls back to default before preview or submit", () => {
  assert.equal(safeStyleForVoice("angry", ["angry", "happy"]), "angry");
  assert.equal(safeStyleForVoice("sad", ["angry", "happy"]), "default");
  assert.equal(safeStyleForVoice("default", ["angry", "happy"]), "default");
});

test("pasted manuscript text takes priority over a selected file", () => {
  assert.deepEqual(manuscriptSourcePayload("C:\\stories\\old.txt", "  新的粘贴文稿。  "), {
    input_text: "新的粘贴文稿。"
  });
});

test("selected file remains the source when pasted text is blank", () => {
  assert.deepEqual(manuscriptSourcePayload("C:\\stories\\story.txt", "   "), {
    input_path: "C:\\stories\\story.txt"
  });
});

test("subtitle warnings are presented as review guidance instead of failure", () => {
  const presentation = subtitleQualityPresentation({
    source_coverage: 1,
    word_split_count: 0,
    overlap_count: 0,
    max_chars: 50,
    warnings: [
      "173 cues exceed preferred character guidance",
      "309 cues exceed reading-speed guidance"
    ]
  });

  assert.equal(presentation.level, "review");
  assert.match(presentation.label, /建议抽查/);
  assert.match(presentation.detail, /部分字幕偏长/);
  assert.match(presentation.detail, /阅读速度偏快/);
});

test("summary subtitle quality with missing hard-gate fields is not treated as repair", () => {
  const presentation = subtitleQualityPresentation({
    quality_level: "review",
    warnings: ["136 cues exceed reading-speed guidance"]
  });

  assert.equal(presentation.level, "review");
  assert.match(presentation.label, /建议抽查/);
});

test("needs-repair quality is downgraded to review when hard gates are clean", () => {
  const presentation = subtitleQualityPresentation({
    quality_level: "needs_repair",
    source_coverage: 1,
    word_split_count: 0,
    overlap_count: 0,
    flash_count: 0,
    hard_issue_count: 0,
    warnings: [
      "174 cues exceed preferred character guidance",
      "136 cues exceed reading-speed guidance"
    ]
  });

  assert.equal(presentation.level, "review");
  assert.match(presentation.label, /建议抽查/);
  assert.match(presentation.detail, /部分字幕偏长/);
});

test("needs-repair quality remains repair when hard-gate fields are missing", () => {
  const presentation = subtitleQualityPresentation({
    quality_level: "needs_repair",
    warnings: ["174 cues exceed preferred character guidance"]
  });

  assert.equal(presentation.level, "repair");
  assert.match(presentation.label, /需修复/);
  assert.match(presentation.detail, /修复字幕/);
  assert.doesNotMatch(presentation.detail, /重建字幕/);
});

test("missing subtitles point to evidence-driven repair instead of blind rebuild", () => {
  const presentation = subtitleQualityPresentation();

  assert.equal(presentation.level, "repair");
  assert.match(presentation.detail, /修复字幕/);
  assert.doesNotMatch(presentation.detail, /仅重建字幕/);
});

test("explicit hard subtitle gates still require repair", () => {
  assert.equal(
    subtitleQualityPresentation({
      quality_level: "review",
      source_coverage: 0.91,
      warnings: []
    }).level,
    "repair"
  );
  assert.equal(
    subtitleQualityPresentation({
      quality_level: "review",
      hard_issue_count: 1,
      hard_issues: [{ sequence: 2, code: "overlap", duration_ms: 300 }]
    }).level,
    "repair"
  );
});

test("pending subtitle alignment is presented as queued work instead of failure", () => {
  const presentation = subtitleQualityPresentation({
    quality_level: "pending",
    alignment_progress: {
      stage: "waiting_subtitle_slot",
      event: "queued",
      message: "waiting for local subtitle worker",
      queue_position: 2,
      active_workers: 1,
      max_workers: 1
    }
  });

  assert.equal(presentation.level, "review");
  assert.match(presentation.label, /等待字幕资源/);
  assert.match(presentation.detail, /waiting for local subtitle worker/);
});

test("account health separates local service from Azure key availability", () => {
  assert.deepEqual(
    accountHealthPresentation({
      usage_warning_level: "ok",
      voice_count: 24,
      status: "ok"
    }),
    {
      tone: "ok",
      label: "Azure 账号可用",
      detail: "音色 24 个，本地估算额度正常"
    }
  );
  assert.equal(
    accountHealthPresentation({
      usage_warning_level: "warning",
      voice_count: 24,
      status: "ok"
    }).tone,
    "warning"
  );
  assert.equal(
    accountHealthPresentation({
      usage_warning_level: "ok",
      voice_count: 0,
      status: "invalid_key",
      last_error: "HTTP 401"
    }).tone,
    "danger"
  );
});

test("copyable job details include diagnostics without manuscript or secret key", () => {
  const text = copyableJobDetails(
    {
      id: "job_001",
      display_name: "story",
      mode: "batch",
      language: "en-US",
      account_id: "account_1",
      region: "southeastasia",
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
      total_chunks: 8,
      completed_chunks: 8,
      failed_chunks: 0,
      input_characters: 60734,
      subtitle_source: "local_forced_alignment",
      subtitle_timing_source: "local_forced_alignment",
      subtitle_status: "completed",
      subtitle_pipeline_version: "2.4.1",
      subtitle_quality: {
        mapping_confidence: .97,
        publication_passed: true,
        alignment_runtime: {inference_executed: false, timing_candidate_reused: true,
          candidate_runtime: {device_name: "NVIDIA GeForce RTX 4060"}},
        source_coverage: 1,
        word_split_count: 0,
        overlap_count: 0,
        max_chars: 50,
        warnings: ["2 cues exceed preferred duration guidance"],
        timing_trust: {
          provider: "local_forced_alignment",
          level: "trusted",
          anchor_count: 9321,
          anchors_per_minute: 132.9,
          max_anchor_chars: 14,
          max_anchor_duration_ms: 1800,
          duplicate_timestamp_ratio: 0,
          monotonic_violation_count: 0,
          reasons: [],
          warnings: []
        },
        timing_fallback_reason: "chunk 2: one timing anchor lasts 180.0 seconds"
      },
      batch_synthesis_id: "supeiyin-abc",
      batch_generation_seconds: 389,
      batch_download_seconds: 26,
      batch_download_method: "range",
      voice_family: "MAI-Voice-2",
      batch_state: "experimental",
      audio_duration_seconds: 4210,
      real_time_factor: 0.092,
      request_attempts: 0,
      created_at: "2026-06-26T00:00:00Z",
      updated_at: "2026-06-26T00:10:00Z"
    },
    { appVersion: "2.4.1", accountName: "张" }
  );

  assert.match(text, /速配音版本: 2\.4\.1/);
  assert.match(text, /任务 ID: job_001/);
  assert.match(text, /账号: 张/);
  assert.match(text, /字幕来源: local_forced_alignment/);
  assert.match(text, /Timing 可信度: trusted/);
  assert.match(text, /原文映射覆盖: 97.00%/);
  assert.match(text, /本次对齐执行: 复用时间数据，未运行对齐模型/);
  assert.match(text, /缓存记录设备: NVIDIA GeForce RTX 4060/);
  assert.match(text, /字幕发布校验: 已通过/);
  assert.match(text, /Timing 锚点: 9321/);
  assert.match(text, /Timing 回退原因: chunk 2/);
  assert.match(text, /质量分级:/);
  assert.doesNotMatch(text, /secret/);
  assert.doesNotMatch(text, /正文/);
});
