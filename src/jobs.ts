import type { TtsJob } from "./types";

export type TaskStatusFilter = "all" | "active" | "completed" | "failed" | "needs_repair";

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
  if (status === "completed") return job.status === "completed";
  if (status === "failed") {
    return ["failed", "recoverable_failed", "interrupted"].includes(job.status);
  }
  return job.subtitle_status === "needs_repair";
}

function normalizeSearch(value: string): string {
  return value.trim().toLowerCase();
}
