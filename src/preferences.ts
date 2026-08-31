export interface UserPreferences {
  pollIntervalSeconds: number;
  notificationsEnabled: boolean;
  taskDetailOpenByDefault: boolean;
}

export const USER_PREFERENCES_KEY = "supeiyin.userPreferences.v1";
export const WORKBENCH_PREFERENCES_KEY = "supeiyin.workbenchPreferences.v1";

export interface WorkbenchPreferences {
  outputDir: string;
  accountId: string;
  language: string;
  voice: string;
  mode: "rest" | "batch";
  outputFormat:
    | "audio-24khz-160kbitrate-mono-mp3"
    | "audio-24khz-96kbitrate-mono-mp3"
    | "riff-24khz-16bit-mono-pcm";
  rate: number;
  pitch: number;
  volume: number;
  style: string;
  styleDegree: number;
  subtitles: boolean;
  cleanWhitespace: boolean;
}

const defaultWorkbenchPreferences: WorkbenchPreferences = {
  outputDir: "D:\\速配音输出",
  accountId: "",
  language: "zh-CN",
  voice: "zh-CN-XiaoqiuNeural",
  mode: "batch",
  outputFormat: "audio-24khz-160kbitrate-mono-mp3",
  rate: 1,
  pitch: 0,
  volume: 1,
  style: "default",
  styleDegree: 1,
  subtitles: true,
  cleanWhitespace: false,
};

const outputFormats = new Set<WorkbenchPreferences["outputFormat"]>([
  "audio-24khz-160kbitrate-mono-mp3",
  "audio-24khz-96kbitrate-mono-mp3",
  "riff-24khz-16bit-mono-pcm",
]);

export const defaultUserPreferences: UserPreferences = {
  pollIntervalSeconds: 2.5,
  notificationsEnabled: true,
  taskDetailOpenByDefault: true
};

function clamp(value: number, min: number, max: number): number {
  if (!Number.isFinite(value)) return min;
  return Math.min(max, Math.max(min, value));
}

export function normalizeUserPreferences(value: Partial<UserPreferences> | null | undefined): UserPreferences {
  return {
    pollIntervalSeconds: clamp(
      Number(value?.pollIntervalSeconds ?? defaultUserPreferences.pollIntervalSeconds),
      1.5,
      15,
    ),
    notificationsEnabled:
      typeof value?.notificationsEnabled === "boolean"
        ? value.notificationsEnabled
        : defaultUserPreferences.notificationsEnabled,
    taskDetailOpenByDefault:
      typeof value?.taskDetailOpenByDefault === "boolean"
        ? value.taskDetailOpenByDefault
        : defaultUserPreferences.taskDetailOpenByDefault
  };
}

export function readUserPreferences(): UserPreferences {
  try {
    const raw = window.localStorage.getItem(USER_PREFERENCES_KEY);
    return normalizeUserPreferences(raw ? (JSON.parse(raw) as Partial<UserPreferences>) : null);
  } catch {
    return defaultUserPreferences;
  }
}

export function writeUserPreferences(value: UserPreferences): UserPreferences {
  const normalized = normalizeUserPreferences(value);
  window.localStorage.setItem(USER_PREFERENCES_KEY, JSON.stringify(normalized));
  return normalized;
}

function safeText(value: unknown, fallback: string, maxLength = 1_024): string {
  return typeof value === "string" && value.length <= maxLength ? value : fallback;
}

export function normalizeWorkbenchPreferences(
  value: Partial<WorkbenchPreferences> | null | undefined,
): WorkbenchPreferences {
  const outputFormat = value?.outputFormat;
  return {
    outputDir: safeText(value?.outputDir, defaultWorkbenchPreferences.outputDir),
    accountId: safeText(value?.accountId, "", 180),
    language: safeText(value?.language, defaultWorkbenchPreferences.language, 20),
    voice: safeText(value?.voice, defaultWorkbenchPreferences.voice, 180),
    mode: value?.mode === "rest" || value?.mode === "batch"
      ? value.mode
      : defaultWorkbenchPreferences.mode,
    outputFormat: outputFormat && outputFormats.has(outputFormat)
      ? outputFormat
      : defaultWorkbenchPreferences.outputFormat,
    rate: clamp(Number(value?.rate ?? 1), 0.5, 2),
    pitch: clamp(Number(value?.pitch ?? 0), -50, 50),
    volume: clamp(Number(value?.volume ?? 1), 0.1, 2),
    style: safeText(value?.style, "default", 100),
    styleDegree: clamp(Number(value?.styleDegree ?? 1), 0.01, 2),
    subtitles:
      typeof value?.subtitles === "boolean" ? value.subtitles : true,
    cleanWhitespace:
      typeof value?.cleanWhitespace === "boolean"
        ? value.cleanWhitespace
        : false,
  };
}

export function readWorkbenchPreferences(): WorkbenchPreferences {
  try {
    const raw = window.localStorage.getItem(WORKBENCH_PREFERENCES_KEY);
    return normalizeWorkbenchPreferences(
      raw ? (JSON.parse(raw) as Partial<WorkbenchPreferences>) : null,
    );
  } catch {
    return defaultWorkbenchPreferences;
  }
}

export function writeWorkbenchPreferences(
  value: WorkbenchPreferences,
): WorkbenchPreferences {
  const normalized = normalizeWorkbenchPreferences(value);
  window.localStorage.setItem(
    WORKBENCH_PREFERENCES_KEY,
    JSON.stringify(normalized),
  );
  return normalized;
}
