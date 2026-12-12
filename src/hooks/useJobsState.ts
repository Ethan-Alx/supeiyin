import { initialFilter, type TaskFilter } from "../taskSearch";
import type { JobPage } from "../types";
import { useEffect, useMemo, useRef, useState } from "react";

import { api } from "../api";
import type { NavKey } from "../components/AppShell";
import {
  clearTaskNotification,
  pickArtifactSavePath,
  sendTaskNotification,
} from "../desktop";
import type { SubtitleOnlyFormState } from "../features/subtitles/SubtitleOnlyPage";
import {
  canDelete,
  isTerminalStatus,
  jobStatusLabel,
  sortJobs,
  subtitleRecoveryNextStep,
  type JobAction,
} from "../features/tasks/taskUtils";
import type { WorkbenchFormState } from "../features/workbench/WorkbenchForm";
import {
  copyableJobDetails,
  manuscriptSourcePayload,
  safeStyleForVoice,
  subtitleRebuildInProgressMessage,
  taskNameForSelectedFile,
  voiceCapabilities,
} from "../jobForm";
import type { UserPreferences } from "../preferences";
import { isAmbiguousSubmissionError, reconcileSubmittedJob } from "../submission";
import type {
  AzureAccount,
  AzureVoice,
  CreateJobPayload,
  CreateSubtitleJobPayload,
  JobPreflightResult,
  JobStageAttempt,
  SubtitleBundlePreview,
  SubtitleRebuildOptions,
  TimingCandidate,
  TtsJob,
} from "../types";
import {
  clientRequestIdFor,
  mergeJobPreservingDetail,
  mergeJobs,
  type PendingSubmission,
} from "./appHelpers";

