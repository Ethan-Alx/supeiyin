import type {
  AccountTestResult,
  AccountUsageLedger,
  AccountUsageEvent,
  AlignmentRuntimeBenchmarkResult,
  AzureAccount,
  AzureAccountDetail,
  AzureVoice,
  CacheCleanupResult,
  CreateAccountPayload,
  CreateJobPayload,
  CreateSubtitleJobPayload,
  JobPage,
  JobPreflightPayload,
  JobPreflightResult,
  JobRequestLookupResult,
  JobStageEvents,
  JobTimingCandidates,
  PreviewVoicePayload,
  PreviewVoiceResult,
  QuotaPeriod,
  QuotaPeriodResetPayload,
  RuntimeConfig,
  RuntimeRepairResult,
  SupportBundleResult,
  SupportDiagnostic,
  SubtitleRebuildOptions,
  SubtitleRecoveryPlan,
  SubtitleBundlePreview,
  TtsJob,
  UsageAdjustmentPayload,
  UsageAdjustmentResult,
  UpdateAccountPayload
} from "./types";
import { requestSidecarViaPipe } from "./desktop";
import { shouldUseNamedPipeFallback } from "./transport";

declare global {
  interface Window {
    __SUPEIYIN_RUNTIME__?: RuntimeConfig;
  }
}

function getRuntimeConfig(): RuntimeConfig {
  return {
    apiBaseUrl: window.__SUPEIYIN_RUNTIME__?.apiBaseUrl ?? import.meta.env.VITE_SUPEIYIN_API_URL,
    sessionToken:
      window.__SUPEIYIN_RUNTIME__?.sessionToken ?? import.meta.env.VITE_SUPEIYIN_SESSION_TOKEN,
    requestTimeoutMs: window.__SUPEIYIN_RUNTIME__?.requestTimeoutMs
  };
}

const DEFAULT_REQUEST_TIMEOUT_MS = 20_000;

function requestTimeoutMs(fallback = DEFAULT_REQUEST_TIMEOUT_MS): number {
  const configured = getRuntimeConfig().requestTimeoutMs;
  if (typeof configured !== "number" || !Number.isFinite(configured)) {
    return fallback;
  }
  return Math.min(300_000, Math.max(250, Math.round(configured)));
}

async function fetchWithDeadline(
  url: string,
  init: RequestInit,
  fallbackTimeoutMs = DEFAULT_REQUEST_TIMEOUT_MS,
  timeoutMessage?: string,
  respectConfiguredTimeout = true
): Promise<Response> {
  const timeoutMs = respectConfiguredTimeout
    ? requestTimeoutMs(fallbackTimeoutMs)
    : fallbackTimeoutMs;
  const controller = new AbortController();
  let timedOut = false;
  const callerSignal = init.signal;
  const abortFromCaller = () => controller.abort(callerSignal?.reason);
  if (callerSignal?.aborted) {
    abortFromCaller();
  } else {
    callerSignal?.addEventListener("abort", abortFromCaller, { once: true });
  }
  const timeout = window.setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, timeoutMs);
  try {
    const response = await fetch(url, { ...init, signal: controller.signal });
    if (!response.body) return response;
    // Keep cancellation live until the last byte, including error bodies.
    const bytes = await response.arrayBuffer();
    return new Response(bytes, {
      status: response.status, statusText: response.statusText, headers: response.headers
    });
  } catch (error) {
    if (callerSignal?.aborted) throw error;
    const method = String(init.method ?? "GET").toUpperCase();
    const parsedUrl = new URL(url);
    const safeRead = method === "GET" || method === "HEAD" || method === "OPTIONS";
    const pipeEligible =
      "__TAURI_INTERNALS__" in window &&
      (safeRead || parsedUrl.pathname.startsWith("/jobs") ||
        parsedUrl.pathname.startsWith("/subtitle-jobs") ||
        parsedUrl.pathname === "/subtitle-imports/preview" ||
        parsedUrl.pathname.startsWith("/accounts") ||
        parsedUrl.pathname.startsWith("/diagnostics"));
    // HTTP and pipe share an idempotency key for replayable writes.
    // A lost reply cannot distinguish a completed write from a failed connection.
    if (
      pipeEligible &&
      (parsedUrl.pathname !== "/diagnostics/cache-cleanup" ||
        Boolean(parsedUrl.searchParams.get("client_request_id")?.trim())) &&
      shouldUseNamedPipeFallback(
        method,
        parsedUrl.pathname,
        timedOut,
        typeof init.body === "string" ? init.body : undefined,
      ) &&
      (error instanceof TypeError || timedOut)
    ) {
      try {
        const pipeResponse = await requestSidecarViaPipe(
          method,
          `${parsedUrl.pathname}${parsedUrl.search}`,
          typeof init.body === "string" ? init.body : undefined
        );
        const nullBodyStatus =
          pipeResponse.status === 204 ||
          pipeResponse.status === 205 ||
          pipeResponse.status === 304;
        return new Response(nullBodyStatus ? null : pipeResponse.body, {
          status: pipeResponse.status,
          headers: pipeResponse.headers
        });
      } catch {
        // Preserve the original timeout/network error and its actionable UI
        // message when the fallback is unavailable as well.
      }
    }
    if (timedOut) {
      throw new Error(
        timeoutMessage ??
          (`本地服务请求超时（${Math.ceil(timeoutMs / 1000)} 秒）。任务可能已经被服务接收，` +
            "请先刷新任务列表对账，再决定是否重试。")
      );
    }
    if (!safeRead && error instanceof TypeError) {
      throw new Error("未收到本地服务的响应，操作结果未知。请先刷新核对，避免重复提交。");
    }
    throw error;
  } finally {
    window.clearTimeout(timeout);
    callerSignal?.removeEventListener("abort", abortFromCaller);
  }
}

