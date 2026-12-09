import { useEffect, useMemo, useRef, useState } from "react";
import { ArrowDown, Filter, Pause, Play } from "lucide-react";
import {
  agentKeyOf,
  agentName,
  agentOptions,
  EMPTY_FILTER,
  filterActivities,
  type ActivityFilter,
  type ExecutionModel,
  type StatusFilter,
} from "../execution";
import type { Activity, ActivityKind } from "../activity";
import { formatClock } from "../activity";
import { ActivityRow } from "./ActivityFeed";

interface Props {
  activities: Activity[];
  model: ExecutionModel;
  live: boolean;
  streaming: boolean;
  updatedAt: string;
  stale: boolean;
  selectedAgentType: string | null;
  onSelectAgent: (agentType: string) => void;
  onOpenPath?: (path: string) => void;
}

const KINDS: { value: ActivityKind | "all"; label: string }[] = [
  { value: "all", label: "All activity" },
  { value: "read", label: "File reads" },
  { value: "search", label: "Code search" },
  { value: "edit", label: "File changes" },
  { value: "command", label: "Commands" },
  { value: "git", label: "Git" },
  { value: "review", label: "Review" },
  { value: "ci", label: "CI" },
  { value: "pull-request", label: "Pull request" },
  { value: "lifecycle", label: "Lifecycle" },
  { value: "error", label: "Errors" },
];

const STATUSES: { value: StatusFilter; label: string }[] = [
  { value: "all", label: "Any status" },
  { value: "ok", label: "Succeeded" },
  { value: "failed", label: "Failed" },
  { value: "warning", label: "Warning" },
  { value: "info", label: "Info" },
];

export default function ExecutionTimeline({
  activities,
  model,
  live,
  streaming,
  updatedAt,
  stale,
  selectedAgentType,
  onSelectAgent,
  onOpenPath,
}: Props) {
  const [filter, setFilter] = useState<ActivityFilter>(EMPTY_FILTER);
  const [following, setFollowing] = useState(true);
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const stick = useRef(true);

  const agents = useMemo(() => agentOptions(model, activities), [model, activities]);
  const visible = useMemo(
    () => filterActivities(activities, filter, model.mode),
    [activities, filter, model.mode],
  );

  useEffect(() => {
    setFilter(EMPTY_FILTER);
    setFollowing(true);
    stick.current = true;
  }, [model.mode]);

  // Follow new events only while following is on and the user is at the bottom.
  useEffect(() => {
    const element = scrollRef.current;
    if (!element || !following || !stick.current) return;
    element.scrollTop = element.scrollHeight;
  }, [visible.length, following]);

  const onScroll = () => {
    const element = scrollRef.current;
    if (!element) return;
    stick.current = element.scrollHeight - element.scrollTop - element.clientHeight < 48;
  };

  const paused = !following;
  const latest = activities.length ? activities[activities.length - 1] : null;

  return (
    <section className="exec-timeline" aria-label="Live technical trace">
      <div className="exec-panel-head timeline-head">
        <h2>Live trace</h2>
        <span className="exec-count" data-testid="timeline-count">
          {visible.length}/{activities.length} events
        </span>
        <div className="timeline-controls">
          <label className="timeline-field">
            <Filter size={12} aria-hidden="true" />
            <span className="sr-only">Filter by agent</span>
            <select
              aria-label="Filter by agent"
              value={filter.agent}
              onChange={(event) =>
                setFilter((prev) => ({ ...prev, agent: event.target.value }))
              }
            >
              <option value="all">All agents</option>
              {agents.map((agent) => (
                <option key={agent} value={agent}>
                  {agent === "unattributed" ? "Unattributed" : agentName(agent)}
                </option>
              ))}
            </select>
          </label>
          <label className="timeline-field">
            <span className="sr-only">Filter by event type</span>
            <select
              aria-label="Filter by event type"
              value={filter.kind}
              onChange={(event) => setFilter((prev) => ({ ...prev, kind: event.target.value }))}
            >
              {KINDS.map((kind) => (
                <option key={kind.value} value={kind.value}>
                  {kind.label}
                </option>
              ))}
            </select>
          </label>
          <label className="timeline-field">
            <span className="sr-only">Filter by status</span>
            <select
              aria-label="Filter by status"
              value={filter.status}
              onChange={(event) =>
                setFilter((prev) => ({ ...prev, status: event.target.value as StatusFilter }))
              }
            >
              {STATUSES.map((status) => (
                <option key={status.value} value={status.value}>
                  {status.label}
                </option>
              ))}
            </select>
          </label>
          <button
            type="button"
            className={`timeline-follow${following ? " on" : ""}`}
            aria-pressed={following}
            onClick={() => {
              setFollowing((value) => !value);
              if (!following) {
                const element = scrollRef.current;
                if (element) element.scrollTop = element.scrollHeight;
              }
            }}
          >
            {following ? <Pause size={12} /> : <Play size={12} />}
            {following ? "Following" : "Paused"}
          </button>
        </div>
      </div>

      <div className="timeline-meta">
        <span
          className={`timeline-live${live && streaming ? " online" : ""}${stale ? " stale" : ""}`}
          role="status"
          aria-live="polite"
          data-testid="timeline-live"
        >
          {stale
            ? "Live updates failing — showing the last recorded state"
            : live && streaming
              ? "Streaming live"
              : "Polling for updates"}
        </span>
        {updatedAt && (
          <span className="timeline-refresh">Refreshed {formatClock(updatedAt)}</span>
        )}
        {latest && <span className="timeline-refresh">Latest {formatClock(latest.at)}</span>}
      </div>

      <div className="timeline-scroll" ref={scrollRef} onScroll={onScroll}>
        {activities.length === 0 ? (
          <div className="activity-empty">
            No activity recorded yet. Steps appear here as the agents work.
          </div>
        ) : visible.length === 0 ? (
          <div className="activity-empty">
            No events match this filter.
            <button type="button" className="link-btn" onClick={() => setFilter(EMPTY_FILTER)}>
              Clear filters
            </button>
          </div>
        ) : (
          visible.map((activity, index) => {
            const agentType = agentKeyOf(activity, model.mode);
            return (
              <ActivityRow
                key={activity.key}
                activity={activity}
                current={model.agents.some((agent) => agent.running) && index === visible.length - 1}
                agentLabel={
                  model.mode === "multi" || activity.agent?.type
                    ? agentName(agentType)
                    : undefined
                }
                onAgentSelect={() => onSelectAgent(agentType)}
                onOpenPath={onOpenPath}
              />
            );
          })
        )}
      </div>

      {paused && (
        <button
          type="button"
          className="timeline-newer"
          onClick={() => {
            setFollowing(true);
            const element = scrollRef.current;
            if (element) element.scrollTop = element.scrollHeight;
          }}
        >
          <ArrowDown size={12} /> Follow newest events
        </button>
      )}

      <div className="timeline-hint">
        Selected agent filter:{" "}
        <strong>
          {selectedAgentType
            ? selectedAgentType === "single"
              ? "Execution agent"
              : agentName(selectedAgentType)
            : "none"}
        </strong>
      </div>
    </section>
  );
}
