export type TtsMode = "rest" | "batch";
export type OutputFormat =
  | "audio-24khz-160kbitrate-mono-mp3"
  | "audio-24khz-96kbitrate-mono-mp3"
  | "riff-24khz-16bit-mono-pcm";

export type JobStatus =
  | "queued"
  | "preparing"
  | "running"
  | "downloading"
  | "validating"
  | "merging"
  | "subtitling"
  | "packaging"
  | "pausing"
  | "paused"
  | "cancelling"
  | "cancelled"
  | "retry_wait"
  | "recoverable_failed"
  | "failed"
  | "interrupted"
  | "completed";

export interface AzureAccount {
  id: string;
  display_name: string;
  region: string;
  enabled: boolean;
  initial_billable_characters?: number;
  quota_characters?: number;
  reset_cycle?: string;
  note?: string;
  created_at: string;
}

export interface AccountUsageSummary {
  account_id: string;
  total_characters: number;
  total_text_characters: number;
  total_billable_characters: number;
  submitted_billable_characters?: number;
  provider_reported_characters?: number;
  rest_billable_characters: number;
  batch_billable_characters: number;
  preview_billable_characters: number;
  recovery_billable_characters: number;
  today_billable_characters: number;
  daily_quota_characters: number;
  daily_warning_threshold: number;
  daily_critical_threshold: number;
  daily_warning_level: "ok" | "warning" | "critical";
  daily_usage_ratio: number;
  remaining_billable_characters: number;
  quota_characters: number;
  warning_threshold: number;
  critical_threshold: number;
  quota_period?: string;
  warning_level: "ok" | "warning" | "critical";
  usage_ratio: number;
}

export interface AccountUsageEvent {
  id: string;
  job_id: string;
  scope: string;
  characters: number;
  text_characters: number;
  azure_billable_chars: number;
  submitted_billable_characters?: number;
  provider_reported_chars?: number | null;
  adjustment_characters?: number;
  mode: TtsMode | "preview" | "recovery" | "adjustment";
  region: string;
  voice_name: string;
  charge_basis?: string;
  quota_period?: string;
  note?: string;
  request_id?: string | null;
  created_at: string;
}

export interface AccountUsageLedgerItem {
  job_id: string;
  job_name: string;
  mode: TtsMode | "preview" | "recovery" | "adjustment";
  region: string;
  voice_name: string;
  event_count: number;
  text_characters: number;
  azure_billable_chars: number;
  submitted_billable_characters?: number;
  provider_reported_chars?: number;
  created_at: string;
}

export interface AccountUsageLedger {
  page: number;
  page_size: number;
  total: number;
  items: AccountUsageLedgerItem[];
}

export interface UsageAdjustmentPayload {
  characters: number;
  note?: string;
}

export interface UsageAdjustmentResult {
  id: string;
  account_id: string;
  job_id: string;
  scope: string;
  mode: "adjustment";
  adjustment_characters: number;
  quota_period: string;
  note: string;
  created_at: string;
}

export interface QuotaPeriodResetPayload {
  opening_balance?: number;
  timezone?: string;
}

export interface QuotaPeriod {
  id: string;
  account_id: string;
  starts_at: string;
  ends_at?: string | null;
  timezone: string;
  opening_balance: number;
  closed_at?: string | null;
  created_at: string;
}

export interface JobPage {
  running_count?: number;
  queued_count?: number;
  all_count?: number;
  schema_version?: number;
  page: number;
  page_size: number;
  total: number;
  items: TtsJob[];
}

export interface JobRequestLookupResult {
  found: boolean;
  job: TtsJob | null;
}

export interface JobStageAttempt {
  id: string;
  job_id: string;
  stage: string;
  attempt: number;
  status: string;
  provider?: string | null;
  started_at: string;
  finished_at?: string | null;
  elapsed_ms?: number | null;
  safe_details: Record<string, unknown>;
  error_code?: string | null;
  error_message?: string | null;
}

export interface JobStageEvents {
  schema_version?: number;
  job_id: string;
  items: JobStageAttempt[];
}

export interface TimingCandidate {
  id: string;
  job_id: string;
  provider: string;
  scope: string;
  language: string;
  confidence?: number | null;
  anchor_count: number;
  max_anchor_chars: number;
  max_anchor_seconds: number;
  rejected_reason?: string | null;
  quality: Record<string, unknown>;
  artifact_path?: string | null;
  created_at: string;
}

export interface JobTimingCandidates {
  schema_version?: number;
  job_id: string;
  items: TimingCandidate[];
}

