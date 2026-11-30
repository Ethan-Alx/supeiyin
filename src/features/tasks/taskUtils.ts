import type { SubtitleRecoveryPlan, TtsJob, TtsMode } from "../../types";

export type JobAction =
  | "pause"
  | "resume"
  | "cancel"
  | "retry"
  | "recover"
  | "save-as"
  | "subtitles"
  | "subtitles-relayout"
  | "subtitles-local"
  | "subtitles-clear"
  | "subtitles-low-confidence";

export type SubtitleRecoveryNextStep =
  | { kind: "execute" }
  | { kind: "repair_runtime" }
  | { kind: "replace_input"; message: string }
  | { kind: "blocked"; message: string };

export function subtitleRecoveryNextStep(
  plan: SubtitleRecoveryPlan
): SubtitleRecoveryNextStep {
  if (plan.executable) return { kind: "execute" };
  if (plan.required_action === "repair_runtime") {
    return { kind: "repair_runtime" };
  }
  if (plan.required_action === "replace_source_or_audio") {
    return {
      kind: "replace_input",
      message: "检测到文稿与音频不一致，请使用正确文稿和音频新建“仅匹配字幕”任务。"
    };
  }
  return {
    kind: "blocked",
    message: plan.estimated_scope || "当前字幕恢复计划不可执行，请先查看诊断信息。"
  };
}

const statusLabels: Record<TtsJob["status"], string> = {
  queued: "排队中",
  preparing: "准备中",
  running: "合成中",
  downloading: "下载中",
  validating: "校验中",
  merging: "合并中",
  subtitling: "字幕中",
  packaging: "打包中",
  pausing: "暂停中",
  paused: "已暂停",
  cancelling: "取消中",
  cancelled: "已取消",
  retry_wait: "等待重试",
  recoverable_failed: "缺失分段，可补跑",
  failed: "失败",
  interrupted: "已中断",
  completed: "已完成"
};

export const subtitleStatusLabels: Record<NonNullable<TtsJob["subtitle_status"]>, string> = {
  pending: "未生成",
  generating: "生成中",
  completed: "已完成",
  needs_repair: "待修复",
  skipped: "未请求"
};

export function isSubtitleOnlyJob(job: TtsJob): boolean {
  return (
    job.job_kind === "subtitle_only" ||
    job.account_id === "local-subtitle" ||
    job.voice?.short_name === "local-subtitle-only"
  );
}

export function jobStatusLabel(job: TtsJob): string {
  if (isSubtitleOnlyJob(job)) {
    if (job.subtitle_quality?.quality_level === "cancelled") return "字幕已取消";
    if (job.subtitle_quality?.quality_level === "interrupted") return "字幕已中断";
    if (job.subtitle_status === "generating") return "字幕匹配中";
    if (job.subtitle_status === "completed") return "字幕已完成";
    if (job.subtitle_status === "needs_repair") return "字幕待修复";
    if (job.subtitle_status === "skipped") return "字幕未请求";
    return "字幕等待匹配";
  }
  if (job.status === "completed" && job.subtitle_status === "completed") {
    return "音频+字幕完成";
  }
  if (job.status === "completed" && job.subtitle_status === "needs_repair") {
    return "音频完成，字幕待修复";
  }
  if (job.status === "completed") {
    return "音频完成";
  }
  return statusLabels[job.status];
}

export function progressOf(job: TtsJob): number {
  if (isSubtitleOnlyJob(job)) {
    if (job.subtitle_status === "completed") return 100;
    const reported = job.subtitle_quality?.alignment_progress?.progress_percent;
    return typeof reported === "number"
      ? Math.max(0, Math.min(99, Math.round(reported)))
      : 0;
  }
  if (job.status === "completed") return 100;
  if (job.total_chunks <= 0) return 0;
  return Math.max(0, Math.min(100, Math.round((job.completed_chunks / job.total_chunks) * 100)));
}

export function modeLabel(mode: TtsMode): string {
  return mode === "rest" ? "REST 实时合成" : "Batch 批量合成";
}

export function formatSeconds(value?: number | null): string {
  if (value == null) return "-";
  if (value < 60) return `${value.toFixed(1)}s`;
  const minutes = Math.floor(value / 60);
  const seconds = Math.round(value % 60);
  return `${minutes}m${seconds}s`;
}

export function formatBytes(value?: number | null): string {
  if (!value || value <= 0) return "0B";
  if (value >= 1024 * 1024) return `${(value / (1024 * 1024)).toFixed(1)}MB`;
  if (value >= 1024) return `${(value / 1024).toFixed(1)}KB`;
  return `${value}B`;
}

export function formatCharacters(value: number): string {
  if (value >= 10_000) {
    return `${(value / 10_000).toFixed(1)} 万`;
  }
  return value.toLocaleString();
}

