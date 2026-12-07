import { Download, FolderOpen, Power, RefreshCw, Trash2 } from "lucide-react";
import { useState } from "react";

import {
  checkDesktopUpdate,
  desktopUpdateCapability,
  downloadInstallAndRelaunch,
} from "../../updater";
import type {
  AlignmentRuntimeBenchmarkResult,
  AzureAccount,
  SupportDiagnostic,
  RuntimeRepairResult,
  TtsJob,
} from "../../types";
import { formatBytes } from "../tasks/taskUtils";

function formatSeconds(seconds?: number): string {
  if (seconds == null) return "未知";
  if (seconds < 60) return `${Math.round(seconds)} 秒`;
  const minutes = Math.floor(seconds / 60);
  const remaining = Math.round(seconds % 60);
  if (minutes < 60) return `${minutes} 分 ${remaining} 秒`;
  const hours = Math.floor(minutes / 60);
  return `${hours} 小时 ${minutes % 60} 分`;
}

export function DiagnosticsPage({
  accounts,
  diagnostic,
  jobs,
  onClearBatchCapabilityCache,
  onCleanupCache,
  cacheCleanupRunning,
  onCreateSupportBundle,
  onOpenPath,
  onRefresh,
  onRestartLocalService,
  onRunAlignmentBenchmark,
  onRepairAlignmentRuntime,
  onRollbackAlignmentRuntime,
  onRefreshVoiceCatalog
}: {
  accounts: AzureAccount[];
  diagnostic: SupportDiagnostic | null;
  jobs: TtsJob[];
  onClearBatchCapabilityCache: () => void;
  onCleanupCache: () => void;
  cacheCleanupRunning: boolean;
  onCreateSupportBundle: () => void;
  onOpenPath: (path: string, label: string) => void;
  onRefresh: () => void;
  onRestartLocalService: () => void;
  onRunAlignmentBenchmark: () => Promise<AlignmentRuntimeBenchmarkResult>;
  onRepairAlignmentRuntime: (preferCuda: boolean | null) => Promise<RuntimeRepairResult>;
  onRollbackAlignmentRuntime: () => Promise<void>;
  onRefreshVoiceCatalog: () => void;
}) {
  const [benchmark, setBenchmark] = useState<AlignmentRuntimeBenchmarkResult | null>(null);
  const [benchmarkRunning, setBenchmarkRunning] = useState(false);
  const [runtimeRepair, setRuntimeRepair] = useState<RuntimeRepairResult | null>(null);
  const [runtimeRepairRunning, setRuntimeRepairRunning] = useState(false);
  const [updateMessage, setUpdateMessage] = useState("");
  const [updateAvailable, setUpdateAvailable] = useState(false);
  const [updateBusy, setUpdateBusy] = useState(false);
  const updateCapability = desktopUpdateCapability();
  const failedCount = jobs.filter((job) => job.status === "failed").length;
  const completedCount = jobs.filter((job) => job.status === "completed").length;
  const service = diagnostic?.local_service;
  const database = diagnostic?.database;
  const eventLoopLag = diagnostic?.event_loop_lag;
  const disk = diagnostic?.disk;
  const manifest = diagnostic?.resource_manifest;
  const runtime = diagnostic?.alignment_runtime;
  const artifactSummary = diagnostic?.artifact_summary;
  const batchCache = diagnostic?.batch_capability_cache;
  const accountSummary = diagnostic?.account_summary;
  const gpu = diagnostic?.gpu;
  const recentErrors = diagnostic?.recent_errors;
  const startupTimings = diagnostic?.startup_timings?.stages;
  const dataDir = service?.data_dir;
  const firstLogPath = service?.log_paths?.[0];
  const dbOk = database?.probe === "ok";
  async function checkForUpdate() {
    setUpdateBusy(true);
    try {
      const update = await checkDesktopUpdate();
      setUpdateAvailable(update.available);
      setUpdateMessage(
        !update.supported
          ? update.reason ?? "当前版本不支持自动更新"
          : update.available
            ? `发现 ${update.version}，当前 ${update.currentVersion}`
            : `当前 ${update.currentVersion} 已是最新版本`,
      );
    } catch (error) {
      setUpdateAvailable(false);
      setUpdateMessage(`更新检查失败：${error instanceof Error ? error.message : String(error)}`);
    } finally {
      setUpdateBusy(false);
    }
  }

  async function installUpdate() {
    setUpdateBusy(true);
    try {
      await downloadInstallAndRelaunch((progress) => {
        if (progress.phase === "downloading") {
          setUpdateMessage(
            `正在下载更新：${formatBytes(progress.downloadedBytes)}` +
              (progress.totalBytes ? ` / ${formatBytes(progress.totalBytes)}` : ""),
          );
        } else if (progress.phase === "installing") {
          setUpdateMessage("更新已验证，正在安装并重启……");
        } else {
          setUpdateMessage("正在准备更新……");
        }
      });
    } catch (error) {
      setUpdateMessage(`更新安装失败：${error instanceof Error ? error.message : String(error)}`);
      setUpdateBusy(false);
    }
  }
  const freeRatio =
    disk?.free_bytes != null && disk.total_bytes ? disk.free_bytes / disk.total_bytes : undefined;
  return (
    <section className="workspace-panel page-panel full-span">
      <div className="panel-title-row">
        <div>
          <h1>诊断</h1>
          <p>本页只展示脱敏状态，不输出 Azure Key；诊断包可直接发给排查人员。</p>
        </div>
        <div className="task-actions">
          <button className="ghost-button" onClick={onRefresh} type="button">
            <RefreshCw size={17} aria-hidden />
            重新检测
          </button>
          <button className="secondary-button" onClick={onCreateSupportBundle} type="button">
            生成诊断包
          </button>
          <button className="ghost-button" onClick={onRestartLocalService} type="button">
            <Power size={17} aria-hidden />
            重启本地服务
          </button>
          {updateCapability.enabled ? (
            <button
              className="ghost-button"
              disabled={updateBusy}
              onClick={() => void (updateAvailable ? installUpdate() : checkForUpdate())}
              type="button"
            >
              <Download size={17} aria-hidden />
              {updateBusy ? "更新处理中…" : updateAvailable ? "安装更新" : "检查更新"}
            </button>
          ) : null}
        </div>
      </div>
      {updateCapability.enabled ? (
        updateMessage ? <p className="inline-note">{updateMessage}</p> : null
      ) : (
        <p className="inline-note">
          {updateCapability.reason ?? "当前版本由管理员手动分发安装包"}
        </p>
      )}
      <div className="metric-grid">
        <div className="metric-card">
          <span>本地服务</span>
          <strong>{service?.port ? `端口 ${service.port}` : "已连接"}</strong>
          <p>PID {service?.pid ?? "-"} · 运行 {formatSeconds(service?.uptime_seconds)}</p>
        </div>
        <div className={dbOk ? "metric-card" : "metric-card warning"}>
          <span>数据库</span>
          <strong>{database?.probe ?? "未知"}</strong>
          <p>
            {database?.integrity_check
              ? `完整性检查=${database.integrity_check}`
              : database?.journal_mode
                ? `journal=${database.journal_mode}`
                : database?.error ?? "尚未读取"}
          </p>
          <p>
            查询最大 {database?.metrics?.query_max_ms?.toFixed(1) ?? "-"} ms · 写锁等待最大{" "}
            {database?.metrics?.write_lock_wait_max_ms?.toFixed(1) ?? "-"} ms · executor 排队最大{" "}
            {database?.executor?.queue_wait_max_ms?.toFixed(1) ?? "-"} ms
          </p>
        </div>
        <div className={eventLoopLag?.blocked ? "metric-card warning" : "metric-card"}>
          <span>本地响应性</span>
          <strong>
            {eventLoopLag?.p95_ms != null ? `p95 ${Math.round(eventLoopLag.p95_ms)} ms` : "未知"}
          </strong>
          <p>
            {eventLoopLag?.blocked
              ? "检测到事件循环曾被阻塞；若反复出现请重启本地服务并检查安全软件。"
              : `最大 ${eventLoopLag?.max_ms != null ? Math.round(eventLoopLag.max_ms) : "-"} ms`}
          </p>
        </div>
        <div className={freeRatio != null && freeRatio < 0.1 ? "metric-card warning" : "metric-card"}>
          <span>数据盘余量</span>
          <strong>{disk?.free_bytes != null ? formatBytes(disk.free_bytes) : "未知"}</strong>
          <p>{disk?.total_bytes != null ? `总计 ${formatBytes(disk.total_bytes)}` : disk?.error ?? "尚未读取"}</p>
        </div>
        <div className={runtime?.ready ? "metric-card" : "metric-card warning"}>
          <span>字幕运行环境</span>
          <strong>
            {runtime?.ready
              ? runtime.cuda_usable
                ? "CUDA 就绪"
                : runtime.cuda_available
                  ? "CPU fallback"
                  : "CPU 就绪"
              : "待检查"}
          </strong>
          <p>
            {runtime?.runtime_probe_warning ??
              runtime?.device_name ??
              runtime?.message ??
              "尚未获取运行环境状态。"}
          </p>
        </div>
        <div className={gpu?.available ? "metric-card" : "metric-card warning"}>
          <span>GPU/CUDA</span>
          <strong>{gpu?.available ? `${gpu.devices.length} 张 GPU` : "不可用"}</strong>
          <p>{gpu?.devices?.[0]?.name ?? gpu?.message ?? "尚未检测"}</p>
        </div>
        <div className={recentErrors?.azure_related ? "metric-card warning" : "metric-card"}>
          <span>最近错误</span>
          <strong>{recentErrors?.total ?? 0} 条</strong>
          <p>Azure / 网络相关 {recentErrors?.azure_related ?? 0} 条</p>
        </div>
      </div>
      <div className="support-grid">
        <div className="support-card">
          <h2>本地服务</h2>
          <dl>
            <dt>版本</dt>
            <dd>
              {diagnostic?.version ?? "未知"}
              {diagnostic?.build_identity?.build_id
                ? ` · ${diagnostic.build_identity.build_id}`
                : ""}
            </dd>
            <dt>构建状态</dt>
            <dd>
              {diagnostic?.build_identity?.dirty ? "dirty 工作树" : "clean"}
              {diagnostic?.build_identity?.git_commit
                ? ` · ${diagnostic.build_identity.git_commit.slice(0, 12)}`
                : ""}
            </dd>
            <dt>端口</dt>
            <dd>{service?.port ?? "未知"}</dd>
            <dt>运行时间</dt>
            <dd>{formatSeconds(service?.uptime_seconds)}</dd>
            <dt>数据目录</dt>
            <dd>{service?.data_dir ?? "尚未读取"}</dd>
            <dt>Python</dt>
            <dd>{service?.python_executable ?? "未知"}</dd>
          </dl>
          <div className="inline-actions">
            {dataDir ? (
              <button
                className="ghost-button"
                onClick={() => onOpenPath(dataDir, "数据目录")}
                type="button"
              >
                <FolderOpen size={16} aria-hidden />
                打开数据目录
              </button>
            ) : null}
            {firstLogPath ? (
              <button
                className="ghost-button"
                onClick={() => onOpenPath(firstLogPath, "最近日志")}
                type="button"
              >
                <FolderOpen size={16} aria-hidden />
                打开最近日志
              </button>
            ) : null}
          </div>
        </div>
        <div className={dbOk ? "support-card" : "support-card warning"}>
          <h2>数据库</h2>
          <dl>
            <dt>路径</dt>
            <dd>{diagnostic?.database_path ?? database?.path ?? "尚未读取"}</dd>
            <dt>连接探针</dt>
            <dd>{database?.probe ?? "未知"}</dd>
            <dt>完整性</dt>
            <dd>{database?.integrity_check ?? "未运行（诊断页不阻塞启动）"}</dd>
            <dt>WAL</dt>
            <dd>{formatBytes(database?.wal_byte_size ?? 0)}</dd>
            <dt>DB 大小</dt>
            <dd>{formatBytes(database?.byte_size ?? 0)}</dd>
            <dt>任务总数</dt>
            <dd>{diagnostic?.job_count ?? jobs.length}</dd>
          </dl>
        </div>
        <div className="support-card">
          <h2>任务与账号</h2>
          <dl>
            <dt>账号</dt>
            <dd>{diagnostic?.account_count ?? accounts.length}</dd>
            <dt>启用 / 停用</dt>
            <dd>
              {accountSummary
                ? `${accountSummary.enabled} / ${accountSummary.disabled}`
                : "未知"}
            </dd>
            <dt>额度预警</dt>
            <dd>
              {accountSummary
                ? `黄色 ${accountSummary.usage_warning} · 红色 ${accountSummary.usage_critical}`
                : "未知"}
            </dd>
            <dt>已完成任务</dt>
            <dd>{diagnostic?.completed_job_count ?? completedCount}</dd>
            <dt>失败任务</dt>
            <dd>{diagnostic?.failed_job_count ?? failedCount}</dd>
            <dt>日志</dt>
            <dd>{service?.log_paths?.length ? `${service.log_paths.length} 个候选日志` : "未发现日志"}</dd>
          </dl>
          {service?.log_paths?.length ? (
            <ul className="resource-list">
              {service.log_paths.slice(0, 6).map((path) => (
                <li key={path}>
                  <span>{path.split(/[\\/]/).pop()}</span>
                  <small>{path}</small>
                </li>
              ))}
            </ul>
          ) : null}
        </div>
        <div className="support-card">
          <h2>启动资源耗时</h2>
          <dl>
            {Object.entries(startupTimings ?? {}).map(([stage, timing]) => (
              <div key={stage}>
                <dt>{startupStageLabel(stage)}</dt>
                <dd>
                  {formatMilliseconds(timing.latest_ms)} · {timing.count} 次
                </dd>
              </div>
            ))}
          </dl>
          {!startupTimings || Object.keys(startupTimings).length === 0 ? (
            <p className="muted-text">本次启动尚无阶段计时。</p>
          ) : null}
        </div>
        <div className="support-card">
          <h2>产物状态</h2>
          <dl>
            <dt>音频</dt>
            <dd>{formatStateMap(artifactSummary?.audio)}</dd>
            <dt>字幕</dt>
            <dd>{formatStateMap(artifactSummary?.subtitle)}</dd>
          </dl>
          <p className="muted-text">
            用于区分“音频已完成但字幕待修复”和“合成阶段失败”，诊断包会包含同样摘要。
          </p>
        </div>
        <div className="support-card">
          <h2>维护操作</h2>
          <p className="muted-text">
            仅删除过期试听、诊断包和中断遗留的 .part 文件；不会删除成品音频、SRT、任务或账号。
          </p>
          <div className="inline-actions">
            <button
              className="ghost-button"
              onClick={onCleanupCache}
              disabled={cacheCleanupRunning}
              type="button"
            >
              <Trash2 size={16} aria-hidden />
              {cacheCleanupRunning ? "正在清理…" : "安全清理缓存"}
            </button>
            <button className="ghost-button" onClick={onRefreshVoiceCatalog} type="button">
              <RefreshCw size={16} aria-hidden />
              刷新当前账号音色
            </button>
            <button
              className="secondary-button"
              disabled={runtimeRepairRunning}
              onClick={() => {
                setRuntimeRepairRunning(true);
                void onRepairAlignmentRuntime(null)
                  .then(setRuntimeRepair)
                  .catch((error) =>
                    setRuntimeRepair({
                      task_id: "runtime-repair-error",
                      status: "failed",
                      stage: "字幕运行环境修复失败",
                      error: error instanceof Error ? error.message : String(error)
                    })
                  )
                  .finally(() => setRuntimeRepairRunning(false));
              }}
              type="button"
            >
              {runtimeRepairRunning ? "修复中..." : "自动修复字幕环境"}
            </button>
            <button
              className="ghost-button"
              disabled={runtimeRepairRunning}
              onClick={() => {
                setRuntimeRepairRunning(true);
                void onRepairAlignmentRuntime(false)
                  .then(setRuntimeRepair)
                  .catch((error) =>
                    setRuntimeRepair({
                      task_id: "runtime-repair-error",
                      status: "failed",
                      stage: "CPU 兼容档修复失败",
                      error: error instanceof Error ? error.message : String(error)
                    })
                  )
                  .finally(() => setRuntimeRepairRunning(false));
              }}
              title="显卡驱动或 CUDA DLL 不兼容时使用 CPU 兼容档；不会删除上一个健康环境"
              type="button"
            >
              使用 CPU 兼容档修复
            </button>
            <button
              className="ghost-button"
              disabled={runtimeRepairRunning || !runtime?.rollback_available}
              onClick={() => {
                setRuntimeRepairRunning(true);
                void onRollbackAlignmentRuntime()
                  .then(() =>
                    setRuntimeRepair({
                      task_id: "runtime-rollback",
                      status: "completed",
                      stage: "已回滚并验证上一版字幕运行环境"
                    })
                  )
                  .catch((error) =>
                    setRuntimeRepair({
                      task_id: "runtime-rollback-error",
                      status: "failed",
                      stage: "字幕运行环境回滚失败",
                      error: error instanceof Error ? error.message : String(error)
                    })
                  )
                  .finally(() => setRuntimeRepairRunning(false));
              }}
              title="仅在新环境激活后仍有问题时使用；回滚后会重新执行健康检查"
              type="button"
            >
              回滚上一版字幕环境
            </button>
          </div>
          {runtimeRepair ? (
            <div
              className={
                runtimeRepair.status === "completed"
                  ? "diagnostic-result"
                  : "diagnostic-result warning"
              }
            >
              <strong>{runtimeRepair.stage ?? runtimeRepair.status}</strong>
              <small>
                {runtimeRepair.recovery_action ??
                  runtimeRepair.error ??
                  runtimeRepair.progress_messages?.at(-1) ??
                  "-"}
              </small>
            </div>
          ) : null}
          {runtime?.fallback_reason ? (
            <p className="muted-text">
              请求设备 {runtime.requested_device ?? "-"}，实际设备 {runtime.alignment_device ?? "-"}
              ；自动回退原因：{runtime.fallback_reason}
            </p>
          ) : null}
        </div>
        <div className="support-card">
          <h2>Batch 能力缓存</h2>
          <dl>
            <dt>缓存项</dt>
            <dd>{batchCache?.entry_count ?? 0}</dd>
            <dt>状态</dt>
            <dd>{formatStateMap(batchCache?.states)}</dd>
            <dt>路径</dt>
            <dd>{batchCache?.path ?? "未启用"}</dd>
          </dl>
          {batchCache?.recent_entries?.length ? (
            <ul className="resource-list">
              {batchCache.recent_entries.slice(0, 5).map((entry) => (
                <li key={`${entry.key}-${entry.updated_at}`}>
                  <span>{entry.state}</span>
                  <small>{entry.key}</small>
                </li>
              ))}
            </ul>
          ) : null}
          <div className="inline-actions">
            <button className="danger-button soft" onClick={onClearBatchCapabilityCache} type="button">
              <Trash2 size={16} aria-hidden />
              清除 Batch 缓存
            </button>
          </div>
        </div>
        <div className={gpu?.available ? "support-card" : "support-card warning"}>
          <h2>GPU / CUDA</h2>
          <dl>
            <dt>字幕 runtime</dt>
            <dd>
              {runtime?.ready
                ? runtime.cuda_usable
                  ? `CUDA 可用 · ${runtime.device_name ?? "未知 GPU"} · torch ${
                      runtime.torch_version ?? "-"
                    }`
                  : `${runtime.cuda_available ? "GPU 可见但字幕使用 CPU" : "未启用 CUDA"} · torch ${
                      runtime.torch_version ?? "-"
                    }`
                : runtime?.message ?? "未知"}
            </dd>
            <dt>CUDA 状态</dt>
            <dd>
              {runtime?.device_status ?? "-"}
              {runtime?.device_capability ? ` · CC ${runtime.device_capability}` : ""}
              {runtime?.torch_cuda ? ` · torch CUDA ${runtime.torch_cuda}` : ""}
            </dd>
            <dt>降级原因</dt>
            <dd>{runtime?.runtime_probe_warning ?? "-"}</dd>
            <dt>runtime Python</dt>
            <dd>{runtime?.python_version ?? runtime?.python_path ?? "-"}</dd>
            <dt>状态</dt>
            <dd>{gpu?.available ? "可用" : gpu?.message ?? "未知"}</dd>
            <dt>驱动</dt>
            <dd>{gpu?.driver ?? "-"}</dd>
            <dt>设备</dt>
            <dd>{gpu?.devices?.length ?? 0}</dd>
          </dl>
          {gpu?.devices?.length ? (
            <ul className="resource-list">
              {gpu.devices.map((device) => (
                <li key={`${device.name}-${device.driver_version}`}>
                  <span>{device.name}</span>
                  <small>
                    driver={device.driver_version ?? "-"} · vram=
                    {device.memory_total_mb ? `${device.memory_total_mb} MB` : "-"}
                  </small>
                </li>
              ))}
            </ul>
          ) : null}
          <div className="inline-actions">
            <button
              className="ghost-button"
              disabled={benchmarkRunning}
              onClick={() => {
                setBenchmarkRunning(true);
                void onRunAlignmentBenchmark()
                  .then(setBenchmark)
                  .catch((error) => {
                    setBenchmark({
                      ok: false,
                      runtime_dir: diagnostic?.alignment_runtime?.runtime_dir ?? "",
                      python_path: diagnostic?.alignment_runtime?.python_path ?? "",
                      alignment_device: "unknown",
                      device_status: "benchmark_failed",
                      device_name: null,
                      device_capability: null,
                      torch_version: null,
                      torch_cuda: null,
                      message: `测速失败：${error instanceof Error ? error.message : String(error)}`
                    });
                  })
                  .finally(() => setBenchmarkRunning(false));
              }}
              type="button"
            >
              <RefreshCw size={16} aria-hidden />
              {benchmarkRunning ? "测速中..." : "字幕 GPU 测速"}
            </button>
          </div>
          {benchmark ? (
            <div className={benchmark.ok ? "diagnostic-result" : "diagnostic-result warning"}>
              <strong>{benchmark.ok ? "测速通过" : "测速失败"}</strong>
              <span>
                {benchmark.benchmark_device ?? "unknown"} ·{" "}
                {benchmark.device_name ?? "CPU"} ·{" "}
                {benchmark.benchmark_seconds != null
                  ? `${benchmark.benchmark_seconds.toFixed(2)}s`
                  : "-"}
              </span>
              <small>{benchmark.message}</small>
            </div>
          ) : null}
        </div>
        <div className={recentErrors?.azure_related ? "support-card warning" : "support-card"}>
          <h2>最近错误</h2>
          <dl>
            <dt>总数</dt>
            <dd>{recentErrors?.total ?? 0}</dd>
            <dt>Azure/网络相关</dt>
            <dd>{recentErrors?.azure_related ?? 0}</dd>
          </dl>
          {recentErrors?.items?.length ? (
            <ul className="resource-list">
              {recentErrors.items.slice(0, 8).map((item) => (
                <li key={`${item.job_id}-${item.stage}-${item.updated_at}`}>
                  <span>
                    {item.error_code || "error"} · {item.stage}
                  </span>
                  <small>
                    {item.job_name} · {item.request_id ? `request=${item.request_id} · ` : ""}
                    {item.message}
                  </small>
                </li>
              ))}
            </ul>
          ) : (
            <p className="muted-text">最近没有记录到任务或分段错误。</p>
          )}
        </div>
        <div className={manifest?.present ? "support-card" : "support-card warning"}>
          <h2>发布资源</h2>
          <dl>
            <dt>Manifest</dt>
            <dd>{manifest?.present ? "已加载" : manifest?.error ?? "未找到"}</dd>
            <dt>路径</dt>
            <dd>{manifest?.path ?? "-"}</dd>
            <dt>资源数</dt>
            <dd>{manifest?.resource_count ?? 0}</dd>
          </dl>
          {manifest?.resources?.length ? (
            <ul className="resource-list">
              {manifest.resources.map((resource) => (
                <li key={`${resource.name}-${resource.bundle_path}`}>
                  <span>{resource.name || "unknown"}</span>
                  <small>{resource.bundle_path}</small>
                </li>
              ))}
            </ul>
          ) : null}
        </div>
      </div>
    </section>
  );
}

function formatStateMap(value?: Record<string, number>): string {
  if (!value || Object.keys(value).length === 0) {
    return "-";
  }
  return Object.entries(value)
    .sort(([left], [right]) => left.localeCompare(right))
    .map(([state, count]) => `${state} ${count}`)
    .join(" · ");
}

function formatMilliseconds(value: number): string {
  return value >= 1000 ? `${(value / 1000).toFixed(2)} 秒` : `${value.toFixed(1)} ms`;
}

function startupStageLabel(stage: string): string {
  const labels: Record<string, string> = {
    database_open: "数据库打开",
    local_accounts_read: "本地账号读取",
    credential_decrypt: "当前账号解密",
    cached_voices_read: "缓存音色读取",
    azure_account_health: "Azure 账号健康",
    voices_list: "voices/list",
    frontend_first_api_wait: "前端首个 API 到达",
    frontend_first_api_request: "前端首个 API 响应",
  };
  return labels[stage] ?? stage;
}
