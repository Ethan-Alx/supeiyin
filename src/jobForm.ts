import type { AccountUsageSummary, TtsJob } from "./types";

export interface VoiceCapabilities {
  supportsBatch: boolean;
  recommendedMode: "rest" | "batch";
  voiceFamily: string;
  batchState: "static_supported" | "live_supported" | "auth_failed" | "unsupported" | "experimental";
  batchWarning?: string;
}

export type HealthTone = "ok" | "warning" | "danger" | "unknown";

export interface AccountHealthInput {
  status?: string | null;
  tone?: HealthTone | null;
  usage_warning_level?: AccountUsageSummary["warning_level"] | null;
  daily_warning_level?: AccountUsageSummary["daily_warning_level"] | null;
  today_billable_characters?: number | null;
  daily_critical_threshold?: number | null;
  voice_count?: number | null;
  last_error?: string | null;
}

export interface AccountHealthPresentation {
  tone: HealthTone;
  label: string;
  detail: string;
}

export interface SubtitleQualityPresentation {
  level: "publishable" | "review" | "repair";
  label: string;
  detail: string;
}

export interface JobControlPolicy {
  canPause: boolean;
  canResume: boolean;
  canCancel: boolean;
  pauseLabel: string;
  cancelLabel: string;
  reason: string;
}

export function subtitleRebuildInProgressMessage(
  job: Pick<TtsJob, "status" | "subtitle_status" | "display_name">
): string {
  if (job.status === "subtitling" || job.subtitle_status === "generating") {
    return `${job.display_name} 正在对齐字幕，请等待当前任务完成。`;
  }
  return "";
}

export type JobRowPrimaryAction =
  | "pause"
  | "resume"
  | "recover"
  | "retry"
  | "subtitles"
  | "open";

export type ManuscriptSourcePayload =
  | { input_text: string; input_path?: never }
  | { input_path: string; input_text?: never };

export function manuscriptSourcePayload(
  inputPath: string,
  inputText: string
): ManuscriptSourcePayload {
  const text = inputText.trim();
  if (text) return { input_text: text };
  return { input_path: inputPath.trim() };
}

export function taskNameForSelectedFile(path: string): string {
  const name = path.split(/[\\/]/).pop() || "";
  return name.replace(/\.[^.]+$/, "");
}

export function voiceCapabilities(shortName: string): VoiceCapabilities {
  const compact = shortName.replaceAll("-", "").replaceAll("_", "").toLowerCase();
  if (compact.includes("dragonhd")) {
    const voiceFamily = compact.includes("omni")
      ? "DragonHD Omni"
      : compact.includes("flash")
        ? "DragonHD Flash"
        : "DragonHD";
    return {
      supportsBatch: false,
      recommendedMode: "rest",
      voiceFamily,
      batchState: "unsupported",
      batchWarning: "DragonHD voices are limited to real-time synthesis."
    };
  }
  if (shortName.toLowerCase().includes("mai-voice-2")) {
    return {
      supportsBatch: true,
      recommendedMode: "rest",
      voiceFamily: "MAI-Voice-2",
      batchState: "experimental",
      batchWarning:
        "MAI Batch support depends on the current region and voice; subtitles may require local alignment."
    };
  }
  if (shortName.toLowerCase().includes("mai-voice-1")) {
    return {
      supportsBatch: true,
      recommendedMode: "rest",
      voiceFamily: "MAI-Voice-1",
      batchState: "experimental",
      batchWarning:
        "MAI Batch support depends on the current region and voice; subtitles may require local alignment."
    };
  }
  if (compact.includes("multilingual")) {
    return {
      supportsBatch: true,
      recommendedMode: "batch",
      voiceFamily: "Multilingual",
      batchState: "static_supported"
    };
  }
  return {
    supportsBatch: true,
    recommendedMode: "batch",
    voiceFamily: "Neural",
    batchState: "static_supported"
  };
}

