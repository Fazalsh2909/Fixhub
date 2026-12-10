import type { Activity } from "../activity";
import type { ExecutionModel } from "../execution";import type { TaskSummary } from "../types";
import ExecutionHeader from "./ExecutionHeader";
import AgentExecutionPanel from "./AgentExecutionPanel";
import ExecutionTimeline from "./ExecutionTimeline";
import QueueStatusPanel from "./QueueStatusPanel";

interface Props {
  task: TaskSummary;
  activities: Activity[];
  model: ExecutionModel;
  selectedAgentKey: string | null;
  streaming: boolean;
  updatedAt: string;
  stale: boolean;
  error: string;
  now: number;
  onSelectAgentKey: (key: string) => void;
  onSelectAgentType: (agentType: string) => void;
  onRetry: () => void;
  /** Refresh tasks/queue/orchestration after a run request. Optional for old callers. */
  onTaskChanged?: () => void;
  /** Recorded queue facts from GET /api/queue/status. Optional. */
  queue?: {
    ok?: boolean;
    workers?: number | null;
    count?: number | null;
    db_queued?: number | null;
    db_queued_stale?: number | null;
    error?: string;
  } | null;
  onRefreshQueue?: () => void;
  onOpenPath?: (path: string) => void;
}

/** Center execution view: header, agents on the left, live trace in the
 *  middle. The inspector is rendered by the shell in the right panel, so
 *  both read the same recorded state. */
export default function ExecutionWorkspace({
  task,
  activities,
  model,
  selectedAgentKey,
  streaming,
  updatedAt,
  stale,
  error,
  now,
  onSelectAgentKey,
  onSelectAgentType,
  onRetry,
  onTaskChanged,
  queue,
  onRefreshQueue,
  onOpenPath,
}: Props) {
  const active = model.agents.find((agent) => agent.running) || null;
  const selected =
    model.agents.find((agent) => agent.key === selectedAgentKey) ||
    (model.orchestrator?.key === selectedAgentKey ? model.orchestrator : null) ||
    null;

  const handleTimelineAgent = (agentType: string) => {
    onSelectAgentType(agentType);
    const byType =
      (model.orchestrator?.agentType === agentType ? model.orchestrator : null) ||
      model.agents.find((agent) => agent.agentType === agentType) ||
      null;
    if (byType) onSelectAgentKey(byType.key);
  };

  return (
    <div className="exec-workspace" data-testid="execution-workspace">
      <ExecutionHeader
        task={task}
        model={model}
        active={active}
        streaming={streaming}
        updatedAt={updatedAt}
        stale={stale}
        now={now}
      />
      {queue != null && onRefreshQueue && (
        <QueueStatusPanel queue={queue} onRefresh={onRefreshQueue} />
      )}
      {error && (
        <div className="exec-error" role="alert">
          <span>{error}</span>
          <button type="button" className="link-btn" onClick={onRetry}>
            Retry
          </button>
        </div>
      )}
      <div className="exec-columns">
        <div className="exec-col-left">
          <AgentExecutionPanel
            model={model}
            selected={selectedAgentKey}
            now={now}
            onSelect={onSelectAgentKey}
          />
        </div>
        <div className="exec-col-center">
          <ExecutionTimeline
            taskId={task.id}
            activities={activities}
            model={model}
            live={streaming || updatedAt !== ""}
            streaming={streaming}
            updatedAt={updatedAt}
            stale={stale}
            selectedAgentType={selected?.agentType ?? null}
            onSelectAgent={handleTimelineAgent}
            onOpenPath={onOpenPath}
          />
        </div>
      </div>
    </div>
  );
}
