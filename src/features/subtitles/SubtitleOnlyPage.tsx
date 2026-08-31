import { FileAudio2, FileText, FolderOpen, Play, RefreshCw } from "lucide-react";
import type { Dispatch, SetStateAction } from "react";

import type { TtsJob } from "../../types";
import { desktopFileDropHelpText } from "../../fileDrop";
import { TaskList } from "../tasks/TaskCenter";
import type { JobAction } from "../tasks/taskUtils";

export interface SubtitleOnlyFormState {
  displayName: string;
  audioPath: string;
  inputPath: string;
  inputText: string;
  outputDir: string;
  language: string;
}

export function SubtitleOnlyPage({
  form,
  jobs,
  jobsTotal,
  languageOptions,
  queuedCount,
  runningCount,
  selectedJobId,
  submitting,
  onChooseAudio,
  onChooseInput,
  onChooseOutput,
  onDeleteJob,
  onFormChange,
  onRefreshJobs,
  onReveal,
  onSelectJob,
  onSubmit,
  onUpdateJob,
}: {
  form: SubtitleOnlyFormState;
  jobs: TtsJob[];
  jobsTotal: number;
  languageOptions: { value: string; label: string }[];
  queuedCount: number;
  runningCount: number;
  selectedJobId: string;
  submitting: boolean;
  onChooseAudio: () => Promise<void>;
  onChooseInput: () => Promise<void>;
  onChooseOutput: () => Promise<void>;
  onDeleteJob: (jobId: string) => Promise<void>;
  onFormChange: Dispatch<SetStateAction<SubtitleOnlyFormState>>;
  onRefreshJobs: () => Promise<void>;
  onReveal: (path?: string | null) => Promise<void>;
  onSelectJob: (jobId: string) => void;
  onSubmit: () => Promise<void>;
  onUpdateJob: (jobId: string, action: JobAction) => Promise<void>;
}) {
  return (
    <div className="subtitle-page-grid">
      <section className="workspace-panel task-panel subtitle-only-panel">
        <div className="panel-title-row">
          <div>
            <h1>仅匹配字幕</h1>
            <p>选择已有音频和原稿，只生成 SRT，不调用 Azure，也不消耗配音字符。</p>
          </div>
          <button
            className="ghost-button"
            onClick={() => void onRefreshJobs()}
            type="button"
          >
            <RefreshCw size={17} aria-hidden />
            刷新
          </button>
        </div>

        <div className="form-grid subtitle-only-form">
          <label className="field span-2 file-drop-zone" data-file-drop-slot="subtitle-audio">
            <span>音频文件</span>
            <div className="input-row">
              <FileAudio2 size={18} aria-hidden />
              <input
                value={form.audioPath}
                onChange={(event) =>
                  onFormChange((current) => ({
                    ...current,
                    audioPath: event.target.value,
                  }))
                }
                placeholder="选择 .mp3 / .wav / .m4a / .aac / .flac"
              />
              <button onClick={() => void onChooseAudio()} type="button">
                浏览
              </button>
            </div>
            <small className="file-drop-help">{desktopFileDropHelpText()}</small>
          </label>

          <label className="field span-2 file-drop-zone" data-file-drop-slot="subtitle-manuscript">
            <span>原稿文件</span>
            <div className="input-row">
              <FileText size={18} aria-hidden />
              <input
                value={form.inputPath}
                onChange={(event) =>
                  onFormChange((current) => ({
                    ...current,
                    inputPath: event.target.value,
                    inputText: "",
                  }))
                }
                placeholder="选择 .txt / .docx / .ssml / .md"
              />
              <button onClick={() => void onChooseInput()} type="button">
                浏览
              </button>
            </div>
            <small className="file-drop-help">{desktopFileDropHelpText()}</small>
          </label>

          <details className="optional-field span-2" open={form.inputText.trim() ? true : undefined}>
            <summary>
              <span>直接粘贴原稿（可选）</span>
              <small>
                {form.inputText.length.toLocaleString()} 字
                {form.inputText.trim() ? " · 将优先使用粘贴内容" : " · 文件用户可保持折叠"}
              </small>
            </summary>
            <label className="field manuscript-text-field">
              <textarea
                maxLength={2_000_000}
                value={form.inputText}
                onChange={(event) =>
                  onFormChange((current) => ({
                    ...current,
                    inputText: event.target.value,
                  }))
                }
                placeholder="可粘贴完整原文。这里有内容时优先使用粘贴原稿，不读取上方文件。"
              />
            </label>
          </details>

          <label className="field">
            <span>任务名称</span>
            <input
              value={form.displayName}
              onChange={(event) =>
                onFormChange((current) => ({
                  ...current,
                  displayName: event.target.value,
                }))
              }
              placeholder="默认使用音频文件名"
            />
          </label>

          <label className="field">
            <span>语言</span>
            <select
              value={form.language}
              onChange={(event) =>
                onFormChange((current) => ({
                  ...current,
                  language: event.target.value,
                }))
              }
            >
              {languageOptions.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
          </label>

          <label className="field span-2">
            <span>输出文件夹</span>
            <div className="input-row">
              <FolderOpen size={18} aria-hidden />
              <input
                value={form.outputDir}
                onChange={(event) =>
                  onFormChange((current) => ({
                    ...current,
                    outputDir: event.target.value,
                  }))
                }
              />
              <button onClick={() => void onChooseOutput()} type="button">
                选择
              </button>
            </div>
          </label>
        </div>

        <div className="action-row">
          <button
            className="primary-button"
            disabled={submitting}
            onClick={() => void onSubmit()}
            type="button"
          >
            <Play size={18} fill="currentColor" aria-hidden />
            {submitting ? "正在提交…" : "开始匹配字幕"}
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

        <div className="subtitle-only-note">
          <strong>运行逻辑</strong>
          <span>
            软件会用本地 forced alignment 按原稿匹配音频时间，输出 SRT；如果环境缺失，会先自动准备字幕运行环境。
          </span>
        </div>
      </section>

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
