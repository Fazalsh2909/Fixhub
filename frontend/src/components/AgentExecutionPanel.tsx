import {
  ArrowDownRight,
  Bot,
  CircleDashed,
  CircleCheck,
  CircleX,
  Clock,
  FileCode2,
  GitCompare,
  Layers,
  LoaderCircle,
  ShieldCheck,
  TriangleAlert,
  Wrench,
} from "lucide-react";
import type { AgentReviewView } from "../types";
import {
  AGENT_STATE_LABEL,
  agentName,
  elapsed,
  type AgentExecution,
  type AgentState,
  type ExecutionModel,
} from "../execution";

interface Props {
  model: ExecutionModel;
  selected: string | null;
  now: number;
  onSelect: (key: string) => void;
}

const STATE_ICON: Record<AgentState, typeof CircleDashed> = {
  PENDING: CircleDashed,
  WORKING: LoaderCircle,
  COMPLETED: CircleCheck,
  FAILED: CircleX,
  BLOCKED: TriangleAlert,
  NEEDS_REVISION: GitCompare,
  CANCELLED: TriangleAlert,
};

const STATE_TONE: Record<AgentState, string> = {
  PENDING: "neutral",
  WORKING: "info",
  COMPLETED: "success",
  FAILED: "destructive",
  BLOCKED: "warning",
  NEEDS_REVISION: "warning",
  CANCELLED: "neutral",
};

function reviewFor(agent: AgentExecution, reviews: AgentReviewView[]): AgentReviewView | null {
  const own = reviews.filter(
    (review) => agent.assignmentId !== null && review.assignment_id === agent.assignmentId,
  );
  return own.length ? own[own.length - 1] : null;
}

function AgentCard({
  agent,
  selected,
  now,
  reviews,
  onSelect,
}: {
  agent: AgentExecution;
  selected: boolean;
  now: number;
  reviews: AgentReviewView[];
  onSelect: () => void;
}) {
  const Icon = STATE_ICON[agent.state];
  const review = reviewFor(agent, reviews);
  const duration = elapsed(agent.startedAt, agent.finishedAt, now);

  return (
    <article
      className={`agent-card${selected ? " selected" : ""}${agent.running ? " running" : ""}${
        agent.isOrchestrator ? " orchestrator" : ""
      }`}
      data-state={agent.state}
      data-agent={agent.agentType}
      data-testid={`agent-card-${agent.key}`}
    >
      <button type="button" className="agent-card-head" onClick={onSelect} aria-pressed={selected}>
        <span className={`agent-glyph${agent.running ? " live" : ""}`} aria-hidden="true">
          {agent.isOrchestrator ? <Layers size={14} /> : <Bot size={14} />}
        </span>
        <span className="agent-identity">
          <span className="agent-name">{agent.name}</span>
          <span className="agent-role">{agent.role}</span>
        </span>
        <span className="agent-state" data-tone={STATE_TONE[agent.state]}>
          <Icon size={12} className={agent.running ? "spin" : undefined} />
          {AGENT_STATE_LABEL[agent.state]}
        </span>
      </button>

      {agent.parallel && <span className="agent-badge">Running in parallel</span>}
      {agent.revision > 0 && <span className="agent-badge">Revision {agent.revision}</span>}
      {agent.attempt > 1 && <span className="agent-badge">Attempt {agent.attempt}</span>}

      {agent.objective && <p className="agent-objective">{agent.objective}</p>}

      {agent.running && agent.activity && (
        <div className="agent-current">
          <LoaderCircle size={12} className="spin" aria-hidden="true" />
          <span>{agent.activity.title}</span>
        </div>
      )}
      {agent.running && !agent.activity && (
        <div className="agent-current">
          <LoaderCircle size={12} className="spin" aria-hidden="true" />
          <span>Starting — no step recorded yet</span>
        </div>
      )}

      <dl className="agent-stats">
        {duration && (
          <div>
            <dt>
              <Clock size={11} /> Elapsed
            </dt>
            <dd>{duration}</dd>
          </div>
        )}
        <div>
          <dt>
            <Wrench size={11} /> Tool calls
          </dt>
          <dd>{agent.toolCalls}</dd>
        </div>
        {agent.filesModified.length > 0 && (
          <div>
            <dt>
              <FileCode2 size={11} /> Files changed
            </dt>
            <dd>{agent.filesModified.length}</dd>
          </div>
        )}
        {agent.filesInspected.length > 0 && (
          <div>
            <dt>
              <FileCode2 size={11} /> Files read
            </dt>
            <dd>{agent.filesInspected.length}</dd>
          </div>
        )}
        {agent.dependencies.length > 0 && (
          <div>
            <dt>
              <ArrowDownRight size={11} /> Depends on
            </dt>
            <dd>{agent.dependencies.length}</dd>
          </div>
        )}
      </dl>

      {agent.blockedBy.length > 0 && (
        <div className="agent-note warn">Blocked by: {agent.blockedBy.join(", ")}</div>
      )}
      {agent.patch && (
        <div className="agent-note mono">
          <GitCompare size={11} /> patch {agent.patch.slice(0, 10)}
        </div>
      )}
      {review && (
        <div className="agent-note" data-tone={review.decision === "APPROVE" ? "ok" : "warn"}>
          <ShieldCheck size={11} /> Review: {review.decision.replace(/_/g, " ").toLowerCase()}
          {review.findings.length > 0 ? ` · ${review.findings.length} finding(s)` : ""}
        </div>
      )}
      {agent.error && <div className="agent-note err">{agent.error.slice(0, 220)}</div>}
    </article>
  );
}

