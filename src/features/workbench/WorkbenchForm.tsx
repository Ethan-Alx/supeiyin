import { FileText, FolderOpen, Search, Volume2 } from "lucide-react";
import { useEffect, useState, type Dispatch, type SetStateAction } from "react";

import { accountHealthPresentation, safeStyleForVoice, styleOptionsForVoice, voiceCapabilities } from "../../jobForm";
import type {
  AccountUsageSummary,
  AzureAccount,
  AzureVoice,
  JobPreflightResult,
  TtsMode,
} from "../../types";
import { desktopFileDropHelpText } from "../../fileDrop";
import { languageLabel, voiceModelGroup } from "../voices/voiceUtils";

export const PREVIEW_TEXT_LIMIT = 200;

export const outputFormats = [
  { value: "audio-24khz-160kbitrate-mono-mp3", label: "MP3 24kHz 160kbps" },
  { value: "audio-24khz-96kbitrate-mono-mp3", label: "MP3 24kHz 96kbps" },
  { value: "riff-24khz-16bit-mono-pcm", label: "WAV 24kHz PCM" }
] as const;

type OutputFormatOption = (typeof outputFormats)[number];

export interface WorkbenchFormState {
  displayName: string;
  inputPath: string;
  inputText: string;
  outputDir: string;
  accountId: string;
  language: string;
  voice: string;
  mode: TtsMode;
  outputFormat: OutputFormatOption["value"];
  rate: number;
  pitch: number;
  volume: number;
  style: string;
  styleDegree: number;
  subtitles: boolean;
  previewText: string;
  cleanWhitespace: boolean;
}

export function JobForm({
  accounts,
  form,
  languageOptions,
  selectedAccount: _selectedAccount,
  voices,
  onChooseInput,
  onChooseOutput,
  onFormChange,
  onOpenVoices,
  onPreviewVoice
}: {
  accounts: AzureAccount[];
  form: WorkbenchFormState;
  languageOptions: { value: string; label: string }[];
  selectedAccount?: AzureAccount;
  voices: AzureVoice[];
  onChooseInput: () => Promise<void>;
  onChooseOutput: () => Promise<void>;
  onFormChange: Dispatch<SetStateAction<WorkbenchFormState>>;
  onOpenVoices: () => void;
  onPreviewVoice: () => void;
}) {
  const activeVoice = voices.find((voice) => voice.short_name === form.voice);
  const activeCapabilities = voiceCapabilities(form.voice);
  return (
    <div className="form-grid">
      <label className="field span-2 file-drop-zone" data-file-drop-slot="synthesis-manuscript">
        <span>稿件文件</span>
        <div className="input-row">
          <FileText size={18} aria-hidden />
          <input
            value={form.inputPath}
            onChange={(event) =>
              onFormChange((current) => ({ ...current, inputPath: event.target.value }))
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
          <span>直接粘贴文稿（可选）</span>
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
                inputText: event.target.value
              }))
            }
            placeholder="可直接粘贴完整原文。这里有内容时优先使用粘贴文稿，不读取上方文件。"
          />
        </label>
      </details>

      <label className="field">
        <span>任务名称</span>
        <input
          value={form.displayName}
          onChange={(event) =>
            onFormChange((current) => ({ ...current, displayName: event.target.value }))
          }
          placeholder="默认使用文件名"
        />
      </label>

      <label className="field">
        <span>Azure 账号</span>
        <select
          value={form.accountId}
          onChange={(event) =>
            onFormChange((current) => ({ ...current, accountId: event.target.value }))
          }
        >
          {accounts.length === 0 && <option value="">请先添加账号</option>}
          {accounts.map((account) => (
            <option key={account.id} value={account.id}>
              {account.display_name}
            </option>
          ))}
        </select>
      </label>

      <label className="field">
        <span>语言</span>
        <select
          value={form.language}
          onChange={(event) => {
            const language = event.target.value;
            const nextVoice = voices.find((voice) => voice.locale === language);
            onFormChange((current) => ({
              ...current,
              language,
              voice: nextVoice?.short_name ?? current.voice,
              style: safeStyleForVoice(current.style, nextVoice?.styles)
            }));
          }}
        >
          {languageOptions.map((option) => (
            <option key={option.value} value={option.value}>
              {option.label}
            </option>
          ))}
        </select>
      </label>

      <label className="field span-2">
        <span>音色</span>
        <select
          value={form.voice}
          onChange={(event) => {
            const nextVoice = voices.find((voice) => voice.short_name === event.target.value);
            onFormChange((current) => ({
              ...current,
              voice: event.target.value,
              language: nextVoice?.locale ?? current.language,
              style: safeStyleForVoice(current.style, nextVoice?.styles)
            }));
          }}
        >
          {voices.length === 0 && <option value={form.voice}>{form.voice}</option>}
          {voices.map((voice) => (
            <option key={voice.short_name} value={voice.short_name}>
              {voice.short_name}（{voice.local_name || voice.locale} / {voice.voice_type}）
            </option>
          ))}
        </select>
      </label>

      <div className="voice-picker-summary span-2">
        <div>
          <strong>{activeVoice?.local_name || form.voice}</strong>
          <span>
            {activeVoice
              ? `${languageLabel(activeVoice.locale)} · ${activeVoice.gender} · ${voiceModelGroup(activeVoice)}`
              : "可在音色中心搜索、筛选和收藏常用音色"}
          </span>
        </div>
        <div className="voice-summary-actions">
          <button className="ghost-button" onClick={onPreviewVoice} type="button">
            <Volume2 size={16} aria-hidden />
            试听
          </button>
          <button className="ghost-button" onClick={onOpenVoices} type="button">
            <Search size={16} aria-hidden />
            音色中心
          </button>
        </div>
      </div>

      <div className="field">
        <span>模式</span>
        <div className="segmented">
          <button
            className={form.mode === "rest" ? "selected" : ""}
            onClick={() => onFormChange((current) => ({ ...current, mode: "rest" }))}
            type="button"
          >
            REST
          </button>
          <button
            className={form.mode === "batch" ? "selected" : ""}
            disabled={!activeCapabilities.supportsBatch}
            onClick={() => onFormChange((current) => ({ ...current, mode: "batch" }))}
            title={
              activeCapabilities.supportsBatch
                ? "Azure Batch 长文合成"
                : `${activeCapabilities.voiceFamily} 音色仅支持实时 REST`
            }
            type="button"
          >
            Batch
          </button>
        </div>
        {!activeCapabilities.supportsBatch && (
          <small className="field-warning">
            {activeCapabilities.voiceFamily} 音色仅支持实时 REST，不能提交 Batch。
          </small>
        )}
        {activeCapabilities.batchState === "experimental" && (
          <small className="field-hint">
            Batch（实验）：当前 region/音色会自动探测；若 Azure 返回不支持，将记住该组合并提示切 REST。
          </small>
        )}
      </div>

      <label className="field">
        <span>输出文件夹</span>
        <div className="input-row">
          <FolderOpen size={18} aria-hidden />
          <input
            value={form.outputDir}
            onChange={(event) =>
              onFormChange((current) => ({ ...current, outputDir: event.target.value }))
            }
          />
          <button onClick={() => void onChooseOutput()} type="button">
            选择
          </button>
        </div>
      </label>
    </div>
  );
}