export function useJobsState(params: {
  activeNav: NavKey;
  appVersion: string;
  accounts: AzureAccount[];
  selectedAccount: AzureAccount | undefined;
  selectedVoice: AzureVoice | undefined;
  form: WorkbenchFormState;
  subtitleForm: SubtitleOnlyFormState;
  currentBundlePreview: SubtitleBundlePreview | null;
  preflight: JobPreflightResult | null;
  preferences: UserPreferences;
  setActiveNav: (nav: NavKey) => void;
  setToast: (message: string) => void;
  refreshAccountUsage: (accountId: string, ledgerPage?: number) => Promise<void>;
  repairAlignmentRuntime: (preferCuda: boolean | null) => Promise<unknown>;
}) {
  const {
    activeNav,
    appVersion,
    accounts,
    selectedAccount,
    selectedVoice,
    form,
    subtitleForm,
    currentBundlePreview,
    preflight,
    preferences,
    setActiveNav,
    setToast,
    refreshAccountUsage,
    repairAlignmentRuntime,
  } = params;

  const [jobs, setJobs] = useState<TtsJob[]>([]);
  const [jobsTotal, setJobsTotal] = useState(0);
  const loadedPages = useRef(1);
  const requestVersion = useRef(0);
  const currentFilter = useRef(initialFilter);
  const [filter, setFilter] = useState<TaskFilter | null>(null);
  const [counts, setCounts] = useState<Pick<JobPage, "running_count" | "queued_count" | "all_count">>({});
  const [selectedJobId, setSelectedJobId] = useState("");
  const [selectedJobEvidence, setSelectedJobEvidence] = useState<{
    jobId: string;
    revision: number;
    timingCandidates: TimingCandidate[];
    stageEvents: JobStageAttempt[];
    errors: { timingCandidates: boolean; stageEvents: boolean };
  } | null>(null);
  const [submittingJob, setSubmittingJob] = useState(false);
  const [submittingSubtitleJob, setSubmittingSubtitleJob] = useState(false);

  const knownJobStatusesRef = useRef<Map<string, TtsJob["status"]>>(new Map());
  const originalDocumentTitleRef = useRef(document.title || "速配音");
  const jobsRefreshInFlightRef = useRef(false);
  const lastAccountUsageRefreshRef = useRef(0);
  const pendingJobSubmissionRef = useRef<PendingSubmission | null>(null);
  const pendingSubtitleSubmissionRef = useRef<PendingSubmission | null>(null);

  const selectedJob = useMemo(
    () => jobs.find((job) => job.id === selectedJobId),
    [jobs, selectedJobId],
  );
  const currentEvidence =
    selectedJobEvidence?.jobId === selectedJobId &&
    selectedJobEvidence.revision === (selectedJob?.revision ?? 0)
      ? selectedJobEvidence
      : null;
  const selectedJobTimingCandidates = currentEvidence?.timingCandidates ?? [];
  const selectedJobStageEvents = currentEvidence?.stageEvents ?? [];

  const runningCount = counts.running_count ?? jobs.filter(
    (job) =>
      [
        "running",
        "downloading",
        "validating",
        "merging",
        "subtitling",
        "packaging",
      ].includes(job.status) ||
      (job.subtitle_status === "generating" &&
        !["queued", "waiting_subtitle_slot"].includes(
          job.subtitle_quality?.alignment_progress?.stage || "",
        )),
  ).length;
  const queuedCount = counts.queued_count ?? jobs.filter(
    (job) =>
      job.status === "queued" ||
      (job.status === "completed" && job.subtitle_status === "pending") ||
      (["pending", "generating"].includes(job.subtitle_status || "") &&
        ["queued", "waiting_subtitle_slot"].includes(
          job.subtitle_quality?.alignment_progress?.stage || "",
        )),
  ).length;
  const failedCount = jobs.filter((job) => job.status === "failed").length;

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
          timingCandidates:
            timingResult.status === "fulfilled" ? timingResult.value.items : [],
          stageEvents:
            stageResult.status === "fulfilled" ? stageResult.value.items : [],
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

  function rememberJobStatuses(nextJobs: TtsJob[]) {
    knownJobStatusesRef.current = new Map(
      nextJobs.map((job) => [job.id, job.status]),
    );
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

  function applyJobs(
    nextJobs: TtsJob[],
    notify = false,
  ): TtsJob[] {
    const sorted = sortJobs(nextJobs);
    const incomingIds = new Set(nextJobs.map((job) => job.id));
    setJobs((current) =>
      sortJobs(
        mergeJobs(current, nextJobs).filter(
          (job) => incomingIds.has(job.id),
        ),
      ),
    );
    if (notify) notifyTerminalTransitions(sorted);
    else rememberJobStatuses(sorted);
    return sorted;
  }

  function upsertJob(nextJob: TtsJob, isCreated = false) {
    invalidateList();
    const existed = jobs.some((job) => job.id === nextJob.id);
    setJobs((current) => {
      const merged = current.some((job) => job.id === nextJob.id)
        ? current.map((job) =>
            job.id === nextJob.id ? mergeJobPreservingDetail(job, nextJob) : job,
          )
        : [nextJob, ...current];
      return sortJobs(merged);
    });
    knownJobStatusesRef.current.set(nextJob.id, nextJob.status);
    setCounts({});
    if (isCreated && !existed) {
      setJobsTotal((total) => Math.max(total + 1, jobs.length + 1));
    }
  }

  function applyJobDetail(detail: TtsJob) {
    setJobs(current => current.map(job => job.id === detail.id
      ? mergeJobPreservingDetail(job, detail) : job));
  }

  function invalidateList() {
    ++requestVersion.current;
    jobsRefreshInFlightRef.current = false;
  }

  function changeFilter(next: TaskFilter) {
    if (next.query === currentFilter.current.query && next.status === currentFilter.current.status) return;
    invalidateList();
    currentFilter.current = next;
    loadedPages.current = 1;
    setFilter(next);
  }

  useEffect(() => {
    changeFilter(initialFilter);
  }, [activeNav]);

  useEffect(() => {
    if (filter === null) return;
    const timer = window.setTimeout(() => void refreshJobs(false), 180);
    return () => window.clearTimeout(timer);
  }, [filter]);

  async function refreshJobs(showToast = true, more = false, force = false) {
    if (jobsRefreshInFlightRef.current && !force) return;
    const version = ++requestVersion.current;
    jobsRefreshInFlightRef.current = true;
    try {
      const target = loadedPages.current + (more ? 1 : 0);
      const criteria = currentFilter.current;
      // Always refresh a contiguous prefix. A single enlarged page is capped by SQLite.
      const first = await api.jobsPage({ page: 1, pageSize: 80, ...criteria });
      const pageSize = first.page_size || 80;
      const pages = Math.min(target, Math.max(1, Math.ceil(first.total / pageSize)));
      const rows = [...first.items];
      for (let page = 2; page <= pages; ++page) {
        if (version !== requestVersion.current) return;
        const result = await api.jobsPage({ page, pageSize, ...criteria });
        rows.push(...result.items);
      }
      if (version !== requestVersion.current) return;
      loadedPages.current = pages;
      setCounts({ running_count: first.running_count, queued_count: first.queued_count,
        all_count: first.all_count });
      setJobsTotal(first.total);
      applyJobs(rows, true);
      const ids = new Set(rows.map(job => job.id));
      const fallback = rows[0]?.id ?? "";
      setSelectedJobId(id => ids.has(id) ? id : fallback);
      if (ids.has(selectedJobId)) {
        void api.job(selectedJobId).then(applyJobDetail).catch(() => undefined);
      }
      const now = Date.now();
      if (selectedAccount && now - lastAccountUsageRefreshRef.current > 15_000) {
        lastAccountUsageRefreshRef.current = now;
        void refreshAccountUsage(selectedAccount.id);
      }
      if (showToast) setToast("任务列表已刷新");
    } catch (error) {
      if (force) throw error;
      if (version === requestVersion.current && (showToast || more ||
        currentFilter.current !== initialFilter)) {
        setToast(`任务刷新失败：${error instanceof Error ? error.message : String(error)}`);
      }
    } finally {
      if (version === requestVersion.current) jobsRefreshInFlightRef.current = false;
    }
  }

  async function loadMoreJobs() {
    if (jobs.length < jobsTotal) await refreshJobs(false, true);
  }

  async function submitJob() {
    if (submittingJob) return;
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
      upsertJob(created, true);
      setSelectedJobId(created.id);
      pendingJobSubmissionRef.current = null;
      void refreshAccountUsage(selectedAccount.id);
      setToast(`任务已提交：${created.display_name}`);
    } catch (error) {
      if (payload.client_request_id && isAmbiguousSubmissionError(error)) {
        setToast("提交响应超时，正在自动核对任务是否已接收…");
        const reconciled = await reconcileSubmittedJob(() =>
          api.jobRequestLookup("synthesis", payload.client_request_id!),
        );
        if (reconciled) {
          upsertJob(reconciled, true);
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
    if (submittingSubtitleJob) return;
    const bundleMode = subtitleForm.importMode === "bundle";
    const selectedEntry = currentBundlePreview?.entries.find(
      (entry) => entry.entry_id === subtitleForm.bundleEntryId,
    );
    if (bundleMode && !selectedEntry?.can_relayout) {
      setToast("请先预检结果包并选择可用的配音结果");
      return;
    }
    if (!bundleMode && !subtitleForm.audioPath.trim()) {
      setToast("请选择要匹配字幕的音频文件");
      return;
    }
    if (
      !bundleMode &&
      !subtitleForm.inputPath.trim() &&
      !subtitleForm.inputText.trim()
    ) {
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
        taskNameForSelectedFile(
          bundleMode ? selectedEntry!.audio_name : subtitleForm.audioPath,
        ) ||
        "仅字幕任务",
      language: subtitleForm.language,
      ...(bundleMode
        ? {
            timing_bundle_path: subtitleForm.bundlePath.trim(),
            bundle_entry_id: selectedEntry!.entry_id,
            bundle_fingerprint: selectedEntry!.fingerprint,
          }
        : { audio_path: subtitleForm.audioPath.trim() }),
      output_dir: subtitleForm.outputDir.trim(),
      ...(subtitleForm.inputText.trim()
        ? { input_text: subtitleForm.inputText }
        : subtitleForm.inputPath.trim()
          ? { input_path: subtitleForm.inputPath.trim() }
          : {}),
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
      upsertJob(created, true);
      setSelectedJobId(created.id);
      pendingSubtitleSubmissionRef.current = null;
      setToast(`仅字幕任务已提交：${created.display_name}`);
    } catch (error) {
      if (payload.client_request_id && isAmbiguousSubmissionError(error)) {
        setToast("仅字幕提交响应超时，正在自动核对任务是否已接收…");
        const reconciled = await reconcileSubmittedJob(() =>
          api.jobRequestLookup("subtitle", payload.client_request_id!),
        );
        if (reconciled) {
          upsertJob(reconciled, true);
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

  async function updateJob(jobId: string, action: JobAction) {
    try {
      if (action === "save-as") {
        const currentJob = jobs.find((job) => job.id === jobId);
        if (!currentJob) return;
        const locked = currentJob.locked_artifact;
        if (!locked?.path) {
          setToast("未找到被占用的文件，请刷新任务后重试");
          return;
        }
        const destination = await pickArtifactSavePath(
          locked.path.replace(/(\.[^./\\]+)$/, " (副本)$1"),
        );
        if (!destination) return;
        const nextJob = await api.saveLockedArtifactAs(jobId, destination);
        upsertJob(nextJob);
        const saved = locked.kind === "subtitle" ? nextJob.srt_path : nextJob.merged_path;
        setToast(`已另存为：${saved || destination}`);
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
      upsertJob(nextJob);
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
    ) {
      return;
    }
    try {
      await api.deleteJob(jobId);
      invalidateList();
      setJobs(current => current.filter(item => item.id !== jobId));
      knownJobStatusesRef.current.delete(jobId);
      setCounts({});
      setJobsTotal(total => Math.max(0, total - 1));
      setSelectedJobId(id => id === jobId ? jobs.find(item => item.id !== jobId)?.id ?? "" : id);
      setToast(`已删除任务记录：${job.display_name}`);
    } catch (error) {
      setToast(
        `删除任务失败：${error instanceof Error ? error.message : String(error)}`,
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

  return {
    jobs,
    jobsTotal,
    allCount: counts.all_count ?? jobsTotal,
    changeFilter,
    selectedJobId,
    setSelectedJobId,
    selectedJob,
    currentEvidence,
    selectedJobTimingCandidates,
    selectedJobStageEvents,
    runningCount,
    queuedCount,
    failedCount,
    submittingJob,
    submittingSubtitleJob,
    refreshJobs,
    loadMoreJobs,
    submitJob,
    submitSubtitleJob,
    updateJob,
    deleteJob,
    copyJobDiagnostics,
  };
}
