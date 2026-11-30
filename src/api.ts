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
    return await fetch(url, { ...init, signal: controller.signal });
  } catch (error) {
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
    // A browser/WebView can be blocked from loopback by a host firewall or
    // security product while the Tauri process still has access to the
    // authenticated sidecar pipe. Read requests may safely fall back even
    // after a timeout; ordinary mutating requests only fall back on an
    // immediate connection failure because a timed-out POST may already have
    // been accepted. Cache cleanup and job creation are exceptions only when
    // they carry a server-enforced client request key, so HTTP/pipe ambiguity
    // resolves to the same durable local operation.
    if (
      pipeEligible &&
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
        return new Response(pipeResponse.body, {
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
    throw error;
  } finally {
    window.clearTimeout(timeout);
    callerSignal?.removeEventListener("abort", abortFromCaller);
  }
}

const now = new Date().toISOString();

let mockAccounts: AzureAccount[] = [
  {
    id: "account-prod",
    display_name: "生产账号",
    region: "southeastasia",
    enabled: true,
    created_at: now
  },
  {
    id: "account-backup",
    display_name: "备用账号",
    region: "canadacentral",
    enabled: true,
    created_at: now
  }
];

const mockAccountUsage: Record<string, AzureAccountDetail["usage"]> = {
  "account-prod": {
    account_id: "account-prod",
    total_characters: 1_230_000,
    total_text_characters: 1_230_000,
    total_billable_characters: 1_230_000,
    provider_reported_characters: 0,
    rest_billable_characters: 430_000,
    batch_billable_characters: 790_000,
    preview_billable_characters: 1_000,
    recovery_billable_characters: 9_000,
    today_billable_characters: 120_000,
    daily_quota_characters: 1_000_000,
    daily_warning_threshold: 800_000,
    daily_critical_threshold: 1_000_000,
    daily_warning_level: "ok",
    daily_usage_ratio: 0.12,
    remaining_billable_characters: 770_000,
    quota_characters: 2_000_000,
    warning_threshold: 1_600_000,
    critical_threshold: 1_900_000,
    warning_level: "ok",
    usage_ratio: 0.615
  },
  "account-backup": {
    account_id: "account-backup",
    total_characters: 1_680_000,
    total_text_characters: 1_680_000,
    total_billable_characters: 1_680_000,
    provider_reported_characters: 0,
    rest_billable_characters: 1_200_000,
    batch_billable_characters: 470_000,
    preview_billable_characters: 2_000,
    recovery_billable_characters: 8_000,
    today_billable_characters: 820_000,
    daily_quota_characters: 1_000_000,
    daily_warning_threshold: 800_000,
    daily_critical_threshold: 1_000_000,
    daily_warning_level: "warning",
    daily_usage_ratio: 0.82,
    remaining_billable_characters: 320_000,
    quota_characters: 2_000_000,
    warning_threshold: 1_600_000,
    critical_threshold: 1_900_000,
    warning_level: "warning",
    usage_ratio: 0.84
  }
};

const mockVoices: AzureVoice[] = [
  {
    short_name: "zh-CN-XiaoqiuNeural",
    locale: "zh-CN",
    gender: "Female",
    local_name: "晓秋",
    voice_type: "Neural HD",
    sample_rate_hertz: 48_000,
    styles: ["default"]
  },
  {
    short_name: "en-US-Iris:MAI-Voice-2",
    locale: "en-US",
    gender: "Female",
    local_name: "Iris",
    voice_type: "MAI-Voice-2",
    sample_rate_hertz: 24_000,
    styles: ["default"]
  },
  {
    short_name: "en-US-CoraMultilingualNeural",
    locale: "en-US",
    gender: "Female",
    local_name: "Cora",
    voice_type: "Multilingual Neural",
    sample_rate_hertz: 24_000,
    styles: ["default"]
  }
];

let mockJobs: TtsJob[] = [
  {
    id: "20260621001",
    display_name: "中文 Batch 测试",
    mode: "batch",
    language: "zh-CN",
    account_id: "account-prod",
    region: "southeastasia",
    voice: {
      short_name: "zh-CN-XiaoqiuNeural",
      output_format: "audio-24khz-160kbitrate-mono-mp3",
      rate: 1,
      pitch_hz: 0,
      volume: 1,
      style: "default",
      style_degree: 1
    },
    input_path: "D:\\稿件\\中文长文.txt",
    output_dir: "D:\\速配音输出",
    status: "running",
    total_chunks: 5,
    completed_chunks: 3,
    failed_chunks: 0,
    created_at: now,
    updated_at: now
  },
  {
    id: "20260621002",
    display_name: "英文 REST 测试",
    mode: "rest",
    language: "en-US",
    account_id: "account-backup",
    region: "canadacentral",
    voice: {
      short_name: "en-US-Iris:MAI-Voice-2",
      output_format: "audio-24khz-160kbitrate-mono-mp3",
      rate: 1,
      pitch_hz: 0,
      volume: 1,
      style: "default",
      style_degree: 1
    },
    input_path: "D:\\稿件\\English.txt",
    output_dir: "D:\\速配音输出",
    status: "queued",
    total_chunks: 10,
    completed_chunks: 0,
    failed_chunks: 0,
    created_at: now,
    updated_at: now
  }
];

async function request<T>(
  path: string,
  init?: RequestInit,
  fallbackTimeoutMs = DEFAULT_REQUEST_TIMEOUT_MS,
  timeoutMessage?: string,
  respectConfiguredTimeout = true
): Promise<T> {
  const { apiBaseUrl, sessionToken } = getRuntimeConfig();
  if (!apiBaseUrl || !sessionToken) {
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

async function mockRequest<T>(path: string, init?: RequestInit): Promise<T> {
  await new Promise((resolve) => window.setTimeout(resolve, 120));
  if (path === "/accounts") {
    return mockAccounts as T;
  }
  if (path === "/jobs/preflight" && init?.method === "POST") {
    const payload = JSON.parse(String(init.body)) as JobPreflightPayload;
    const rawText = payload.input_text || "";
    return {
      language: payload.language,
      raw_text_characters: rawText.length,
      cleaned_text: rawText,
      cleaned_text_characters: rawText.length,
      // Development mocks deliberately avoid reimplementing billing rules.
      // Production values always come from the sidecar UsageAccounting path.
      estimated_billable_characters: rawText.length,
      estimated_savings: 0,
      cleaned: false,
      source_qa_warnings: []
    } as T;
  }
  if (path.startsWith("/accounts/") && !path.includes("/usage-") && !path.includes("/voices") && !path.endsWith("/test") && !path.endsWith("/preview") && (!init || init.method === "GET")) {
    const [, , accountId] = path.split("/");
    const account = mockAccounts.find((current) => current.id === accountId);
    if (account) {
      const usage =
        mockAccountUsage[account.id] ??
        {
          account_id: account.id,
          total_characters: 0,
          total_text_characters: 0,
          total_billable_characters: 0,
          provider_reported_characters: 0,
          rest_billable_characters: 0,
          batch_billable_characters: 0,
          preview_billable_characters: 0,
          recovery_billable_characters: 0,
          today_billable_characters: 0,
          daily_quota_characters: 1_000_000,
          daily_warning_threshold: 800_000,
          daily_critical_threshold: 1_000_000,
          daily_warning_level: "ok",
          daily_usage_ratio: 0,
          remaining_billable_characters: 2_000_000,
          quota_characters: 2_000_000,
          warning_threshold: 1_600_000,
          critical_threshold: 1_900_000,
          warning_level: "ok",
          usage_ratio: 0
        };
      return {
        ...account,
        key_preview: "abcd****wxyz",
        usage,
        recent_usage: [
          {
            id: `usage-${account.id}-demo`,
            job_id: "mock-job",
            scope: "batch-submitted",
            characters: 42_000,
            text_characters: 42_000,
            azure_billable_chars: 42_000,
            provider_reported_chars: null,
            mode: "batch",
            region: account.region,
            voice_name: "zh-CN-XiaoqiuNeural",
            charge_basis: "submitted",
            request_id: null,
            created_at: now
          }
        ]
      } as T;
    }
  }
  if (path.includes("/usage-summary")) {
    const [, , accountId] = path.split("/");
    return (mockAccountUsage[accountId] ?? mockAccountUsage["account-prod"]) as T;
  }
  if (path.includes("/usage-adjustments") && init?.method === "POST") {
    const [, , accountId] = path.split("/");
    const payload = JSON.parse(String(init.body)) as UsageAdjustmentPayload;
    const usage = mockAccountUsage[accountId] ?? mockAccountUsage["account-prod"];
    usage.total_characters = Math.max(0, usage.total_characters + payload.characters);
    usage.total_billable_characters = Math.max(
      0,
      usage.total_billable_characters + payload.characters
    );
    usage.today_billable_characters = Math.max(
      0,
      usage.today_billable_characters + payload.characters
    );
    usage.remaining_billable_characters = Math.max(
      0,
      usage.quota_characters - usage.total_billable_characters
    );
    usage.usage_ratio = usage.total_billable_characters / usage.quota_characters;
    usage.daily_usage_ratio = usage.today_billable_characters / usage.daily_quota_characters;
    usage.daily_warning_level =
      usage.today_billable_characters >= usage.daily_critical_threshold
        ? "critical"
        : usage.today_billable_characters >= usage.daily_warning_threshold
          ? "warning"
          : "ok";
    return {
      id: `usage-adjustment-${Date.now()}`,
      account_id: accountId,
      job_id: `usage-adjustment-${Date.now()}`,
      scope: "manual-adjustment",
      mode: "adjustment",
      adjustment_characters: payload.characters,
      quota_period: "lifetime",
      note: payload.note ?? "",
      created_at: new Date().toISOString()
    } as T;
  }
  if (path.includes("/quota-periods/reset") && init?.method === "POST") {
    const [, , accountId] = path.split("/");
    const payload = JSON.parse(String(init.body)) as QuotaPeriodResetPayload;
    const usage = mockAccountUsage[accountId] ?? mockAccountUsage["account-prod"];
    usage.total_characters = payload.opening_balance ?? 0;
    usage.total_billable_characters = payload.opening_balance ?? 0;
    usage.today_billable_characters = 0;
    usage.remaining_billable_characters = Math.max(
      0,
      usage.quota_characters - usage.total_billable_characters
    );
    usage.usage_ratio = usage.total_billable_characters / usage.quota_characters;
    usage.daily_usage_ratio = 0;
    usage.daily_warning_level = "ok";
    usage.quota_period = `quota-period-${Date.now()}`;
    return {
      id: usage.quota_period,
      account_id: accountId,
      starts_at: new Date().toISOString(),
      ends_at: null,
      timezone: payload.timezone ?? "Asia/Shanghai",
      opening_balance: payload.opening_balance ?? 0,
      closed_at: null,
      created_at: new Date().toISOString()
    } as T;
  }
  if (path.includes("/usage-ledger") && !path.endsWith(".csv")) {
    const [, , accountId] = path.split("/");
    const usage = mockAccountUsage[accountId] ?? mockAccountUsage["account-prod"];
    return {
      page: 1,
      page_size: 50,
      total: 2,
      items: [
        {
          job_id: "mock-job",
          job_name: "示例任务",
          mode: "batch",
          region: "southeastasia",
          voice_name: "zh-CN-XiaoqiuNeural",
          event_count: 1,
          text_characters: usage.total_text_characters,
          azure_billable_chars: usage.total_billable_characters,
          provider_reported_chars: usage.provider_reported_characters ?? 0,
          created_at: now
        },
        {
          job_id: "preview-1",
          job_name: "试听",
          mode: "preview",
          region: "southeastasia",
          voice_name: "zh-CN-XiaoqiuNeural",
          event_count: 1,
          text_characters: 120,
          azure_billable_chars: 120,
          provider_reported_chars: null,
          created_at: now
        }
      ]
    } as T;
  }
  if (path.includes("/usage-events")) {
    return [
      {
        id: "mock-usage-event",
        job_id: "mock-job",
        scope: "batch-submitted",
        characters: 42_000,
        text_characters: 42_000,
        azure_billable_chars: 42_000,
        provider_reported_chars: null,
        mode: "batch",
        region: "southeastasia",
        voice_name: "zh-CN-XiaoqiuNeural",
        charge_basis: "submitted",
        request_id: "mock-request",
        created_at: now
      }
    ] as T;
  }
  if (path.includes("/voices")) {
    return mockVoices as T;
  }
  if (path.startsWith("/jobs-page") && (!init || init.method === "GET")) {
    const url = new URL(path, "mock://supeiyin");
    const page = Math.max(1, Number(url.searchParams.get("page") ?? 1));
    const pageSize = Math.max(1, Number(url.searchParams.get("page_size") ?? 80));
    const offset = (page - 1) * pageSize;
    const items = [...mockJobs]
      .sort((a, b) => b.created_at.localeCompare(a.created_at))
      .slice(offset, offset + pageSize);
    return {
      page,
      page_size: pageSize,
      total: mockJobs.length,
      items
    } as T;
  }
  if ((path === "/jobs" || path.startsWith("/jobs?")) && (!init || init.method === "GET")) {
    return mockJobs as T;
  }
  if (path === "/subtitle-imports/preview" && init?.method === "POST") {
    return { schema_version: 1, entries: [{
      entry_id: "0", audio_name: "0001.mp3", source_origin: "summary_ssml",
      source_preview: "这是一份用于界面预览的配音文稿。", source_characters: 19,
      word_count: 12, usable_word_count: 12, sentence_count: 1, duration_ms: 6000,
      timing_level: "word", can_relayout: true, issues: [], fingerprint: "0".repeat(64),
    }] } as T;
  }
  if (path === "/subtitle-jobs" && init?.method === "POST") {
    const payload = JSON.parse(String(init.body ?? "{}")) as CreateSubtitleJobPayload;
    const createdAt = new Date().toISOString();
    const job: TtsJob = {
      id: `subtitle-${Date.now()}`,
      display_name: payload.display_name,
      mode: "rest",
      language: payload.language,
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
      input_path: payload.input_path ?? "",
      output_dir: payload.output_dir,
      status: "subtitling",
      total_chunks: 1,
      completed_chunks: 1,
      failed_chunks: 0,
      merged_path: payload.audio_path ?? `${payload.timing_bundle_path}/0001.mp3`,
      subtitle_status: "generating",
      subtitle_requested: true,
      created_at: createdAt,
      updated_at: createdAt
    };
    mockJobs = [job, ...mockJobs];
    return job as T;
  }
  if (/^\/jobs\/[^/]+\/stage-events/.test(path) && (!init || init.method === "GET")) {
    const [, , jobId] = path.split("/");
    return {
      schema_version: 2,
      job_id: jobId,
      items: [
        {
          id: `mock-stage-${jobId}`,
          job_id: jobId,
          stage: "mock_stage",
          attempt: 1,
          status: "completed",
          provider: "mock",
          started_at: now,
          finished_at: now,
          elapsed_ms: 120,
          safe_details: {},
          error_code: null,
          error_message: null
        }
      ]
    } as T;
  }
  if (/^\/jobs\/[^/]+\/timing-candidates/.test(path) && (!init || init.method === "GET")) {
    const [, , jobId] = path.split("/");
    return {
      schema_version: 2,
      job_id: jobId,
      items: [
        {
          id: `mock-timing-${jobId}`,
          job_id: jobId,
          provider: "azure_word_boundary",
          scope: "job",
          language: "en-US",
          confidence: 0.99,
          anchor_count: 1200,
          max_anchor_chars: 18,
          max_anchor_seconds: 2.4,
          rejected_reason: null,
          quality: { level: "trusted" },
          artifact_path: null,
          created_at: now
        }
      ]
    } as T;
  }
  if (/^\/jobs\/[^/]+$/.test(path) && (!init || init.method === "GET")) {
    const [, , jobId] = path.split("/");
    return mockJobs.find((job) => job.id === jobId) as T;
  }
  if (path === "/capabilities/batch/clear" && init?.method === "POST") {
    return { cleared: true } as T;
  }
  if (path === "/diagnostics/support") {
    return {
      version: "3.0.1",
      database_path: "mock://jobs.db",
      local_service: {
        pid: 1000,
        port: 17321,
        uptime_seconds: 125.4,
        python_executable: "mock://python.exe",
        data_dir: "mock://data",
        log_paths: ["mock://data/logs/sidecar.log"]
      },
      account_count: mockAccounts.length,
      job_count: mockJobs.length,
      completed_job_count: mockJobs.filter((job) => job.status === "completed").length,
      failed_job_count: mockJobs.filter((job) => job.status === "failed").length,
      event_loop_lag: {
        sample_count: 240,
        last_ms: 2.1,
        max_ms: 12.4,
        p95_ms: 4.8,
        blocked: false
      },
      database: {
        path: "mock://jobs.db",
        exists: true,
        probe: "ok",
        integrity_check: "not_run",
        journal_mode: "wal",
        byte_size: 4096,
        wal_byte_size: 0,
        shm_byte_size: 0,
        page_count: 1,
        page_size: 4096,
        freelist_count: 0,
        tables: ["jobs", "chunks", "accounts"]
      },
      disk: {
        path: "mock://data",
        total_bytes: 1_000_000_000,
        used_bytes: 300_000_000,
        free_bytes: 700_000_000
      },
      gpu: {
        available: true,
        driver: "mock-driver",
        message: "ok",
        devices: [
          {
            name: "Mock RTX",
            driver_version: "mock-driver",
            memory_total_mb: 8192
          }
        ]
      },
      recent_errors: {
        total: 1,
        azure_related: 1,
        items: [
          {
            job_id: "job_mock_error",
            job_name: "Mock failed job",
            stage: "chunk-3",
            error_code: "NetworkReadError",
            message: "Mock Azure network read error",
            request_id: "mock-request",
            is_azure_related: true,
            updated_at: now
          }
        ]
      },
      alignment_runtime: {
        ready: true,
        runtime_dir: "mock://runtime",
        python_path: "mock://runtime/python.exe",
        message: "mock runtime ready"
      },
      resource_manifest: {
        present: true,
        path: "mock://resource-manifest.json",
        resource_count: 3,
        resources: [
          {
            name: "supeiyin-sidecar",
            bundle_path: "binaries/supeiyin-sidecar-x86_64-pc-windows-msvc.exe",
            size_bytes: 1,
            sha256: "mock"
          },
          { name: "ffmpeg", bundle_path: "resources/bin/ffmpeg.exe", size_bytes: 1, sha256: "mock" },
          { name: "user-manual", bundle_path: "resources/user-manual.txt", size_bytes: 1, sha256: "mock" }
        ]
      }
    } as T;
  }
  if (path === "/diagnostics/support-bundle" && init?.method === "POST") {
    return {
      bundle_path: "mock://supeiyin-diagnostic.zip",
      byte_size: 12345,
      created_at: now
    } as T;
  }
  if (path === "/diagnostics/alignment-runtime/benchmark" && init?.method === "POST") {
    return {
      ok: true,
      runtime_dir: "mock://runtime",
      python_path: "mock://runtime/python.exe",
      message: "benchmark ok",
      cuda_available: true,
      torch_version: "mock-torch",
      device_name: "Mock RTX",
      python_version: "3.11",
      benchmark_device: "cuda:0",
      benchmark_seconds: 1.2
    } as T;
  }
  if (path === "/diagnostics/cache-cleanup/preview" && (!init?.method || init.method === "GET")) {
    return {
      status: "completed",
      files_deleted: 2,
      bytes_reclaimed: 2_048,
      categories: { previews: 1, parts: 1 },
      deleted_paths: [],
      dry_run: true
    } as T;
  }
  if (path === "/diagnostics/cache-cleanup" && init?.method === "POST") {
    return {
      task_id: "mock-cache-cleanup",
      status: "completed",
      files_deleted: 3,
      bytes_reclaimed: 1_024_000,
      categories: { previews: 2, parts: 1 },
      deleted_paths: []
    } as T;
  }
  if (path === "/jobs" && init?.method === "POST") {
    const payload = JSON.parse(String(init.body)) as CreateJobPayload;
    const job: TtsJob = {
      id: `${Date.now()}`,
      ...payload,
      input_path: payload.input_path ?? "[粘贴文稿]",
      status: "queued",
      total_chunks: payload.mode === "batch" ? 3 : 10,
      completed_chunks: 0,
      failed_chunks: 0,
      subtitle_requested: payload.subtitle_requested ?? true,
      subtitle_status: payload.subtitle_requested === false ? "skipped" : "pending",
      created_at: new Date().toISOString(),
      updated_at: new Date().toISOString()
    };
    mockJobs = [job, ...mockJobs];
    return job as T;
  }
  if (path === "/accounts" && init?.method === "POST") {
    const payload = JSON.parse(String(init.body)) as CreateAccountPayload;
    const account: AzureAccount = {
      id: `account-${Date.now()}`,
      display_name: payload.display_name,
      region: payload.region,
      enabled: true,
      created_at: new Date().toISOString()
    };
    mockAccounts.push(account);
    return account as T;
  }
  if (path.includes("/accounts/") && init?.method === "DELETE") {
    const [, , accountId] = path.split("/");
    mockAccounts = mockAccounts.filter((account) => account.id !== accountId);
    return undefined as T;
  }
  if (path.includes("/accounts/") && init?.method === "PATCH") {
    const [, , accountId] = path.split("/");
    const payload = JSON.parse(String(init.body)) as UpdateAccountPayload;
    mockAccounts = mockAccounts.map((account) =>
      account.id === accountId
        ? {
            ...account,
            display_name: payload.display_name ?? account.display_name,
            region: payload.region ?? account.region,
            enabled: payload.enabled ?? account.enabled
          }
        : account
    );
    return mockAccounts.find((account) => account.id === accountId) as T;
  }
  if (path.endsWith("/test") && init?.method === "POST") {
    return { ok: true, voice_count: mockVoices.length } as T;
  }
  if (path.endsWith("/preview") && init?.method === "POST") {
    return {
      audio_path: "D:\\速配音输出\\preview.mp3",
      byte_size: 32_000,
      request_id: "mock-preview",
      elapsed_seconds: 0.2
    } as T;
  }
  if (path.includes("/jobs/") && init?.method === "POST") {
    const [, , jobId, action] = path.split("/");
    const job = mockJobs.find((current) => current.id === jobId);
    if (job) {
      if (action === "pause") job.status = "paused";
      if (action === "resume" || action === "retry") job.status = "queued";
      if (action === "cancel") job.status = "cancelled";
      if (action === "recover-missing") {
        job.status = "queued";
        job.failed_chunks = 0;
      }
      if (action === "subtitles") job.status = "subtitling";
      job.updated_at = new Date().toISOString();
      return job as T;
    }
  }
  if (path.includes("/jobs/") && init?.method === "DELETE") {
    const [, , jobId] = path.split("/");
    mockJobs = mockJobs.filter((job) => job.id !== jobId);
    return undefined as T;
  }
  return {} as T;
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
