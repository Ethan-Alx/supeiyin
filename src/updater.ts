export interface DesktopUpdateInfo {
  supported: boolean;
  available: boolean;
  currentVersion?: string;
  version?: string;
  date?: string;
  notes?: string;
  reason?: string;
}

export interface DesktopUpdateCapability {
  enabled: boolean;
  reason?: string;
}

export interface DesktopUpdateProgress {
  phase: "started" | "downloading" | "finished" | "installing";
  downloadedBytes: number;
  totalBytes?: number;
}

export type DesktopUpdaterDownloadEvent =
  | { event: "Started"; contentLength?: number }
  | { event: "Progress"; chunkLength: number }
  | { event: "Finished" };

export interface DesktopUpdateTransaction {
  download: (
    onEvent: (event: DesktopUpdaterDownloadEvent) => void,
  ) => Promise<void>;
  prepareLocalService: () => Promise<void>;
  install: () => Promise<void>;
  restartLocalService: () => Promise<void>;
  relaunch: () => Promise<void>;
}

function isTauriDesktop(): boolean {
  return typeof window !== "undefined" && "__TAURI_INTERNALS__" in window;
}

export function desktopUpdateCapability(): DesktopUpdateCapability {
  if (!isTauriDesktop()) {
    return { enabled: false, reason: "浏览器预览不支持自动更新" };
  }
  const runtime = (
    window as Window & {
      __SUPEIYIN_RUNTIME__?: {
        updateCapability?: { enabled: boolean; reason?: string | null };
      };
    }
  ).__SUPEIYIN_RUNTIME__;
  const capability = runtime?.updateCapability;
  if (!capability?.enabled) {
    return {
      enabled: false,
      reason: capability?.reason ?? "当前安装包未配置自动更新",
    };
  }
  return { enabled: true };
}

export async function checkDesktopUpdate(): Promise<DesktopUpdateInfo> {
  const capability = desktopUpdateCapability();
  if (!capability.enabled) {
    return {
      supported: false,
      available: false,
      reason: capability.reason,
    };
  }
  const [{ check }, { getVersion }] = await Promise.all([
    import("@tauri-apps/plugin-updater"),
    import("@tauri-apps/api/app"),
  ]);
  const currentVersion = await getVersion();
  const update = await check();
  if (!update) {
    return { supported: true, available: false, currentVersion };
  }
  return {
    supported: true,
    available: true,
    currentVersion,
    version: update.version,
    date: update.date ?? undefined,
    notes: update.body ?? undefined,
  };
}

export async function executeDesktopUpdateTransaction(
  transaction: DesktopUpdateTransaction,
  onProgress: (progress: DesktopUpdateProgress) => void,
): Promise<void> {
  let downloadedBytes = 0;
  let totalBytes: number | undefined;
  await transaction.download((event) => {
    if (event.event === "Started") {
      totalBytes = event.contentLength;
      onProgress({ phase: "started", downloadedBytes, totalBytes });
      return;
    }
    if (event.event === "Progress") {
      downloadedBytes += event.chunkLength;
      onProgress({ phase: "downloading", downloadedBytes, totalBytes });
      return;
    }
    onProgress({ phase: "finished", downloadedBytes, totalBytes });
  });
  onProgress({ phase: "installing", downloadedBytes, totalBytes });
  try {
    await transaction.prepareLocalService();
    await transaction.install();
  } catch (error) {
    // Preparation can fail after the old Sidecar has already entered stopping.
    // The recovery attempt is therefore required for both preparation and
    // installer failures, while preserving the original actionable error.
    await transaction.restartLocalService().catch(() => undefined);
    throw error;
  }
  await transaction.relaunch();
}

export async function downloadInstallAndRelaunch(
  onProgress: (progress: DesktopUpdateProgress) => void,
): Promise<void> {
  const capability = desktopUpdateCapability();
  if (!capability.enabled) {
    throw new Error(capability.reason ?? "当前安装包不支持自动更新");
  }
  const [{ check }, { relaunch }, desktop] = await Promise.all([
    import("@tauri-apps/plugin-updater"),
    import("@tauri-apps/plugin-process"),
    import("./desktop"),
  ]);
  const update = await check();
  if (!update) {
    throw new Error("当前没有可安装的更新");
  }
  await executeDesktopUpdateTransaction(
    {
      download: (onEvent) =>
        update.download((event) => {
          if (event.event === "Started") {
            onEvent({
              event: "Started",
              contentLength: event.data.contentLength ?? undefined,
            });
            return;
          }
          if (event.event === "Progress") {
            onEvent({ event: "Progress", chunkLength: event.data.chunkLength });
            return;
          }
          onEvent({ event: "Finished" });
        }),
      prepareLocalService: desktop.prepareLocalServiceForUpdate,
      install: () => update.install(),
      restartLocalService: async () => {
        await desktop.restartLocalService();
      },
      relaunch,
    },
    onProgress,
  );
}
