import type {
  AzureAccount,
  AzureAccountDetail,
  AzureVoice,
  CreateAccountPayload,
  CreateJobPayload,
  CreateSubtitleJobPayload,
  JobPreflightPayload,
  QuotaPeriodResetPayload,
  TtsJob,
  UpdateAccountPayload,
  UsageAdjustmentPayload,
} from "./types";

import { selectVisibleJobs } from "./jobs";
import type { TaskStatusFilter } from "./jobs";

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


export async function mockRequest<T>(path: string, init?: RequestInit): Promise<T> {
  await new Promise((resolve) => window.setTimeout(resolve, 120));
  if (path === "/accounts" && (!init?.method || init.method === "GET")) {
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
    const filtered = selectVisibleJobs(mockJobs, {
      query: url.searchParams.get("query") ?? "",
      status: (url.searchParams.get("status_filter") || "all") as TaskStatusFilter,
      limit: mockJobs.length
    });
    const items = filtered.slice(offset, offset + pageSize);
    return {
      page,
      page_size: pageSize,
      total: filtered.length,
      all_count: mockJobs.length,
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

