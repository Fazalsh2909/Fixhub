import {
  ChevronDown,
  ChevronRight,
  CircleAlert,
  CircleCheck,
  CircleDot,
  CircleX,
  Clock,
  Eye,
  FilePenLine,
  FileText,
  GitBranch,
  GitPullRequest,
  ListTree,
  LoaderCircle,
  MessageSquare,
  Search,
  Terminal,
  TriangleAlert,
  type LucideIcon,
} from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import {
  buildActivityFeed,
  currentActivity,
  formatClock,
  formatDuration,
  type Activity,
  type ActivityKind,
  type ActivityTone,
} from "../activity";
import { useTaskEvents } from "../hooks/useTaskEvents";
import { Reveal } from "./ScrollReveal";

interface Props {
  taskId: number | null;
  status?: string | null;
  error?: string | null;
}

const KIND_ICONS: Record<ActivityKind, LucideIcon> = {
  inspect: ListTree,
  read: FileText,
  search: Search,
  edit: FilePenLine,
  command: Terminal,
  git: GitBranch,
  note: MessageSquare,
  model: CircleDot,
  "pull-request": GitPullRequest,
  ci: Clock,
  review: Eye,
  lifecycle: CircleDot,
  error: CircleAlert,
};

const TONE_ICONS: Record<ActivityTone, LucideIcon> = {
  ok: CircleCheck,
  failed: CircleX,
  running: LoaderCircle,
  warning: TriangleAlert,
  info: CircleDot,
};

export interface ActivityRowProps {
  activity: Activity;
  current: boolean;
  delay?: number;
  /** Recorded agent type for this event, when the backend supplies one. */
  agentLabel?: string;
  onAgentSelect?: (agentType: string) => void;
  /** Opens a file mentioned by the event in the existing code/diff views. */
  onOpenPath?: (path: string) => void;
}

export function ActivityRow({
  activity,
  current,
  delay = 0,
  agentLabel,
  onAgentSelect,
  onOpenPath,
}: ActivityRowProps) {
  const [open, setOpen] = useState(false);
  const Icon = KIND_ICONS[activity.kind] || CircleDot;
  const ToneIcon = TONE_ICONS[activity.tone] || CircleDot;
  const clock = formatClock(activity.at);
  const details = activity.details;
  const argEntries = Object.entries(details.args);
  const running = activity.tone === "running";
  const stateLabel = running
    ? "running"
    : details.phase === "model_completed" && details.tool === "model"
      ? activity.tone === "failed"
        ? "failed"
        : "completed"
      : details.tool
        ? activity.tone === "failed"
          ? "failed"
          : "completed"
        : "";
  const hasOutputs = !!(
    details.output ||
    details.stdoutPreview ||
    details.stderrPreview ||
    details.outputPreview
  );

  return (
    <Reveal
      as="article"
      className={`activity-item${current ? " current" : ""}`}
      data-tone={activity.tone}
      data-kind={activity.kind}
      delay={delay}
    >
      <span className="activity-icon" aria-hidden="true">
        <Icon size={14} />
      </span>
      <div className="activity-body">
        <div className="activity-line">
          {agentLabel && (
            <button
              type="button"
              className="activity-agent"
              onClick={() => onAgentSelect?.(agentLabel)}
              title={`Show ${agentLabel}`}
            >
              {agentLabel}
            </button>
          )}
          {details.tool && details.tool !== "model" && (
            <code className="tool-chip">{details.tool}</code>
          )}
          <span className="activity-title">{activity.title}</span>
          {stateLabel && <span className="tool-state">{stateLabel}</span>}
          {details.durationMs !== undefined && (
            <span className="activity-duration">{formatDuration(details.durationMs)}</span>
          )}
          <span className="activity-state" aria-hidden="true">
            <ToneIcon size={12} className={running ? "spin" : undefined} />
          </span>
          {clock && (
            <time className="activity-time" dateTime={activity.at}>
              {clock}
            </time>
          )}
        </div>
        {activity.detail && <div className="activity-detail">{activity.detail}</div>}
        {details.note && (
          <div className="activity-note" data-testid="activity-note">
            <MessageSquare size={11} aria-hidden="true" />
            <span>{details.note}</span>
          </div>
        )}
        {details.error && (
          <div className="activity-detail" data-testid="activity-error">
            {details.error}
          </div>
        )}
        {details.path && onOpenPath && (
          <button
            type="button"
            className="activity-path-link"
            onClick={() => onOpenPath(details.path!)}
          >
            Open {details.path}
          </button>
        )}
        {(details.tool || hasOutputs || argEntries.length > 0) && (
          <button
            type="button"
            className="activity-expand"
            aria-expanded={open}
            onClick={() => setOpen((value) => !value)}
          >
            {open ? <ChevronDown size={12} /> : <ChevronRight size={12} />}
            {details.tool && details.tool !== "model" ? "Input & output" : "Details"}
          </button>
        )}
        {open && (
          <div className="activity-details">
            <dl>
              <div>
                <dt>Event</dt>
                <dd>
                  <code>{details.eventTypes.join(" · ")}</code>
                </dd>
              </div>
              {details.tool && (
                <div>
                  <dt>Tool</dt>
                  <dd>
                    <code>{details.tool}</code>
                    {details.phase ? ` · ${details.phase}` : ""}
                    {details.invocationId ? ` · ${details.invocationId}` : ""}
                  </dd>
                </div>
              )}
              {details.step !== undefined && (
                <div>
                  <dt>Step</dt>
                  <dd>
                    <code>{details.step}</code>
                  </dd>
                </div>
              )}
              {details.path && (
                <div>
                  <dt>Path</dt>
                  <dd>
                    <code>{details.path}</code>
                  </dd>
                </div>
              )}
              {details.command && (
                <div>
                  <dt>Command</dt>
                  <dd>
                    <code>{details.command}</code>
                  </dd>
                </div>
              )}
              {details.cwd && (
                <div>
                  <dt>Working dir</dt>
                  <dd>
                    <code>{details.cwd}</code>
                  </dd>
                </div>
              )}
              {details.exitCode !== undefined && (
                <div>
                  <dt>Exit code</dt>
                  <dd>
                    <code>{details.exitCode === null ? "timeout" : details.exitCode}</code>
                  </dd>
                </div>
              )}
              {details.durationMs !== undefined && (
                <div>
                  <dt>Duration</dt>
                  <dd>
                    <code>{formatDuration(details.durationMs)}</code>
                  </dd>
                </div>
              )}
              {details.timedOut && (
                <div>
                  <dt>Timeout</dt>
                  <dd>Command exceeded its execution limit</dd>
                </div>
              )}
              {argEntries.length > 0 && (
                <div>
                  <dt>Input</dt>
                  <dd>
                    <pre>{JSON.stringify(details.args, null, 2)}</pre>
                  </dd>
                </div>
              )}
            </dl>
            {details.url && (
              <a className="activity-link" href={details.url} target="_blank" rel="noreferrer">
                Open on GitHub
              </a>
            )}
            {hasOutputs && (
              <div className="activity-outputs">
                {details.output && (
                  <>
                    <div className="activity-output-label">
                      output (redacted{details.outputTruncated ? ", truncated" : ""})
                    </div>
                    <pre className="activity-output">{details.output}</pre>
                  </>
                )}
                {details.stdoutPreview && (
                  <>
                    <div className="activity-output-label">
                      stdout (redacted{details.outputTruncated ? ", truncated" : ""})
                    </div>
                    <pre className="activity-output">{details.stdoutPreview}</pre>
                  </>
                )}
                {details.stderrPreview && (
                  <>
                    <div className="activity-output-label">
                      stderr (redacted{details.outputTruncated ? ", truncated" : ""})
                    </div>
                    <pre className="activity-output activity-output-err">{details.stderrPreview}</pre>
                  </>
                )}
                {details.outputPreview && (
                  <>
                    <div className="activity-output-label">
                      output (redacted{details.outputTruncated ? ", truncated" : ""})
                    </div>
                    <pre className="activity-output">{details.outputPreview}</pre>
                  </>
                )}
              </div>
            )}
          </div>
        )}
      </div>
    </Reveal>
  );
}