export function styleOptionsForVoice(styles: string[] = []): string[] {
  const seen = new Set<string>(["default"]);
  const options = ["default"];
  for (const style of styles) {
    const normalized = style.trim();
    if (!normalized || seen.has(normalized)) continue;
    seen.add(normalized);
    options.push(normalized);
  }
  return options;
}

export function safeStyleForVoice(style: string, styles: string[] = []): string {
  return style === "default" || styles.includes(style) ? style : "default";
}

export function jobControlPolicy(
  mode: "rest" | "batch",
  batchSubmitted: boolean,
  status: string
): JobControlPolicy {
  const batchLocked =
    mode === "batch" && (batchSubmitted || !["queued", "paused"].includes(status));
  const terminal = ["completed", "recoverable_failed", "failed", "cancelled", "interrupted"].includes(status);
  const canResume = status === "paused" || status === "pausing";
  return {
    canPause:
      !batchLocked &&
      !canResume &&
      (status === "queued" || (mode === "rest" && ["running", "downloading"].includes(status))),
    canResume,
    canCancel: !batchLocked && !terminal && status !== "cancelling",
    pauseLabel: mode === "rest" && status !== "queued" ? "当前段完成后暂停" : "暂停排队",
    cancelLabel: mode === "rest" && status !== "queued" ? "取消后续段落" : "取消任务",
    reason: batchLocked
      ? "Azure Batch 正在提交或已提交，无法暂停或取消；删除任务记录也不会停止 Azure 处理或计费。"
      : ""
  };
}

export function jobRowPrimaryAction(input: {
  mode: "rest" | "batch";
  batchSubmitted: boolean;
  status: string;
  canRecover: boolean;
  canRebuildSubtitles: boolean;
}): JobRowPrimaryAction {
  const policy = jobControlPolicy(input.mode, input.batchSubmitted, input.status);
  if (policy.canResume) return "resume";
  if (policy.canPause) return "pause";
  if (input.canRecover) return "recover";
  if (["recoverable_failed", "failed", "interrupted", "cancelled"].includes(input.status)) {
    return "retry";
  }
  if (input.canRebuildSubtitles) return "subtitles";
  return "open";
}