export function PreflightSummary({
  account,
  accountHealth,
  accountUsage,
  form,
  preflight
}: {
  account?: AzureAccount;
  accountHealth: ReturnType<typeof accountHealthPresentation>;
  accountUsage: AccountUsageSummary | null;
  form: WorkbenchFormState;
  preflight: JobPreflightResult | null;
}) {
  const capabilities = voiceCapabilities(form.voice);
  const todayUsed = accountUsage?.today_billable_characters ?? 0;
  const todayLimit = accountUsage?.daily_critical_threshold ?? 1_000_000;
  const projectedToday = todayUsed + (preflight?.estimated_billable_characters ?? 0);
  const dailyTone =
    projectedToday >= todayLimit
      ? "danger"
      : projectedToday >= (accountUsage?.daily_warning_threshold ?? 800_000)
        ? "warning"
        : "ok";
  const estimatedText = preflight
    ? `原始 ${preflight.raw_text_characters.toLocaleString()}；清理后 ${preflight.cleaned_text_characters.toLocaleString()}；Azure 估算 ${preflight.estimated_billable_characters.toLocaleString()}`
    : form.inputPath
      ? "正在读取稿件并估算"
      : "未选择稿件";
  const modeRisk =
    form.mode === "batch" && capabilities.batchState === "experimental"
      ? `推荐 ${capabilities.recommendedMode.toUpperCase()}；Batch 实验：若 Azure 不返回 word boundary，会自动改用本地补字幕。`
      : form.mode === "batch" && !capabilities.supportsBatch
        ? "当前音色不支持 Batch，提交会被阻止。"
        : `推荐 ${capabilities.recommendedMode.toUpperCase()}；当前音色/模式组合可提交。`;
  const modeTone =
    form.mode === "batch" && !capabilities.supportsBatch
      ? "danger"
      : capabilities.batchState === "experimental"
        ? "warning"
        : "ok";
  const accountCheck = preflight?.checks?.account;
  const modeCheck = preflight?.checks?.voice_mode;
  const outputCheck = preflight?.checks?.output;
  const runtimeCheck = preflight?.checks?.subtitle_runtime;
  const transportCheck = preflight?.checks?.transport;
  const azureNetworkCheck = preflight?.checks?.azure_network;
  return (
    <details className="preflight-summary" aria-label="任务预检">
      <summary>
        <strong>提交预检</strong>
        <span className={account ? accountHealth.tone : "danger"}>
          {account ? accountHealth.label : "未配置账号"}
        </span>
        <span>{preflight ? `预计 ${preflight.estimated_billable_characters.toLocaleString()} 字符` : "等待稿件"}</span>
        <span className={modeTone}>{form.mode.toUpperCase()}</span>
      </summary>
      <div className="preflight-grid">
      <div className={`preflight-item ${accountCheck?.status ?? (account ? accountHealth.tone : "danger")}`}>
        <strong>账号</strong>
        <span>{accountCheck?.detail ?? (account ? accountHealth.label : "未配置账号")}</span>
      </div>
      <div className="preflight-item ok">
        <strong>预计消耗</strong>
        <span>
          {preflight
            ? `原始 ${preflight.raw_text_characters.toLocaleString()}；Azure 估算 ${preflight.estimated_billable_characters.toLocaleString()}`
            : estimatedText}
          <br />
          智能清理已移除；按原文提交和估算，避免影响语速、断句和字幕对齐
        </span>
      </div>
      <div className={`preflight-item ${dailyTone}`}>
        <strong>今日额度</strong>
        <span>
          今日已用 {todayUsed.toLocaleString()}；提交后预计{" "}
          {projectedToday.toLocaleString()} / {todayLimit.toLocaleString()}
          <br />
          {dailyTone === "danger"
            ? "将达到或超过每日 100 万提醒线，建议确认账号额度和任务必要性。"
            : dailyTone === "warning"
              ? "接近日提醒线，请注意当天重复提交和失败重试。"
              : "今日用量处于正常范围。"}
        </span>
      </div>
      <div className={`preflight-item ${modeCheck?.status ?? modeTone}`}>
        <strong>音色/模式</strong>
        <span>{modeCheck?.detail ?? modeRisk}</span>
      </div>
      <div className={`preflight-item ${outputCheck?.status ?? (form.outputDir.trim() ? "ok" : "danger")}`}>
        <strong>输出目录</strong>
        <span>{outputCheck?.detail ?? (form.outputDir.trim() ? "等待服务端校验" : "未选择输出目录")}</span>
      </div>
      <div className={`preflight-item ${runtimeCheck?.status ?? "warning"}`}>
        <strong>字幕资源</strong>
        <span>{runtimeCheck?.detail ?? "正在检查本地字幕环境"}</span>
      </div>
      <div className={`preflight-item ${transportCheck?.status ?? "unknown"}`}>
        <strong>本地传输</strong>
        <span>{transportCheck?.detail ?? "等待服务端检查"}</span>
      </div>
      <div className={`preflight-item ${azureNetworkCheck?.status ?? "unknown"}`}>
        <strong>Azure 网络</strong>
        <span>{azureNetworkCheck?.detail ?? "选择账号后检查 region 的 DNS/TLS/HTTP 路径"}</span>
      </div>
      {preflight?.source_qa_warnings?.length ? (
        <div className="preflight-item warning">
          <strong>源稿 QA</strong>
          <span>{preflight.source_qa_warnings.slice(0, 3).join("；")}</span>
        </div>
      ) : null}
      </div>
    </details>
  );
}