async function request<T>(
  path: string,
  init?: RequestInit,
  fallbackTimeoutMs = DEFAULT_REQUEST_TIMEOUT_MS,
  timeoutMessage?: string,
  respectConfiguredTimeout = true
): Promise<T> {
  const { apiBaseUrl, sessionToken } = getRuntimeConfig();
  if (!apiBaseUrl || !sessionToken) {
    if (import.meta.env.MODE !== "demo" || "__TAURI_INTERNALS__" in window) {
      throw new Error("本地服务尚未连接，请等待启动或在诊断页重新连接。");
    }
    const { mockRequest } = await import("./apiMock");
    return mockRequest<T>(path, init);
  }
  const response = await fetchWithDeadline(
    `${apiBaseUrl}${path}`,
    {
      ...init,
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${sessionToken}`,
        ...init?.headers
      }
    },
    fallbackTimeoutMs,
    timeoutMessage,
    respectConfiguredTimeout
  );
  if (!response.ok) {
    let message = await response.text();
    try {
      const parsed = JSON.parse(message) as { detail?: unknown };
      if (typeof parsed.detail === "string") {
        message = parsed.detail;
      }
    } catch {
      // keep original response text
    }
    throw new Error(message || `HTTP ${response.status}`);
  }
  if (response.status === 204) {
    return undefined as T;
  }
  return response.json() as Promise<T>;
}

async function requestText(path: string, init?: RequestInit): Promise<string> {
  const { apiBaseUrl, sessionToken } = getRuntimeConfig();
  if (!apiBaseUrl || !sessionToken) {
    if (import.meta.env.MODE !== "demo" || "__TAURI_INTERNALS__" in window) {
      throw new Error("本地服务尚未连接，请等待启动或在诊断页重新连接。");
    }
    return "job_id,job_name,mode,region,voice_name,event_count,text_characters,azure_billable_chars,submitted_billable_characters,provider_reported_chars,created_at\n";
  }
  const response = await fetchWithDeadline(`${apiBaseUrl}${path}`, {
    ...init,
    headers: {
      Authorization: `Bearer ${sessionToken}`,
      ...init?.headers
    }
  });
  if (!response.ok) {
    throw new Error((await response.text()) || `HTTP ${response.status}`);
  }
  return response.text();
}

export const api = {
  accounts: () => request<AzureAccount[]>("/accounts"),
  account: (accountId: string) => request<AzureAccountDetail>(`/accounts/${accountId}`),
  createAccount: (payload: CreateAccountPayload) =>
    request<AzureAccount>("/accounts", {
      method: "POST",
      body: JSON.stringify(payload)
    }),
  updateAccount: (accountId: string, payload: UpdateAccountPayload) =>
    request<AzureAccount>(`/accounts/${accountId}`, {
      method: "PATCH",
      body: JSON.stringify(payload)
    }),
  testAccount: (accountId: string) =>
    request<AccountTestResult>(`/accounts/${accountId}/test`, {
      method: "POST"
    }),
  voices: (accountId: string, refresh = true) =>
    request<AzureVoice[]>(`/accounts/${accountId}/voices?refresh=${refresh}`),
  accountUsageSummary: (accountId: string) =>
    request<AzureAccountDetail["usage"]>(`/accounts/${accountId}/usage-summary`),
  accountUsageLedger: (accountId: string, page = 1, pageSize = 50) =>
    request<AccountUsageLedger>(
      `/accounts/${accountId}/usage-ledger?page=${page}&page_size=${pageSize}`
    ),
  accountUsageEvents: (accountId: string, jobId: string) =>
    request<AccountUsageEvent[]>(
      `/accounts/${accountId}/usage-events?job_id=${encodeURIComponent(jobId)}`
    ),
  accountUsageCsv: (accountId: string) =>
    requestText(`/accounts/${accountId}/usage-ledger.csv`),
  createUsageAdjustment: (accountId: string, payload: UsageAdjustmentPayload) =>
    request<UsageAdjustmentResult>(`/accounts/${accountId}/usage-adjustments`, {
      method: "POST",
      body: JSON.stringify(payload)
    }),
  resetQuotaPeriod: (accountId: string, payload: QuotaPeriodResetPayload) =>
    request<QuotaPeriod>(`/accounts/${accountId}/quota-periods/reset`, {
      method: "POST",
      body: JSON.stringify(payload)
    }),
  deleteAccount: (accountId: string) => request<void>(`/accounts/${accountId}`, { method: "DELETE" }),
  jobPreflight: (payload: JobPreflightPayload) =>
    request<JobPreflightResult>("/jobs/preflight", {
      method: "POST",
      body: JSON.stringify(payload)
    }),
  previewVoice: (accountId: string, payload: PreviewVoicePayload) =>
    request<PreviewVoiceResult>(`/accounts/${accountId}/preview`, {
      method: "POST",
      body: JSON.stringify(payload)
    }),
  jobs: () => request<TtsJob[]>("/jobs?summary=true"),
  jobsPage: ({
    page = 1,
    pageSize = 80,
    status = "all",
    query = ""
  }: {
    page?: number;
    pageSize?: number;
    status?: string;
    query?: string;
  } = {}) =>
    request<JobPage>(
      `/jobs-page?summary=true&page=${page}&page_size=${pageSize}&status_filter=${encodeURIComponent(
        status
      )}&query=${encodeURIComponent(query)}`
    ),
  jobRequestLookup: (
    scope: "synthesis" | "subtitle",
    clientRequestId: string
  ) =>
    request<JobRequestLookupResult>(
      `/job-requests/lookup?scope=${encodeURIComponent(
        scope
      )}&client_request_id=${encodeURIComponent(clientRequestId)}`,
      undefined,
      4_000
    ),
  job: (jobId: string) => request<TtsJob>(`/jobs/${jobId}`),
  jobStageEvents: (jobId: string, limit = 200) =>
    request<JobStageEvents>(`/jobs/${jobId}/stage-events?limit=${limit}`),
  jobTimingCandidates: (jobId: string, limit = 200) =>
    request<JobTimingCandidates>(`/jobs/${jobId}/timing-candidates?limit=${limit}`),
  createJob: (payload: CreateJobPayload) =>
    request<TtsJob>("/jobs", {
      method: "POST",
      body: JSON.stringify(payload)
    }, 30_000),
  createSubtitleJob: (payload: CreateSubtitleJobPayload) =>
    request<TtsJob>("/subtitle-jobs", {
      method: "POST",
      body: JSON.stringify(payload)
    }, 30_000),
  previewSubtitleBundle: (payload: { bundle_path: string; input_path?: string; input_text?: string }) =>
    request<SubtitleBundlePreview>("/subtitle-imports/preview", {
      method: "POST", body: JSON.stringify(payload),
    }, 30_000),
  pauseJob: (jobId: string) => request<TtsJob>(`/jobs/${jobId}/pause`, { method: "POST" }),
  resumeJob: (jobId: string) => request<TtsJob>(`/jobs/${jobId}/resume`, { method: "POST" }),
  cancelJob: (jobId: string) => request<TtsJob>(`/jobs/${jobId}/cancel`, { method: "POST" }),
  retryJob: (jobId: string) => request<TtsJob>(`/jobs/${jobId}/retry`, { method: "POST" }),
  saveLockedArtifactAs: (jobId: string, destinationPath: string) =>
    request<TtsJob>(`/jobs/${jobId}/artifacts/save-as`, {
      method: "POST",
      body: JSON.stringify({ destination_path: destinationPath })
    }),
  recoverMissingJob: (jobId: string) =>
    request<TtsJob>(`/jobs/${jobId}/recover-missing`, { method: "POST" }),
  rebuildSubtitles: (jobId: string, options: SubtitleRebuildOptions = {}) =>
    request<TtsJob>(`/jobs/${jobId}/subtitles`, {
      method: "POST",
      body: JSON.stringify(options)
    }),
  subtitleRecoveryPlan: (jobId: string, options: SubtitleRebuildOptions = {}) =>
    request<SubtitleRecoveryPlan>(`/jobs/${jobId}/subtitles/recovery-plan`, {
      method: "POST",
      body: JSON.stringify(options)
    }),
  deleteJob: (jobId: string) => request<void>(`/jobs/${jobId}`, { method: "DELETE" }),
  clearBatchCapabilityCache: () =>
    request<{ cleared: boolean }>("/capabilities/batch/clear", { method: "POST" }),
  supportDiagnostics: () => request<SupportDiagnostic>("/diagnostics/support"),
  supportBundle: () =>
    request<SupportBundleResult>("/diagnostics/support-bundle", { method: "POST" }, 120_000),
  alignmentRuntimeBenchmark: () =>
    request<AlignmentRuntimeBenchmarkResult>("/diagnostics/alignment-runtime/benchmark", {
      method: "POST"
    }, 120_000),
  repairAlignmentRuntime: (preferCuda: boolean | null) => {
    const requestId =
      globalThis.crypto?.randomUUID?.() ??
      `runtime-${Date.now()}-${Math.random().toString(36).slice(2)}`;
    return request<RuntimeRepairResult>(
      `/diagnostics/alignment-runtime/repair?client_request_id=${encodeURIComponent(requestId)}`,
      {
        method: "POST",
        body: JSON.stringify({ prefer_cuda: preferCuda, model: "base" })
      }
    );
  },
  alignmentRuntimeRepairStatus: (taskId: string) =>
    request<RuntimeRepairResult>(
      `/diagnostics/alignment-runtime/repair/${encodeURIComponent(taskId)}`
    ),
  rollbackAlignmentRuntime: () =>
    request<NonNullable<SupportDiagnostic["alignment_runtime"]>>(
      "/diagnostics/alignment-runtime/rollback",
      { method: "POST" },
      120_000
    ),
  cacheCleanupPreview: () =>
    request<CacheCleanupResult>("/diagnostics/cache-cleanup/preview", undefined, 60_000),
  cleanupCache: () =>
    (() => {
      const requestId =
        globalThis.crypto?.randomUUID?.() ??
        `cache-${Date.now()}-${Math.random().toString(36).slice(2)}`;
      return request<CacheCleanupResult>(
        `/diagnostics/cache-cleanup?client_request_id=${encodeURIComponent(requestId)}`,
        { method: "POST" },
        10_000,
        "本地服务没有及时确认缓存清理请求。请先检查本地服务状态并刷新诊断，不要重复点击；任务和音频文件不会被删除。",
        false
      );
    })(),
  cacheCleanupStatus: (taskId: string) =>
    request<CacheCleanupResult>(`/diagnostics/cache-cleanup/${encodeURIComponent(taskId)}`)
};