export function subtitleQualityPresentation(
  quality?: TtsJob["subtitle_quality"],
  job?: Pick<TtsJob, "subtitle_status" | "subtitle_artifact" | "srt_path">
): SubtitleQualityPresentation {
  if (quality?.quality_level === "cancelled" || quality?.quality_level === "interrupted") {
    return { level: "repair", label: quality.quality_level === "cancelled" ? "字幕已取消" : "字幕已中断",
      detail: "本次字幕未完成，尚不能发布；已保留音频和处理记录。" };
  }
  if (job && !["pending", "generating"].includes(job.subtitle_status || "")) {
    const artifact = job.subtitle_artifact;
    const completed = job.subtitle_status === "completed" &&
      (artifact ? artifact.status === "completed" && !!artifact.srt_path : !!job.srt_path);
    if (!completed) return { level: "repair", label: "字幕未完成",
      detail: "当前没有已确认发布的字幕产物；音频仍可使用，请查看错误或点击“修复字幕”。" };
  }
  if (job && ["pending", "generating"].includes(job.subtitle_status || "") && quality?.quality_level !== "pending") {
    return { level: "review", label: "字幕等待完成", detail: "字幕尚未完成，暂不能发布。" };
  }
  if (!quality) {
    return {
      level: "repair",
      label: "字幕未生成",
      detail: "音频完成后可打开任务详情，点击“修复字幕”，程序会自动处理异常片段。"
    };
  }
  if (quality.quality_level === "pending") {
    const progress = quality.alignment_progress;
    const waiting =
      progress?.stage === "waiting_subtitle_slot" || progress?.event === "queued";
    return {
      level: "review",
      label: waiting ? "等待字幕资源" : "字幕生成中",
      detail: progress?.message || "本地字幕对齐正在排队或运行中，请等待进度更新。"
    };
  }
  const warnings = quality.warnings || [];
  const hasSourceCoverageFailure =
    typeof quality.source_coverage === "number" && quality.source_coverage < 0.98;
  const hasWordSplitFailure =
    typeof quality.word_split_count === "number" && quality.word_split_count > 0;
  const hasOverlapFailure =
    typeof quality.overlap_count === "number" && quality.overlap_count > 0;
  const hasFlashFailure =
    typeof quality.flash_count === "number" && quality.flash_count > 0;
  const hasExplicitHardIssue =
    typeof quality.hard_issue_count === "number" && quality.hard_issue_count > 0;
  const hasLanguageUnitBreakFailure =
    typeof quality.language_unit_break_count === "number" &&
    quality.language_unit_break_count > 0;
  const hardGateFieldsKnown =
    typeof quality.source_coverage === "number" &&
    typeof quality.word_split_count === "number" &&
    typeof quality.overlap_count === "number" &&
    typeof quality.flash_count === "number" &&
    typeof quality.hard_issue_count === "number";
  const hasHardIssue =
    hasExplicitHardIssue ||
    hasSourceCoverageFailure ||
    hasWordSplitFailure ||
    hasOverlapFailure ||
    hasFlashFailure ||
    hasLanguageUnitBreakFailure ||
    quality.timing_trust?.level === "untrusted";
  const shouldTreatNeedsRepairAsHardFailure =
    quality.quality_level === "needs_repair" && (!hardGateFieldsKnown || hasHardIssue);
  if (shouldTreatNeedsRepairAsHardFailure || hasHardIssue) {
    const hardExample = quality.hard_issues?.[0];
    const hardDetail = hardExample
      ? `发布门禁：第 ${hardExample.sequence ?? "?"} 条 ${hardExample.code ?? "quality"}，${hardExample.chars ?? "-"} 字 / ${hardExample.duration_ms ?? "-"}ms。`
      : "";
    return {
      level: "repair",
      label: "需修复",
      detail: `${hardDetail}字幕存在缺失、重叠、切词或极端时间分配问题，请点击“修复字幕”进行强化修复。`
    };
  }
  const details: string[] = [];
  if (warnings.some((item) => /character|chars/i.test(item))) {
    details.push("部分字幕偏长");
  }
  if (warnings.some((item) => /reading-speed|cps/i.test(item))) {
    details.push("阅读速度偏快");
  }
  if (warnings.some((item) => /duration|6 seconds/i.test(item))) {
    details.push("部分字幕停留时间偏长");
  }
  if (warnings.some((item) => /large subtitle timing gap/i.test(item))) {
    details.push("存在较长字幕空窗");
  }
  if ((quality.short_cue_ratio ?? 0) > 0.25 || (quality.flicker_cue_count ?? 0) > 0) {
    details.push("字幕切换偏密");
  }
  if ((quality.line_width_violation_count ?? 0) > 0) {
    details.push("部分字幕行宽偏长");
  }
  if (warnings.length || quality.quality_level === "review") {
    return {
      level: "review",
      label: "建议抽查",
      detail: details.length
        ? `${details.join("，")}；音频和字幕可发布，但建议抽查开头、中段和结尾。`
        : "音频和字幕可发布，但存在质量警告，建议抽查。"
    };
  }
  if (!hardGateFieldsKnown && quality.quality_level !== "publishable") {
    return { level: "repair", label: "字幕质量未确认", detail: "缺少字幕校验记录，不能确认原稿覆盖或发布质量。" };
  }
  return {
    level: "publishable",
    label: "可发布",
    detail: "原稿覆盖完整，未发现切词、重叠或闪烁字幕。"
  };
}