export interface AccountHealth {
  ok: boolean;
  voice_count: number;
  status: "ok" | "unknown" | "unreachable" | "invalid_key" | "rate_limited" | "azure_error";
  tone: "ok" | "warning" | "danger" | "unknown";
  label: string;
  detail: string;
  last_error?: string | null;
}

export interface AzureAccountDetail extends AzureAccount {
  key_preview: string;
  usage: AccountUsageSummary;
  recent_usage: AccountUsageEvent[];
  health?: AccountHealth;
}

export interface AzureVoice {
  short_name: string;
  locale: string;
  gender: string;
  local_name: string;
  voice_type: string;
  sample_rate_hertz: number;
  styles: string[];
}

export interface VoicePayload {
  short_name: string;
  output_format: OutputFormat;
  rate: number;
  pitch_hz: number;
  volume: number;
  style: string;
  style_degree: number;
}

export interface TtsJob {
  locked_artifact?: { kind: string; path: string } | null;
  schema_version?: number;
  job_kind?: "synthesis" | "subtitle_only";
  id: string;
  display_name: string;
  mode: TtsMode;
  language: string;
  account_id: string;
  region: string;
  voice: VoicePayload;
  input_path: string;
  output_dir: string;
  status: JobStatus;
  desired_state?: "run" | "pause_after_current" | "cancel_after_current";
  revision?: number;
  total_chunks: number;
  completed_chunks: number;
  failed_chunks: number;
  input_characters?: number;
  merged_path?: string | null;
  srt_path?: string | null;
  zip_path?: string | null;
  subtitle_source?: string | null;
  subtitle_requested?: boolean;
  subtitle_status?: "pending" | "generating" | "completed" | "needs_repair" | "skipped";
  audio_artifact?: {
    status: "queued" | "running" | "completed" | "recoverable_failed" | "failed" | "cancelled" | "paused";
    merged_path?: string | null;
    total_chunks: number;
    completed_chunks: number;
    failed_chunks: number;
    duration_ms?: number;
    updated_at?: string;
  };
  subtitle_artifact?: {
    status: "pending" | "generating" | "completed" | "needs_repair" | "failed" | "skipped" | "cancelled";
    source?: string | null;
    timing_source?: string | null;
    srt_path?: string | null;
    pipeline_version?: string | null;
    cache_hit?: boolean;
    updated_at?: string;
  };
  subtitle_pipeline_version?: string | null;
  subtitle_timing_source?: string | null;
  subtitle_quality?: {
    publication_passed?: boolean;
    mapping_failure?: { mapping_confidence?: number };
    mapping_confidence?: number;
    source_coverage?: number;
    cue_count?: number;
    word_split_count?: number;
    overlap_count?: number;
    flash_count?: number;
    max_chars?: number;
    min_duration_ms?: number;
    max_duration_ms?: number;
    large_gap_count?: number;
    max_gap_ms?: number;
    large_gap_examples?: {
      start_ms: number;
      end_ms: number;
      gap_ms: number;
      before?: string;
      after?: string;
      chunk_sequence?: number;
    }[];
    alignment_details?: {
      sequence?: number;
      mapping_confidence?: number;
      longest_unmatched_run?: number;
      word_count?: number;
      alignment_seconds?: number;
      strategy?: string;
      checkpoint_reused?: boolean;
    }[];
    max_cps?: number;
    warnings?: string[];
    subtitle_renderer?: string;
    cache_hit?: boolean;
    quality_level?: "pending" | "publishable" | "review" | "needs_repair" | "cancelled" | "interrupted";
    alignment_progress?: {
      progress_event?: string;
      event?: string;
      stage?: string;
      model?: string;
      language?: string;
      current_index?: number;
      total_items?: number;
      current_sequence?: number;
      source_characters?: number;
      elapsed_seconds?: number;
      model_load_seconds?: number;
      cuda_available?: boolean;
      cuda_usable?: boolean;
      device_name?: string | null;
      device_capability?: string | null;
      torch_version?: string | null;
      torch_cuda?: string | null;
      device_status?: string | null;
      alignment_device?: string | null;
      runtime_probe_warning?: string | null;
      runtime_probe_error?: string | null;
      mapping_confidence?: number;
      longest_unmatched_run?: number;
      alignment_seconds?: number;
      checkpoint_reused?: boolean;
      updated_at?: string;
      message?: string;
      queue_position?: number;
      active_workers?: number;
      max_workers?: number;
      audio_progress_seconds?: number;
      audio_duration_seconds?: number;
      progress_percent?: number;
    };
    hard_issue_count?: number;
    hard_issues?: {
      code?: string;
      severity?: "hard" | "warning" | string;
      sequence?: number;
      start_ms?: number;
      end_ms?: number;
      duration_ms?: number;
      chars?: number;
      cps?: number;
      text?: string;
    }[];
    quality_issues?: {
      code?: string;
      severity?: "hard" | "warning" | string;
      sequence?: number;
      start_ms?: number;
      end_ms?: number;
      duration_ms?: number;
      chars?: number;
      cps?: number;
      text?: string;
    }[];
    layout_quality?: {
      language_unit_break_count?: number;
      language_unit_break_examples?: {
        text?: string;
        kind?: string;
        boundary?: number;
      }[];
      semantic_boundary_score?: number;
      flicker_cue_count?: number;
      short_cue_count?: number;
      short_cue_ratio?: number;
      flicker_ratio?: number;
      cue_density_per_minute?: number;
      quote_fragment_count?: number;
      line_width_violation_count?: number;
      display_profile?: string;
      max_lines?: number;
      line_width?: number;
    };
    language_unit_break_count?: number;
    line_width_violation_count?: number;
    flicker_cue_count?: number;
    short_cue_ratio?: number;
    cue_density_per_minute?: number;
    timing_trust?: {
      provider?: string;
      level?: "trusted" | "untrusted" | "unknown";
      anchor_count?: number;
      audio_duration_ms?: number;
      source_canonical_chars?: number;
      anchors_per_minute?: number;
      source_chars_per_anchor?: number;
      max_anchor_chars?: number;
      max_anchor_duration_ms?: number;
      span_ratio?: number;
      duplicate_timestamp_ratio?: number;
      monotonic_violation_count?: number;
      reasons?: string[];
      warnings?: string[];
    };
    timing_candidates?: {
      provider?: string;
      level?: "trusted" | "untrusted" | "unknown";
      anchor_count?: number;
      anchors_per_minute?: number;
      reasons?: string[];
      warnings?: string[];
    }[];
    alignment_runtime?: {
      selected_candidate_reused?: boolean;
      candidate_runtime?: { device_name?: string | null };
      inference_executed?: boolean;
      timing_candidate_reused?: boolean;
      cuda_available?: boolean;
      cuda_usable?: boolean;
      device_name?: string | null;
      device_capability?: string | null;
      torch_version?: string | null;
      torch_cuda?: string | null;
      device_status?: string | null;
      alignment_device?: string | null;
      runtime_probe_warning?: string | null;
      runtime_probe_error?: string | null;
    };
    timing_fallback_reason?: string;
  } | null;
  error_code?: string | null;
  error_message?: string | null;
  batch_synthesis_id?: string | null;
  batch_submitted?: boolean;
  batch_generation_seconds?: number | null;
  batch_download_seconds?: number | null;
  batch_download_method?: string | null;
  voice_family?: string;
  supports_batch?: boolean;
  recommended_mode?: TtsMode;
  batch_state?: "static_supported" | "live_supported" | "auth_failed" | "unsupported" | "experimental";
  batch_warning?: string | null;
  input_count?: number;
  audio_duration_seconds?: number | null;
  real_time_factor?: number | null;
  request_attempts?: number;
  queue?: {
    client_request_id?: string | null;
    accepted_at?: string | null;
    queue_since?: string | null;
    queue_reason?: string | null;
    waiting_gate?: string | null;
    position_hint?: number | null;
    current_stage?: string | null;
    local_stage?: string | null;
    remote_stage?: string | null;
    artifact_stage?: string | null;
  };
  feature_flags?: Record<string, unknown>;
  timing_metrics?: {
    job_created_at?: string;
    job_updated_at?: string;
    audio_updated_at?: string;
    subtitle_updated_at?: string;
    rest_first_request_at?: string | null;
    rest_last_activity_at?: string | null;
    rest_wall_seconds?: number | null;
    rest_request_seconds_sum?: number;
    rest_active_request_count?: number;
    rest_first_byte_wait_seconds_max?: number | null;
    subtitle_alignment_seconds_sum?: number;
    subtitle_progress_elapsed_seconds?: number | null;
    subtitle_model_load_seconds?: number | null;
  } | null;
  chunk_summaries?: {
    sequence: number;
    status: string;
    attempt: number;
    duration_ms?: number | null;
    request_id?: string | null;
      request_started_at?: string | null;
      first_byte_at?: string | null;
      last_byte_at?: string | null;
    received_bytes?: number;
    active_elapsed_seconds?: number | null;
    error_code?: string | null;
  }[];
  created_at: string;
  updated_at: string;
}

