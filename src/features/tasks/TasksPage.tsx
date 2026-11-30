import { SplitPane } from "../../components/SplitPane";
import type { JobStageAttempt, TimingCandidate, TtsJob } from "../../types";
import { JobDetail, TaskList } from "./TaskCenter";
import type { JobAction } from "./taskUtils";

export function TasksPage({
  detailOpen,
  evidenceErrors,
  jobs,
  jobsTotal,
  queuedCount,
  runningCount,
  selectedJob,
  selectedJobId,
  selectedJobStageEvents,
  selectedJobTimingCandidates,
  onCloseDetail,
  onCopyDetails,
  onDeleteJob,
  onLoadMore,
  onOpenPath,
  onRefresh,
  onReveal,
  onSelectJob,
  onUpdateJob,
}: {
  detailOpen: boolean;
  evidenceErrors?: { timingCandidates: boolean; stageEvents: boolean };
  jobs: TtsJob[];
  jobsTotal: number;
  queuedCount: number;
  runningCount: number;
  selectedJob?: TtsJob;
  selectedJobId: string;
  selectedJobStageEvents?: JobStageAttempt[];
  selectedJobTimingCandidates?: TimingCandidate[];
  onCloseDetail: () => void;
  onCopyDetails: (job: TtsJob) => Promise<void>;
  onDeleteJob: (jobId: string) => Promise<void>;
  onLoadMore: () => Promise<void>;
  onOpenPath: (path: string | null | undefined, label: string) => Promise<void>;
  onRefresh: () => Promise<void>;
  onReveal: (path?: string | null) => Promise<void>;
  onSelectJob: (jobId: string) => void;
  onUpdateJob: (jobId: string, action: JobAction) => Promise<void>;
}) {
  const list = (
    <TaskList
      jobs={jobs}
      queuedCount={queuedCount}
      runningCount={runningCount}
      selectedJobId={selectedJobId}
      serverTotal={jobsTotal}
      onRefresh={() => void onRefresh()}
      onLoadMore={() => void onLoadMore()}
      onSelect={onSelectJob}
      onJobAction={onUpdateJob}
      onDeleteJob={onDeleteJob}
      onReveal={onReveal}
    />
  );

  if (!detailOpen || !selectedJob) {
    return <div className="page-grid detail-closed">{list}</div>;
  }

  return (
    <SplitPane
      className="page-grid task-split-pane"
      defaultPrimaryPercent={60}
      label="调整任务列表和任务详情宽度"
      minPrimaryPercent={42}
      minSecondaryPercent={24}
      storageKey="supeiyin.tasks.detailSplit.v1"
      primary={list}
      secondary={
        <JobDetail
          job={selectedJob}
          stageEvents={selectedJobStageEvents}
          timingCandidates={selectedJobTimingCandidates}
          evidenceErrors={evidenceErrors}
          onClose={onCloseDetail}
          onJobAction={onUpdateJob}
          onDeleteJob={onDeleteJob}
          onOpenPath={onOpenPath}
          onReveal={onReveal}
          onCopyDetails={onCopyDetails}
        />
      }
    />
  );
}
