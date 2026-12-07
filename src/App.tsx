import { useEffect, useMemo, useRef, useState } from "react";

import versionManifest from "../version.json";
import { api } from "./api";
import { AppShell, type NavKey } from "./components/AppShell";
import {
  getAppVersion,
  openPath,
  pickAudioFile,
  pickInputFile,
  pickOutputDirectory,
  pickSubtitleBundle,
  requestNotificationAccess,
  revealPath,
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
import { VoicesPage } from "./features/voices/VoicesPage";
import type { WorkbenchFormState } from "./features/workbench/WorkbenchForm";
import { WorkbenchPage } from "./features/workbench/WorkbenchPage";
import {
  initialWorkbenchForm,
  resourceLoadStatusLabel,
  SIDEBAR_COLLAPSED_KEY,
  subtitleBundleInputKey,
} from "./hooks/appHelpers";
import { useAccountsState } from "./hooks/useAccountsState";
import { useDiagnosticsActions } from "./hooks/useDiagnosticsActions";
import { useJobsState } from "./hooks/useJobsState";
import {
  manuscriptSourcePayload,
  safeStyleForVoice,
  taskNameForSelectedFile,
} from "./jobForm";
import { subtitleLanguageOptions } from "./languages";
import {
  readUserPreferences,
  type UserPreferences,
  writeUserPreferences,
  writeWorkbenchPreferences,
} from "./preferences";
import type { JobPreflightResult, SubtitleBundlePreview } from "./types";

const languageOptions = [...subtitleLanguageOptions];

export function App() {
  const [activeNav, setActiveNav] = useState<NavKey>("workbench");
  const activeNavRef = useRef<NavKey>(activeNav);
  activeNavRef.current = activeNav;

  const [sidebarCollapsed, setSidebarCollapsed] = useState(() => {
    try {
      return window.localStorage.getItem(SIDEBAR_COLLAPSED_KEY) === "1";
    } catch {
      return false;
    }
  });
  const [preferences, setPreferences] = useState<UserPreferences>(readUserPreferences);
  const [taskDetailOpen, setTaskDetailOpen] = useState(
    () => readUserPreferences().taskDetailOpenByDefault,
  );
  const [parameterDrawerOpen, setParameterDrawerOpen] = useState(false);
  const [loading, setLoading] = useState(true);
  const [appVersion, setAppVersion] = useState(versionManifest.version);
  const [toast, setToast] = useState("就绪");

  const [form, setForm] = useState<WorkbenchFormState>(initialWorkbenchForm);
  const [preflight, setPreflight] = useState<JobPreflightResult | null>(null);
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
  const [bundlePreview, setBundlePreview] = useState<{
    key: string;
    result: SubtitleBundlePreview;
  } | null>(null);
  const [previewingBundle, setPreviewingBundle] = useState(false);

  const preflightRequestSeqRef = useRef(0);
  const automaticBundlePreviewKey = useRef("");
  const refreshAllRef = useRef<() => Promise<void>>(async () => undefined);
  const refreshJobsRef = useRef<(showToast?: boolean) => Promise<void>>(
    async () => undefined,
  );
  const repairRuntimeRef = useRef<(preferCuda: boolean | null) => Promise<unknown>>(
    async () => undefined,
  );

  const bundleInputKey = useMemo(
    () => subtitleBundleInputKey(subtitleForm),
    [subtitleForm.bundlePath, subtitleForm.inputPath, subtitleForm.inputText],
  );
  const currentBundlePreview =
    bundlePreview?.key === bundleInputKey ? bundlePreview.result : null;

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

  const accountsState = useAccountsState({
    form,
    setForm,
    setActiveNav,
    setToast,
    openOutputPath,
  });

  const jobsState = useJobsState({
    activeNav,
    appVersion,
    accounts: accountsState.accounts,
    selectedAccount: accountsState.selectedAccount,
    selectedVoice: accountsState.selectedVoice,
    form,
    subtitleForm,
    currentBundlePreview,
    preflight,
    preferences,
    setActiveNav,
    setToast,
    refreshAccountUsage: accountsState.refreshAccountUsage,
    repairAlignmentRuntime: (preferCuda) => repairRuntimeRef.current(preferCuda),
  });

  async function refreshAll() {
    setLoading(true);
    const accountsRequest = api.accounts();
    const jobsRequest = api.jobsPage({ page: 1, pageSize: 80 });
    try {
      const nextAccounts = await accountsRequest;
      accountsState.setAccounts(nextAccounts);
      accountsState.setResourceLoadState("local_loaded");
      setForm((current) => ({
        ...current,
        accountId: current.accountId || nextAccounts[0]?.id || "",
      }));
      const jobsPageResult = await jobsRequest;
      jobsState.setJobsTotal(jobsPageResult.total);
      jobsState.setJobsPage(jobsPageResult.page);
      const sortedJobs = jobsState.applyJobs(jobsPageResult.items, false);
      const detailJobId = jobsState.selectedJobId || sortedJobs[0]?.id || "";
      jobsState.setSelectedJobId((current) => current || sortedJobs[0]?.id || "");
      if (detailJobId) {
        void api
          .job(detailJobId)
          .then(jobsState.applyJobDetail)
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

  const diagnosticsState = useDiagnosticsActions({
    jobs: jobsState.jobs,
    setLoading,
    setToast,
    refreshAll,
  });

  const { copyJobDiagnostics } = jobsState;

  refreshAllRef.current = refreshAll;
  refreshJobsRef.current = jobsState.refreshJobs;
  repairRuntimeRef.current = diagnosticsState.repairAlignmentRuntime;

  async function chooseSubtitleBundle(directory: boolean) {
    const selected = await pickSubtitleBundle(subtitleForm.bundlePath, directory);
    if (selected) {
      setSubtitleForm((current) => ({
        ...current,
        bundlePath: selected,
        bundleEntryId: "",
      }));
    }
  }

  async function previewSubtitleBundle() {
    if (previewingBundle || !subtitleForm.bundlePath.trim()) return;
    const key = bundleInputKey;
    automaticBundlePreviewKey.current = key;
    setPreviewingBundle(true);
    try {
      const result = await api.previewSubtitleBundle({
        bundle_path: subtitleForm.bundlePath.trim(),
        ...(subtitleForm.inputText.trim()
          ? { input_text: subtitleForm.inputText }
          : subtitleForm.inputPath.trim()
            ? { input_path: subtitleForm.inputPath.trim() }
            : {}),
      });
      setBundlePreview({ key, result });
      setSubtitleForm((current) =>
        subtitleBundleInputKey(current) === key
          ? {
              ...current,
              bundleEntryId:
                result.entries.length === 1 ? result.entries[0].entry_id : "",
            }
          : current,
      );
    } catch (error) {
      setBundlePreview(null);
      setToast(
        `结果包预检失败：${error instanceof Error ? error.message : String(error)}`,
      );
    } finally {
      setPreviewingBundle(false);
    }
  }

  useEffect(() => {
    if (
      subtitleForm.importMode !== "bundle" ||
      !subtitleForm.bundlePath.trim() ||
      previewingBundle ||
      automaticBundlePreviewKey.current === bundleInputKey
    ) {
      return;
    }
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
          setSubtitleForm((current) =>
            applySubtitleDrop(current, decision.assignments),
          );
          setToast(
            decision.assignments["subtitle-bundle"]
              ? "已载入结果包，正在读取词时间和原稿"
              : "已载入音频或原稿",
          );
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
    void refreshAllRef.current();
    const onRuntimeReady = () => {
      void refreshAllRef.current();
    };
    window.addEventListener("supeiyin-runtime-ready", onRuntimeReady);
    return () => {
      window.removeEventListener("supeiyin-runtime-ready", onRuntimeReady);
    };
  }, []);

  useEffect(() => {
    if (preferences.notificationsEnabled) {
      void requestNotificationAccess();
    }
  }, [preferences.notificationsEnabled]);

  useEffect(() => {
    const timer = window.setInterval(
      () => {
        void refreshJobsRef.current(false);
      },
      Math.round(preferences.pollIntervalSeconds * 1000),
    );
    return () => {
      window.clearInterval(timer);
    };
  }, [preferences.pollIntervalSeconds]);

  useEffect(() => {
    if (activeNav === "diagnostics") {
      void diagnosticsState.refreshSupportDiagnostics(false);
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
    const hasInput = Boolean(form.inputText.trim() || form.inputPath.trim());
    if (!hasInput) {
      setPreflight(null);
      return;
    }
    const requestSeq = ++preflightRequestSeqRef.current;
    let cancelled = false;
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
                style: safeStyleForVoice(
                  form.style,
                  accountsState.selectedVoice?.styles,
                ),
                style_degree: form.styleDegree,
              }
            : undefined,
        })
        .then((result) => {
          if (!cancelled && preflightRequestSeqRef.current === requestSeq) {
            setPreflight(result);
          }
        })
        .catch(() => undefined);
    }, 600);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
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
    accountsState.selectedVoice?.styles,
  ]);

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

  async function showNotificationSummary() {
    setActiveNav("tasks");
    const granted = await requestNotificationAccess();
    setToast(
      granted
        ? `系统通知已开启：运行中 ${jobsState.runningCount}，排队 ${jobsState.queuedCount}，失败 ${jobsState.failedCount}`
        : `系统通知未授权：运行中 ${jobsState.runningCount}，排队 ${jobsState.queuedCount}，失败 ${jobsState.failedCount}`,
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
      accountHealth={accountsState.azureHealth}
      appVersion={appVersion}
      jobCount={jobsState.jobs.length}
      loading={loading}
      onHelp={showHelpSummary}
      onNavChange={setActiveNav}
      onNotifications={showNotificationSummary}
      onToggleSidebar={toggleSidebar}
      queuedCount={jobsState.queuedCount}
      runningCount={jobsState.runningCount}
      selectedAccount={accountsState.selectedAccount}
      sidebarCollapsed={sidebarCollapsed}
      toast={toast}
    >
      {activeNav === "workbench" && (
        <WorkbenchPage
          accounts={accountsState.accounts}
          accountHealth={accountsState.azureHealth}
          accountUsage={accountsState.accountDetail?.usage ?? null}
          form={form}
          jobs={jobsState.jobs}
          jobsTotal={jobsState.jobsTotal}
          languageOptions={languageOptions}
          parameterDrawerOpen={parameterDrawerOpen}
          preflight={preflight}
          queuedCount={jobsState.queuedCount}
          runningCount={jobsState.runningCount}
          selectedAccount={accountsState.selectedAccount}
          selectedJobId={jobsState.selectedJobId}
          selectedVoice={accountsState.selectedVoice}
          voices={accountsState.voices}
          resourceStatus={resourceLoadStatusLabel(accountsState.resourceLoadState)}
          submitting={jobsState.submittingJob}
          onChooseInput={chooseInputFile}
          onChooseOutput={chooseOutputDirectory}
          onCloseParameters={() => setParameterDrawerOpen(false)}
          onDeleteJob={jobsState.deleteJob}
          onFormChange={setForm}
          onOpenParameters={() => setParameterDrawerOpen(true)}
          onOpenVoices={() => setActiveNav("voices")}
          onPreviewVoice={accountsState.previewVoice}
          onRefreshAll={refreshAll}
          onRefreshJobs={() => jobsState.refreshJobs()}
          onReveal={revealOutputPath}
          onSelectJob={jobsState.setSelectedJobId}
          onSubmit={jobsState.submitJob}
          onUpdateJob={jobsState.updateJob}
        />
      )}

      {activeNav === "tasks" && (
        <TasksPage
          detailOpen={taskDetailOpen}
          jobs={jobsState.jobs}
          jobsTotal={jobsState.jobsTotal}
          queuedCount={jobsState.queuedCount}
          runningCount={jobsState.runningCount}
          selectedJob={jobsState.selectedJob}
          selectedJobId={jobsState.selectedJobId}
          selectedJobStageEvents={jobsState.selectedJobStageEvents}
          selectedJobTimingCandidates={jobsState.selectedJobTimingCandidates}
          evidenceErrors={jobsState.currentEvidence?.errors}
          onCloseDetail={() => setTaskDetailOpen(false)}
          onCopyDetails={copyJobDiagnostics}
          onDeleteJob={jobsState.deleteJob}
          onLoadMore={jobsState.loadMoreJobs}
          onOpenPath={openOutputPath}
          onRefresh={() => jobsState.refreshJobs()}
          onReveal={revealOutputPath}
          onSelectJob={(jobId) => {
            jobsState.setSelectedJobId(jobId);
            setTaskDetailOpen(true);
          }}
          onUpdateJob={jobsState.updateJob}
        />
      )}

      {activeNav === "subtitles" && (
        <SubtitleOnlyPage
          form={subtitleForm}
          jobs={jobsState.jobs}
          jobsTotal={jobsState.jobsTotal}
          languageOptions={languageOptions}
          queuedCount={jobsState.queuedCount}
          runningCount={jobsState.runningCount}
          selectedJobId={jobsState.selectedJobId}
          submitting={jobsState.submittingSubtitleJob}
          bundlePreview={currentBundlePreview}
          previewingBundle={previewingBundle}
          onChooseBundle={chooseSubtitleBundle}
          onPreviewBundle={previewSubtitleBundle}
          onChooseAudio={chooseSubtitleAudioFile}
          onChooseInput={chooseSubtitleInputFile}
          onChooseOutput={chooseSubtitleOutputDirectory}
          onDeleteJob={jobsState.deleteJob}
          onFormChange={setSubtitleForm}
          onRefreshJobs={() => jobsState.refreshJobs()}
          onReveal={revealOutputPath}
          onSelectJob={jobsState.setSelectedJobId}
          onSubmit={jobsState.submitSubtitleJob}
          onUpdateJob={jobsState.updateJob}
        />
      )}

      {activeNav === "accounts" && (
        <AccountsPage
          accountForm={accountsState.accountForm}
          accounts={accountsState.accounts}
          selectedAccountId={accountsState.selectedAccount?.id ?? ""}
          accountDetail={accountsState.accountDetail}
          accountLedger={accountsState.accountLedger}
          expandedLedgerJobId={accountsState.expandedLedgerJobId}
          ledgerEvents={accountsState.ledgerEvents}
          editingAccountId={accountsState.editingAccountId}
          accountEditForm={accountsState.accountEditForm}
          onAccountFormChange={accountsState.setAccountForm}
          onAccountEditFormChange={accountsState.setAccountEditForm}
          onCreateAccount={accountsState.createAccount}
          onStartEditAccount={accountsState.startEditAccount}
          onSaveAccountEdit={accountsState.saveAccountEdit}
          onCancelAccountEdit={() => accountsState.setEditingAccountId("")}
          onSelectAccount={(accountId) => {
            accountsState.setAccountLedgerPage(1);
            accountsState.setExpandedLedgerJobId("");
            setForm((current) => ({ ...current, accountId }));
          }}
          onTestAccount={accountsState.testAccount}
          onDeleteAccount={accountsState.deleteAccount}
          onToggleLedgerJob={(jobId) =>
            accountsState.setExpandedLedgerJobId((current) =>
              current === jobId ? "" : jobId,
            )
          }
          onExportUsageCsv={(accountId) =>
            void accountsState.exportAccountUsageCsv(accountId)
          }
          onCreateUsageAdjustment={(accountId, characters, note) =>
            void accountsState.createUsageAdjustment(accountId, characters, note)
          }
          onResetQuotaPeriod={(accountId, openingBalance, timezone) =>
            void accountsState.resetQuotaPeriod(accountId, openingBalance, timezone)
          }
          onLedgerPageChange={(page) => accountsState.setAccountLedgerPage(page)}
        />
      )}

      {activeNav === "voices" && (
        <VoicesPage
          account={accountsState.selectedAccount}
          voices={accountsState.voices}
          selectedVoice={form.voice}
          favoriteVoices={accountsState.favoriteVoices}
          resourceStatus={resourceLoadStatusLabel(accountsState.resourceLoadState)}
          onRefresh={() => {
            void accountsState.refreshCurrentAccountVoices();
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
          onToggleFavorite={accountsState.toggleFavoriteVoice}
          onPreviewVoice={(voice) => void accountsState.previewVoice(voice)}
        />
      )}

      {activeNav === "settings" && (
        <SettingsPage
          onClearBatchCapabilityCache={diagnosticsState.clearBatchCapabilityCache}
          onPreferencesChange={updatePreferences}
          preferences={preferences}
        />
      )}
      {activeNav === "diagnostics" && (
        <DiagnosticsPage
          accounts={accountsState.accounts}
          diagnostic={diagnosticsState.supportDiagnostic}
          jobs={jobsState.jobs}
          onClearBatchCapabilityCache={diagnosticsState.clearBatchCapabilityCache}
          onCleanupCache={() => void diagnosticsState.cleanupDisposableCache()}
          cacheCleanupRunning={diagnosticsState.cacheCleanupRunning}
          onCreateSupportBundle={() => void diagnosticsState.createSupportBundle()}
          onOpenPath={(path, label) => void openOutputPath(path, label)}
          onRefresh={() => void diagnosticsState.refreshSupportDiagnostics()}
          onRestartLocalService={() =>
            void diagnosticsState.restartDesktopService()
          }
          onRunAlignmentBenchmark={() => api.alignmentRuntimeBenchmark()}
          onRepairAlignmentRuntime={(preferCuda) =>
            diagnosticsState.repairAlignmentRuntime(preferCuda)
          }
          onRollbackAlignmentRuntime={() =>
            diagnosticsState.rollbackAlignmentRuntime()
          }
          onRefreshVoiceCatalog={() =>
            void accountsState.refreshCurrentAccountVoices()
          }
        />
      )}
    </AppShell>
  );
}
