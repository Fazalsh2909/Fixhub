import { useEffect, useMemo, useRef, useState } from "react";
import { ArrowDown, Filter, Pause, Play, Search } from "lucide-react";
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
  taskId?: number | null;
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

const KINDS: { value: ActivityKind | "all" | "agents" | "tools" | "files" | "commands" | "tests" | "errors" | "model"; label: string }[] = [
  { value: "all", label: "All activity" },
  { value: "model", label: "Model" },
  { value: "agents", label: "Agents" },
  { value: "tools", label: "Tools" },
  { value: "files", label: "Files" },
  { value: "commands", label: "Commands" },
  { value: "tests", label: "Tests" },
  { value: "errors", label: "Errors" },
  { value: "read", label: "File reads" },
  { value: "search", label: "Code search" },
  { value: "edit", label: "File changes" },
  { value: "command", label: "Commands (kind)" },
  { value: "git", label: "Git" },
  { value: "review", label: "Review" },
  { value: "ci", label: "CI" },
  { value: "pull-request", label: "Pull request" },
  { value: "lifecycle", label: "Lifecycle" },
  { value: "error", label: "Errors (kind)" },
];

const STATUSES: { value: StatusFilter; label: string }[] = [
  { value: "all", label: "Any status" },
  { value: "ok", label: "Succeeded" },
  { value: "failed", label: "Failed" },
  { value: "warning", label: "Warning" },
  { value: "info", label: "Info" },
];

export default function ExecutionTimeline({
  taskId,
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
  const [unseen, setUnseen] = useState(0);
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const stick = useRef(true);
  const seenCount = useRef(0);

  const agents = useMemo(() => agentOptions(model, activities), [model, activities]);
  const visible = useMemo(
    () => filterActivities(activities, filter, model.mode),
    [activities, filter, model.mode],
  );

  const resetKey = `${taskId ?? ""}:${model.mode}`;
  useEffect(() => {
    setFilter(EMPTY_FILTER);
    setFollowing(true);
    stick.current = true;
    seenCount.current = 0;
    setUnseen(0);
  }, [resetKey]);

  // Follow new events only while following is on and the user is at the bottom.
  useEffect(() => {
    const element = scrollRef.current;
    if (!element || !following || !stick.current) {
      // Not following: count arrivals the user has not seen at the bottom.
      if (visible.length > seenCount.current && !stick.current) {
        setUnseen(visible.length - seenCount.current);
      }
      seenCount.current = Math.max(seenCount.current, visible.length);
      if (stick.current) setUnseen(0);
      return;
    }
    element.scrollTop = element.scrollHeight;
    seenCount.current = visible.length;
    setUnseen(0);
  }, [visible.length, following]);

  const onScroll = () => {
    const element = scrollRef.current;
    if (!element) return;
    stick.current = element.scrollHeight - element.scrollTop - element.clientHeight < 48;
    if (stick.current) {
      seenCount.current = visible.length;
      setUnseen(0);
    }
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
            <Search size={12} aria-hidden="true" />
            <span className="sr-only">Search activity</span>
            <input
              type="search"
              aria-label="Search activity"
              placeholder="Search output…"
              value={filter.query}
              onChange={(event) =>
                setFilter((prev) => ({ ...prev, query: event.target.value }))
              }
            />
          </label>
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
            setUnseen(0);
            const element = scrollRef.current;
            if (element) element.scrollTop = element.scrollHeight;
          }}
        >
          <ArrowDown size={12} />{" "}
          {unseen > 0 ? `New activity (${unseen})` : "Follow newest events"}
        </button>
      )}
      {!paused && unseen > 0 && (
        <button
          type="button"
          className="timeline-newer"
          onClick={() => {
            setUnseen(0);
            const element = scrollRef.current;
            if (element) element.scrollTop = element.scrollHeight;
          }}
        >
          <ArrowDown size={12} /> New activity ({unseen})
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
