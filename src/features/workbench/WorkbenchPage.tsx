import { FolderOpen, Play, RefreshCw, RotateCcw, SlidersHorizontal } from "lucide-react";
import { useState, type Dispatch, type SetStateAction } from "react";
import { ManuscriptEditor, StudioDialog } from "./ManuscriptEditor";
import { StudioQueue } from "./StudioQueue";
import { accountHealthPresentation } from "../../jobForm";
import type {
  AccountUsageSummary,
  AzureAccount,
  AzureVoice,
  JobPreflightResult,
  TtsJob,
} from "../../types";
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
  preflight,
  queuedCount,
  runningCount,
  selectedAccount,
  selectedVoice,
  submitting,
  voices,
  resourceStatus,
  onChooseInput,
  onChooseOutput,
  onFormChange,
  onOpenVoices,
  onPreviewVoice,
  onRefreshAll,
  onReveal,
  onSubmit,
  onShowTasks,
  onUpdateJob,
}: {
  accounts: AzureAccount[];
  accountHealth: ReturnType<typeof accountHealthPresentation>;
  accountUsage: AccountUsageSummary | null;
  form: WorkbenchFormState;
  jobs: TtsJob[];
  jobsTotal: number;
  languageOptions: { value: string; label: string }[];
  preflight: JobPreflightResult | null;
  queuedCount: number;
  runningCount: number;
  selectedAccount?: AzureAccount;
  selectedVoice?: AzureVoice;
  submitting: boolean;
  voices: AzureVoice[];
  resourceStatus: string;
  onChooseInput: () => Promise<void>;
  onChooseOutput: () => Promise<void>;
  onFormChange: Dispatch<SetStateAction<WorkbenchFormState>>;
  onOpenVoices: () => void;
  onPreviewVoice: (sample?: string) => Promise<void>;
  onRefreshAll: () => Promise<void>;
  onReveal: (path?: string | null) => Promise<void>;
  onShowTasks: (id?: string) => void;
  onSubmit: () => Promise<void>;
  onUpdateJob: (jobId: string, action: JobAction) => Promise<void>;
}) {
  const [dialog, setDialog] = useState<"parameters" | "preflight" | null>(null);
  const [previewing, setPreviewing] = useState(false);
  async function preview(sample?: string) {
    if (previewing) return;
    setPreviewing(true);
    try { await onPreviewVoice(sample); }
    finally { setPreviewing(false); }
  }
  return (
    <div className="studio">
      <div className="studio-desk">
        <ManuscriptEditor form={form} onChange={onFormChange} onChoose={onChooseInput}
          preflight={preflight} onPreview={preview} previewing={previewing}
          onCheck={() => setDialog("preflight")} />
        <StudioQueue jobs={jobs} total={jobsTotal} running={runningCount} queued={queuedCount}
          onShow={onShowTasks} onUpdate={onUpdateJob} />
      </div>
      <aside className="studio-settings">
        <div className="studio-settings-head">
          <h2>配音设置</h2>
          <button type="button" onClick={() => setDialog("parameters")}>
            <SlidersHorizontal size={16}/> 参数
          </button>
        </div>
        <div className="studio-scroll">
          <JobForm accounts={accounts} form={form} languageOptions={languageOptions}
            voices={voices} onChooseOutput={onChooseOutput} onFormChange={onFormChange}
            onOpenVoices={onOpenVoices} onPreviewVoice={() => void preview()} previewing={previewing} />
          <div className="studio-tools">
            <button type="button" onClick={() => void onRefreshAll()} aria-label="刷新" title="刷新账号和音色">
              <RefreshCw size={13}/><span aria-live="polite">{resourceStatus}</span>
            </button>
            <button type="button" title="打开输出目录" onClick={() => void onReveal(form.outputDir)}>
              <FolderOpen size={14}/> 打开目录
            </button>
          </div>
        </div>
        <button className="primary-button studio-submit" type="button" disabled={submitting}
          onClick={() => void onSubmit()}>
          <Play size={17} fill="currentColor" aria-hidden />
          {submitting ? "正在提交…" : "开始合成"}
        </button>
      </aside>
      {dialog === "parameters" && <StudioDialog title="声音与输出参数" onClose={() => setDialog(null)}>
        <div className="studio-params">
          <Inspector form={form} outputFormatOptions={outputFormats} selectedVoice={selectedVoice} onFormChange={onFormChange}/>
          <button className="ghost-button" type="button" onClick={() => onFormChange(current => ({
            ...current, rate: 1, pitch: 0, volume: 1, style: "default", styleDegree: 1,
          }))}><RotateCcw size={15}/> 恢复默认声音</button>
        </div>
      </StudioDialog>}
      {dialog === "preflight" && <StudioDialog title="提交预检" onClose={() => setDialog(null)}>
        <PreflightSummary account={selectedAccount} accountHealth={accountHealth} accountUsage={accountUsage}
          form={form} preflight={preflight}/>
      </StudioDialog>}
    </div>
  );
}
