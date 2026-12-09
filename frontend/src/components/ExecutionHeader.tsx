import { AlertTriangle, ArrowUpRight, CircleDot, GitBranch, LoaderCircle, Radio } from "lucide-react";
import {
  elapsed,
  queueWaitSeconds,
  type AgentExecution,
  type ExecutionModel,
} from "../execution";
import { TaskStatus } from "./ui";
import type { TaskSummary } from "../types";

interface Props {
  task: TaskSummary;
  model: ExecutionModel;
  active: AgentExecution | null;
  streaming: boolean;
  updatedAt: string;
  stale: boolean;
  now: number;
}

function triggerLabel(task: TaskSummary): string {
  if (task.trigger_type === "issue" && task.issue_number) return `Issue #${task.issue_number}`;
  if (task.trigger_type === "ci") return "CI failure";
  return task.trigger_type ? task.trigger_type.replace(/_/g, " ") : "Manual";
}

/** Short duration label for the queue wait (a recorded number of seconds). */
function waitLabel(seconds: number): string {
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m ${seconds % 60}s`;
  const hours = Math.floor(minutes / 60);
  return `${hours}h ${minutes % 60}m`;
}

export default function ExecutionHeader({
  task,
  model,
  active,
  streaming,
  updatedAt,
  stale,
  now,
}: Props) {
  const status = (task.status || "").toUpperCase();
  const started = model.orchestrator?.startedAt || task.created_at || "";
  const finished =
    model.orchestrator?.finishedAt ||
    (["COMPLETED", "FAILED", "CANCELLED"].includes(status) ? task.updated_at || "" : "");
  const duration = elapsed(started, finished, now);
  // Queue wait is its own clock: time waiting for a worker, not task age.
  const queueWait = queueWaitSeconds(task, now);
  const stuck = Boolean(task.queue_stuck) && status === "QUEUED";

  return (
    <header className="exec-header" aria-label="Task execution header">
      <div className="exec-head-main">
        <div className="exec-title-row">
          <code className="exec-task-id">#{task.id}</code>
          <h1>{task.issue_title || `${task.trigger_type} · ${task.repository}`}</h1>
        </div>
        <div className="exec-meta">
          <span className="exec-meta-item">{task.repository}</span>
          {task.branch && (
            <span className="exec-meta-item">
              <GitBranch size={12} /> <code>{task.branch}</code>
            </span>
          )}
          <span className="exec-meta-item">Trigger: {triggerLabel(task)}</span>
          <span className="exec-meta-item exec-mode">
            {model.mode === "multi" ? "Multi-agent" : "Single agent"}
          </span>
        </div>
      </div>

      <div className="exec-head-status">
        <TaskStatus status={task.status} />
        <div className="exec-stage" data-testid="execution-stage">
          <span className="exec-stage-label">Stage</span>
          <strong>{model.stage || "—"}</strong>
        </div>
        {active && (
          <div className="exec-active" data-testid="active-agent">
            <LoaderCircle size={13} className="spin" aria-hidden="true" />
            <span>
              <strong>{active.name}</strong> is working
            </span>
          </div>
        )}
        {!active && model.waiting && (
          <div className="exec-waiting" data-testid="execution-waiting">
            <CircleDot size={13} aria-hidden="true" />
            <span>{model.waiting}</span>
          </div>
        )}
        {queueWait != null && (
          <div className="exec-queue" data-testid="execution-queue-wait">
            <span className="exec-stage-label">Queue wait</span>
            <code>{waitLabel(queueWait)}</code>
          </div>
        )}
        {duration && (
          <div className="exec-duration" data-testid="execution-duration">
            <span className="exec-stage-label">Elapsed</span>
            <code>{duration}</code>
          </div>
        )}
        <div
          className={`exec-live${streaming ? " online" : ""}${stale ? " stale" : ""}`}
          role="status"
          aria-live="polite"
          title={
            updatedAt
              ? `Last refreshed ${new Date(updatedAt).toLocaleTimeString()}`
              : "Waiting for the first refresh"
          }
        >
          <Radio size={12} aria-hidden="true" />
          {stale ? "Reconnecting" : streaming ? "Live" : "Polling"}
        </div>
        {task.pr_url && (
          <a className="exec-pr" href={task.pr_url} target="_blank" rel="noreferrer">
            PR #{task.pr_number} <ArrowUpRight size={12} />
          </a>
        )}
      </div>
      {stuck && (
        <div className="exec-queue-stuck" role="status" data-testid="queue-stuck">
          <AlertTriangle size={13} aria-hidden="true" />
          <span>
            {task.error
              ? task.error
              : "This task is still queued. FixHub keeps retrying it automatically."}
          </span>
        </div>
      )}
    </header>
  );
}
