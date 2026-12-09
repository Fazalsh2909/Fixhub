import { X } from "lucide-react";
import {
  AGENT_STATE_LABEL,
  elapsed,
  type AgentExecution,
  type ExecutionModel,
} from "../execution";
import type { Activity } from "../activity";
import type { TaskSummary } from "../types";
import { ActivityRow } from "./ActivityFeed";

interface Props {
  agent: AgentExecution | null;
  model: ExecutionModel;
  task: TaskSummary;
  now: number;
  onClose: () => void;
  onOpenPath?: (path: string) => void;
}

function Section({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <section className="inspect-section">
      <h3>{title}</h3>
      {children}
    </section>
  );
}

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="inspect-field">
      <span>{label}</span>
      <div>{children}</div>
    </div>
  );
}

function EventList({ events }: { events: Activity[] }) {
  if (!events.length) return <p className="inspect-empty">No events recorded for this agent.</p>;
  return (
    <div className="inspect-events">
      {events.map((event, index) => (
        <ActivityRow
          key={event.key}
          activity={event}
          current={index === events.length - 1}
        />
      ))}
    </div>
  );
}

function Overview({ model, task }: { model: ExecutionModel; task: TaskSummary }) {
  const files = Array.from(new Set(model.agents.flatMap((agent) => agent.filesModified)));
  return (
    <>
      <Section title="Context">
        <Field label="Repository">
          <code>{task.repository}</code>
        </Field>
        <Field label="Branch">
          <code>{task.branch || "pending"}</code>
        </Field>
        <Field label="Trigger">{task.trigger_type || "manual"}</Field>
        <Field label="Execution mode">
          {model.mode === "multi" ? "Multi-agent" : "Single agent"}
        </Field>
        <Field label="Stage">{model.stage || "—"}</Field>
        {task.pr_url && (
          <Field label="Pull request">
            <a href={task.pr_url} target="_blank" rel="noreferrer">
              #{task.pr_number}
            </a>
          </Field>
        )}
      </Section>

      <Section title="Changed files">
        {files.length === 0 ? (
          <p className="inspect-empty">No files changed yet.</p>
        ) : (
          <ul className="inspect-files">
            {files.map((path) => (
              <li key={path}>
                <code>{path}</code>
              </li>
            ))}
          </ul>
        )}
      </Section>

      {model.totals && model.mode === "multi" && (
        <Section title="Recorded usage">
          <Field label="Runs">{model.totals.runs}</Field>
          <Field label="Tool calls">{model.totals.tool_calls}</Field>
          <Field label="Model calls">{model.totals.model_calls}</Field>
          <Field label="Input tokens">{model.totals.input_tokens || "unknown"}</Field>
          <Field label="Output tokens">{model.totals.output_tokens || "unknown"}</Field>
        </Section>
      )}

      <p className="inspect-hint">Select an agent to inspect its execution.</p>
    </>
  );
}

export default function AgentInspector({ agent, model, task, now, onClose, onOpenPath }: Props) {
  if (!agent) {
    return (
      <div className="inspector" aria-label="Task context">
        <div className="inspector-head">
          <h2>Context</h2>
        </div>
        <div className="inspector-scroll">
          <Overview model={model} task={task} />
        </div>
      </div>
    );
  }

  const duration = elapsed(agent.startedAt, agent.finishedAt, now);

  return (
    <div className="inspector" aria-label={`${agent.name} details`}>
      <div className="inspector-head">
        <div>
          <h2>{agent.name}</h2>
          <span className="inspector-role">{agent.role}</span>
        </div>
        <button type="button" className="inspector-close" onClick={onClose} aria-label="Close agent details">
          <X size={14} />
        </button>
      </div>

      <div className="inspector-scroll">
        <Section title="Identity">
          <Field label="Role">
            <code>{agent.agentType}</code>
          </Field>
          <Field label="State">{AGENT_STATE_LABEL[agent.state]}</Field>
          <Field label="Assignment">{agent.assignmentId ?? "—"}</Field>
          <Field label="Run">{agent.runId ?? "—"}</Field>
          <Field label="Status">
            <code>{agent.status || "—"}</code>
          </Field>
          <Field label="Started">{agent.startedAt || "—"}</Field>
          <Field label="Finished">{agent.finishedAt || "in progress"}</Field>
          {duration && <Field label="Duration">{duration}</Field>}
        </Section>

        <Section title="Assignment">
          <Field label="Objective">{agent.objective || "—"}</Field>
          {agent.acceptance.length > 0 && (
            <Field label="Deliverables">
              <ul className="inspect-list">
                {agent.acceptance.map((item) => (
                  <li key={item}>{item}</li>
                ))}
              </ul>
            </Field>
          )}
          <Field label="Dependencies">
            {agent.dependencies.length ? agent.dependencies.join(", ") : "none"}
          </Field>
          <Field label="Base commit">
            <code>{agent.baseCommit || "—"}</code>
          </Field>
          {agent.allowedPaths.length > 0 && (
            <Field label="Allowed paths">
              <code>{agent.allowedPaths.join(", ")}</code>
            </Field>
          )}
          {agent.forbiddenPaths.length > 0 && (
            <Field label="Forbidden paths">
              <code>{agent.forbiddenPaths.join(", ")}</code>
            </Field>
          )}
        </Section>

        <Section title="Execution">
          <Field label="Tool calls">{agent.toolCalls}</Field>
          <Field label="Commands">{agent.commands}</Field>
          <Field label="Files read">{agent.filesInspected.length}</Field>
          <Field label="Files changed">{agent.filesModified.length}</Field>
          {agent.filesModified.length > 0 && (
            <ul className="inspect-files">
              {agent.filesModified.map((path) => (
                <li key={path}>
                  <button type="button" className="link-btn" onClick={() => onOpenPath?.(path)}>
                    <code>{path}</code>
                  </button>
                </li>
              ))}
            </ul>
          )}
        </Section>

        <Section title="Output">
          <Field label="Summary">{agent.summary || "—"}</Field>
          <Field label="Patch">
            <code>{agent.patch ? agent.patch.slice(0, 16) : "no patch recorded"}</code>
          </Field>
          {agent.error && <Field label="Error">{agent.error}</Field>}
        </Section>

        <Section title="Usage">
          <Field label="Provider">{agent.provider || "not recorded"}</Field>
          <Field label="Model">{agent.model || "not recorded"}</Field>
          <Field label="Input tokens">{agent.inputTokens ?? "unknown"}</Field>
          <Field label="Output tokens">{agent.outputTokens ?? "unknown"}</Field>
          <Field label="Attempt">{agent.attempt || "—"}</Field>
          <Field label="Revision">{agent.revision}</Field>
        </Section>

        <Section title="Events">
          <EventList events={agent.events.slice(-40)} />
        </Section>
      </div>
    </div>
  );
}