export default function AgentExecutionPanel({ model, selected, now, onSelect }: Props) {
  const profile = model.planSteps.length ? model.notes : "";
  return (
    <section className="exec-agents" aria-label="Execution plan and agents">
      <div className="exec-panel-head">
        <h2>Execution plan</h2>
        <span className="exec-count">
          {model.agents.length} agent{model.agents.length === 1 ? "" : "s"}
        </span>
      </div>

      {profile && <p className="exec-notes">{profile}</p>}

      {model.planSteps.length > 0 && (
        <ol className="plan-list" aria-label="Planned steps">
          {model.planSteps.map((step) => (
            <li key={step.key} className="plan-step">
              <span className="plan-key">{step.key}</span>
              <span className="plan-body">
                <span className="plan-agent">{agentName(step.agent_type)}</span>
                {step.reason && <span className="plan-reason">{step.reason}</span>}
                {step.depends_on.length > 0 && (
                  <span className="plan-deps">after {step.depends_on.join(", ")}</span>
                )}
              </span>
            </li>
          ))}
        </ol>
      )}

      {model.skipped.length > 0 && (
        <details className="plan-skipped">
          <summary>{model.skipped.length} agent(s) not assigned</summary>
          <ul>
            {model.skipped.map((entry) => (
              <li key={entry.agent}>
                <strong>{agentName(entry.agent)}</strong> — {entry.reason}
              </li>
            ))}
          </ul>
        </details>
      )}

      <div className="exec-panel-head">
        <h2>Agents</h2>
        {model.mode === "single" && <span className="exec-count">single mode</span>}
      </div>

      {model.orchestrator && (
        <AgentCard
          agent={model.orchestrator}
          selected={selected === model.orchestrator.key}
          now={now}
          reviews={model.reviews}
          onSelect={() => onSelect(model.orchestrator!.key)}
        />
      )}

      {model.agents.length === 0 && !model.orchestrator && (
        <div className="exec-empty">
          This task ran on the single-agent path, so it has no specialist assignments. The
          execution agent below is the real run.
        </div>
      )}

      {model.agents.map((agent) => (
        <AgentCard
          key={agent.key}
          agent={agent}
          selected={selected === agent.key}
          now={now}
          reviews={model.reviews}
          onSelect={() => onSelect(agent.key)}
        />
      ))}
    </section>
  );
}
