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
  const [jobsPage, setJobsPage] = useState(1);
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

  const runningCount = jobs.filter(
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
  const queuedCount = jobs.filter(
    (job) =>
      job.status === "queued" ||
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
    append = false,
  ): TtsJob[] {
    const sorted = sortJobs(nextJobs);
    const incomingIds = new Set(nextJobs.map((job) => job.id));
    setJobs((current) =>
      sortJobs(
        mergeJobs(current, nextJobs).filter(
          (job) => append || incomingIds.has(job.id) || job.id === selectedJobId,
        ),
      ),
    );
    if (notify) notifyTerminalTransitions(sorted);
    else rememberJobStatuses(sorted);
    return sorted;
  }

  function upsertJob(nextJob: TtsJob, isCreated = false) {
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
    if (isCreated && !existed) {
      setJobsTotal((total) => Math.max(total + 1, jobs.length + 1));
    }
  }

  function applyJobDetail(detail: TtsJob) {
    upsertJob(detail, true);
  }

  async function fetchJobsPage(
    page = 1,
    options: {
      append?: boolean;
      notify?: boolean;
      preserveLoadedPages?: boolean;
    } = {},
  ) {
    const basePageSize = activeNav === "tasks" ? 80 : 60;
    const loadedPages = options.preserveLoadedPages ? Math.max(1, jobsPage) : 1;
    const requestPageSize = options.preserveLoadedPages
      ? Math.min(500, basePageSize * loadedPages)
      : basePageSize;
    const pageResult = await api.jobsPage({
      page,
      pageSize: requestPageSize,
    });
    setJobsTotal(pageResult.total);
    if (!options.preserveLoadedPages) {
      setJobsPage(pageResult.page);
    }
    return applyJobs(
      pageResult.items,
      Boolean(options.notify),
      Boolean(options.append),
    );
  }

  async function refreshJobs(showToast = true) {
    if (jobsRefreshInFlightRef.current) {
      return;
    }
    jobsRefreshInFlightRef.current = true;
    try {
      const sortedJobs = await fetchJobsPage(1, {
        notify: true,
        preserveLoadedPages: jobsPage > 1,
      });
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
      if (showToast) {
        setToast(
          `任务刷新失败：${error instanceof Error ? error.message : String(error)}`,
        );
      }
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
        const destination = await pickArtifactSavePath(
          currentJob.merged_path ?? currentJob.srt_path ?? currentJob.output_dir,
        );
        if (!destination) return;
        const nextJob = await api.saveLockedArtifactAs(jobId, destination);
        upsertJob(nextJob);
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
      const remaining = sortJobs(jobs.filter((item) => item.id !== jobId));
      setJobs(remaining);
      rememberJobStatuses(remaining);
      setJobsTotal((total) => Math.max(0, total - 1));
      if (selectedJobId === jobId) {
        setSelectedJobId(remaining[0]?.id ?? "");
      }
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
    setJobsTotal,
    jobsPage,
    setJobsPage,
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
    applyJobs,
    applyJobDetail,
    refreshJobs,
    loadMoreJobs,
    submitJob,
    submitSubtitleJob,
    updateJob,
    deleteJob,
    copyJobDiagnostics,
  };
}
