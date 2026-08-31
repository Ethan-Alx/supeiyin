import {
  FolderOpen,
  Play,
  RefreshCw,
  RotateCcw,
  SlidersHorizontal,
  X,
} from "lucide-react";
import type { Dispatch, SetStateAction } from "react";

import { SplitPane } from "../../components/SplitPane";
import { accountHealthPresentation } from "../../jobForm";
import type {
  AccountUsageSummary,
  AzureAccount,
  AzureVoice,
  JobPreflightResult,
  TtsJob,
} from "../../types";
import { TaskList } from "../tasks/TaskCenter";
import type { JobAction } from "../tasks/taskUtils";
import {
  Inspector,
  JobForm,
  PreflightSummary,
  outputFormats,
  type WorkbenchFormState,
} from "./WorkbenchForm";

export function WorkbenchPage({
  accounts,
  accountHealth,
  accountUsage,
  form,
  jobs,
  jobsTotal,
  languageOptions,
  parameterDrawerOpen,
  preflight,
  queuedCount,
  runningCount,
  selectedAccount,
  selectedJobId,
  selectedVoice,
  submitting,
  voices,
  resourceStatus,
  onChooseInput,
  onChooseOutput,
  onDeleteJob,
  onFormChange,
  onOpenParameters,
  onCloseParameters,
  onOpenVoices,
  onPreviewVoice,
  onRefreshAll,
  onRefreshJobs,
  onReveal,
  onSelectJob,
  onSubmit,
  onUpdateJob,
}: {
  accounts: AzureAccount[];
  accountHealth: ReturnType<typeof accountHealthPresentation>;
  accountUsage: AccountUsageSummary | null;
  form: WorkbenchFormState;
  jobs: TtsJob[];
  jobsTotal: number;
  languageOptions: { value: string; label: string }[];
  parameterDrawerOpen: boolean;
  preflight: JobPreflightResult | null;
  queuedCount: number;
  runningCount: number;
  selectedAccount?: AzureAccount;
  selectedJobId: string;
  selectedVoice?: AzureVoice;
  submitting: boolean;
  voices: AzureVoice[];
  resourceStatus: string;
  onChooseInput: () => Promise<void>;
  onChooseOutput: () => Promise<void>;
  onDeleteJob: (jobId: string) => Promise<void>;
  onFormChange: Dispatch<SetStateAction<WorkbenchFormState>>;
  onOpenParameters: () => void;
  onCloseParameters: () => void;
  onOpenVoices: () => void;
  onPreviewVoice: () => Promise<void>;
  onRefreshAll: () => Promise<void>;
  onRefreshJobs: () => Promise<void>;
  onReveal: (path?: string | null) => Promise<void>;
  onSelectJob: (jobId: string) => void;
  onSubmit: () => Promise<void>;
  onUpdateJob: (jobId: string, action: JobAction) => Promise<void>;
}) {
  return (
    <div className="content-grid">
      <SplitPane
        className={`workbench-main-split ${parameterDrawerOpen ? "secondary-drawer-open" : ""}`}
        defaultPrimaryPercent={74}
        label="调整新建任务和参数设置宽度"
        minPrimaryPercent={62}
        minSecondaryPercent={18}
        storageKey="supeiyin.workbench.mainSplit.v1"
        primary={
          <section className="workspace-panel task-panel">
            <div className="panel-title-row">
              <div>
                <h1>新建任务</h1>
                <p>
                  选择稿件、账号、音色与合成模式；提交后任务在后台继续运行。
                </p>
                <p aria-live="polite">{resourceStatus}</p>
              </div>
              <button
                className="ghost-button"
                onClick={() => void onRefreshAll()}
                type="button"
              >
                <RefreshCw size={17} aria-hidden />
                刷新
              </button>
              <button
                className="ghost-button mobile-parameter-trigger"
                onClick={onOpenParameters}
                type="button"
              >
                <SlidersHorizontal size={17} aria-hidden />
                参数
              </button>
            </div>
            <JobForm
              accounts={accounts}
              form={form}
              languageOptions={languageOptions}
              selectedAccount={selectedAccount}
              voices={voices}
              onChooseInput={onChooseInput}
              onChooseOutput={onChooseOutput}
              onFormChange={onFormChange}
              onOpenVoices={onOpenVoices}
              onPreviewVoice={() => void onPreviewVoice()}
            />
            <div className="action-row">
              <button
                className="primary-button"
                disabled={submitting}
                onClick={() => void onSubmit()}
                type="button"
              >
                <Play size={18} fill="currentColor" aria-hidden />
                {submitting ? "正在提交…" : "开始合成"}
              </button>
              <button
                className="secondary-button"
                onClick={() => void onReveal(form.outputDir)}
                type="button"
              >
                <FolderOpen size={18} aria-hidden />
                打开输出目录
              </button>
            </div>
            <PreflightSummary
              account={selectedAccount}
              accountHealth={accountHealth}
              accountUsage={accountUsage}
              form={form}
              preflight={preflight}
            />
          </section>
        }
        secondary={
          <aside className="workspace-panel inspector">
            <div className="panel-title-row">
              <h2>参数设置</h2>
              <div className="panel-title-actions">
                <button
                  className="ghost-button"
                  onClick={() =>
                    onFormChange((current) => ({
                      ...current,
                      rate: 1,
                      pitch: 0,
                      volume: 1,
                      style: "default",
                      styleDegree: 1,
                    }))
                  }
                  type="button"
                >
                  <RotateCcw size={17} aria-hidden />
                  复位
                </button>
                <button
                  aria-label="关闭参数设置"
                  className="icon-button drawer-close-button"
                  onClick={onCloseParameters}
                  type="button"
                >
                  <X size={18} aria-hidden />
                </button>
              </div>
            </div>
            <Inspector
              form={form}
              outputFormatOptions={outputFormats}
              selectedVoice={selectedVoice}
              onFormChange={onFormChange}
            />
          </aside>
        }
      />
      {parameterDrawerOpen ? (
        <button
          aria-label="关闭参数设置"
          className="drawer-backdrop"
          onClick={onCloseParameters}
          type="button"
        />
      ) : null}
      <TaskList
        compact
        jobs={jobs}
        queuedCount={queuedCount}
        runningCount={runningCount}
        selectedJobId={selectedJobId}
        serverTotal={jobsTotal}
        onRefresh={() => void onRefreshJobs()}
        onSelect={onSelectJob}
        onJobAction={onUpdateJob}
        onDeleteJob={onDeleteJob}
        onReveal={onReveal}
      />
    </div>
  );
}
