import { useContext } from "react";
import { TaskSearch } from "../../taskSearch";
import { FolderOpen, MoreHorizontal, Pause, Play, RefreshCw, Search, Subtitles, Trash2, Wrench, X } from "lucide-react";
import { useEffect, useMemo, useState } from "react";

import {
  jobControlPolicy,
  jobRowPrimaryAction,
  subtitleQualityPresentation
} from "../../jobForm";
import { selectVisibleJobs, type TaskStatusFilter } from "../../jobs";
import type { JobStageAttempt, TimingCandidate, TtsJob } from "../../types";
import {
  activeChunkSummaries,
  activeRequestSummary,
  canDelete,
  canRebuildSubtitles,
  canRecover,
  formatBytes,
  formatSeconds,
  jobStatusLabel,
  isSubtitleOnlyJob,
  modeLabel,
  progressOf,
  queueSummary,
  subtitleStatusLabels,
  type JobAction
} from "./taskUtils";

export function TaskList({
  compact = false,
  subtitleMode = false,
  jobs,
  queuedCount,
  runningCount,
  selectedJobId,
  serverTotal,
  onRefresh,
  onLoadMore,
  onSelect,
  onJobAction,
  onDeleteJob,
  onReveal
}: {
  compact?: boolean;
  subtitleMode?: boolean;
  jobs: TtsJob[];
  queuedCount: number;
  runningCount: number;
  selectedJobId: string;
  serverTotal?: number;
  onRefresh: () => void;
  onLoadMore?: () => void;
  onSelect: (jobId: string) => void;
  onJobAction: (jobId: string, action: JobAction) => Promise<void>;
  onDeleteJob: (jobId: string) => Promise<void>;
  onReveal: (path?: string | null) => Promise<void>;
}) {
  const changeFilter = useContext(TaskSearch);
  const [query, setQuery] = useState("");
  const [statusFilter, setStatusFilter] = useState<TaskStatusFilter>("all");
  const pageSize = compact ? 8 : 50;
  const [visibleLimit, setVisibleLimit] = useState(pageSize);
  const filteredJobs = useMemo(
    () =>
      selectVisibleJobs(jobs, {
        query,
        status: statusFilter,
        limit: Math.max(jobs.length, pageSize)
      }),
    [jobs, pageSize, query, statusFilter]
  );
  useEffect(() => {
    setVisibleLimit(pageSize);
  }, [pageSize, query, statusFilter]);
  const visibleJobs = filteredJobs.slice(0, visibleLimit);
  const hasMore = visibleJobs.length < filteredJobs.length;
  return (
    <section className={compact ? "workspace-panel tasks-panel compact" : "workspace-panel tasks-panel"}>
      <div className="panel-title-row">
        <div>
          <h2>活动任务</h2>
          <p>
            运行中 {runningCount} · 排队 {queuedCount} · 已载入 {jobs.length}
            {serverTotal !== undefined ? ` / 总计 ${serverTotal}` : ""}
          </p>
        </div>
        <button className="ghost-button" onClick={onRefresh} type="button">
          <RefreshCw size={17} aria-hidden />
          刷新
        </button>
      </div>
      <div className="task-list-controls">
        <label className="search-field">
          <Search size={16} aria-hidden />
          <input
            value={query}
            onChange={(event) => {
              setQuery(event.target.value);
              changeFilter({ query: event.target.value.trim(), status: statusFilter });
            }}
            placeholder="搜索任务名、音色、状态"
          />
        </label>
        <select
          aria-label="任务状态过滤"
          value={statusFilter}
          onChange={(event) => {
            const status = event.target.value as TaskStatusFilter;
            setStatusFilter(status);
            changeFilter({ query: query.trim(), status });
          }}
        >
          <option value="all">全部任务</option>
          <option value="active">仅运行/排队</option>
          <option value="completed">仅已完成</option>
          <option value="failed">仅失败/可补跑</option>
          <option value="needs_repair">仅字幕待修复</option>
        </select>
        <span>{`显示 ${visibleJobs.length}/${serverTotal ?? filteredJobs.length}`}</span>
      </div>
      <div className="table-wrap">
        <table>
          <thead>
            <tr>
              <th className="col-name">名称</th>
              <th className="col-mode">模式</th>
              <th className="col-voice">语言 / 音色</th>
              <th className="col-progress">进度</th>
              <th className="col-status">状态</th>
              <th className="col-actions">操作</th>
            </tr>
          </thead>
          <tbody>
            {visibleJobs.map((job) => {
              const progress = progressOf(job);
              const subtitleOnly = isSubtitleOnlyJob(job);
              const controls = jobControlPolicy(job.mode, Boolean(job.batch_submitted), job.status);
              const activeSummary = activeRequestSummary(job);
              const recoverable = canRecover(job);
              const rebuildable = canRebuildSubtitles(job);
              const primaryAction = jobRowPrimaryAction({
                mode: job.mode,
                batchSubmitted: Boolean(job.batch_submitted),
                status: job.status,
                canRecover: recoverable,
                canRebuildSubtitles: rebuildable
              });
              return (
                <tr
                  className={job.id === selectedJobId ? "is-selected-row" : ""}
                  key={job.id}
                  onClick={() => onSelect(job.id)}
                >
                  <td className="col-name">{job.display_name}</td>
                  <td className="col-mode" title={subtitleOnly ? "仅匹配字幕" : modeLabel(job.mode)}>{subtitleOnly ? "字幕" : job.mode === "rest" ? "REST" : "Batch"}</td>
                  <td className="col-voice">
                    <span>{job.language}</span>
                    <span className="subtle-block">{job.voice.short_name}</span>
                  </td>
                  <td className="col-progress">
                    <div className="progress-cell">
                      <div className="progress-track">
                        <div className="progress-fill" style={{ width: `${progress}%` }} />
                      </div>
                      <span>{progress}%</span>
                      {activeSummary ? <span className="active-request-line">{activeSummary}</span> : null}
                    </div>
                  </td>
                  <td className="col-status">
                    <span className={`status-badge ${job.status}`}>{jobStatusLabel(job)}</span>
                  </td>
                  <td className="col-actions">
                    <div className="row-actions" onClick={(event) => event.stopPropagation()}>
                      {primaryAction === "resume" ? (
                        <button aria-label={`继续：${job.display_name}`} onClick={() => void onJobAction(job.id, "resume")} title="继续" type="button">
                          <Play size={16} aria-hidden />
                          继续
                        </button>
                      ) : primaryAction === "pause" ? (
                        <button
                          aria-label={`${job.status === "queued" ? "暂停排队" : "段后暂停"}：${job.display_name}`}
                          onClick={() => void onJobAction(job.id, "pause")}
                          title={controls.pauseLabel}
                          type="button"
                        >
                          <Pause size={16} aria-hidden />
                          {job.status === "queued" ? "暂停排队" : "段后暂停"}
                        </button>
                      ) : primaryAction === "recover" ? (
                        <button onClick={() => void onJobAction(job.id, "recover")} type="button">
                          <Wrench size={16} aria-hidden />
                          补段
                        </button>
                      ) : primaryAction === "retry" ? (
                        <button aria-label={`重试：${job.display_name}`} onClick={() => void onJobAction(job.id, "retry")} title="重试" type="button">
                          <RefreshCw size={16} aria-hidden />
                          重试
                        </button>
                      ) : primaryAction === "subtitles" ? (
                        <button aria-label={`修复字幕：${job.display_name}`} onClick={() => void onJobAction(job.id, "subtitles")} title="修复字幕" type="button">
                          <Subtitles size={16} aria-hidden />
                          修复字幕
                        </button>
                      ) : (
                        <button aria-label={`打开：${job.display_name}`} onClick={() => void onReveal(job.merged_path ?? job.srt_path ?? job.output_dir)} title="打开" type="button">
                          <FolderOpen size={16} aria-hidden />
                          打开
                        </button>
                      )}
                      <details className="row-more-menu">
                        <summary
                          aria-label={`更多操作：${job.display_name}`}
                          title={controls.reason || "更多操作"}
                        >
                          <MoreHorizontal size={18} aria-hidden />
                        </summary>
                        <div>
                          {recoverable && primaryAction !== "recover" ? (
                            <button onClick={() => void onJobAction(job.id, "recover")} type="button">
                              <Wrench size={16} aria-hidden />
                              补跑失败分段
                            </button>
                          ) : null}
                          {job.error_code === "ARTIFACT_DESTINATION_LOCKED" ? (
                            <button onClick={() => void onJobAction(job.id, "save-as")} type="button">
                              <FolderOpen size={16} aria-hidden />
                              将已完成文件另存为
                            </button>
                          ) : null}
                          {["recoverable_failed", "failed", "interrupted", "cancelled"].includes(job.status) &&
                          primaryAction !== "retry" ? (
                            <button onClick={() => void onJobAction(job.id, "retry")} type="button">
                              <RefreshCw size={16} aria-hidden />
                              整体重试
                            </button>
                          ) : null}
                          {rebuildable && primaryAction !== "subtitles" ? (
                            <button onClick={() => void onJobAction(job.id, "subtitles")} type="button">
                              <Subtitles size={16} aria-hidden />
                              修复字幕
                            </button>
                          ) : null}
                          {controls.canCancel ? (
                            <button
                              onClick={() => void onJobAction(job.id, "cancel")}
                              title={controls.cancelLabel}
                              type="button"
                            >
                              <X size={16} aria-hidden />
                              {job.status === "queued" ? "取消任务" : "取消后续段落"}
                            </button>
                          ) : null}
                          {primaryAction !== "open" ? (
                            <button onClick={() => void onReveal(job.merged_path ?? job.srt_path ?? job.output_dir)} type="button">
                              <FolderOpen size={16} aria-hidden />
                              打开所在目录
                            </button>
                          ) : null}
                          {canDelete(job) ? (
                            <button className="danger-button" onClick={() => void onDeleteJob(job.id)} type="button">
                              <Trash2 size={16} aria-hidden />
                              删除任务记录
                            </button>
                          ) : null}
                        </div>
                      </details>
                    </div>
                  </td>
                </tr>
              );
            })}
            {visibleJobs.length === 0 && (
              <tr>
                <td colSpan={6}>
                  {query || statusFilter !== "all" ? "没有符合当前过滤条件的任务。" :
                    subtitleMode ? "选择音频和原稿，或导入字幕 ZIP 即可开始。" :
                    "暂无任务。添加账号并选择稿件后即可开始。"}
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
      {hasMore ? (
        <div className="load-more-row">
          <button
            className="secondary-button"
            onClick={() => setVisibleLimit((current) => current + pageSize)}
            type="button"
          >
            加载更多任务
          </button>
        </div>
      ) : null}
      {!hasMore && onLoadMore && serverTotal !== undefined && jobs.length < serverTotal ? (
        <div className="load-more-row">
          <button className="secondary-button" onClick={onLoadMore} type="button">
            加载更早任务
          </button>
        </div>
      ) : null}
    </section>
  );
}

export function JobDetail({
  job,
  stageEvents = [],
  timingCandidates = [],
  evidenceErrors,
  onClose,
  onJobAction,
  onDeleteJob,
  onOpenPath,
  onReveal,
  onCopyDetails
}: {
  job?: TtsJob;
  stageEvents?: JobStageAttempt[];
  timingCandidates?: TimingCandidate[];
  evidenceErrors?: { timingCandidates: boolean; stageEvents: boolean };
  onClose: () => void;
  onJobAction: (jobId: string, action: JobAction) => Promise<void>;
  onDeleteJob: (jobId: string) => Promise<void>;
  onOpenPath: (path: string | null | undefined, label: string) => Promise<void>;
  onReveal: (path?: string | null) => Promise<void>;
  onCopyDetails: (job: TtsJob) => Promise<void>;
}) {
  if (!job) {
    return (
      <aside className="workspace-panel detail-panel">
        <h2>任务详情</h2>
        <p>暂无任务。</p>
      </aside>
    );
  }
  const quality = subtitleQualityPresentation(job.subtitle_quality, job);
  const activeRequests = activeChunkSummaries(job);
  const rawProgress = job.subtitle_quality?.alignment_progress;
  const terminalQuality = job.subtitle_quality?.quality_level;
  const alignmentProgress = rawProgress && (terminalQuality === "cancelled" || terminalQuality === "interrupted")
    ? { ...rawProgress, stage: terminalQuality, event: terminalQuality }
    : rawProgress;
  const timing = job.timing_metrics;
  const alignmentRuntime = job.subtitle_quality?.alignment_runtime;
  const mappingCoverage = job.subtitle_quality?.mapping_failure?.mapping_confidence
    ?? job.subtitle_quality?.mapping_confidence;
  const runtimeCudaAvailable =
    alignmentRuntime?.cuda_available ?? alignmentProgress?.cuda_available ?? null;
  const runtimeCudaUsable =
    alignmentRuntime?.cuda_usable ?? alignmentProgress?.cuda_usable ?? null;
  const runtimeDevice =
    alignmentRuntime?.device_name ?? alignmentProgress?.device_name ?? null;
  const runtimeTorch =
    alignmentRuntime?.torch_version ?? alignmentProgress?.torch_version ?? null;
  const runtimeDeviceStatus =
    alignmentRuntime?.device_status ?? alignmentProgress?.device_status ?? null;
  const runtimeWarning =
    alignmentRuntime?.runtime_probe_warning ??
    alignmentProgress?.runtime_probe_warning ??
    alignmentRuntime?.runtime_probe_error ??
    alignmentProgress?.runtime_probe_error ??
    null;
  const qualityFacts = job.subtitle_quality
    ? [
        typeof job.subtitle_quality.source_coverage === "number"
          ? `原稿覆盖 ${Math.round(job.subtitle_quality.source_coverage * 100)}%`
          : "原稿覆盖：旧版本未记录",
        typeof job.subtitle_quality.word_split_count === "number"
          ? `切词 ${job.subtitle_quality.word_split_count}`
          : "切词：未记录",
        typeof job.subtitle_quality.overlap_count === "number"
          ? `重叠 ${job.subtitle_quality.overlap_count}`
          : "重叠：未记录",
        typeof job.subtitle_quality.max_chars === "number"
          ? `最长 ${job.subtitle_quality.max_chars} 字符`
          : "最长字符：未记录"
      ].join("，")
    : "-";
  const layout = job.subtitle_quality?.layout_quality;
  const persistedTimingCandidateLines = timingCandidates.map((candidate) => {
    const status = candidate.rejected_reason ? "已拒绝" : "可用";
    const maxAnchor =
      candidate.max_anchor_chars || candidate.max_anchor_seconds
        ? `，最大锚点 ${candidate.max_anchor_chars} 字 / ${formatSeconds(candidate.max_anchor_seconds)}`
        : "";
    return `${candidate.provider}（${status}，${candidate.anchor_count} 锚点${maxAnchor}${
      candidate.rejected_reason ? `，原因：${candidate.rejected_reason}` : ""
    }）`;
  });
  const inlineTimingCandidateLines = (job.subtitle_quality?.timing_candidates || []).map(
    (candidate) =>
      `${candidate.provider}（${candidate.level ?? "unknown"}，${candidate.anchor_count} 锚点${
        candidate.reasons?.length ? `，原因：${candidate.reasons.join("；")}` : ""
      }）`
  );
  const timingCandidateLines =
    persistedTimingCandidateLines.length > 0
      ? persistedTimingCandidateLines
      : inlineTimingCandidateLines;
  const stageLabel = (stage: string) =>
    ({
      preflight: "提交前检查",
      prepare: "准备文本",
      synthesize: "Azure 合成",
      download: "下载结果",
      merge: "合并音频",
      subtitle: "生成字幕",
      publish: "发布产物",
      recovery: "恢复任务",
      align: "对齐字幕",
      checking_checkpoints: "检查已有对齐结果",
      model_loading: "加载对齐模型",
      model_loaded: "对齐模型已加载",
      chunk_start: "准备当前分段",
      chunk_aligning: "对齐当前分段",
      chunk_completed: "当前分段已完成",
      strategy_start: "尝试对齐策略",
      strategy_failed: "本轮对齐未通过",
      strategy_completed: "本轮对齐已完成",
      waiting_subtitle_slot: "等待字幕资源",
      queued: "等待执行",
      running: "正在处理字幕",
      failed: "字幕处理失败",
      cancelled: "字幕已取消（保留最后进度）",
      interrupted: "字幕已中断（保留最后进度）",
      completed: "字幕处理完成",
    } as Record<string, string>)[stage] ?? stage;
  const stageStatusLabel = (status: string) =>
    ({ running: "进行中", completed: "完成", failed: "失败", skipped: "跳过",
      cancelled: "已取消", cancelling: "正在取消", interrupted: "已中断", queued: "等待执行" } as Record<
      string,
      string
    >)[status] ?? status;
  const layoutFacts = layout
    ? [
        typeof layout.language_unit_break_count === "number"
          ? `语言单位断裂 ${layout.language_unit_break_count}`
          : null,
        typeof layout.flicker_cue_count === "number"
          ? `闪烁字幕 ${layout.flicker_cue_count}`
          : null,
        typeof layout.short_cue_ratio === "number"
          ? `短字幕占比 ${Math.round(layout.short_cue_ratio * 100)}%`
          : null,
        typeof layout.cue_density_per_minute === "number"
          ? `密度 ${layout.cue_density_per_minute.toFixed(1)}/分钟`
          : null,
        typeof layout.line_width_violation_count === "number"
          ? `行宽超限 ${layout.line_width_violation_count}`
          : null
      ]
        .filter(Boolean)
        .join("，")
    : "";
  return (
    <aside className="workspace-panel detail-panel">
      <div className="panel-title-row">
        <div>
          <h2>任务详情</h2>
          <p>{job.display_name}</p>
        </div>
        <div className="detail-title-actions">
          <button className="ghost-button" onClick={() => void onCopyDetails(job)} type="button">
            复制详情
          </button>
          <span className={`status-badge ${job.status}`}>{jobStatusLabel(job)}</span>
          <button aria-label="关闭任务详情" className="icon-button" onClick={onClose} type="button">
            <X size={18} aria-hidden />
          </button>
        </div>
      </div>
      <div className="job-summary">
        <div className="job-meter">
          <span>音频 · {job.merged_path ? "已就绪" : jobStatusLabel(job)}</span>
          <strong>{job.merged_path ? 100 : progressOf(job)}%</strong>
        </div>
        <progress aria-label="音频进度" value={job.merged_path ? 100 : progressOf(job)} max={100} />
        <div className="job-meter">
          <span>字幕</span>
          <strong>{job.subtitle_status === "pending" ? "等待生成" :
            job.subtitle_status ? subtitleStatusLabels[job.subtitle_status] : "未请求"}</strong>
        </div>
      </div>
      <dl className="detail-list job-overview">
        <dt>语言</dt><dd>{job.language}</dd>
        {!isSubtitleOnlyJob(job) && <><dt>音色</dt><dd>{job.voice.short_name}</dd></>}
        <dt>输入字符</dt><dd>{job.input_characters?.toLocaleString() ?? "—"}</dd>
        {job.total_chunks > 0 && <><dt>片段</dt>
          <dd>{job.completed_chunks}/{job.total_chunks} 完成，失败 {job.failed_chunks}</dd></>}
        <dt>输出目录</dt><dd>{job.output_dir}</dd>
      </dl>
      {(job.error_message || job.error_code) &&
        <p className="job-warning">{job.error_message || job.error_code}</p>}
      <div className="detail-actions">
        {canRecover(job) && (
          <button className="secondary-button" onClick={() => void onJobAction(job.id, "recover")} type="button">
            补跑失败分段
          </button>
        )}
        {canRebuildSubtitles(job) && (
          <>
            <button className="secondary-button" onClick={() => void onJobAction(job.id, "subtitles")} type="button">
              修复字幕
            </button>

          </>
        )}
        <button className="secondary-button" disabled={!job.merged_path} onClick={() => void onOpenPath(job.merged_path, "音频")} type="button">
          打开音频
        </button>
        <button className="secondary-button" disabled={!job.srt_path} onClick={() => void onOpenPath(job.srt_path, "字幕")} type="button">
          打开字幕
        </button>
        <button className="secondary-button" onClick={() => void onReveal(job.merged_path ?? job.srt_path ?? job.output_dir)} type="button">
          打开所在目录
        </button>
        {canDelete(job) && (
          <button className="secondary-button danger-button" onClick={() => void onDeleteJob(job.id)} type="button">
            删除任务记录
          </button>
        )}
      </div>
      <details className="job-technical">
        <summary>高级诊断</summary>
      <dl className="detail-list">
        <dt>任务 ID</dt>
        <dd className="mono">{job.id}</dd>
        <dt>用户意图</dt>
        <dd>
          {job.desired_state ?? "-"}
          {typeof job.revision === "number" ? ` · revision ${job.revision}` : ""}
        </dd>
        <dt>队列</dt>
        <dd>{queueSummary(job)}</dd>
        <dt>执行阶段</dt>
        <dd>
          本地 {job.queue?.local_stage ?? "-"} · 远端 {job.queue?.remote_stage ?? "-"} · 产物{" "}
          {job.queue?.artifact_stage ?? "-"}
        </dd>
        <dt>{isSubtitleOnlyJob(job) ? "导入音频" : "音频产物"}</dt>
        <dd>
          {isSubtitleOnlyJob(job) && job.audio_artifact?.status === "completed"
            ? "已就绪"
            : job.audio_artifact?.status ?? job.status}
          {typeof job.audio_artifact?.duration_ms === "number" && job.audio_artifact.duration_ms > 0
            ? ` · ${formatSeconds(job.audio_artifact.duration_ms / 1_000)}`
            : ""}
        </dd>
        <dt>字幕产物</dt>
        <dd>
          {job.subtitle_artifact?.status ?? job.subtitle_status ?? "-"}
          {job.subtitle_artifact?.timing_source
            ? ` · ${job.subtitle_artifact.timing_source}`
            : ""}
          {job.subtitle_artifact?.cache_hit ? " · 命中缓存" : ""}
        </dd>
        <dt>字幕来源</dt>
        <dd>{job.subtitle_source ?? "-"}</dd>
        <dt>字幕 timing 来源</dt>
        <dd>{job.subtitle_timing_source ?? "-"}</dd>
        <dt>时间候选检查</dt>
        <dd>
          {job.subtitle_quality?.timing_trust?.level ?? "-"}
          {" · 仅时序结构"}
          {job.subtitle_quality?.timing_trust?.provider
            ? ` · ${job.subtitle_quality.timing_trust.provider}`
            : ""}
          {typeof job.subtitle_quality?.timing_trust?.anchor_count === "number"
            ? ` · ${job.subtitle_quality.timing_trust.anchor_count} 个锚点`
            : ""}
        </dd>
        <dt>原文映射覆盖</dt>
        <dd>{typeof mappingCoverage === "number" ? `${(mappingCoverage * 100).toFixed(2)}%` : "未记录"}</dd>
        <dt>字幕发布校验</dt>
        <dd>{job.subtitle_quality?.publication_passed === true ? "已通过"
          : job.subtitle_quality?.publication_passed === false ? "未通过" : "未记录"}</dd>
        <dt>Timing 回退</dt>
        <dd>{job.subtitle_quality?.timing_fallback_reason || "-"}</dd>
        <dt>Timing 候选</dt>
        <dd>
          {evidenceErrors?.timingCandidates ? <p role="status">时间候选读取失败，请刷新重试</p> : null}
          {timingCandidateLines.length ? (
            <ul className="gap-example-list">
              {timingCandidateLines.slice(0, 5).map((line, index) => (
                <li key={`${index}-${line}`}>{line}</li>
              ))}
            </ul>
          ) : (
            "-"
          )}
        </dd>
        <dt>处理阶段</dt>
        <dd>
          {stageEvents.length ? (
            <ol className="stage-event-list">
              {stageEvents.slice(-8).map((event) => (
                <li key={event.id} className={`stage-event ${event.status}`}>
                  <span className="stage-event-marker" aria-hidden />
                  <div>
                    <strong>
                      {stageLabel(event.stage)} · {stageStatusLabel(event.status)}
                    </strong>
                    <span>
                      {event.elapsed_ms != null ? `${formatSeconds(event.elapsed_ms / 1000)} · ` : ""}
                      {event.provider ?? "本地"}
                      {event.attempt > 1 ? ` · 第 ${event.attempt} 次` : ""}
                    </span>
                    {event.error_message ? <small>{event.error_message}</small> : null}
                  </div>
                </li>
              ))}
            </ol>
          ) : (
            evidenceErrors?.stageEvents ? "阶段记录读取失败，请刷新重试" : "暂无阶段记录"
          )}
        </dd>
        <dt>字幕状态</dt>
        <dd>
          {job.subtitle_status ? subtitleStatusLabels[job.subtitle_status] : "-"}
          {job.subtitle_pipeline_version ? `（管线 ${job.subtitle_pipeline_version}）` : ""}
        </dd>
        <dt>字幕质量</dt>
        <dd>
          <div className={`quality-summary ${quality.level}`}>
            <strong>{quality.label}</strong>
            <span>{quality.detail}</span>
          </div>
          {qualityFacts}
          {layoutFacts ? `；排版：${layoutFacts}` : ""}
          {job.subtitle_quality?.warnings?.length
            ? `；警告：${job.subtitle_quality.warnings.join("；")}`
            : ""}
          {job.subtitle_quality?.hard_issues?.length ? (
            <ul className="gap-example-list">
              {job.subtitle_quality.hard_issues.slice(0, 3).map((issue) => (
                <li key={`${issue.sequence}-${issue.code}-${issue.start_ms}`}>
                  发布门禁 #{issue.sequence ?? "?"}: {issue.code || "quality"} ·{" "}
                  {issue.chars ?? "-"} 字 / {issue.duration_ms ?? "-"}ms · CPS{" "}
                  {issue.cps ?? "-"}
                </li>
              ))}
            </ul>
          ) : null}
          {job.subtitle_quality?.large_gap_examples?.length ? (
            <ul className="gap-example-list">
              {job.subtitle_quality.large_gap_examples.slice(0, 3).map((gap) => (
                <li key={`${gap.start_ms}-${gap.end_ms}`}>
                  {gap.chunk_sequence ? `分段 #${gap.chunk_sequence} · ` : ""}
                  {formatSeconds(gap.start_ms / 1_000)}–{formatSeconds(gap.end_ms / 1_000)}
                  （空窗 {formatSeconds(gap.gap_ms / 1_000)}）
                </li>
              ))}
            </ul>
          ) : null}
        </dd>
        <dt>音色系列</dt>
        <dd>
          {job.voice_family ?? "-"}
          {job.batch_state === "experimental" ? "（Batch 实验）" : ""}
          {job.batch_state === "unsupported" || job.supports_batch === false ? "（仅 REST）" : ""}
        </dd>
        <dt>Batch 能力状态</dt>
        <dd>
          {job.batch_state ?? "-"}
          {job.batch_warning ? `：${job.batch_warning}` : ""}
        </dd>
        <dt>{job.mode === "batch" ? "Batch 输入" : "分段数"}</dt>
        <dd>{job.mode === "batch" ? `${job.input_count ?? job.total_chunks} 个` : `${job.total_chunks ?? "-"}`}</dd>
        <dt>音频总时长</dt>
        <dd>{formatSeconds(job.audio_duration_seconds)}</dd>
        <dt>Batch 生成 / 下载</dt>
        <dd>
          {formatSeconds(job.batch_generation_seconds)} / {formatSeconds(job.batch_download_seconds)}
          {job.batch_download_method ? `（${job.batch_download_method}）` : ""}
        </dd>
        <dt>生成实时系数</dt>
        <dd>{job.real_time_factor == null ? "-" : job.real_time_factor.toFixed(3)}</dd>
        <dt>累计请求次数</dt>
        <dd>{job.request_attempts ?? "-"}</dd>
        <dt>REST 合成耗时</dt>
        <dd>
          {job.mode === "rest" ? (
            <>
              墙钟 {formatSeconds(timing?.rest_wall_seconds)}；请求累计{" "}
              {formatSeconds(timing?.rest_request_seconds_sum)}；最长首包等待{" "}
              {formatSeconds(timing?.rest_first_byte_wait_seconds_max)}
            </>
          ) : (
            "-"
          )}
        </dd>
        <dt>REST 活动请求</dt>
        <dd>
          {activeRequests.length ? (
            <ul className="active-request-list">
              {activeRequests.map((chunk) => (
                <li key={chunk.sequence}>
                  <span>#{chunk.sequence}</span>
                  <span>{formatSeconds(chunk.active_elapsed_seconds)}</span>
                  <span>{chunk.last_byte_at ? `已收 ${formatBytes(chunk.received_bytes)}` : "等待首包"}</span>
                  {chunk.request_id ? <span className="mono">{chunk.request_id}</span> : null}
                </li>
              ))}
            </ul>
          ) : (
            "-"
          )}
        </dd>
        <dt>字幕耗时</dt>
        <dd>
          对齐累计 {formatSeconds(timing?.subtitle_alignment_seconds_sum)}；本次总耗时{" "}
          {formatSeconds(timing?.subtitle_progress_elapsed_seconds)}；模型加载{" "}
          {formatSeconds(timing?.subtitle_model_load_seconds)}
        </dd>
        <dt>本次对齐执行</dt>
        <dd>
          {alignmentRuntime?.inference_executed === false
            ? alignmentRuntime.timing_candidate_reused
              ? "复用时间数据，未运行对齐模型" : "未运行对齐模型"
            : alignmentRuntime?.inference_executed === true ? "已运行对齐模型" : "未记录"}
        </dd>
        <dt>字幕 GPU</dt>
        <dd>
          {runtimeCudaUsable === null
            ? "-"
            : runtimeCudaUsable
              ? `CUDA 可用${runtimeDevice ? ` · ${runtimeDevice}` : ""}${
                  runtimeTorch ? ` · torch ${runtimeTorch}` : ""
                }`
              : `${runtimeCudaAvailable ? "GPU 可见但使用 CPU" : "未使用 CUDA"}${
                  runtimeTorch ? ` · torch ${runtimeTorch}` : ""
                }`}
          {runtimeDeviceStatus ? ` · ${runtimeDeviceStatus}` : ""}
          {runtimeWarning ? (
            <p className="muted-text">原因：{runtimeWarning}</p>
          ) : null}
        </dd>
        <dt>字幕对齐进度</dt>
        <dd>
          {alignmentProgress ? (
            <div className="alignment-progress">
              <strong>
                {stageLabel(alignmentProgress.stage ?? alignmentProgress.event ?? "running")}
                {alignmentProgress.model ? ` · ${alignmentProgress.model}` : ""}
              </strong>
              <span>
                {typeof alignmentProgress.current_index === "number" &&
                typeof alignmentProgress.total_items === "number"
                  ? `分段 ${alignmentProgress.current_index}/${alignmentProgress.total_items}`
                  : "准备中"}
                {typeof alignmentProgress.current_sequence === "number"
                  ? ` · #${alignmentProgress.current_sequence}`
                  : ""}
                {typeof alignmentProgress.elapsed_seconds === "number"
                  ? ` · ${formatSeconds(alignmentProgress.elapsed_seconds)}`
                  : ""}
              </span>
              {typeof alignmentProgress.mapping_confidence === "number" ? (
                <span>置信度 {alignmentProgress.mapping_confidence.toFixed(3)}</span>
              ) : null}
              {alignmentProgress.updated_at ? (
                <span className="muted-text">
                  心跳 {new Date(alignmentProgress.updated_at).toLocaleTimeString()}
                </span>
              ) : null}
            </div>
          ) : (
            "-"
          )}
        </dd>
      </dl>
      </details>
    </aside>
  );
}
