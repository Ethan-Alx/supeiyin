const isTauri = () => "__TAURI_INTERNALS__" in window;

type DesktopRuntimeConfig = {
  apiBaseUrl: string;
  sessionToken: string;
  pipeName?: string;
  version: string;
  updateCapability?: {
    enabled: boolean;
    reason?: string | null;
  };
};

export type SidecarPipeResponse = {
  status: number;
  headers: Record<string, string>;
  body: string;
};

export type LocalServiceDiagnostic = {
  processAlive: boolean;
  listeningIdentity: boolean;
  tcpConnected: boolean;
  authenticatedHttp: boolean;
  namedPipeResponsive: boolean;
  failureStage: "lock" | "process" | "bind" | "tcp_connect" | "application_response" | "ready";
  detail: string;
  port?: number | null;
};

export async function getAppVersion(fallback: string): Promise<string> {
  if (!isTauri()) return fallback;
  const { getVersion } = await import("@tauri-apps/api/app");
  return getVersion();
}

export async function pickInputFile(currentPath?: string): Promise<string | null> {
  if (!isTauri()) {
    return window.prompt("输入稿件文件路径", currentPath ?? "");
  }
  const { open } = await import("@tauri-apps/plugin-dialog");
  const selected = await open({
    title: "选择稿件文件",
    multiple: false,
    defaultPath: currentPath || undefined,
    filters: [
      {
        name: "稿件文件",
        extensions: ["txt", "docx", "md", "ssml"]
      }
    ]
  });
  return Array.isArray(selected) ? (selected[0] ?? null) : selected;
}

export async function pickAudioFile(currentPath?: string): Promise<string | null> {
  if (!isTauri()) {
    return window.prompt("输入音频文件路径", currentPath ?? "");
  }
  const { open } = await import("@tauri-apps/plugin-dialog");
  const selected = await open({
    title: "选择音频文件",
    multiple: false,
    defaultPath: currentPath || undefined,
    filters: [
      {
        name: "音频文件",
        extensions: ["mp3", "wav", "m4a", "aac", "flac"]
      }
    ]
  });
  return Array.isArray(selected) ? (selected[0] ?? null) : selected;
}

export async function pickOutputDirectory(currentPath?: string): Promise<string | null> {
  if (!isTauri()) {
    return window.prompt("输入输出文件夹路径", currentPath ?? "");
  }
  const { open } = await import("@tauri-apps/plugin-dialog");
  const selected = await open({
    title: "选择输出文件夹",
    multiple: false,
    directory: true,
    defaultPath: currentPath || undefined
  });
  return Array.isArray(selected) ? (selected[0] ?? null) : selected;
}

export async function pickSubtitleBundle(currentPath: string, directory: boolean): Promise<string | null> {
  const title = directory ? "选择配音结果目录" : "选择配音结果 ZIP";
  if (!isTauri()) return window.prompt(title, currentPath);
  const { open } = await import("@tauri-apps/plugin-dialog");
  const selected = await open({
    title, directory, multiple: false, defaultPath: currentPath || undefined,
    ...(directory ? {} : { filters: [{ name: "配音结果压缩包", extensions: ["zip"] }] }),
  });
  return Array.isArray(selected) ? (selected[0] ?? null) : selected;
}

export async function pickArtifactSavePath(currentPath?: string): Promise<string | null> {
  if (!isTauri()) {
    return window.prompt("输入新的音频或字幕文件路径", currentPath ?? "");
  }
  const { save } = await import("@tauri-apps/plugin-dialog");
  return await save({
    title: "将已完成产物另存为",
    defaultPath: currentPath || undefined,
    filters: [{ name: "当前文件格式", extensions: [currentPath?.split(".").pop() || "srt"] }]
  });
}

export async function openPath(path?: string | null): Promise<void> {
  if (!path) return;
  if (!isTauri()) {
    window.open(`file:///${path.replaceAll("\\", "/")}`, "_blank");
    return;
  }
  const { invoke } = await import("@tauri-apps/api/core");
  await invoke("open_local_path", { path });
}

export async function revealPath(path?: string | null): Promise<void> {
  if (!path) return;
  if (!isTauri()) {
    await openPath(path);
    return;
  }
  const { invoke } = await import("@tauri-apps/api/core");
  await invoke("reveal_local_path", { path });
}

export async function restartLocalService(): Promise<DesktopRuntimeConfig> {
  if (!isTauri()) {
    throw new Error("本地服务重启仅在桌面版可用");
  }
  const { invoke } = await import("@tauri-apps/api/core");
  const runtime = await invoke<DesktopRuntimeConfig>("restart_local_service");
  (
    window as Window & {
      __SUPEIYIN_RUNTIME__?: DesktopRuntimeConfig;
    }
  ).__SUPEIYIN_RUNTIME__ = runtime;
  window.dispatchEvent(new Event("supeiyin-runtime-ready"));
  return runtime;
}

export async function prepareLocalServiceForUpdate(): Promise<void> {
  if (!isTauri()) return;
  const { invoke } = await import("@tauri-apps/api/core");
  await invoke("prepare_local_service_for_update");
}

export async function diagnoseLocalService(): Promise<LocalServiceDiagnostic | null> {
  if (!isTauri()) return null;
  const { invoke } = await import("@tauri-apps/api/core");
  return invoke<LocalServiceDiagnostic>("diagnose_local_service");
}

/**
 * Send one already-authenticated API request through the sidecar's named
 * pipe. The sidecar forwards it through the same FastAPI app, so this is a
 * transport fallback only and does not duplicate business logic.
 */
export async function requestSidecarViaPipe(
  method: string,
  path: string,
  body?: string
): Promise<SidecarPipeResponse> {
  if (!isTauri()) {
    throw new Error("named-pipe transport is only available in the desktop app");
  }
  const { invoke } = await import("@tauri-apps/api/core");
  return invoke<SidecarPipeResponse>("sidecar_request", {
    request: { method, path, body: body ?? null }
  });
}

export async function requestNotificationAccess(): Promise<boolean> {
  if (isTauri()) return true;
  if (!("Notification" in window)) return false;
  if (Notification.permission === "granted") return true;
  return (await Notification.requestPermission()) === "granted";
}

export async function sendTaskNotification(
  title: string,
  body: string,
  isError = false
): Promise<boolean> {
  if (isTauri()) {
    const { getCurrentWindow, ProgressBarStatus, UserAttentionType } = await import(
      "@tauri-apps/api/window"
    );
    const currentWindow = getCurrentWindow();
    const results = await Promise.allSettled([
      currentWindow.requestUserAttention(UserAttentionType.Critical),
      currentWindow.setProgressBar({
        status: isError ? ProgressBarStatus.Error : ProgressBarStatus.Normal,
        progress: 100
      })
    ]);
    return results.some((result) => result.status === "fulfilled");
  }
  if (!(await requestNotificationAccess())) return false;
  new Notification(title, { body });
  return true;
}

export async function clearTaskNotification(): Promise<void> {
  if (!isTauri()) return;
  const { getCurrentWindow, ProgressBarStatus } = await import("@tauri-apps/api/window");
  const currentWindow = getCurrentWindow();
  await Promise.allSettled([
    currentWindow.requestUserAttention(null),
    currentWindow.setProgressBar({ status: ProgressBarStatus.None, progress: 0 })
  ]);
}