const queueReasonLabels: Record<string, string> = {
  accepted: "本地已受理",
  waiting_scheduler: "等待调度名额",
  running: "正在执行",
  retry_wait: "等待重试",
  service_stopping: "服务正在安全停止",
  completed: "已完成",
  cancelled: "已取消",
  failed: "失败"
};

const queueGateLabels: Record<string, string> = {
  scheduler_job_slot: "全局任务并发",
  account_job_limit: "当前账号任务并发",
  endpoint_health: "Azure 端点健康冷却",
  request_limit: "Azure 请求并发",
  batch_create: "Batch 创建/对账",
  batch_poll: "Batch 远端处理",
  batch_download: "Batch 结果下载",
  subtitle_runtime: "字幕运行环境",
  worker: "本地工作线程"
};

const queueStageLabels: Record<string, string> = {
  accepted: "已受理",
  awaiting_scheduler: "等待调度",
  preparing: "准备稿件",
  running: "执行中",
  batch_reconciling: "Batch 对账",
  batch_submitting: "提交 Batch",
  batch_polling: "等待 Azure Batch",
  downloading: "下载结果",
  subtitling: "匹配字幕",
  artifact_published: "产物已发布"
};

export function queueAgeSeconds(job: TtsJob, nowMs = Date.now()): number | null {
  const raw = job.queue?.queue_since ?? job.queue?.accepted_at;
  if (!raw) return null;
  const started = Date.parse(raw);
  if (!Number.isFinite(started)) return null;
  return Math.max(0, Math.floor((nowMs - started) / 1_000));
}

export function queueSummary(job: TtsJob, nowMs = Date.now()): string {
  if (isSubtitleOnlyJob(job)) {
    const level = job.subtitle_quality?.quality_level;
    if (level === "cancelled") return "字幕已取消 · 已退出队列";
    if (level === "interrupted") return job.subtitle_status === "pending"
      ? "字幕已中断 · 服务恢复后继续" : "字幕已中断 · 等待修复";
    if (job.subtitle_status === "needs_repair") return "字幕待修复 · 当前未排队";
    if (job.subtitle_status === "completed") return "字幕已完成";
  }
  const reason = job.queue?.queue_reason ?? (job.status === "queued" ? "accepted" : "-");
  const parts = [queueReasonLabels[reason] ?? reason];
  const age = queueAgeSeconds(job, nowMs);
  if (age !== null && !["completed", "cancelled", "failed"].includes(reason)) {
    parts.push(`已等待 ${formatSeconds(age)}`);
  }
  const gate = job.queue?.waiting_gate;
  if (gate) parts.push(`等待 ${queueGateLabels[gate] ?? gate}`);
  if (typeof job.queue?.position_hint === "number" && job.queue.position_hint > 0) {
    parts.push(`位置 ${job.queue.position_hint}`);
  }
  const stage = job.queue?.current_stage;
  if (stage) parts.push(`阶段 ${queueStageLabels[stage] ?? stage}`);
  return parts.join(" · ");
}

export function sortJobs(jobs: TtsJob[]): TtsJob[] {
  return [...jobs].sort((a, b) => b.created_at.localeCompare(a.created_at));
}

export function activeChunkSummaries(job: TtsJob) {
  return (job.chunk_summaries ?? [])
    .filter((chunk) => chunk.status === "running" && chunk.request_started_at)
    .sort((a, b) => (b.active_elapsed_seconds ?? 0) - (a.active_elapsed_seconds ?? 0));
}

export function activeRequestSummary(job: TtsJob): string | null {
  const [slowest] = activeChunkSummaries(job);
  if (!slowest) return null;
  const elapsed = formatSeconds(slowest.active_elapsed_seconds);
  const received = formatBytes(slowest.received_bytes);
  const dataState = slowest.last_byte_at ? `已收 ${received}` : "等待首包";
  return `#${slowest.sequence} ${elapsed} · ${dataState}`;
}

export function canRecover(job: TtsJob): boolean {
  return (
    ["recoverable_failed", "failed", "interrupted", "cancelled"].includes(job.status) &&
    job.total_chunks > 0 &&
    (job.failed_chunks > 0 ||
      job.completed_chunks < job.total_chunks ||
      job.error_code === "INCOMPLETE_CHUNKS")
  );
}

export function canRebuildSubtitles(job: TtsJob): boolean {
  return Boolean(job.merged_path) && !["queued", "running", "downloading", "subtitling"].includes(job.status);
}

export function canDelete(job: TtsJob): boolean {
  return isTerminalStatus(job.status);
}

export function isTerminalStatus(status: TtsJob["status"]): boolean {
  return ["completed", "recoverable_failed", "failed", "cancelled", "interrupted"].includes(status);
}
