import type { JobRequestLookupResult, TtsJob } from "./types";

export function isAmbiguousSubmissionError(error: unknown): boolean {
  const message = error instanceof Error ? error.message : String(error);
  return (
    message.includes("操作结果未知") ||
    message.includes("本地服务请求超时") &&
    message.includes("任务可能已经被服务接收")
  );
}

export async function reconcileSubmittedJob(
  lookup: () => Promise<JobRequestLookupResult>,
  {
    attempts = 8,
    delayMs = 1_000,
  }: {
    attempts?: number;
    delayMs?: number;
  } = {},
): Promise<TtsJob | null> {
  for (let attempt = 0; attempt < Math.max(1, attempts); attempt += 1) {
    try {
      const result = await lookup();
      if (result.found && result.job) {
        return result.job;
      }
    } catch {
      // The same local-service stall may affect lookup briefly; keep reconciling.
    }
    if (attempt + 1 < attempts && delayMs > 0) {
      await new Promise((resolve) => window.setTimeout(resolve, delayMs));
    }
  }
  return null;
}