export function Inspector({
  form,
  outputFormatOptions,
  selectedVoice,
  onFormChange
}: {
  form: WorkbenchFormState;
  outputFormatOptions: readonly OutputFormatOption[];
  selectedVoice?: AzureVoice;
  onFormChange: Dispatch<SetStateAction<WorkbenchFormState>>;
}) {
  return (
    <>
      <label className="field compact">
        <span>输出格式</span>
        <select
          value={form.outputFormat}
          onChange={(event) =>
            onFormChange((current) => ({
              ...current,
              outputFormat: event.target.value as WorkbenchFormState["outputFormat"]
            }))
          }
        >
          {outputFormatOptions.map((option) => (
            <option key={option.value} value={option.value}>
              {option.label}
            </option>
          ))}
        </select>
      </label>
      <SliderField
        label="语速"
        min={0.5}
        max={2}
        step={0.01}
        suffix="x"
        value={form.rate}
        onChange={(value) => onFormChange((current) => ({ ...current, rate: value }))}
      />
      <SliderField
        label="音调"
        min={-50}
        max={50}
        step={1}
        suffix="Hz"
        value={form.pitch}
        onChange={(value) => onFormChange((current) => ({ ...current, pitch: value }))}
      />
      <SliderField
        label="音量"
        min={0.1}
        max={2}
        step={0.01}
        suffix="%"
        value={form.volume}
        onChange={(value) => onFormChange((current) => ({ ...current, volume: value }))}
        displayValue={Math.round(form.volume * 100)}
      />
      <label className="field compact">
        <span>风格</span>
        <select
          value={form.style}
          onChange={(event) =>
            onFormChange((current) => ({ ...current, style: event.target.value }))
          }
        >
          {styleOptionsForVoice(selectedVoice?.styles).map((style) => (
            <option key={style} value={style}>
              {style === "default" ? "通用" : style}
            </option>
          ))}
        </select>
      </label>
      <SliderField
        label="风格强度"
        min={0.01}
        max={2}
        step={0.01}
        value={form.styleDegree}
        onChange={(value) => onFormChange((current) => ({ ...current, styleDegree: value }))}
      />
      <details className="optional-field inspector-optional" open={form.previewText.trim() ? true : undefined}>
        <summary>
          <span>试听文本（可选）</span>
          <small>{form.previewText.length}/{PREVIEW_TEXT_LIMIT}</small>
        </summary>
        <label className="field preview-text-field">
          <textarea
            maxLength={PREVIEW_TEXT_LIMIT}
            value={form.previewText}
            onChange={(event) =>
              onFormChange((current) => ({
                ...current,
                previewText: event.target.value.slice(0, PREVIEW_TEXT_LIMIT)
              }))
            }
            placeholder="留空则使用当前语言的默认试听句。试听会调用 Azure 并消耗少量字符额度。"
          />
        </label>
      </details>
      <div className="divider" />
      <label className="check-row">
        <input
          checked={form.subtitles}
          onChange={(event) =>
            onFormChange((current) => ({ ...current, subtitles: event.target.checked }))
          }
          type="checkbox"
        />
        生成字幕（.srt）
      </label>
    </>
  );
}