export function accountHealthPresentation(
  health: AccountHealthInput
): AccountHealthPresentation {
  const status = health.status || "unknown";
  const voiceCount = health.voice_count ?? 0;
  const today = health.today_billable_characters ?? 0;
  const dailyLimit = health.daily_critical_threshold ?? 1_000_000;
  if (health.tone) {
    return {
      tone:
        health.daily_warning_level === "critical"
          ? "danger"
          : health.daily_warning_level === "warning" && health.tone === "ok"
            ? "warning"
            : health.tone,
      label:
        health.daily_warning_level === "critical"
          ? "今日用量危险"
          : health.daily_warning_level === "warning" && health.tone === "ok"
            ? "今日用量预警"
            : healthLabel(status, health.tone),
      detail:
        health.daily_warning_level === "critical" ||
        (health.daily_warning_level === "warning" && health.tone === "ok")
          ? `今日已用 ${today.toLocaleString()} / ${dailyLimit.toLocaleString()} Azure 计费字符`
          : healthDetail(status, voiceCount, health.usage_warning_level, health.last_error)
    };
  }
  if (status === "ok") {
    if (health.daily_warning_level === "critical") {
      return {
        tone: "danger",
        label: "今日用量危险",
        detail: `今日已用 ${today.toLocaleString()} / ${dailyLimit.toLocaleString()} Azure 计费字符`
      };
    }
    if (health.daily_warning_level === "warning") {
      return {
        tone: "warning",
        label: "今日用量预警",
        detail: `今日已用 ${today.toLocaleString()} / ${dailyLimit.toLocaleString()} Azure 计费字符`
      };
    }
    if (health.usage_warning_level === "critical") {
      return {
        tone: "danger",
        label: "本地估算额度危险",
        detail: `音色 ${voiceCount} 个，本地估算字符已接近或超过上限`
      };
    }
    if (health.usage_warning_level === "warning") {
      return {
        tone: "warning",
        label: "本地估算额度预警",
        detail: `音色 ${voiceCount} 个，本地估算字符已超过提醒线`
      };
    }
    return {
      tone: "ok",
      label: "Azure 账号可用",
      detail: `音色 ${voiceCount} 个，本地估算额度正常`
    };
  }
  if (status === "invalid_key") {
    return {
      tone: "danger",
      label: "Azure 账号不可用",
      detail: health.last_error || "key、region 或资源状态异常"
    };
  }
  return {
    tone: "warning",
    label: "Azure 状态未知",
    detail: health.last_error || "网络超时或 Azure 临时异常，稍后可重试"
  };
}

function healthLabel(status: string, tone: HealthTone): string {
  if (status === "ok" && tone === "ok") return "Azure 账号可用";
  if (status === "ok" && tone === "warning") return "本地估算额度预警";
  if (status === "ok" && tone === "danger") return "本地估算额度危险";
  if (status === "invalid_key") return "Azure 账号不可用";
  if (status === "rate_limited") return "Azure 临时限流";
  return "Azure 状态未知";
}

function healthDetail(
  status: string,
  voiceCount: number,
  warningLevel?: AccountUsageSummary["warning_level"] | null,
  lastError?: string | null
): string {
  if (status === "ok") {
    if (warningLevel === "critical") return `音色 ${voiceCount} 个，本地估算字符已接近或超过上限`;
    if (warningLevel === "warning") return `音色 ${voiceCount} 个，本地估算字符已超过提醒线`;
    return `音色 ${voiceCount} 个，本地估算额度正常`;
  }
  return lastError || "无法确认 Azure key 与 region 状态";
}

