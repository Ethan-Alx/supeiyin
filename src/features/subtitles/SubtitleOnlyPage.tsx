import { FileAudio2, FileText, FolderOpen, Play, RefreshCw } from "lucide-react";
import type { Dispatch, SetStateAction } from "react";

import type { SubtitleBundlePreview, TtsJob } from "../../types";
import { desktopFileDropHelpText } from "../../fileDrop";
import { TaskList } from "../tasks/TaskCenter";
import type { JobAction } from "../tasks/taskUtils";

export interface SubtitleOnlyFormState {
  importMode: "audio" | "bundle";
  bundlePath: string;
  bundleEntryId: string;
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
  bundlePreview,
  previewingBundle,
  onPreviewBundle,
  onChooseBundle,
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
  bundlePreview: SubtitleBundlePreview | null;
  previewingBundle: boolean;
  onPreviewBundle: () => Promise<void>;
  onChooseBundle: (directory: boolean) => Promise<void>;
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
  const bundleMode = form.importMode === "bundle";
  const selectedEntry = bundlePreview?.entries.find((entry) => entry.entry_id === form.bundleEntryId);
  return (
    <div className="subtitle-page-grid">
      <section className="workspace-panel task-panel subtitle-only-panel">
        <div className="panel-title-row">
          <div>
            <h1>仅匹配字幕</h1>
            <p>可拖入网站下载的 ZIP，直接使用词时间生成字幕；也可导入音频与原稿。</p>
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
          <label className="field span-2">
            <span>输入方式</span>
            <select value={form.importMode} onChange={(event) => onFormChange((current) => ({
              ...current, importMode: event.target.value as "audio" | "bundle",
            }))}>
              <option value="audio">已有音频与原稿</option>
              <option value="bundle">配音结果包（复用时间数据）</option>
            </select>
          </label>
          {bundleMode ? <>
            <label className="field span-2 file-drop-zone" data-file-drop-slot="subtitle-bundle">
              <span>结果包目录或 ZIP</span>
              <div className="input-row subtitle-bundle-path">
                <input value={form.bundlePath} placeholder="包含 summary、音频和时间边界的结果包"
                  onChange={(event) => onFormChange((current) => ({ ...current, bundlePath: event.target.value }))} />
                <button type="button" onClick={() => void onChooseBundle(true)}>选目录</button>
                <button type="button" onClick={() => void onChooseBundle(false)}>选 ZIP</button>
              </div>
            </label>
            <div className="field span-2">
              <button type="button" className="secondary-button" disabled={previewingBundle || !form.bundlePath.trim()}
                onClick={() => void onPreviewBundle()}>{previewingBundle ? "正在预检…" : "预检结果包"}</button>
              <small>先检查文件配对与文稿来源，再选择一项生成字幕。</small>
            </div>
            {bundlePreview && <label className="field span-2">
              <span>选择配音结果</span>
              <select value={form.bundleEntryId} onChange={(event) => onFormChange((current) => ({
                ...current, bundleEntryId: event.target.value,
              }))}>
                <option value="">请选择一项</option>
                {bundlePreview.entries.map((entry) => <option key={entry.entry_id} value={entry.entry_id}>
                  {entry.audio_name} · {(entry.duration_ms / 60000).toFixed(1)} 分钟
                </option>)}
              </select>
            </label>}
            {selectedEntry && <div className="subtitle-bundle-preview span-2" aria-live="polite">
              <strong>{selectedEntry.audio_name}</strong>
              <p>原文来源：{selectedEntry.source_origin === "user_source" ? "你提供的原稿" : selectedEntry.source_origin === "source_required" ? "需要提供原稿" : "合成时提交的文稿"}</p>
              <p>{selectedEntry.source_preview || "请在下方选择或粘贴原稿，然后重新预检。"}</p>
              <small>{selectedEntry.source_characters.toLocaleString()} 字 · 词级时间 {selectedEntry.word_count.toLocaleString()} 条 · 句级时间 {selectedEntry.sentence_count.toLocaleString()} 条</small>
              {selectedEntry.issues.map((issue) => <p role="status" key={issue}>{issue}</p>)}
              <p>生成时会再次校验原文和时间数据；请核对文稿与音频是否对应。</p>
            </div>}
          </> : <label className="field span-2 file-drop-zone" data-file-drop-slot="subtitle-audio">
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
          </label>}

          <label className="field span-2 file-drop-zone" data-file-drop-slot="subtitle-manuscript">
            <span>{bundleMode ? "原稿文件（可选，优先使用）" : "原稿文件"}</span>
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
            disabled={submitting || (bundleMode && !selectedEntry?.can_relayout)}
            onClick={() => void onSubmit()}
            type="button"
          >
            <Play size={18} fill="currentColor" aria-hidden />
            {submitting ? "正在提交…" : bundleMode ? "使用时间数据生成字幕" : "开始匹配字幕"}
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
          <strong>字幕生成方式</strong>
          <span>
            {bundleMode ? "复用结果包里的词级时间完成断句和排版，经过质量检查后保存字幕。修改结果包或原稿后需要重新预检。"
              : "软件会在本地按原稿匹配音频时间；首次使用可能需要准备字幕运行环境。"}
          </span>
        </div>
      </section>

      <TaskList
        compact
        subtitleMode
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
