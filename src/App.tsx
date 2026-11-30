import { useEffect, useMemo, useRef, useState } from "react";
import versionManifest from "../version.json";
import { api } from "./api";
import { AppShell, type NavKey } from "./components/AppShell";
import {
  diagnoseLocalService,
  clearTaskNotification,
  getAppVersion,
  openPath,
  pickAudioFile,
  pickInputFile,
  pickOutputDirectory,
  pickSubtitleBundle,
  pickArtifactSavePath,
  requestNotificationAccess,
  restartLocalService,
  revealPath,
  sendTaskNotification,
} from "./desktop";
import {
  applySubtitleDrop,
  applySynthesisDrop,
  subscribeDesktopFileDrops,
} from "./fileDrop";
import { AccountsPage } from "./features/accounts/AccountsPage";
import { DiagnosticsPage } from "./features/diagnostics/DiagnosticsPage";
import { SettingsPage } from "./features/settings/SettingsPage";
import {
  SubtitleOnlyPage,
  type SubtitleOnlyFormState,
} from "./features/subtitles/SubtitleOnlyPage";
import { TasksPage } from "./features/tasks/TasksPage";
import {
  canDelete,
  formatCharacters,
  isTerminalStatus,
  jobStatusLabel,
  sortJobs,
  subtitleRecoveryNextStep,
  type JobAction,
} from "./features/tasks/taskUtils";
import { VoicesPage } from "./features/voices/VoicesPage";
import {
  PREVIEW_TEXT_LIMIT,
  type WorkbenchFormState,
  useJobFormShape,
} from "./features/workbench/WorkbenchForm";
import { WorkbenchPage } from "./features/workbench/WorkbenchPage";
import {
  accountHealthPresentation,
  copyableJobDetails,
  manuscriptSourcePayload,
  safeStyleForVoice,
  styleOptionsForVoice,
  subtitleRebuildInProgressMessage,
  taskNameForSelectedFile,
  voiceCapabilities,
} from "./jobForm";
import type {
  AccountUsageEvent,
  AccountUsageLedger,
  AzureAccount,
  AzureAccountDetail,
  AzureVoice,
  CreateAccountPayload,
  CreateJobPayload,
  CreateSubtitleJobPayload,
  JobStageAttempt,
  JobPreflightResult,
  SupportDiagnostic,
  SubtitleRebuildOptions,
  SubtitleBundlePreview,
  TimingCandidate,
  TtsJob,
} from "./types";
import {
  readWorkbenchPreferences,
  readUserPreferences,
  type UserPreferences,
  writeWorkbenchPreferences,
  writeUserPreferences,
} from "./preferences";
import {
  isAmbiguousSubmissionError,
  reconcileSubmittedJob,
} from "./submission";
import { subtitleLanguageOptions } from "./languages";

const FAVORITE_VOICES_KEY = "supeiyin.favoriteVoices.v1";
const SIDEBAR_COLLAPSED_KEY = "supeiyin.sidebarCollapsed.v1";

function subtitleBundleInputKey(form: SubtitleOnlyFormState): string {
  return JSON.stringify([form.bundlePath.trim(), form.inputPath.trim(), form.inputText]);
}

type ResourceLoadState =
  | "loading_local"
  | "local_loaded"
  | "azure_validating"
  | "azure_ready"
  | "azure_error";

interface PendingSubmission {
  fingerprint: string;
  requestId: string;
}

function clientRequestIdFor(
  pending: { current: PendingSubmission | null },
  payload: object,
): string {
  const fingerprint = JSON.stringify(payload);
  if (pending.current?.fingerprint === fingerprint) {
    return pending.current.requestId;
  }
  const requestId =
    typeof crypto.randomUUID === "function"
      ? crypto.randomUUID()
      : `${Date.now()}-${Math.random().toString(16).slice(2)}`;
  pending.current = { fingerprint, requestId };
  return requestId;
}

function resourceLoadStatusLabel(state: ResourceLoadState): string {
  if (state === "loading_local") return "正在读取本地账号和音色缓存";
  if (state === "azure_validating") return "本地账号和缓存已加载 · Azure 正在验证";
  if (state === "azure_ready") return "本地账号和缓存已加载 · Azure 已验证";
  if (state === "azure_error") return "本地账号和缓存已加载 · Azure 验证失败";
  return "本地账号和缓存已加载";
}

const languageOptions = [...subtitleLanguageOptions];

const voiceLanguageFilters = [
  ["en-US", "English (en-US)"],
  ["en-GB", "English (en-GB)"],
  ["en-AU", "English (en-AU)"],
  ["zh-CN", "中文 (zh-CN)"],
  ["zh-TW", "中文 (zh-TW)"],
  ["ja-JP", "日本語 (ja-JP)"],
  ["ko-KR", "한국어 (ko-KR)"],
  ["fr-FR", "Français (fr-FR)"],
  ["de-DE", "Deutsch (de-DE)"],
  ["es-ES", "Español (es-ES)"],
  ["es-MX", "Español (es-MX)"],
  ["pt-BR", "Português (pt-BR)"],
  ["pt-PT", "Português (pt-PT)"],
  ["it-IT", "Italiano (it-IT)"],
  ["hi-IN", "Hindi (hi-IN)"],
  ["hu-HU", "Hungarian (hu-HU)"],
  ["nl-NL", "Nederlands (nl-NL)"],
  ["ro-RO", "Romanian (ro-RO)"],
  ["ru-RU", "Русский (ru-RU)"],
  ["th-TH", "ไทย (th-TH)"],
  ["tr-TR", "Türkçe (tr-TR)"],
] as const;

const voiceTypeFilters = [
  "MAI 全部",
  "MAI-Voice-2 (Build 2026 多语言)",
  "MAI-Voice-1 (英文情感)",
  "DragonHD (最强)",
  "Multilingual (多语言)",
  "Neural HD (48kHz)",
  "Neural (标准)",
  "有情感/风格 (StyleList)",
] as const;

function previewTextFor(locale: string): string {
  if (locale.toLowerCase().startsWith("zh")) {
    return "这是速配音的音色试听，用于确认声音、语速和音调是否合适。";
  }
  if (locale.toLowerCase().startsWith("es")) {
    return "Esta es una breve prueba de voz para confirmar el tono y la velocidad.";
  }
  if (locale.toLowerCase().startsWith("de")) {
    return "Dies ist eine kurze Stimmprobe, um Stimme, Tempo und Tonhöhe zu prüfen.";
  }
  if (locale.toLowerCase().startsWith("ja")) {
    return "これは声質、話す速さ、音程を確認するための短い音声テストです。";
  }
  if (locale.toLowerCase().startsWith("ko")) {
    return "음색과 말하기 속도, 음높이를 확인하기 위한 짧은 음성 테스트입니다.";
  }
  return "This is a short voice preview for checking the voice, speed, and pitch.";
}

function readFavoriteVoices(): Set<string> {
  try {
    return new Set(
      JSON.parse(
        window.localStorage.getItem(FAVORITE_VOICES_KEY) || "[]",
      ) as string[],
    );
  } catch {
    return new Set();
  }
}

function initialWorkbenchForm(): WorkbenchFormState {
  const remembered = readWorkbenchPreferences();
  return {
    displayName: "",
    inputPath: "",
    inputText: "",
    ...remembered,
    previewText: "",
  };
}