export interface CreateJobPayload {
  client_request_id?: string;
  display_name: string;
  mode: TtsMode;
  language: string;
  account_id: string;
  region: string;
  voice: VoicePayload;
  input_path?: string;
  input_text?: string;
  output_dir: string;
  clean_redundant_whitespace?: boolean;
  subtitle_requested?: boolean;
}

export interface CreateSubtitleJobPayload {
  client_request_id?: string;
  display_name: string;
  language: string;
  audio_path?: string;
  timing_bundle_path?: string;
  bundle_entry_id?: string;
  bundle_fingerprint?: string;
  input_path?: string;
  input_text?: string;
  output_dir: string;
}

export interface SubtitleBundleEntry {
  entry_id: string;
  audio_name: string;
  source_origin: string;
  source_preview: string;
  source_characters: number;
  word_count: number;
  usable_word_count: number;
  sentence_count: number;
  duration_ms: number;
  timing_level: "word" | "sentence" | "none";
  can_relayout: boolean;
  issues: string[];
  fingerprint: string;
}

export interface SubtitleBundlePreview {
  schema_version: number;
  entries: SubtitleBundleEntry[];
}

export interface SubtitleRebuildOptions {
  force_local?: boolean;
  clear_cache?: boolean;
  low_confidence_only?: boolean;
  relayout_only?: boolean;
}

