import { ArrowUpRight, ChevronDown, ChevronUp, Ellipsis, Pause, Play } from "lucide-react";
import { useState } from "react";
import { jobRowPrimaryAction } from "../../jobForm";
import type { TtsJob } from "../../types";
import { canRecover, canRebuildSubtitles, isSubtitleOnlyJob, jobStatusLabel, progressOf, type JobAction } from "../tasks/taskUtils";

export function StudioQueue({ jobs, total, running, queued, onShow, onUpdate }: {
  jobs: TtsJob[];
  total: number;
  running: number;
  queued: number;
  onShow: (id?: string) => void;
  onUpdate: (id: string, action: JobAction) => Promise<void>;
}) {
  const [expanded, setExpanded] = useState(true);
  return (
    <section className={"studio-queue" + (expanded ? "" : " is-closed")}>
      <header>
        <h2><button type="button" aria-expanded={expanded} onClick={() => setExpanded(value => !value)}>
          任务队列 <span>{total}</span>{expanded ? <ChevronDown size={14}/> : <ChevronUp size={14}/>}
        </button></h2>
        {(running + queued > 0) && <small>运行中 {running} · 排队 {queued}</small>}
        <button type="button" onClick={() => onShow()}><ArrowUpRight size={15}/>全部任务</button>
      </header>
      {expanded && <div className="queue-body">
        {!jobs.length && <p>提交后，任务进度会显示在这里。</p>}
        {jobs.slice(0, 8).map(job => {
          const progress = progressOf(job);
          const action = jobRowPrimaryAction({
            mode: job.mode, batchSubmitted: Boolean(job.batch_submitted), status: job.status,
            canRecover: canRecover(job), canRebuildSubtitles: canRebuildSubtitles(job),
          });
          const direct = action === "pause" || action === "resume";
          const label = action === "pause" ? (job.status === "queued" ? "暂停排队" : "段后暂停") : action === "resume" ? "继续" : "查看详情";
          const status = jobStatusLabel(job);
          return (
            <div key={job.id} className="queue-row">
              <button className="queue-item" type="button" title={job.display_name} onClick={() => onShow(job.id)}>
                <strong>{job.display_name}</strong>
                <small>{isSubtitleOnlyJob(job) ? "仅匹配字幕" : job.voice.short_name + " · " + job.mode.toUpperCase()}</small>
                <progress max={100} value={progress}/><small>{progress}%</small>
                <span title={status} className={"queue-status " + (job.subtitle_status === "needs_repair" ? "repair" : job.status)}>{status}</span>
              </button>
              <button type="button" aria-label={label + "：" + job.display_name} title={label}
                onClick={() => direct ? void onUpdate(job.id, action) : onShow(job.id)}>
                {action === "pause" ? <Pause size={15}/> : action === "resume" ? <Play size={15}/> : <Ellipsis size={16}/>}
              </button>
            </div>
          );
        })}
      </div>}
    </section>
  );
}