interface SliderFieldProps {
  label: string;
  min: number;
  max: number;
  step: number;
  value: number;
  suffix?: string;
  displayValue?: number;
  onChange: (value: number) => void;
}

function SliderField({
  label,
  min,
  max,
  step,
  value,
  suffix = "",
  displayValue,
  onChange
}: SliderFieldProps) {
  const shownValue = displayValue ?? value;
  const inputMin = suffix === "%" ? min * 100 : min;
  const inputMax = suffix === "%" ? max * 100 : max;
  const inputStep = suffix === "%" ? step * 100 : step;
  const decimals = suffix === "%" || step >= 1 ? 0 : 2;
  const formattedShown = Number.isFinite(shownValue)
    ? Number(shownValue).toFixed(decimals)
    : Number(inputMin).toFixed(decimals);
  const [draft, setDraft] = useState(formattedShown);
  const [editing, setEditing] = useState(false);

  useEffect(() => {
    if (!editing) {
      setDraft(formattedShown);
    }
  }, [editing, formattedShown]);

  const commitText = (rawText: string) => {
    const trimmed = rawText.trim();
    if (!trimmed || trimmed === "-" || trimmed === "." || trimmed === "-.") {
      setDraft(formattedShown);
      return;
    }
    const parsed = Number(trimmed);
    if (!Number.isFinite(parsed)) {
      setDraft(formattedShown);
      return;
    }
    const bounded = Math.min(inputMax, Math.max(inputMin, parsed));
    onChange(suffix === "%" ? bounded / 100 : bounded);
    setDraft(bounded.toFixed(decimals));
  };
  return (
    <label className="slider-field">
      <span>{label}</span>
      <div className="slider-row">
        <input
          min={min}
          max={max}
          step={step}
          type="range"
          value={Number.isFinite(value) ? value : min}
          onChange={(event) => {
            const next = Number(event.target.value);
            if (Number.isFinite(next)) onChange(next);
          }}
        />
        <span className="slider-number">
          <input
            min={inputMin}
            max={inputMax}
            step={inputStep}
            type="number"
            value={editing ? draft : formattedShown}
            onFocus={() => {
              setEditing(true);
              setDraft(formattedShown);
            }}
            onChange={(event) => {
              const raw = event.target.value;
              setDraft(raw);
              const parsed = Number(raw);
              if (
                raw.trim() !== "" &&
                raw.trim() !== "-" &&
                Number.isFinite(parsed) &&
                parsed >= inputMin &&
                parsed <= inputMax
              ) {
                onChange(suffix === "%" ? parsed / 100 : parsed);
              }
            }}
            onBlur={() => {
              setEditing(false);
              commitText(draft);
            }}
          />
          <em>{suffix}</em>
        </span>
      </div>
    </label>
  );
}