export default function ActivityFeed({ taskId, status, error }: Props) {
  const [live, setLive] = useState(true);
  const { events, streaming } = useTaskEvents(taskId, live);
  const activities = useMemo(() => buildActivityFeed(events), [events]);
  const current = useMemo(
    () => currentActivity(status, activities, error),
    [status, activities, error],
  );
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const stick = useRef(true);

  const CurrentIcon = current.running ? LoaderCircle : TONE_ICONS[current.tone];

  // A new task starts at the top of its own feed.
  useEffect(() => {
    stick.current = true;
    const element = scrollRef.current;
    if (element) element.scrollTop = element.scrollHeight;
  }, [taskId]);

  // Follow live output only while the user is already at the bottom.
  useEffect(() => {
    const element = scrollRef.current;
    if (!element || !stick.current) return;
    element.scrollTop = element.scrollHeight;
  }, [activities.length]);

  const onScroll = () => {
    const element = scrollRef.current;
    if (!element) return;
    stick.current =
      element.scrollHeight - element.scrollTop - element.clientHeight < 48;
  };

  const emptyMessage = !taskId
    ? "Select a task to follow the agent's activity."
    : (status || "").toUpperCase() === "QUEUED"
      ? "Waiting for a worker — activity appears as soon as the run starts."
      : "No activity yet — the agent's first step appears here.";

  return (
    <section className="activity" aria-label="Agent activity">
      <div className="activity-current" data-tone={current.tone} role="status" aria-live="polite">
        <span className="activity-current-icon">
          <CurrentIcon size={15} className={current.running ? "spin" : undefined} />
        </span>
        <div className="activity-current-text">
          <strong>{current.label}</strong>
          {current.detail && <span>{current.detail}</span>}
        </div>
        <label className="activity-live" title="Follow live agent events">
          <input
            type="checkbox"
            checked={live}
            onChange={(event) => setLive(event.target.checked)}
            aria-label="Follow live agent events"
          />
          <span className={`activity-live-dot${live && streaming ? " online" : ""}`} />
          Live
        </label>
      </div>

      <div className="activity-scroll" ref={scrollRef} onScroll={onScroll}>
        {activities.length === 0 ? (
          <div className="activity-empty">{emptyMessage}</div>
        ) : (
          activities.map((activity, index) => (
            <ActivityRow
              key={activity.key}
              activity={activity}
              current={current.running && index === activities.length - 1}
              delay={Math.min(index * 30, 180)}
            />
          ))
        )}
      </div>
    </section>
  );
}
