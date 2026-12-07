import { useRef, useState } from "react";

import { api } from "../api";
import {
  diagnoseLocalService,
  restartLocalService,
  revealPath,
} from "../desktop";
import { isTerminalStatus } from "../features/tasks/taskUtils";
import type { SupportDiagnostic, TtsJob } from "../types";

export function useDiagnosticsActions(params: {
  jobs: TtsJob[];
  setLoading: (loading: boolean) => void;
  setToast: (message: string) => void;
  refreshAll: () => Promise<void>;
}) {
  const { jobs, setLoading, setToast, refreshAll } = params;
  const [supportDiagnostic, setSupportDiagnostic] =
    useState<SupportDiagnostic | null>(null);
  const [cacheCleanupRunning, setCacheCleanupRunning] = useState(false);
  const runtimeRepairInFlightRef = useRef(false);

  async function refreshSupportDiagnostics(showToast = true) {
    if (showToast) {
      setLoading(true);
    }
    try {
      const nextDiagnostic = await api.supportDiagnostics();
      setSupportDiagnostic(nextDiagnostic);
      if (showToast) {
        setToast("诊断状态已刷新");
      }
    } catch (error) {
      setSupportDiagnostic(null);
      if (showToast) {
        const transport = await diagnoseLocalService().catch(() => null);
        const stageLabels: Record<string, string> = {
          lock: "后台身份文件",
          process: "后台进程",
          bind: "端口监听",
          tcp_connect: "本机 TCP 连接",
          application_response: "认证后的应用响应",
          ready: "已就绪",
        };
        setToast(
          transport
            ? `诊断刷新失败：故障阶段=${stageLabels[transport.failureStage] ?? transport.failureStage}；` +
                `${transport.detail}；备用管道=${transport.namedPipeResponsive ? "可响应" : "不可响应"}`
            : `诊断刷新失败：${error instanceof Error ? error.message : String(error)}`,
        );
      }
    } finally {
      if (showToast) {
        setLoading(false);
      }
    }
  }

  async function createSupportBundle() {
    setLoading(true);
    try {
      const bundle = await api.supportBundle();
      setToast(`诊断包已生成：${bundle.bundle_path}`);
      await revealPath(bundle.bundle_path);
    } catch (error) {
      setToast(
        `生成诊断包失败：${error instanceof Error ? error.message : String(error)}`,
      );
    } finally {
      setLoading(false);
    }
  }

  async function clearBatchCapabilityCache() {
    try {
      await api.clearBatchCapabilityCache();
      setToast("Batch 能力缓存已清除；下次提交会重新探测当前 region/音色。");
    } catch (error) {
      setToast(
        `清除缓存失败：${error instanceof Error ? error.message : String(error)}`,
      );
    }
  }

  async function cleanupDisposableCache() {
    if (cacheCleanupRunning) return;
    setCacheCleanupRunning(true);
    try {
      setToast("正在扫描可安全清理的缓存…");
      const preview = await api.cacheCleanupPreview();
      if (preview.files_deleted === 0) {
        setToast("没有可安全清理的过期缓存；任务、原稿和产物均未改动。");
        return;
      }
      const categories = Object.entries(preview.categories)
        .map(([name, count]) => `${name} ${count} 个`)
        .join("、");
      const confirmed = window.confirm(
        `预计可清理 ${preview.files_deleted} 个文件，释放 ${(
          preview.bytes_reclaimed /
          1024 /
          1024
        ).toFixed(1)} MB。\n\n分类：${categories || "可再生缓存"}\n\n` +
          "不会删除 jobs.db、原稿、活动下载、当前/previous runtime、已完成音频或字幕。是否继续？",
      );
      if (!confirmed) {
        setToast("已取消缓存清理，未删除任何文件。");
        return;
      }
      setToast("正在安全清理缓存，请不要重复点击…");
      let result = await api.cleanupCache();
      const cleanupDeadline = Date.now() + 30 * 60 * 1_000;
      while (result.status === "queued" || result.status === "running") {
        if (!result.task_id) {
          throw new Error("缓存清理已启动但没有返回任务 ID");
        }
        if (Date.now() > cleanupDeadline) {
          throw new Error("缓存清理等待超时，请稍后刷新诊断页查看结果");
        }
        await new Promise((resolve) => window.setTimeout(resolve, 1_000));
        result = await api.cacheCleanupStatus(result.task_id);
      }
      if (result.status === "failed" || result.status === "cancelled") {
        throw new Error(result.error || "本地服务未完成缓存清理");
      }
      setToast(
        `安全清理完成：删除 ${result.files_deleted} 个临时文件，释放 ${(
          result.bytes_reclaimed /
          1024 /
          1024
        ).toFixed(1)} MB`,
      );
      const nextDiagnostic = await api.supportDiagnostics();
      setSupportDiagnostic(nextDiagnostic);
    } catch (error) {
      setToast(
        `缓存清理失败：${error instanceof Error ? error.message : String(error)}`,
      );
    } finally {
      setCacheCleanupRunning(false);
    }
  }

  async function restartDesktopService() {
    const activeJobs = jobs.filter((job) => !isTerminalStatus(job.status));
    if (
      activeJobs.length > 0 &&
      !window.confirm(
        `当前有 ${activeJobs.length} 个未结束任务。重启本地服务会中断当前执行，是否继续？`,
      )
    ) {
      return;
    }
    setToast("正在重启本地服务，请稍候…");
    try {
      await restartLocalService();
      await refreshAll();
      setToast("本地服务已重启并通过健康检查");
    } catch (error) {
      setToast(
        `本地服务重启失败：${error instanceof Error ? error.message : String(error)}`,
      );
    }
  }

  async function repairAlignmentRuntime(preferCuda: boolean | null) {
    if (runtimeRepairInFlightRef.current) {
      throw new Error("字幕运行环境修复已在进行中，请等待完成");
    }
    runtimeRepairInFlightRef.current = true;
    try {
      let result = await api.repairAlignmentRuntime(preferCuda);
      const repairDeadline = Date.now() + 35 * 60 * 1_000;
      while (result.status === "queued" || result.status === "running") {
        if (Date.now() > repairDeadline) {
          throw new Error("字幕运行环境修复等待超时，请刷新诊断页查看最新状态");
        }
        setToast(result.stage ?? "正在修复字幕运行环境，请保持软件打开…");
        await new Promise((resolve) => window.setTimeout(resolve, 1_000));
        result = await api.alignmentRuntimeRepairStatus(result.task_id);
      }
      if (result.status !== "completed") {
        throw new Error(result.error || "字幕运行环境修复未完成");
      }
      setToast(
        `字幕运行环境已修复：${result.runtime?.alignment_device ?? "可用"}`,
      );
      await refreshSupportDiagnostics();
      return result;
    } finally {
      runtimeRepairInFlightRef.current = false;
    }
  }

  async function rollbackAlignmentRuntime() {
    const result = await api.rollbackAlignmentRuntime();
    setToast(`已回滚上一版字幕环境：${result.alignment_device ?? result.message}`);
    await refreshSupportDiagnostics();
  }

  return {
    supportDiagnostic,
    cacheCleanupRunning,
    refreshSupportDiagnostics,
    createSupportBundle,
    clearBatchCapabilityCache,
    cleanupDisposableCache,
    restartDesktopService,
    repairAlignmentRuntime,
    rollbackAlignmentRuntime,
  };
}
