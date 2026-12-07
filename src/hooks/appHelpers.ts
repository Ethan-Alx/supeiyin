import type { SubtitleOnlyFormState } from "../features/subtitles/SubtitleOnlyPage";
import type { WorkbenchFormState } from "../features/workbench/WorkbenchForm";
import { readWorkbenchPreferences } from "../preferences";
import type { TtsJob } from "../types";

export const FAVORITE_VOICES_KEY = "supeiyin.favoriteVoices.v1";
export const SIDEBAR_COLLAPSED_KEY = "supeiyin.sidebarCollapsed.v1";

export type ResourceLoadState =
  | "loading_local"
  | "local_loaded"
  | "azure_validating"
  | "azure_ready"
  | "azure_error";

export interface PendingSubmission {
  fingerprint: string;
  requestId: string;
}

export function subtitleBundleInputKey(form: SubtitleOnlyFormState): string {
  return JSON.stringify([form.bundlePath.trim(), form.inputPath.trim(), form.inputText]);
}

export function clientRequestIdFor(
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

export function resourceLoadStatusLabel(state: ResourceLoadState): string {
  if (state === "loading_local") return "正在读取本地账号和音色缓存";
  if (state === "azure_validating") return "本地账号和缓存已加载 · Azure 正在验证";
  if (state === "azure_ready") return "本地账号和缓存已加载 · Azure 已验证";
  if (state === "azure_error") return "本地账号和缓存已加载 · Azure 验证失败";
  return "本地账号和缓存已加载";
}

export function previewTextFor(locale: string): string {
  if (locale.toLowerCase().startsWith("zh")) {
    return "这是速配音的音色试听，用于确认声音、语速和音调是否合适。";
  }
  if (locale.toLowerCase().startsWith("es")) {
    return "Esta es una breve prueba de voz para confirmar el tono y la velocidad.";
  }
  if (locale.toLowerCase().startsWith("de")) {
    return "Dies ist eine kurze Stimmprobe zur Prüfung von Klang und Sprechtempo.";
  }
  if (locale.toLowerCase().startsWith("ja")) {
    return "これは音声と話す速さを確認するための短い試聴サンプルです。";
  }
  if (locale.toLowerCase().startsWith("ko")) {
    return "음색과 말하는 속도를 확인하기 위한 짧은 미리듣기입니다.";
  }
  return "This is a short voice preview to check tone, pacing, and clarity.";
}

export function readFavoriteVoices(): Set<string> {
  try {
    const raw = window.localStorage.getItem(FAVORITE_VOICES_KEY);
    if (!raw) return new Set();
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed)
      ? new Set(parsed.filter((item): item is string => typeof item === "string"))
      : new Set();
  } catch {
    return new Set();
  }
}

export function initialWorkbenchForm(): WorkbenchFormState {
  const saved = readWorkbenchPreferences();
  return {
    ...saved,
    displayName: "",
    inputPath: "",
    inputText: "",
    previewText: "",
  };
}

export function mergeJobPreservingDetail(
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
    subtitle_quality:
      incomingJob.subtitle_quality === undefined
        ? currentJob.subtitle_quality
        : incomingJob.subtitle_quality === null
          ? null
          : Array.isArray(currentJob.chunk_summaries)
            ? { ...incomingJob.subtitle_quality, ...currentJob.subtitle_quality }
            : { ...currentJob.subtitle_quality, ...incomingJob.subtitle_quality },
    audio_artifact:
      incomingJob.audio_artifact === undefined
        ? currentJob.audio_artifact
        : incomingJob.audio_artifact
          ? { ...currentJob.audio_artifact, ...incomingJob.audio_artifact }
          : undefined,
    subtitle_artifact:
      incomingJob.subtitle_artifact === undefined
        ? currentJob.subtitle_artifact
        : incomingJob.subtitle_artifact
          ? { ...currentJob.subtitle_artifact, ...incomingJob.subtitle_artifact }
          : undefined,
  };
}

export function mergeJobs(current: TtsJob[], incoming: TtsJob[]): TtsJob[] {
  const merged = new Map(current.map((job) => [job.id, job]));
  for (const job of incoming) {
    merged.set(job.id, mergeJobPreservingDetail(merged.get(job.id), job));
  }
  return [...merged.values()];
}