export interface SubtitleRecoveryPlan {
  failure_class: string;
  provider_strategy: string;
  mapping_strategy: string;
  layout_strategy: string;
  changed_dimensions: string[];
  estimated_scope: string;
  retry_sequences: number[];
  fingerprint: string;
  executable: boolean;
  required_action: string;
  relayout_only: boolean;
}

export interface CreateAccountPayload {
  display_name: string;
  region: string;
  api_key: string;
  initial_billable_characters?: number;
  quota_characters?: number;
  reset_cycle?: string;
  note?: string;
  client_request_id?: string;
}

export interface UpdateAccountPayload {
  display_name?: string;
  region?: string;
  api_key?: string;
  enabled?: boolean;
  initial_billable_characters?: number;
  quota_characters?: number;
  reset_cycle?: string;
  note?: string;
}

export interface JobPreflightPayload {
  language: string;
  input_path?: string;
  input_text?: string;
  clean_redundant_whitespace?: boolean;
  account_id?: string;
  voice?: VoicePayload;
  mode?: "rest" | "batch";
  output_dir?: string;
  task_name?: string;
  subtitle_requested?: boolean;
}

export interface JobPreflightResult {
  language: string;
  raw_text_characters: number;
  cleaned_text: string;
  cleaned_text_characters: number;
  estimated_billable_characters: number;
  estimated_savings: number;
  cleaned: boolean;
  source_qa_warnings?: string[];
  ready?: boolean;
  checks?: Record<
    string,
    {
      status: "ok" | "warning" | "danger" | "unknown";
      detail: string;
      [key: string]: unknown;
    }
  >;
}

export interface PreviewVoicePayload {
  language: string;
  voice: VoicePayload;
  text?: string;
}

export interface PreviewVoiceResult {
  audio_path: string;
  byte_size: number;
  request_id?: string | null;
  elapsed_seconds: number;
}

export type AccountTestResult = AccountHealth;

