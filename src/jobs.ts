import type { TtsJob } from "./types";

export type TaskStatusFilter = "all" | "active" | "completed" | "failed" | "needs_repair";

export const statusText: Record<TtsJob["status"], string> = {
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

const ACTIVE_STATUSES = new Set<TtsJob["status"]>([
  "queued",
  "preparing",
  "running",
  "downloading",
  "validating",
  "merging",
  "subtitling",
  "packaging",
  "pausing",
  "cancelling",
  "retry_wait"
]);

export function isActiveJob(job: Pick<TtsJob, "status" | "subtitle_status">): boolean {
  return ACTIVE_STATUSES.has(job.status) || (job.status === "completed" &&
    (job.subtitle_status === "pending" || job.subtitle_status === "generating"));
}

export function selectVisibleJobs(
  jobs: TtsJob[],
  options: {
    query?: string;
    status?: TaskStatusFilter;
    limit?: number;
  } = {}
): TtsJob[] {
  const query = normalizeSearch(options.query ?? "");
  const status = options.status ?? "all";
  const limit = Math.max(1, options.limit ?? 50);
  const filtered = [...jobs]
    .sort((a, b) => b.created_at.localeCompare(a.created_at))
    .filter((job) => matchesStatus(job, status))
    .filter((job) => {
      if (!query) return true;
      return [
        job.display_name,
        job.id,
        job.language,
        job.voice.short_name,
        job.mode,
        job.status,
        statusText[job.status],
        job.subtitle_status === "needs_repair" ? "字幕待修复" :
          job.status === "completed" && job.subtitle_status === "pending" ? "字幕排队中 字幕等待匹配" :
          job.subtitle_status === "generating" ? "字幕匹配中 字幕生成中" :
          job.subtitle_status === "completed" ? "音频+字幕完成 字幕已完成" : "",
        job.subtitle_status ?? ""
      ]
        .map(normalizeSearch)
        .some((value) => value.includes(query));
    });

  if (query || status !== "all") {
    return filtered.slice(0, limit);
  }

  const active = filtered.filter(isActiveJob);
  const activeIds = new Set(active.map((job) => job.id));
  const recent = filtered.filter((job) => !activeIds.has(job.id)).slice(0, limit);
  return [...active, ...recent];
}

function matchesStatus(job: TtsJob, status: TaskStatusFilter): boolean {
  if (status === "all") return true;
  if (status === "active") return isActiveJob(job);
  if (status === "completed") return job.status === "completed" && !isActiveJob(job);
  if (status === "failed") {
    return ["failed", "recoverable_failed", "interrupted"].includes(job.status);
  }
  return job.subtitle_status === "needs_repair";
}

function normalizeSearch(value: string): string {
  return value.trim().toLowerCase();
}