export function copyableJobDetails(
  job: TtsJob,
  options: { appVersion?: string; accountName?: string } = {}
): string {
  const subtitleOnly =
    job.job_kind === "subtitle_only" ||
    job.account_id === "local-subtitle" ||
    job.voice.short_name === "local-subtitle-only";
  const quality = subtitleQualityPresentation(job.subtitle_quality, job);
  const seconds = (value?: number | null) =>
    typeof value === "number" ? `${Math.round(value * 10) / 10}s` : "-";
  const bytes = (value?: number | null) => {
    if (!value) return "0B";
    if (value >= 1024 * 1024) return `${(value / 1024 / 1024).toFixed(1)}MB`;
    if (value >= 1024) return `${(value / 1024).toFixed(1)}KB`;
    return `${value}B`;
  };
  const retriedChunks = (job.chunk_summaries || [])
    .filter((chunk) => chunk.attempt > 1 || chunk.error_code)
    .sort((left, right) => right.attempt - left.attempt || left.sequence - right.sequence)
    .slice(0, 5)
    .map((chunk) => {
      const duration = seconds((chunk.duration_ms || 0) / 1_000);
      const request = chunk.request_id ? ` ${chunk.request_id}` : "";
      const error = chunk.error_code ? ` ${chunk.error_code}` : "";
      return `#${chunk.sequence} x${chunk.attempt} ${duration}${request}${error}`;
    });
  const activeChunks = (job.chunk_summaries || [])
    .filter((chunk) => chunk.status === "running" && chunk.request_started_at)
    .sort((left, right) => left.sequence - right.sequence)
    .slice(0, 5)
    .map((chunk) => {
      const elapsed = seconds(chunk.active_elapsed_seconds);
      const received = bytes(chunk.received_bytes || 0);
      const request = chunk.request_id ? ` ${chunk.request_id}` : "";
      return `#${chunk.sequence} ${elapsed} 已收 ${received}${request}`;
    });
  const gapExamples = (job.subtitle_quality?.large_gap_examples || [])
    .slice(0, 5)
    .map(
      (gap) =>
        `${gap.chunk_sequence ? `#${gap.chunk_sequence} ` : ""}${seconds(
          gap.start_ms / 1_000
        )}-${seconds(gap.end_ms / 1_000)} gap=${seconds(gap.gap_ms / 1_000)}`
    );
  const alignmentDetails = (job.subtitle_quality?.alignment_details || [])
    .filter((item) => {
      const confidence = item.mapping_confidence ?? 1;
      const unmatched = item.longest_unmatched_run ?? 0;
      return confidence < 0.985 || unmatched > 48 || item.checkpoint_reused;
    })
    .slice(0, 5)
    .map((item) => {
      const confidence =
        typeof item.mapping_confidence === "number"
          ? item.mapping_confidence.toFixed(3)
          : "-";
      const reused = item.checkpoint_reused ? " cache" : "";
      return `#${item.sequence ?? "?"} conf=${confidence} unmatched=${
        item.longest_unmatched_run ?? "-"
      }${reused}`;
    });
  const timingTrust = job.subtitle_quality?.timing_trust;
  const hardIssues = (job.subtitle_quality?.hard_issues || [])
    .slice(0, 5)
    .map(
      (issue) =>
        `#${issue.sequence ?? "?"} ${issue.code || "quality"} chars=${issue.chars ?? "-"} duration=${issue.duration_ms ?? "-"}ms cps=${issue.cps ?? "-"}`
    );
  const qualityIssues = (job.subtitle_quality?.quality_issues || [])
    .filter((issue) => issue.severity !== "hard")
    .slice(0, 5)
    .map(
      (issue) =>
        `#${issue.sequence ?? "?"} ${issue.code || "quality"} chars=${issue.chars ?? "-"} duration=${issue.duration_ms ?? "-"}ms cps=${issue.cps ?? "-"}`
    );
  const rejectedTimingCandidates = (job.subtitle_quality?.timing_candidates || [])
    .filter((candidate) => candidate.level === "untrusted")
    .slice(0, 3)
    .map(
      (candidate) =>
        `${candidate.provider || "unknown"}: ${
          (candidate.reasons || []).slice(0, 3).join("; ") || "untrusted"
        }`
    );
  const rawProgress = job.subtitle_quality?.alignment_progress;
  const terminalQuality = job.subtitle_quality?.quality_level;
  const progress = rawProgress && (terminalQuality === "cancelled" || terminalQuality === "interrupted")
    ? { ...rawProgress, stage: terminalQuality, event: terminalQuality } : rawProgress;
  const timing = job.timing_metrics;
  const alignmentRuntime = job.subtitle_quality?.alignment_runtime;
  const mappingCoverage = job.subtitle_quality?.mapping_failure?.mapping_confidence
    ?? job.subtitle_quality?.mapping_confidence;
  const runtimeCudaAvailable =
    alignmentRuntime?.cuda_available ?? progress?.cuda_available ?? null;
  const runtimeCudaUsable =
    alignmentRuntime?.cuda_usable ?? progress?.cuda_usable ?? null;
  const runtimeDevice =
    alignmentRuntime?.device_name ?? progress?.device_name ?? null;
  const runtimeTorch =
    alignmentRuntime?.torch_version ?? progress?.torch_version ?? null;
  const runtimeDeviceStatus =
    alignmentRuntime?.device_status ?? progress?.device_status ?? null;
  const runtimeWarning =
    alignmentRuntime?.runtime_probe_warning ??
    progress?.runtime_probe_warning ??
    alignmentRuntime?.runtime_probe_error ??
    progress?.runtime_probe_error ??
    null;
  const alignmentProgress = progress
    ? `${progress.stage || progress.event || "running"} ${
        typeof progress.current_index === "number" && typeof progress.total_items === "number"
          ? `${progress.current_index}/${progress.total_items}`
          : ""
      }${typeof progress.current_sequence === "number" ? ` #${progress.current_sequence}` : ""}${
        typeof progress.elapsed_seconds === "number" ? ` ${seconds(progress.elapsed_seconds)}` : ""
      }`
    : "-";
  const inputLabel =
    job.mode === "batch"
      ? `Batch 输入: ${job.input_count || job.total_chunks || "-"}`
      : `分段数: ${job.total_chunks || job.input_count || "-"}`;
  const lines = [
    `速配音版本: ${options.appVersion || "-"}`,
    `任务 ID: ${job.id}`,
    `任务名称: ${job.display_name}`,
    `任务类型: ${subtitleOnly ? "仅匹配字幕" : "语音合成"}`,
    `账号: ${options.accountName || job.account_id}`,
    `region: ${job.region}`,
    `音色: ${job.voice.short_name}`,
    `音色系列: ${job.voice_family || "-"}`,
    `模式: ${job.mode}`,
    `状态: ${job.status}`,
    `用户意图: ${job.desired_state || "-"}`,
    `任务修订: ${job.revision ?? "-"}`,
    `输入字符: ${job.input_characters ?? "-"}`,
    `片段: ${job.completed_chunks}/${job.total_chunks} 完成，失败 ${job.failed_chunks}`,
    `${subtitleOnly ? "导入音频" : "音频产物"}状态: ${
      subtitleOnly && job.audio_artifact?.status === "completed"
        ? "已就绪"
        : job.audio_artifact?.status || "-"
    }`,
    `${subtitleOnly ? "导入音频" : "音频产物"}时长: ${seconds(
      typeof job.audio_artifact?.duration_ms === "number"
        ? job.audio_artifact.duration_ms / 1_000
        : null
    )}`,
    `字幕产物状态: ${job.subtitle_artifact?.status || "-"}`,
    `字幕产物来源: ${job.subtitle_artifact?.source || "-"}`,
    `字幕产物 timing: ${job.subtitle_artifact?.timing_source || "-"}`,
    `字幕产物缓存: ${job.subtitle_artifact?.cache_hit ? "是" : "否"}`,
    `字幕来源: ${job.subtitle_source || "-"}`,
    `字幕 timing 来源: ${job.subtitle_timing_source || "-"}`,
    `字幕状态: ${job.subtitle_status || "-"}`,
    `字幕管线: ${job.subtitle_pipeline_version || "-"}`,
    `字幕渲染器: ${job.subtitle_quality?.subtitle_renderer || "-"}`,
    `缓存命中: ${job.subtitle_quality?.cache_hit ? "是" : "否"}`,
    `Timing 可信度: ${timingTrust?.level || "-"}（仅时序结构检查）`,
    `原文映射覆盖: ${typeof mappingCoverage === "number" ? `${(mappingCoverage * 100).toFixed(2)}%` : "未记录"}`,
    `字幕发布校验: ${job.subtitle_quality?.publication_passed === true ? "已通过"
      : job.subtitle_quality?.publication_passed === false ? "未通过" : "未记录"}`,
    `Timing 提供方: ${timingTrust?.provider || "-"}`,
    `Timing 锚点: ${timingTrust?.anchor_count ?? "-"}（${
      timingTrust?.anchors_per_minute ?? "-"
    }/分钟）`,
    `Timing 最大锚点: ${timingTrust?.max_anchor_chars ?? "-"} 字符 / ${seconds(
      (timingTrust?.max_anchor_duration_ms ?? 0) / 1_000
    )}`,
    `Timing 回退原因: ${job.subtitle_quality?.timing_fallback_reason || "-"}`,
    `Timing 被拒候选: ${rejectedTimingCandidates.join(" | ") || "-"}`,
    `字幕发布门禁: ${hardIssues.join(" | ") || "-"}`,
    `字幕质量问题: ${qualityIssues.join(" | ") || "-"}`,
    `质量分级: ${quality.label} - ${
      subtitleOnly && job.subtitle_status !== "completed"
        ? "字幕正在匹配、等待匹配或需要修复；导入音频不受影响。"
        : quality.detail
    }`,
    inputLabel,
    `音频总时长: ${seconds(job.audio_duration_seconds)}`,
    `Batch 生成 / 下载: ${seconds(job.batch_generation_seconds)} / ${seconds(
      job.batch_download_seconds
    )} (${job.batch_download_method || "-"})`,
    `生成实时系数: ${job.real_time_factor ?? "-"}`,
    `累计请求次数: ${job.request_attempts ?? 0}`,
    `REST 合成耗时: 墙钟 ${seconds(timing?.rest_wall_seconds)} / 请求累计 ${seconds(
      timing?.rest_request_seconds_sum
    )} / 最长首包等待 ${seconds(timing?.rest_first_byte_wait_seconds_max)}`,
    `活动请求: ${activeChunks.join(" | ") || "-"}`,
    `字幕耗时: 对齐累计 ${seconds(
      timing?.subtitle_alignment_seconds_sum
    )} / 本次总耗时 ${seconds(timing?.subtitle_progress_elapsed_seconds)} / 模型加载 ${seconds(
      timing?.subtitle_model_load_seconds
    )}`,
    `本次对齐执行: ${alignmentRuntime?.inference_executed === false
      ? alignmentRuntime.timing_candidate_reused ? "复用时间数据，未运行对齐模型" : "未运行对齐模型"
      : alignmentRuntime?.inference_executed === true ? "已运行对齐模型" : "未记录"}`,
    `缓存记录设备: ${alignmentRuntime?.candidate_runtime?.device_name || "未记录"}`,
    `字幕 GPU: ${
      runtimeCudaUsable === null
        ? "-"
        : runtimeCudaUsable
          ? `CUDA ${runtimeDevice || ""} ${runtimeTorch ? `torch ${runtimeTorch}` : ""}`.trim()
          : `${
              runtimeCudaAvailable ? "GPU可见但使用CPU" : "CPU/未启用CUDA"
            } ${runtimeTorch ? `torch ${runtimeTorch}` : ""}`.trim()
    }`,
    `字幕 GPU 状态: ${runtimeDeviceStatus || "-"}${
      runtimeWarning ? `；${runtimeWarning}` : ""
    }`,
    `重试分段: ${retriedChunks.join(" | ") || "-"}`,
    `Batch 能力状态: ${job.batch_state || "-"}`,
    `字幕空窗: ${job.subtitle_quality?.large_gap_count ?? 0} 个 / 最大 ${job.subtitle_quality?.max_gap_ms ?? 0}ms`,
    `字幕空窗位置: ${gapExamples.join(" | ") || "-"}`,
    `字幕分段对齐: ${alignmentDetails.join(" | ") || "-"}`,
    `字幕对齐进度: ${alignmentProgress}`,
    `错误: ${job.error_message || "-"}`,
    `警告: ${(job.subtitle_quality?.warnings || []).slice(0, 5).join(" | ") || "-"}`
  ];
  return lines.join("\n");
}