export interface SupportDiagnostic {
  version: string;
  build_identity?: {
    product_version?: string;
    build_id?: string;
    git_commit?: string | null;
    dirty?: boolean;
    build_channel?: string;
    build_time?: string;
    artifact_sha256?: Record<string, string>;
  };
  database_path: string;
  local_service?: {
    pid?: number;
    port?: number | null;
    uptime_seconds?: number;
    python_executable?: string;
    data_dir?: string;
    log_paths?: string[];
  };
  account_count: number;
  account_summary?: {
    enabled: number;
    disabled: number;
    usage_warning: number;
    usage_critical: number;
  };
  job_count: number;
  completed_job_count: number;
  failed_job_count: number;
  event_loop_lag?: {
    sample_count: number;
    last_ms?: number | null;
    max_ms?: number | null;
    p95_ms?: number | null;
    blocked: boolean;
  };
  artifact_summary?: {
    audio?: Record<string, number>;
    subtitle?: Record<string, number>;
  };
  database?: {
    path: string;
    exists?: boolean;
    probe?: string;
    integrity_check?: string;
    quick_check?: string;
    journal_mode?: string;
    page_count?: number;
    page_size?: number;
    freelist_count?: number;
    byte_size?: number;
    wal_byte_size?: number;
    shm_byte_size?: number;
    tables?: string[];
    error?: string;
    metrics?: {
      connection_count: number;
      connection_average_ms: number;
      connection_max_ms: number;
      query_count: number;
      query_average_ms: number;
      query_max_ms: number;
      write_lock_wait_count: number;
      write_lock_wait_average_ms: number;
      write_lock_wait_max_ms: number;
      busy_error_count: number;
      slow_query_threshold_ms: number;
      recent_slow_queries: Array<{
        operation: string;
        statement: string;
        elapsed_ms: number;
        failed: boolean;
      }>;
    };
    executor?: {
      max_workers: number;
      max_queue: number;
      submitted: number;
      completed: number;
      active: number;
      queue_wait_average_ms: number;
      queue_wait_max_ms: number;
      execution_average_ms: number;
      execution_max_ms: number;
    };
  };
  disk?: {
    path: string;
    total_bytes?: number;
    used_bytes?: number;
    free_bytes?: number;
    error?: string;
  };
  gpu?: {
    available: boolean;
    driver?: string | null;
    message?: string;
    devices: {
      name: string;
      driver_version?: string;
      memory_total_mb?: number | null;
    }[];
  };
  recent_errors?: {
    total: number;
    azure_related: number;
    items: {
      job_id: string;
      job_name: string;
      stage: string;
      error_code?: string | null;
      message: string;
      request_id?: string | null;
      is_azure_related?: boolean;
      updated_at: string;
    }[];
  };
  alignment_runtime: {
    ready: boolean;
    runtime_dir: string;
    python_path: string;
    message: string;
    cuda_available?: boolean | null;
    cuda_usable?: boolean | null;
    torch_version?: string | null;
    device_name?: string | null;
    device_capability?: string | null;
    torch_cuda?: string | null;
    device_status?: string | null;
    alignment_device?: string | null;
    runtime_probe_warning?: string | null;
    python_version?: string | null;
    profile?: string | null;
    requested_device?: string | null;
    fallback_reason?: string | null;
    rollback_available?: boolean;
  };
  resource_manifest: {
    present: boolean;
    path?: string | null;
    error?: string | null;
    resource_count?: number;
    resources?: {
      name?: string | null;
      bundle_path?: string | null;
      size_bytes?: number | null;
      sha256?: string | null;
    }[];
  };
  batch_capability_cache?: {
    path: string;
    entry_count: number;
    states: Record<string, number>;
    recent_entries: {
      key: string;
      state: string;
      reason: string;
      updated_at: string;
    }[];
  } | null;
  startup_timings?: {
    schema_version: number;
    stages: Record<
      string,
      {
        count: number;
        latest_ms: number;
        average_ms: number;
        total_ms: number;
        min_ms: number;
        max_ms: number;
      }
    >;
  };
}

export interface SupportBundleResult {
  bundle_path: string;
  byte_size: number;
  created_at: string;
}

export interface AlignmentRuntimeBenchmarkResult {
  ok: boolean;
  runtime_dir: string;
  python_path: string;
  message: string;
  cuda_available?: boolean | null;
  cuda_usable?: boolean | null;
  torch_version?: string | null;
  device_name?: string | null;
  device_capability?: string | null;
  torch_cuda?: string | null;
  device_status?: string | null;
  alignment_device?: string | null;
  runtime_probe_warning?: string | null;
  python_version?: string | null;
  benchmark_device?: string | null;
  benchmark_seconds?: number | null;
}

export interface RuntimeRepairResult {
  task_id: string;
  status: "queued" | "running" | "completed" | "failed" | "cancelled";
  stage?: string;
  progress_messages?: string[];
  error?: string | null;
  error_code?: string | null;
  recovery_action?: string | null;
  cpu_fallback_available?: boolean;
  runtime?: SupportDiagnostic["alignment_runtime"];
}

export interface CacheCleanupResult {
  task_id?: string;
  status?: "queued" | "running" | "completed" | "failed" | "cancelled";
  error?: string;
  files_deleted: number;
  bytes_reclaimed: number;
  categories: Record<string, number>;
  deleted_paths: string[];
  dry_run?: boolean;
  scanned_files?: number;
  scan_truncated?: boolean;
}

export interface RuntimeConfig {
  apiBaseUrl?: string;
  sessionToken?: string;
  pipeName?: string;
  version?: string;
  requestTimeoutMs?: number;
  updateCapability?: {
    enabled: boolean;
    reason?: string | null;
  };
}