export function App() {
  const [activeNav, setActiveNav] = useState<NavKey>("workbench");
  const activeNavRef = useRef<NavKey>(activeNav);
  activeNavRef.current = activeNav;
  const [sidebarCollapsed, setSidebarCollapsed] = useState(
    () => window.localStorage.getItem(SIDEBAR_COLLAPSED_KEY) === "1",
  );
  const [favoriteVoices, setFavoriteVoices] =
    useState<Set<string>>(readFavoriteVoices);
  const [accounts, setAccounts] = useState<AzureAccount[]>([]);
  const [accountDetail, setAccountDetail] = useState<AzureAccountDetail | null>(
    null,
  );
  const [accountLedger, setAccountLedger] = useState<AccountUsageLedger | null>(
    null,
  );
  const [accountLedgerPage, setAccountLedgerPage] = useState(1);
  const [expandedLedgerJobId, setExpandedLedgerJobId] = useState("");
  const [ledgerEvents, setLedgerEvents] = useState<AccountUsageEvent[]>([]);
  const [editingAccountId, setEditingAccountId] = useState("");
  const [accountEditForm, setAccountEditForm] = useState({
    displayName: "",
    region: "",
    apiKey: "",
    enabled: true,
    initialBillableCharacters: 0,
    quotaCharacters: 2_000_000,
    resetCycle: "none",
    note: "",
  });
  const [preflight, setPreflight] = useState<JobPreflightResult | null>(null);
  const [supportDiagnostic, setSupportDiagnostic] =
    useState<SupportDiagnostic | null>(null);
  const [preferences, setPreferences] =
    useState<UserPreferences>(readUserPreferences);
  const [voices, setVoices] = useState<AzureVoice[]>([]);
  const [resourceLoadState, setResourceLoadState] =
    useState<ResourceLoadState>("loading_local");
  const [jobs, setJobs] = useState<TtsJob[]>([]);
  const [jobsTotal, setJobsTotal] = useState(0);
  const [jobsPage, setJobsPage] = useState(1);
  const [selectedJobId, setSelectedJobId] = useState<string>("");
  const [selectedJobEvidence, setSelectedJobEvidence] = useState<{
    jobId: string;
    revision: number;
    timingCandidates: TimingCandidate[];
    stageEvents: JobStageAttempt[];
    errors: { timingCandidates: boolean; stageEvents: boolean };
  } | null>(null);
  const [taskDetailOpen, setTaskDetailOpen] = useState(
    () => readUserPreferences().taskDetailOpenByDefault,
  );
  const [parameterDrawerOpen, setParameterDrawerOpen] = useState(false);
  const [loading, setLoading] = useState(true);
  const [submittingJob, setSubmittingJob] = useState(false);
  const [submittingSubtitleJob, setSubmittingSubtitleJob] = useState(false);
  const [cacheCleanupRunning, setCacheCleanupRunning] = useState(false);
  const [appVersion, setAppVersion] = useState(versionManifest.version);
  const [toast, setToast] = useState("就绪");
  const knownJobStatusesRef = useRef<Map<string, TtsJob["status"]>>(new Map());
  const originalDocumentTitleRef = useRef(document.title || "速配音");
  const jobsRefreshInFlightRef = useRef(false);
  const pendingJobSubmissionRef = useRef<PendingSubmission | null>(null);
  const pendingSubtitleSubmissionRef = useRef<PendingSubmission | null>(null);
  const pendingAccountSubmissionRef = useRef<PendingSubmission | null>(null);
  const lastAccountUsageRefreshRef = useRef(0);
  const [accountForm, setAccountForm] = useState({
    displayName: "",
    region: "southeastasia",
    apiKey: "",
    initialBillableCharacters: 0,
    quotaCharacters: 2_000_000,
    resetCycle: "none",
    note: "",
  });
  const [form, setForm] = useState<WorkbenchFormState>(initialWorkbenchForm);
  const [subtitleForm, setSubtitleForm] = useState<SubtitleOnlyFormState>({
    importMode: "audio",
    bundlePath: "",
    bundleEntryId: "",
    displayName: "",
    audioPath: "",
    inputPath: "",
    inputText: "",
    outputDir: "D:\\速配音输出",
    language: "en-US",
  });
  const [bundlePreview, setBundlePreview] = useState<{ key: string; result: SubtitleBundlePreview } | null>(null);
  const [previewingBundle, setPreviewingBundle] = useState(false);
  const bundleInputKey = useMemo(() => subtitleBundleInputKey(subtitleForm),
    [subtitleForm.bundlePath, subtitleForm.inputPath, subtitleForm.inputText]);
  const currentBundlePreview = bundlePreview?.key === bundleInputKey ? bundlePreview.result : null;

  async function chooseSubtitleBundle(directory: boolean) {
    const selected = await pickSubtitleBundle(subtitleForm.bundlePath, directory);
    if (selected) setSubtitleForm((current) => ({ ...current, bundlePath: selected, bundleEntryId: "" }));
  }

  async function previewSubtitleBundle() {
    if (previewingBundle || !subtitleForm.bundlePath.trim()) return;
    const key = bundleInputKey;
    setPreviewingBundle(true);
    try {
      const result = await api.previewSubtitleBundle({
        bundle_path: subtitleForm.bundlePath.trim(),
        ...(subtitleForm.inputText.trim() ? { input_text: subtitleForm.inputText }
          : subtitleForm.inputPath.trim() ? { input_path: subtitleForm.inputPath.trim() } : {}),
      });
      setBundlePreview({ key, result });
      setSubtitleForm((current) => subtitleBundleInputKey(current) === key ? {
        ...current, bundleEntryId: result.entries.length === 1 ? result.entries[0].entry_id : "",
      } : current);
    } catch (error) {
      setBundlePreview(null);
      setToast(`结果包预检失败：${error instanceof Error ? error.message : String(error)}`);
    } finally {
      setPreviewingBundle(false);
    }
  }

  const automaticBundlePreviewKey = useRef("");
  useEffect(() => {
    if (subtitleForm.importMode !== "bundle" || !subtitleForm.bundlePath.trim()
      || previewingBundle || automaticBundlePreviewKey.current === bundleInputKey) return;
    const timer = window.setTimeout(() => {
      automaticBundlePreviewKey.current = bundleInputKey;
      void previewSubtitleBundle();
    }, 350);
    return () => window.clearTimeout(timer);
  }, [bundleInputKey, subtitleForm.importMode, previewingBundle]);

  useEffect(() => {
    let disposed = false;
    let unlisten: (() => void) | undefined;
    void subscribeDesktopFileDrops({
      getPage: () =>
        activeNavRef.current === "workbench"
          ? "synthesis"
          : activeNavRef.current === "subtitles"
            ? "subtitle"
            : "unsupported",
      onDrop: ({ page, decision }) => {
        if (decision.kind === "reject") {
          setToast(`拖放未接受：${decision.message}`);
          return;
        }
        if (page === "synthesis") {
          setForm((current) => applySynthesisDrop(current, decision.assignments));
          setToast("已从拖放载入原稿；账号、音色和参数保持不变");
          return;
        }
        if (page === "subtitle") {
          setSubtitleForm((current) => applySubtitleDrop(current, decision.assignments));
          setToast(decision.assignments["subtitle-bundle"]
            ? "已载入结果包，正在读取词时间和原稿" : "已载入音频或原稿");
        }
      },
    }).then((cleanup) => {
      if (disposed) cleanup();
      else unlisten = cleanup;
    });
    return () => {
      disposed = true;
      unlisten?.();
    };
  }, []);

  useEffect(() => {
    void getAppVersion(versionManifest.version)
      .then(setAppVersion)
      .catch(() => undefined);
    void refreshAll();
    if (preferences.notificationsEnabled) {
      void requestNotificationAccess();
    }
    const onRuntimeReady = () => {
      void refreshAll();
    };
    window.addEventListener("supeiyin-runtime-ready", onRuntimeReady);
    const timer = window.setInterval(
      () => {
        void refreshJobs(false);
      },
      Math.round(preferences.pollIntervalSeconds * 1000),
    );
    return () => {
      window.removeEventListener("supeiyin-runtime-ready", onRuntimeReady);
      window.clearInterval(timer);
    };
  }, [preferences.notificationsEnabled, preferences.pollIntervalSeconds]);

  useEffect(() => {
    if (activeNav === "diagnostics") {
      void refreshSupportDiagnostics(false);
    }
  }, [activeNav]);

  useEffect(() => {
    writeWorkbenchPreferences({
      outputDir: form.outputDir,
      accountId: form.accountId,
      language: form.language,
      voice: form.voice,
      mode: form.mode,
      outputFormat: form.outputFormat,
      rate: form.rate,
      pitch: form.pitch,
      volume: form.volume,
      style: form.style,
      styleDegree: form.styleDegree,
      subtitles: form.subtitles,
      cleanWhitespace: form.cleanWhitespace,
    });
  }, [
    form.accountId,
    form.cleanWhitespace,
    form.language,
    form.mode,
    form.outputDir,
    form.outputFormat,
    form.pitch,
    form.rate,
    form.style,
    form.styleDegree,
    form.subtitles,
    form.voice,
    form.volume,
  ]);

  useEffect(() => {
    const restoreTitle = () => {
      if (document.visibilityState === "visible" && document.hasFocus()) {
        document.title = originalDocumentTitleRef.current;
        void clearTaskNotification();
      }
    };
    document.addEventListener("visibilitychange", restoreTitle);
    window.addEventListener("focus", restoreTitle);
    return () => {
      document.removeEventListener("visibilitychange", restoreTitle);
      window.removeEventListener("focus", restoreTitle);
    };
  }, []);

  const voiceAccountId = form.accountId || accounts[0]?.id || "";

  useEffect(() => {
    const accountId = voiceAccountId;
    if (!accountId) {
      setVoices([]);
      setResourceLoadState("local_loaded");
      return;
    }
    let cancelled = false;
    const applyVoiceCatalog = (nextVoices: AzureVoice[]) => {
      if (cancelled) return;
      setVoices(nextVoices);
      setForm((current) => {
        if (nextVoices.some((voice) => voice.short_name === current.voice)) {
          return current;
        }
        const nextVoice = nextVoices[0];
        return {
            ...current,
            voice: nextVoice?.short_name ?? current.voice,
            style: safeStyleForVoice(current.style, nextVoice?.styles),
        };
      });
    };
    setResourceLoadState("azure_validating");
    void (async () => {
      try {
        applyVoiceCatalog(await api.voices(accountId, false));
      } catch {
        applyVoiceCatalog([]);
      }
      if (cancelled) return;
      try {
        const liveVoices = await api.voices(accountId, true);
        applyVoiceCatalog(liveVoices);
        if (!cancelled) setResourceLoadState("azure_ready");
      } catch (error: unknown) {
        if (cancelled) return;
        setResourceLoadState("azure_error");
        setToast(
          `Azure 音色后台验证失败，继续使用本地缓存：${error instanceof Error ? error.message : String(error)}`,
        );
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [voiceAccountId]);

  const selectedAccount = useMemo(
    () =>
      accounts.find((account) => account.id === form.accountId) ?? accounts[0],
    [accounts, form.accountId],
  );

  useEffect(() => {
    if (!selectedAccount) {
      setAccountDetail(null);
      setAccountLedger(null);
      setAccountLedgerPage(1);
      setLedgerEvents([]);
      return;
    }
    let cancelled = false;
    void api
      .account(selectedAccount.id)
      .then((detail) => {
        if (!cancelled) {
          setAccountDetail(detail);
        }
      })
      .catch((error: unknown) => {
        if (!cancelled) {
          setAccountDetail(null);
          setToast(
            `账号详情刷新失败：${error instanceof Error ? error.message : String(error)}`,
          );
        }
      });
    return () => {
      cancelled = true;
    };
  }, [selectedAccount?.id]);

  useEffect(() => {
    if (!selectedAccount) return;
    let cancelled = false;
    void api
      .accountUsageLedger(selectedAccount.id, accountLedgerPage)
      .then((ledger) => {
        if (!cancelled) setAccountLedger(ledger);
      })
      .catch(() => {
        if (!cancelled) setAccountLedger(null);
      });
    return () => {
      cancelled = true;
    };
  }, [
    selectedAccount?.id,
    accountLedgerPage,
    accountDetail?.usage?.total_characters,
  ]);

  useEffect(() => {
    if (!selectedAccount || !expandedLedgerJobId) {
      setLedgerEvents([]);
      return;
    }
    let cancelled = false;
    void api
      .accountUsageEvents(selectedAccount.id, expandedLedgerJobId)
      .then((events) => {
        if (!cancelled) setLedgerEvents(events);
      })
      .catch(() => {
        if (!cancelled) setLedgerEvents([]);
      });
    return () => {
      cancelled = true;
    };
  }, [selectedAccount?.id, expandedLedgerJobId]);

  const selectedVoice = useMemo(
    () => voices.find((voice) => voice.short_name === form.voice) ?? voices[0],
    [voices, form.voice],
  );

  const selectedJob = useMemo(
    () => jobs.find((job) => job.id === selectedJobId),
    [jobs, selectedJobId],
  );
  const currentEvidence = selectedJobEvidence?.jobId === selectedJobId
    && selectedJobEvidence.revision === (selectedJob?.revision ?? 0)
    ? selectedJobEvidence : null;
  const selectedJobTimingCandidates = currentEvidence?.timingCandidates ?? [];
  const selectedJobStageEvents = currentEvidence?.stageEvents ?? [];

  useEffect(() => {
    if (!selectedJobId) return;
    let cancelled = false;
    void api
      .job(selectedJobId)
      .then((detail) => {
        if (!cancelled) applyJobDetail(detail);
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [selectedJobId]);

  useEffect(() => {
    if (!selectedJobId) {
      setSelectedJobEvidence(null);
      return;
    }
    let cancelled = false;
    void Promise.allSettled([
      api.jobTimingCandidates(selectedJobId),
      api.jobStageEvents(selectedJobId),
    ])
      .then(([timingResult, stageResult]) => {
        if (cancelled) return;
        setSelectedJobEvidence({
          jobId: selectedJobId,
          revision: selectedJob?.revision ?? 0,
          timingCandidates: timingResult.status === "fulfilled" ? timingResult.value.items : [],
          stageEvents: stageResult.status === "fulfilled" ? stageResult.value.items : [],
          errors: {
            timingCandidates: timingResult.status === "rejected",
            stageEvents: stageResult.status === "rejected",
          },
        });
      })
      .catch(() => {
        if (cancelled) return;
        setSelectedJobEvidence(null);
      });
    return () => {
      cancelled = true;
    };
  }, [
    selectedJobId,
    selectedJob?.status,
    selectedJob?.revision,
    selectedJob?.subtitle_status,
    selectedJob?.subtitle_quality?.alignment_progress?.updated_at,
    selectedJob?.subtitle_quality?.timing_candidates,
  ]);

  useEffect(() => {
    const hasInput = Boolean(form.inputText.trim() || form.inputPath.trim());
    if (!hasInput) {
      setPreflight(null);
      return;
    }
    // Billing estimates are authoritative only after the backend preflight.
    // Keeping the prior result visible here would mix two implementations of
    // Azure's CJK accounting rules, so clear it while the request is pending.
    setPreflight(null);
    const timer = window.setTimeout(() => {
      const source = manuscriptSourcePayload(form.inputPath, form.inputText);
      void api
        .jobPreflight({
          language: form.language,
          ...source,
          clean_redundant_whitespace: false,
          account_id: form.accountId || undefined,
          mode: form.mode,
          output_dir: form.outputDir || undefined,
          task_name:
            form.displayName.trim() || taskNameForSelectedFile(form.inputPath),
          subtitle_requested: form.subtitles,
          voice: form.voice
            ? {
                short_name: form.voice,
                output_format: form.outputFormat,
                rate: form.rate,
                pitch_hz: form.pitch,
                volume: form.volume,
                style: safeStyleForVoice(form.style, selectedVoice?.styles),
                style_degree: form.styleDegree,
              }
            : undefined,
        })
        .then(setPreflight)
        .catch(() => undefined);
    }, 600);
    return () => window.clearTimeout(timer);
  }, [
    form.accountId,
    form.displayName,
    form.inputPath,
    form.inputText,
    form.language,
    form.mode,
    form.outputDir,
    form.outputFormat,
    form.pitch,
    form.rate,
    form.style,
    form.styleDegree,
    form.subtitles,
    form.voice,
    form.volume,
    selectedVoice?.styles,
  ]);

  const azureHealth = useMemo(
    () =>
      accountHealthPresentation({
        status: accountDetail?.health?.status ?? "unknown",
        tone: accountDetail?.health?.tone,
        usage_warning_level: accountDetail?.usage?.warning_level,
        daily_warning_level: accountDetail?.usage?.daily_warning_level,
        today_billable_characters: accountDetail?.usage?.today_billable_characters,
        daily_critical_threshold: accountDetail?.usage?.daily_critical_threshold,
        voice_count: accountDetail?.health?.voice_count ?? voices.length,
        last_error: accountDetail?.health?.last_error,
      }),
    [accountDetail, voices.length],
  );

  const runningCount = jobs.filter((job) =>
    [
      "running",
      "downloading",
      "validating",
      "merging",
      "subtitling",
      "packaging",
    ].includes(job.status) || (job.subtitle_status === "generating" &&
      !["queued", "waiting_subtitle_slot"].includes(job.subtitle_quality?.alignment_progress?.stage || "")),
  ).length;
  const queuedCount = jobs.filter((job) => job.status === "queued" ||
    (["pending", "generating"].includes(job.subtitle_status || "") &&
      ["queued", "waiting_subtitle_slot"].includes(job.subtitle_quality?.alignment_progress?.stage || ""))).length;
  const failedCount = jobs.filter((job) => job.status === "failed").length;

  function rememberJobStatuses(nextJobs: TtsJob[]) {
    knownJobStatusesRef.current = new Map(
      nextJobs.map((job) => [job.id, job.status]),
    );
  }

  function notifyTerminalTransitions(nextJobs: TtsJob[]) {
    const previous = knownJobStatusesRef.current;
    for (const job of nextJobs) {
      const previousStatus = previous.get(job.id);
      if (
        previousStatus &&
        previousStatus !== job.status &&
        !isTerminalStatus(previousStatus) &&
        isTerminalStatus(job.status)
      ) {
        void showTaskCompletionNotice(job);
      }
    }
    rememberJobStatuses(nextJobs);
  }

  function applyJobs(nextJobs: TtsJob[], notify = false, append = false): TtsJob[] {
    const sorted = sortJobs(nextJobs);
    const incomingIds = new Set(nextJobs.map((job) => job.id));
    setJobs((current) => {
      // Resolve against the state at delivery, not the render that started
      // this request. A detail or action response may have arrived meanwhile.
      const merged = sortJobs(mergeJobs(current, nextJobs).filter((job) =>
        append || incomingIds.has(job.id) || job.id === selectedJobId,
      ));
      if (notify) notifyTerminalTransitions(merged);
      else rememberJobStatuses(merged);
      return merged;
    });
    return sorted;
  }

  function mergeJobPreservingDetail(
    currentJob: TtsJob | undefined,
    incomingJob: TtsJob,
  ): TtsJob {
    if (!currentJob) return incomingJob;
    const currentRevision = currentJob.revision ?? 0;
    const incomingRevision = incomingJob.revision ?? 0;
    if (incomingRevision < currentRevision) return currentJob;
    if (incomingRevision > currentRevision) return incomingJob;
    // Legacy jobs may not carry a revision. Keep their timestamp ordering.
    if (incomingJob.updated_at < currentJob.updated_at) return currentJob;
    const fullDetail = Array.isArray(incomingJob.chunk_summaries);
    if (fullDetail) return { ...currentJob, ...incomingJob };
    return {
      ...currentJob,
      ...incomingJob,
      chunk_summaries: currentJob.chunk_summaries,
      subtitle_quality: incomingJob.subtitle_quality === undefined ? currentJob.subtitle_quality
        : incomingJob.subtitle_quality === null ? null
        // Same-revision summaries truncate candidate/warning arrays. Retain
        // full detail when available; a null response remains an explicit clear.
        : Array.isArray(currentJob.chunk_summaries)
          ? { ...incomingJob.subtitle_quality, ...currentJob.subtitle_quality }
          : { ...currentJob.subtitle_quality, ...incomingJob.subtitle_quality },
      audio_artifact: incomingJob.audio_artifact === undefined ? currentJob.audio_artifact
        : incomingJob.audio_artifact ? { ...currentJob.audio_artifact, ...incomingJob.audio_artifact }
        : undefined,
      subtitle_artifact: incomingJob.subtitle_artifact === undefined ? currentJob.subtitle_artifact
        : incomingJob.subtitle_artifact ? { ...currentJob.subtitle_artifact, ...incomingJob.subtitle_artifact }
        : undefined,
    };
  }

  function mergeJobs(current: TtsJob[], incoming: TtsJob[]): TtsJob[] {
    const merged = new Map(current.map((job) => [job.id, job]));
    for (const job of incoming) {
      merged.set(job.id, mergeJobPreservingDetail(merged.get(job.id), job));
    }
    return [...merged.values()];
  }

  async function fetchJobsPage(
    page = 1,
    options: { append?: boolean; notify?: boolean } = {},
  ) {
    const pageResult = await api.jobsPage({
      page,
      pageSize: activeNav === "tasks" ? 80 : 60,
    });
    setJobsTotal(pageResult.total);
    setJobsPage(pageResult.page);
    return applyJobs(pageResult.items, Boolean(options.notify), Boolean(options.append));
  }

  function applyJobDetail(detail: TtsJob) {
    setJobs((current) => {
      const exists = current.some((job) => job.id === detail.id);
      const next = exists
        ? current.map((job) =>
            job.id === detail.id ? mergeJobPreservingDetail(job, detail) : job,
          )
        : [detail, ...current];
      if (!exists) {
        setJobsTotal((total) => Math.max(total + 1, next.length));
      }
      return sortJobs(next);
    });
  }

  async function refreshAccountUsage(
    accountId: string,
    ledgerPage = accountLedgerPage,
  ) {
    try {
      const [detail, ledger] = await Promise.all([
        api.account(accountId),
        api.accountUsageLedger(accountId, ledgerPage),
      ]);
      setAccountDetail(detail);
      setAccountLedger(ledger);
      setAccountLedgerPage(ledger.page);
    } catch {
      // Do not interrupt task polling when only the ledger refresh fails.
    }
  }

  async function createUsageAdjustment(
    accountId: string,
    characters: number,
    note: string,
  ) {
    if (!Number.isFinite(characters) || characters === 0) {
      setToast("人工校准字符必须是非零整数");
      return;
    }
    try {
      await api.createUsageAdjustment(accountId, {
        characters: Math.trunc(characters),
        note: note.trim(),
      });
      setAccountLedgerPage(1);
      await refreshAccountUsage(accountId, 1);
      setToast(
        `已记录人工校准：${characters > 0 ? "+" : ""}${Math.trunc(characters)}`,
      );
    } catch (error) {
      setToast(
        `人工校准失败：${error instanceof Error ? error.message : String(error)}`,
      );
    }
  }

  async function resetQuotaPeriod(
    accountId: string,
    openingBalance: number,
    timezone: string,
  ) {
    if (!Number.isFinite(openingBalance) || openingBalance < 0) {
      setToast("新账期起始用量不能小于 0");
      return;
    }
    try {
      await api.resetQuotaPeriod(accountId, {
        opening_balance: Math.trunc(openingBalance),
        timezone,
      });
      setAccountLedgerPage(1);
      await refreshAccountUsage(accountId, 1);
      setExpandedLedgerJobId("");
      setToast("新账期已开启，历史账本仍保留");
    } catch (error) {
      setToast(
        `开启新账期失败：${error instanceof Error ? error.message : String(error)}`,
      );
    }
  }

  async function showTaskCompletionNotice(job: TtsJob) {
    const isForeground =
      document.visibilityState === "visible" && document.hasFocus();
    if (isForeground) return;
    const title =
      job.status === "completed" && job.subtitle_status === "needs_repair"
        ? "配音完成，字幕待修复"
        : job.status === "completed"
          ? "配音任务已完成"
          : "配音任务需要处理";
    const body = `${job.display_name} · ${jobStatusLabel(job)}`;
    if (preferences.notificationsEnabled) {
      try {
        await sendTaskNotification(title, body, job.status !== "completed");
      } catch {
        // Keep the window-title fallback if Windows notification delivery fails.
      }
    }
    document.title = `● ${title} - ${originalDocumentTitleRef.current}`;
  }

  function updatePreferences(nextPreferences: UserPreferences) {
    const saved = writeUserPreferences(nextPreferences);
    setPreferences(saved);
    setTaskDetailOpen(saved.taskDetailOpenByDefault);
    setToast("设置已保存");
  }

  function toggleSidebar() {
    setSidebarCollapsed((current) => {
      const next = !current;
      window.localStorage.setItem(SIDEBAR_COLLAPSED_KEY, next ? "1" : "0");
      return next;
    });
  }

  function toggleFavoriteVoice(shortName: string) {
    setFavoriteVoices((current) => {
      const next = new Set(current);
      if (next.has(shortName)) {
        next.delete(shortName);
      } else {
        next.add(shortName);
      }
      window.localStorage.setItem(
        FAVORITE_VOICES_KEY,
        JSON.stringify([...next]),
      );
      return next;
    });
  }

  async function refreshAll() {
    setLoading(true);
    const accountsRequest = api.accounts();
    const jobsRequest = api.jobsPage({ page: 1, pageSize: 80 });
    try {
      const nextAccounts = await accountsRequest;
      setAccounts(nextAccounts);
      setResourceLoadState("local_loaded");
      setForm((current) => ({
        ...current,
        accountId: current.accountId || nextAccounts[0]?.id || "",
      }));
      const jobsPageResult = await jobsRequest;
      setJobsTotal(jobsPageResult.total);
      setJobsPage(jobsPageResult.page);
      const sortedJobs = applyJobs(jobsPageResult.items, false);
      const detailJobId = selectedJobId || sortedJobs[0]?.id || "";
      setSelectedJobId((current) => current || sortedJobs[0]?.id || "");
      if (detailJobId) {
        void api
          .job(detailJobId)
          .then(applyJobDetail)
          .catch(() => undefined);
      }
      setToast("资源状态已刷新");
    } catch (error) {
      setToast(
        `刷新失败：${error instanceof Error ? error.message : String(error)}`,
      );
    } finally {
      setLoading(false);
    }
  }

  async function refreshSupportDiagnostics(showToast = true) {
    if (showToast) {
      setLoading(true);
    }
    try {
      const nextDiagnostic = await api.supportDiagnostics();
      setSupportDiagnostic(nextDiagnostic);
      if (showToast) {
        setToast("诊断状态已刷新");
      }
    } catch (error) {
      setSupportDiagnostic(null);
      if (showToast) {
        const transport = await diagnoseLocalService().catch(() => null);
        const stageLabels: Record<string, string> = {
          lock: "后台身份文件",
          process: "后台进程",
          bind: "端口监听",
          tcp_connect: "本机 TCP 连接",
          application_response: "认证后的应用响应",
          ready: "已就绪",
        };
        setToast(
          transport
            ? `诊断刷新失败：故障阶段=${stageLabels[transport.failureStage] ?? transport.failureStage}；` +
                `${transport.detail}；备用管道=${transport.namedPipeResponsive ? "可响应" : "不可响应"}`
            : `诊断刷新失败：${error instanceof Error ? error.message : String(error)}`,
        );
      }
    } finally {
      if (showToast) {
        setLoading(false);
      }
    }
  }

  async function createSupportBundle() {
    setLoading(true);
    try {
      const bundle = await api.supportBundle();
      setToast(`诊断包已生成：${bundle.bundle_path}`);
      await revealPath(bundle.bundle_path);
    } catch (error) {
      setToast(
        `生成诊断包失败：${error instanceof Error ? error.message : String(error)}`,
      );
    } finally {
      setLoading(false);
    }
  }

  async function refreshJobs(showToast = true) {
    if (jobsRefreshInFlightRef.current) {
      return;
    }
    jobsRefreshInFlightRef.current = true;
    try {
      const sortedJobs = await fetchJobsPage(1, { notify: true });
      const detailJobId = selectedJobId || sortedJobs[0]?.id;
      if (detailJobId) {
        void api
          .job(detailJobId)
          .then(applyJobDetail)
          .catch(() => undefined);
      }
      const now = Date.now();
      if (
        selectedAccount &&
        now - lastAccountUsageRefreshRef.current > 15_000
      ) {
        lastAccountUsageRefreshRef.current = now;
        void refreshAccountUsage(selectedAccount.id);
      }
      if (showToast) setToast("任务列表已刷新");
    } catch (error) {
      if (showToast)
        setToast(
          `任务刷新失败：${error instanceof Error ? error.message : String(error)}`,
        );
    } finally {
      jobsRefreshInFlightRef.current = false;
    }
  }

  async function loadMoreJobs() {
    if (jobsRefreshInFlightRef.current || jobs.length >= jobsTotal) {
      return;
    }
    jobsRefreshInFlightRef.current = true;
    try {
      await fetchJobsPage(jobsPage + 1, { append: true, notify: false });
    } catch (error) {
      setToast(
        `加载更多任务失败：${error instanceof Error ? error.message : String(error)}`,
      );
    } finally {
      jobsRefreshInFlightRef.current = false;
    }
  }

  async function chooseInputFile() {
    const selected = await pickInputFile(form.inputPath);
    if (!selected) return;
    setForm((current) => ({
      ...current,
      inputPath: selected,
      inputText: "",
      displayName: taskNameForSelectedFile(selected),
    }));
  }

  async function chooseOutputDirectory() {
    const selected = await pickOutputDirectory(form.outputDir);
    if (!selected) return;
    setForm((current) => ({ ...current, outputDir: selected }));
  }

  async function chooseSubtitleAudioFile() {
    const selected = await pickAudioFile(subtitleForm.audioPath);
    if (!selected) return;
    setSubtitleForm((current) => ({
      ...current,
      audioPath: selected,
      displayName: taskNameForSelectedFile(selected),
    }));
  }

  async function chooseSubtitleInputFile() {
    const selected = await pickInputFile(subtitleForm.inputPath);
    if (!selected) return;
    setSubtitleForm((current) => ({
      ...current,
      inputPath: selected,
      inputText: "",
      displayName: current.displayName || taskNameForSelectedFile(selected),
    }));
  }

  async function chooseSubtitleOutputDirectory() {
    const selected = await pickOutputDirectory(subtitleForm.outputDir);
    if (!selected) return;
    setSubtitleForm((current) => ({ ...current, outputDir: selected }));
  }

  async function submitJob() {
    if (submittingJob) {
      return;
    }
    if (!selectedAccount) {
      setToast("请先在账号页添加 Azure 账号");
      setActiveNav("accounts");
      return;
    }
    if (!form.inputPath.trim() && !form.inputText.trim()) {
      setToast("请选择稿件文件或粘贴文稿正文");
      return;
    }
    if (!form.outputDir.trim()) {
      setToast("请选择输出文件夹");
      return;
    }
    const blockingPreflight = Object.values(preflight?.checks ?? {}).find(
      (check) => check.status === "danger",
    );
    if (blockingPreflight) {
      setToast(`提交预检未通过：${blockingPreflight.detail}`);
      return;
    }
    const capabilities = voiceCapabilities(form.voice);
    if (form.mode === "batch" && !capabilities.supportsBatch) {
      setToast(
        `${capabilities.voiceFamily} 音色仅支持实时 REST；请切换 REST 或更换普通 Neural 音色。`,
      );
      return;
    }
    const style = safeStyleForVoice(form.style, selectedVoice?.styles);
    const manuscriptSource = manuscriptSourcePayload(
      form.inputPath,
      form.inputText,
    );
    const payloadWithoutRequestId: CreateJobPayload = {
      display_name:
        form.displayName.trim() ||
        taskNameForSelectedFile(form.inputPath) ||
        (form.inputText.trim() ? "粘贴文稿" : "速配音任务"),
      mode: form.mode,
      language: form.language,
      account_id: selectedAccount.id,
      region: selectedAccount.region,
      ...manuscriptSource,
      output_dir: form.outputDir.trim(),
      subtitle_requested: form.subtitles,
      voice: {
        short_name: form.voice,
        output_format: form.outputFormat,
        rate: form.rate,
        pitch_hz: form.pitch,
        volume: form.volume,
        style,
        style_degree: form.styleDegree,
      },
    };
    const payload: CreateJobPayload = {
      ...payloadWithoutRequestId,
      client_request_id: clientRequestIdFor(
        pendingJobSubmissionRef,
        payloadWithoutRequestId,
      ),
    };
    setSubmittingJob(true);
    setToast("正在提交任务…");
    try {
      const created = await api.createJob(payload);
      setJobs((current) => {
        const next = sortJobs([
          created,
          ...current.filter((job) => job.id !== created.id),
        ]);
        rememberJobStatuses(next);
        return next;
      });
      setSelectedJobId(created.id);
      pendingJobSubmissionRef.current = null;
      void refreshAccountUsage(selectedAccount.id);
      setToast(`任务已提交：${created.display_name}`);
    } catch (error) {
      if (
        payload.client_request_id &&
        isAmbiguousSubmissionError(error)
      ) {
        setToast("提交响应超时，正在自动核对任务是否已接收…");
        const reconciled = await reconcileSubmittedJob(() =>
          api.jobRequestLookup("synthesis", payload.client_request_id!),
        );
        if (reconciled) {
          setJobs((current) => {
            const next = sortJobs([
              reconciled,
              ...current.filter((job) => job.id !== reconciled.id),
            ]);
            rememberJobStatuses(next);
            return next;
          });
          setSelectedJobId(reconciled.id);
          pendingJobSubmissionRef.current = null;
          void refreshAccountUsage(selectedAccount.id);
          setToast(`任务已确认接收：${reconciled.display_name}`);
          return;
        }
      }
      setToast(
        `提交失败：${error instanceof Error ? error.message : String(error)}`,
      );
    } finally {
      setSubmittingJob(false);
    }
  }

  async function submitSubtitleJob() {
    if (submittingSubtitleJob) {
      return;
    }
    const bundleMode = subtitleForm.importMode === "bundle";
    const selectedEntry = currentBundlePreview?.entries.find((entry) => entry.entry_id === subtitleForm.bundleEntryId);
    if (bundleMode && !selectedEntry?.can_relayout) {
      setToast("请先预检结果包并选择可用的配音结果");
      return;
    }
    if (!bundleMode && !subtitleForm.audioPath.trim()) {
      setToast("请选择要匹配字幕的音频文件");
      return;
    }
    if (!bundleMode && !subtitleForm.inputPath.trim() && !subtitleForm.inputText.trim()) {
      setToast("请选择原稿文件或粘贴原稿正文");
      return;
    }
    if (!subtitleForm.outputDir.trim()) {
      setToast("请选择输出文件夹");
      return;
    }
    const payloadWithoutRequestId: CreateSubtitleJobPayload = {
      display_name:
        subtitleForm.displayName.trim() ||
        taskNameForSelectedFile(bundleMode ? selectedEntry!.audio_name : subtitleForm.audioPath) ||
        "仅字幕任务",
      language: subtitleForm.language,
      ...(bundleMode ? {
        timing_bundle_path: subtitleForm.bundlePath.trim(),
        bundle_entry_id: selectedEntry!.entry_id,
        bundle_fingerprint: selectedEntry!.fingerprint,
      } : { audio_path: subtitleForm.audioPath.trim() }),
      output_dir: subtitleForm.outputDir.trim(),
      ...(subtitleForm.inputText.trim()
        ? { input_text: subtitleForm.inputText }
        : subtitleForm.inputPath.trim() ? { input_path: subtitleForm.inputPath.trim() } : {}),
    };
    const payload: CreateSubtitleJobPayload = {
      ...payloadWithoutRequestId,
      client_request_id: clientRequestIdFor(
        pendingSubtitleSubmissionRef,
        payloadWithoutRequestId,
      ),
    };
    setSubmittingSubtitleJob(true);
    setToast("正在提交仅字幕任务…");
    try {
      const created = await api.createSubtitleJob(payload);
      setJobs((current) => {
        const next = sortJobs([
          created,
          ...current.filter((job) => job.id !== created.id),
        ]);
        rememberJobStatuses(next);
        return next;
      });
      setSelectedJobId(created.id);
      pendingSubtitleSubmissionRef.current = null;
      setToast(`仅字幕任务已提交：${created.display_name}`);
    } catch (error) {
      if (
        payload.client_request_id &&
        isAmbiguousSubmissionError(error)
      ) {
        setToast("仅字幕提交响应超时，正在自动核对任务是否已接收…");
        const reconciled = await reconcileSubmittedJob(() =>
          api.jobRequestLookup("subtitle", payload.client_request_id!),
        );
        if (reconciled) {
          setJobs((current) => {
            const next = sortJobs([
              reconciled,
              ...current.filter((job) => job.id !== reconciled.id),
            ]);
            rememberJobStatuses(next);
            return next;
          });
          setSelectedJobId(reconciled.id);
          pendingSubtitleSubmissionRef.current = null;
          setToast(`仅字幕任务已确认接收：${reconciled.display_name}`);
          return;
        }
      }
      setToast(
        `仅字幕提交失败：${error instanceof Error ? error.message : String(error)}`,
      );
    } finally {
      setSubmittingSubtitleJob(false);
    }
  }

  async function createAccount() {
    if (!accountForm.displayName.trim() || !accountForm.apiKey.trim()) {
      setToast("账号名称和 Azure Key 不能为空");
      return;
    }
    try {
      const payloadWithoutRequestId: CreateAccountPayload = {
        display_name: accountForm.displayName.trim(),
        region: accountForm.region.trim(),
        api_key: accountForm.apiKey.trim(),
        initial_billable_characters: accountForm.initialBillableCharacters,
        quota_characters: accountForm.quotaCharacters,
        reset_cycle: accountForm.resetCycle,
        note: accountForm.note.trim(),
      };
      const account = await api.createAccount({
        ...payloadWithoutRequestId,
        client_request_id: clientRequestIdFor(
          pendingAccountSubmissionRef,
          payloadWithoutRequestId,
        ),
      });
      pendingAccountSubmissionRef.current = null;
      setAccounts((current) => [...current, account]);
      setForm((current) => ({ ...current, accountId: account.id }));
      setAccountForm((current) => ({ ...current, apiKey: "" }));
      setToast(`账号已添加：${account.display_name}`);
    } catch (error) {
      setToast(
        `账号添加失败：${error instanceof Error ? error.message : String(error)}`,
      );
    }
  }

  function startEditAccount(account: AzureAccount) {
    setEditingAccountId(account.id);
    setAccountEditForm({
      displayName: account.display_name,
      region: account.region,
      apiKey: "",
      enabled: account.enabled,
      initialBillableCharacters: account.initial_billable_characters ?? 0,
      quotaCharacters: account.quota_characters ?? 2_000_000,
      resetCycle: account.reset_cycle ?? "none",
      note: account.note ?? "",
    });
  }

  async function saveAccountEdit() {
    if (!editingAccountId) return;
    try {
      const updated = await api.updateAccount(editingAccountId, {
        display_name: accountEditForm.displayName.trim(),
        region: accountEditForm.region.trim(),
        api_key: accountEditForm.apiKey.trim() || undefined,
        enabled: accountEditForm.enabled,
        initial_billable_characters: accountEditForm.initialBillableCharacters,
        quota_characters: accountEditForm.quotaCharacters,
        reset_cycle: accountEditForm.resetCycle,
        note: accountEditForm.note.trim(),
      });
      setAccounts((current) =>
        current.map((account) =>
          account.id === updated.id ? updated : account,
        ),
      );
      setEditingAccountId("");
      setAccountEditForm({
        displayName: "",
        region: "",
        apiKey: "",
        enabled: true,
        initialBillableCharacters: 0,
        quotaCharacters: 2_000_000,
        resetCycle: "none",
        note: "",
      });
      await refreshAccountUsage(updated.id);
      setToast(`账号已更新：${updated.display_name}`);
    } catch (error) {
      setToast(
        `账号更新失败：${error instanceof Error ? error.message : String(error)}`,
      );
    }
  }

  async function exportAccountUsageCsv(accountId: string) {
    try {
      const csv = await api.accountUsageCsv(accountId);
      const blob = new Blob([csv], { type: "text/csv;charset=utf-8" });
      const url = window.URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = `supeiyin-usage-${accountId}.csv`;
      link.click();
      window.URL.revokeObjectURL(url);
      setToast("用量账本 CSV 已导出");
    } catch (error) {
      setToast(
        `导出失败：${error instanceof Error ? error.message : String(error)}`,
      );
    }
  }

  async function testAccount(accountId: string) {
    try {
      const result = await api.testAccount(accountId);
      setAccountDetail((current) =>
        current?.id === accountId ? { ...current, health: result } : current,
      );
      setToast(`${result.label}：${result.detail}`);
    } catch (error) {
      setToast(
        `账号测试失败：${error instanceof Error ? error.message : String(error)}`,
      );
    }
  }

  async function copyJobDiagnostics(job: TtsJob) {
    const accountName =
      accounts.find((account) => account.id === job.account_id)?.display_name ??
      job.account_id;
    const text = copyableJobDetails(job, { appVersion, accountName });
    try {
      await navigator.clipboard.writeText(text);
      setToast("任务详情已复制，可直接发给排查人员");
    } catch {
      window.prompt("复制任务详情", text);
    }
  }

  async function deleteAccount(account: AzureAccount) {
    const confirmed = window.confirm(
      `删除 Azure 账号“${account.display_name}”？\n\n这会删除本地保存的 Speech Key。历史任务记录会保留，但正在运行或后续重跑的任务不能再使用这个账号。`,
    );
    if (!confirmed) return;
    try {
      await api.deleteAccount(account.id);
      const nextAccounts = await api.accounts();
      setAccounts(nextAccounts);
      setForm((current) => ({
        ...current,
        accountId:
          current.accountId === account.id
            ? (nextAccounts[0]?.id ?? "")
            : current.accountId,
      }));
      if (form.accountId === account.id) {
        setVoices([]);
      }
      setToast(`账号已删除：${account.display_name}`);
    } catch (error) {
      setToast(
        `账号删除失败：${error instanceof Error ? error.message : String(error)}`,
      );
    }
  }

  async function clearBatchCapabilityCache() {
    try {
      await api.clearBatchCapabilityCache();
      setToast("Batch 能力缓存已清除；下次提交会重新探测当前 region/音色。");
    } catch (error) {
      setToast(
        `清除缓存失败：${error instanceof Error ? error.message : String(error)}`,
      );
    }
  }

  async function cleanupDisposableCache() {
    if (cacheCleanupRunning) return;
    setCacheCleanupRunning(true);
    try {
      setToast("正在扫描可安全清理的缓存…");
      const preview = await api.cacheCleanupPreview();
      if (preview.files_deleted === 0) {
        setToast("没有可安全清理的过期缓存；任务、原稿和产物均未改动。");
        return;
      }
      const categories = Object.entries(preview.categories)
        .map(([name, count]) => `${name} ${count} 个`)
        .join("、");
      const confirmed = window.confirm(
        `预计可清理 ${preview.files_deleted} 个文件，释放 ${(
          preview.bytes_reclaimed /
          1024 /
          1024
        ).toFixed(1)} MB。\n\n分类：${categories || "可再生缓存"}\n\n` +
          "不会删除 jobs.db、原稿、活动下载、当前/previous runtime、已完成音频或字幕。是否继续？",
      );
      if (!confirmed) {
        setToast("已取消缓存清理，未删除任何文件。");
        return;
      }
      setToast("正在安全清理缓存，请不要重复点击…");
      let result = await api.cleanupCache();
      while (result.status === "queued" || result.status === "running") {
        if (!result.task_id) {
          throw new Error("缓存清理已启动但没有返回任务 ID");
        }
        await new Promise((resolve) => window.setTimeout(resolve, 1_000));
        result = await api.cacheCleanupStatus(result.task_id);
      }
      if (result.status === "failed" || result.status === "cancelled") {
        throw new Error(result.error || "本地服务未完成缓存清理");
      }
      setToast(
        `安全清理完成：删除 ${result.files_deleted} 个临时文件，释放 ${(
          result.bytes_reclaimed /
          1024 /
          1024
        ).toFixed(1)} MB`,
      );
      const nextDiagnostic = await api.supportDiagnostics();
      setSupportDiagnostic(nextDiagnostic);
    } catch (error) {
      setToast(
        `缓存清理失败：${error instanceof Error ? error.message : String(error)}`,
      );
    } finally {
      setCacheCleanupRunning(false);
    }
  }

  async function restartDesktopService() {
    const activeJobs = jobs.filter((job) => !isTerminalStatus(job.status));
    if (
      activeJobs.length > 0 &&
      !window.confirm(
        `当前有 ${activeJobs.length} 个未结束任务。重启本地服务会中断当前执行，是否继续？`,
      )
    ) {
      return;
    }
    setToast("正在重启本地服务，请稍候…");
    try {
      await restartLocalService();
      await refreshAll();
      setToast("本地服务已重启并通过健康检查");
    } catch (error) {
      setToast(
        `本地服务重启失败：${error instanceof Error ? error.message : String(error)}`,
      );
    }
  }

  async function repairAlignmentRuntime(preferCuda: boolean | null) {
    let result = await api.repairAlignmentRuntime(preferCuda);
    while (result.status === "queued" || result.status === "running") {
      setToast(result.stage ?? "正在修复字幕运行环境，请保持软件打开…");
      await new Promise((resolve) => window.setTimeout(resolve, 1_000));
      result = await api.alignmentRuntimeRepairStatus(result.task_id);
    }
    if (result.status !== "completed") {
      throw new Error(result.error || "字幕运行环境修复未完成");
    }
    setToast(
      `字幕运行环境已修复：${result.runtime?.alignment_device ?? "可用"}`,
    );
    await refreshSupportDiagnostics();
    return result;
  }

  async function rollbackAlignmentRuntime() {
    const result = await api.rollbackAlignmentRuntime();
    setToast(`已回滚上一版字幕环境：${result.alignment_device ?? result.message}`);
    await refreshSupportDiagnostics();
  }

  async function refreshCurrentAccountVoices() {
    if (!selectedAccount) {
      setToast("请先选择 Azure 账号");
      return;
    }
    setResourceLoadState("azure_validating");
    try {
      const nextVoices = await api.voices(selectedAccount.id, true);
      setVoices(nextVoices);
      setResourceLoadState("azure_ready");
      setToast(`音色目录已刷新：当前账号返回 ${nextVoices.length} 个音色`);
    } catch (error) {
      setResourceLoadState("azure_error");
      setToast(
        `音色目录刷新失败：${error instanceof Error ? error.message : String(error)}`,
      );
    }
  }

  async function updateJob(jobId: string, action: JobAction) {
    try {
      if (action === "save-as") {
        const currentJob = jobs.find((job) => job.id === jobId);
        if (!currentJob) return;
        const destination = await pickArtifactSavePath(
          currentJob.merged_path ?? currentJob.srt_path ?? currentJob.output_dir,
        );
        if (!destination) return;
        const nextJob = await api.saveLockedArtifactAs(jobId, destination);
        setJobs((current) => sortJobs([
          nextJob,
          ...current.filter((job) => job.id !== nextJob.id),
        ]));
        setToast(`已另存为：${destination}`);
        return;
      }
      if (action.startsWith("subtitles")) {
        const currentJob = jobs.find((job) => job.id === jobId);
        const inProgressMessage = currentJob
          ? subtitleRebuildInProgressMessage(currentJob)
          : "";
        if (inProgressMessage) {
          setToast(inProgressMessage);
          return;
        }
      }
      let subtitleOptions: SubtitleRebuildOptions | null =
        action === "subtitles-local"
          ? { force_local: true }
          : action === "subtitles-clear"
            ? { force_local: true, clear_cache: true }
            : action === "subtitles-low-confidence"
              ? { force_local: true, low_confidence_only: true }
              : action === "subtitles-relayout"
                ? { relayout_only: true }
              : action === "subtitles"
                ? {}
                : null;
      if (subtitleOptions !== null) {
        let plan = await api.subtitleRecoveryPlan(jobId, subtitleOptions);
        let nextStep = subtitleRecoveryNextStep(plan);
        if (nextStep.kind === "repair_runtime") {
          if (
            !window.confirm(
              "字幕运行环境当前不可用。是否先自动修复运行环境，再按新的本地对齐路径继续？\n\n首次修复可能需要下载较大依赖，请保持软件打开。",
            )
          ) {
            return;
          }
          await repairAlignmentRuntime(null);
          subtitleOptions = {
            ...subtitleOptions,
            force_local: true,
            clear_cache: true,
          };
          plan = await api.subtitleRecoveryPlan(jobId, subtitleOptions);
          nextStep = subtitleRecoveryNextStep(plan);
        }
        if (nextStep.kind !== "execute") {
          setToast(
            nextStep.kind === "repair_runtime"
              ? "字幕运行环境修复后仍未通过检查，请打开“诊断”查看修复详情。"
              : nextStep.message,
          );
          return;
        }
        setToast("正在启动强化修复，程序会自动处理异常片段；可能比首次生成耗时更长");
      }
      const nextJob =
        action === "pause"
          ? await api.pauseJob(jobId)
          : action === "resume"
            ? await api.resumeJob(jobId)
            : action === "cancel"
              ? await api.cancelJob(jobId)
              : action === "recover"
                ? await api.recoverMissingJob(jobId)
                : subtitleOptions !== null
                  ? await api.rebuildSubtitles(jobId, subtitleOptions)
                  : await api.retryJob(jobId);
      setJobs((current) => {
        const next = sortJobs([
          nextJob,
          ...current.filter((job) => job.id !== nextJob.id),
        ]);
        rememberJobStatuses(next);
        return next;
      });
      setToast(`${jobStatusLabel(nextJob)}：${nextJob.display_name}`);
    } catch (error) {
      setToast(
        `任务操作失败：${error instanceof Error ? error.message : String(error)}`,
      );
    }
  }

  async function deleteJob(jobId: string) {
    const job = jobs.find((current) => current.id === jobId);
    if (!job || !canDelete(job)) return;
    if (
      !window.confirm(
        `删除任务记录：${job.display_name}？\n最终输出文件不会被删除。`,
      )
    )
      return;
    try {
      await api.deleteJob(jobId);
      setJobs((current) => {
        const next = sortJobs(current.filter((item) => item.id !== jobId));
        rememberJobStatuses(next);
        setSelectedJobId((selected) =>
          selected === jobId ? (next[0]?.id ?? "") : selected,
        );
        return next;
      });
      setToast(`已删除任务记录：${job.display_name}`);
    } catch (error) {
      setToast(
        `删除任务失败：${error instanceof Error ? error.message : String(error)}`,
      );
    }
  }

  async function openOutputPath(
    path: string | null | undefined,
    label: string,
  ) {
    if (!path) {
      setToast(`当前任务还没有${label}文件路径`);
      return;
    }
    try {
      await openPath(path);
      setToast(`已打开${label}`);
    } catch (error) {
      setToast(
        `打开${label}失败：${error instanceof Error ? error.message : String(error)}`,
      );
    }
  }

  async function revealOutputPath(path: string | null | undefined) {
    if (!path) {
      setToast("当前任务还没有可打开的输出路径");
      return;
    }
    try {
      await revealPath(path);
      setToast("已打开所在目录");
    } catch (error) {
      setToast(
        `打开所在目录失败：${error instanceof Error ? error.message : String(error)}`,
      );
    }
  }

  async function previewVoice(voice?: AzureVoice) {
    if (!selectedAccount) {
      setToast("请先添加并选择 Azure 账号");
      setActiveNav("accounts");
      return;
    }
    const targetVoice = voice ??
      selectedVoice ?? {
        short_name: form.voice,
        locale: form.language,
        gender: "",
        local_name: form.voice,
        voice_type: "",
        sample_rate_hertz: 0,
        styles: [],
      };
    const language = targetVoice.locale || form.language;
    const style = safeStyleForVoice(form.style, targetVoice.styles);
    const previewText = (
      form.previewText.trim() || previewTextFor(language)
    ).slice(0, PREVIEW_TEXT_LIMIT);
    try {
      setToast(`正在生成试听：${targetVoice.short_name}`);
      const result = await api.previewVoice(selectedAccount.id, {
        language,
        text: previewText,
        voice: {
          short_name: targetVoice.short_name,
          output_format: form.outputFormat,
          rate: form.rate,
          pitch_hz: form.pitch,
          volume: form.volume,
          style,
          style_degree: form.styleDegree,
        },
      });
      await openOutputPath(result.audio_path, "试听音频");
      void refreshAccountUsage(selectedAccount.id);
    } catch (error) {
      setToast(
        `试听失败：${error instanceof Error ? error.message : String(error)}`,
      );
    }
  }

  async function showNotificationSummary() {
    setActiveNav("tasks");
    const granted = await requestNotificationAccess();
    setToast(
      granted
        ? `系统通知已开启：运行中 ${runningCount}，排队 ${queuedCount}，失败 ${failedCount}`
        : `系统通知未授权：运行中 ${runningCount}，排队 ${queuedCount}，失败 ${failedCount}`,
    );
  }

  function showHelpSummary() {
    setActiveNav("diagnostics");
    setToast(
      "帮助：先配置 Azure 账号，工作台可试听音色；失败任务可补段，已有音频可仅匹配字幕。",
    );
  }

  return (
    <AppShell
      activeNav={activeNav}
      accountHealth={azureHealth}
      appVersion={appVersion}
      jobCount={jobs.length}
      loading={loading}
      onHelp={showHelpSummary}
      onNavChange={setActiveNav}
      onNotifications={showNotificationSummary}
      onToggleSidebar={toggleSidebar}
      queuedCount={queuedCount}
      runningCount={runningCount}
      selectedAccount={selectedAccount}
      sidebarCollapsed={sidebarCollapsed}
      toast={toast}
    >
      {activeNav === "workbench" && (
        <WorkbenchPage
          accounts={accounts}
          accountHealth={azureHealth}
          accountUsage={accountDetail?.usage ?? null}
          form={form}
          jobs={jobs}
          jobsTotal={jobsTotal}
          languageOptions={languageOptions}
          parameterDrawerOpen={parameterDrawerOpen}
          preflight={preflight}
          queuedCount={queuedCount}
          runningCount={runningCount}
          selectedAccount={selectedAccount}
          selectedJobId={selectedJobId}
          selectedVoice={selectedVoice}
          voices={voices}
          resourceStatus={resourceLoadStatusLabel(resourceLoadState)}
          submitting={submittingJob}
          onChooseInput={chooseInputFile}
          onChooseOutput={chooseOutputDirectory}
          onCloseParameters={() => setParameterDrawerOpen(false)}
          onDeleteJob={deleteJob}
          onFormChange={setForm}
          onOpenParameters={() => setParameterDrawerOpen(true)}
          onOpenVoices={() => setActiveNav("voices")}
          onPreviewVoice={previewVoice}
          onRefreshAll={refreshAll}
          onRefreshJobs={() => refreshJobs()}
          onReveal={revealOutputPath}
          onSelectJob={setSelectedJobId}
          onSubmit={submitJob}
          onUpdateJob={updateJob}
        />
      )}

      {activeNav === "tasks" && (
        <TasksPage
          detailOpen={taskDetailOpen}
          jobs={jobs}
          jobsTotal={jobsTotal}
          queuedCount={queuedCount}
          runningCount={runningCount}
          selectedJob={selectedJob}
          selectedJobId={selectedJobId}
          selectedJobStageEvents={selectedJobStageEvents}
          selectedJobTimingCandidates={selectedJobTimingCandidates}
          evidenceErrors={currentEvidence?.errors}
          onCloseDetail={() => setTaskDetailOpen(false)}
          onCopyDetails={copyJobDiagnostics}
          onDeleteJob={deleteJob}
          onLoadMore={loadMoreJobs}
          onOpenPath={openOutputPath}
          onRefresh={() => refreshJobs()}
          onReveal={revealOutputPath}
          onSelectJob={(jobId) => {
            setSelectedJobId(jobId);
            setTaskDetailOpen(true);
          }}
          onUpdateJob={updateJob}
        />
      )}

      {activeNav === "subtitles" && (
        <SubtitleOnlyPage
          form={subtitleForm}
          jobs={jobs}
          jobsTotal={jobsTotal}
          languageOptions={languageOptions}
          queuedCount={queuedCount}
          runningCount={runningCount}
          selectedJobId={selectedJobId}
          submitting={submittingSubtitleJob}
          bundlePreview={currentBundlePreview}
          previewingBundle={previewingBundle}
          onChooseBundle={chooseSubtitleBundle}
          onPreviewBundle={previewSubtitleBundle}
          onChooseAudio={chooseSubtitleAudioFile}
          onChooseInput={chooseSubtitleInputFile}
          onChooseOutput={chooseSubtitleOutputDirectory}
          onDeleteJob={deleteJob}
          onFormChange={setSubtitleForm}
          onRefreshJobs={() => refreshJobs()}
          onReveal={revealOutputPath}
          onSelectJob={setSelectedJobId}
          onSubmit={submitSubtitleJob}
          onUpdateJob={updateJob}
        />
      )}

      {activeNav === "accounts" && (
        <AccountsPage
          accountForm={accountForm}
          accounts={accounts}
          selectedAccountId={selectedAccount?.id ?? ""}
          accountDetail={accountDetail}
          accountLedger={accountLedger}
          expandedLedgerJobId={expandedLedgerJobId}
          ledgerEvents={ledgerEvents}
          editingAccountId={editingAccountId}
          accountEditForm={accountEditForm}
          onAccountFormChange={setAccountForm}
          onAccountEditFormChange={setAccountEditForm}
          onCreateAccount={createAccount}
          onStartEditAccount={startEditAccount}
          onSaveAccountEdit={saveAccountEdit}
          onCancelAccountEdit={() => setEditingAccountId("")}
          onSelectAccount={(accountId) => {
            setAccountLedgerPage(1);
            setExpandedLedgerJobId("");
            setForm((current) => ({ ...current, accountId }));
          }}
          onTestAccount={testAccount}
          onDeleteAccount={deleteAccount}
          onToggleLedgerJob={(jobId) =>
            setExpandedLedgerJobId((current) =>
              current === jobId ? "" : jobId,
            )
          }
          onExportUsageCsv={(accountId) =>
            void exportAccountUsageCsv(accountId)
          }
          onCreateUsageAdjustment={(accountId, characters, note) =>
            void createUsageAdjustment(accountId, characters, note)
          }
          onResetQuotaPeriod={(accountId, openingBalance, timezone) =>
            void resetQuotaPeriod(accountId, openingBalance, timezone)
          }
          onLedgerPageChange={(page) => setAccountLedgerPage(page)}
        />
      )}

      {activeNav === "voices" && (
        <VoicesPage
          account={selectedAccount}
          voices={voices}
          selectedVoice={form.voice}
          favoriteVoices={favoriteVoices}
          resourceStatus={resourceLoadStatusLabel(resourceLoadState)}
          onRefresh={() => {
            void refreshCurrentAccountVoices();
          }}
          onSelectVoice={(voice) => {
            setForm((current) => ({
              ...current,
              voice: voice.short_name,
              language: voice.locale || current.language,
              style: safeStyleForVoice(current.style, voice.styles),
            }));
            setActiveNav("workbench");
          }}
          onToggleFavorite={toggleFavoriteVoice}
          onPreviewVoice={(voice) => void previewVoice(voice)}
        />
      )}

      {activeNav === "settings" && (
        <SettingsPage
          onClearBatchCapabilityCache={clearBatchCapabilityCache}
          onPreferencesChange={updatePreferences}
          preferences={preferences}
        />
      )}
      {activeNav === "diagnostics" && (
        <DiagnosticsPage
          accounts={accounts}
          diagnostic={supportDiagnostic}
          jobs={jobs}
          onClearBatchCapabilityCache={clearBatchCapabilityCache}
          onCleanupCache={() => void cleanupDisposableCache()}
          cacheCleanupRunning={cacheCleanupRunning}
          onCreateSupportBundle={() => void createSupportBundle()}
          onOpenPath={(path, label) => void openOutputPath(path, label)}
          onRefresh={() => void refreshSupportDiagnostics()}
          onRestartLocalService={() => void restartDesktopService()}
          onRunAlignmentBenchmark={() => api.alignmentRuntimeBenchmark()}
          onRepairAlignmentRuntime={(preferCuda) => repairAlignmentRuntime(preferCuda)}
          onRollbackAlignmentRuntime={() => rollbackAlignmentRuntime()}
          onRefreshVoiceCatalog={() => void refreshCurrentAccountVoices()}
        />
      )}
    </AppShell>
  );
}
