import { CircleCheck, CircleX, GitCompare, ShieldCheck } from "lucide-react";
import { agentName, findingsOf, type ExecutionModel } from "../execution";
import type { ChangesInfo, FileDiffInfo, TaskSummary, Verification } from "../types";

/* ------------------------------------------------------------- artifacts */

interface ArtifactsProps {
  model: ExecutionModel;
  changes: ChangesInfo | null;
  files: string[];
  onOpenFile?: (path: string) => void;
}

export function ArtifactsView({ model, changes, files, onOpenFile }: ArtifactsProps) {
  const agents = model.agents.filter((agent) => agent.patch || agent.filesModified.length);
  return (
    <section className="evidence" aria-label="Artifacts">
      <header className="evidence-head">
        <h2>Artifacts</h2>
        <span className="exec-count">{agents.length} agent output(s)</span>
      </header>

      {agents.length === 0 && (
        <p className="evidence-empty">No agent has produced a patch or changed a file yet.</p>
      )}

      {agents.map((agent) => (
        <article key={agent.key} className="evidence-card">
          <div className="evidence-card-head">
            <strong>{agent.name}</strong>
            <span className="evidence-meta">assignment {agent.assignmentId ?? "—"}</span>
          </div>
          <dl className="evidence-fields">
            <div>
              <dt>Patch</dt>
              <dd>
                <code>{agent.patch ? agent.patch.slice(0, 16) : "no patch recorded"}</code>
              </dd>
            </div>
            <div>
              <dt>Status</dt>
              <dd>{agent.status || agent.state}</dd>
            </div>
            {agent.baseCommit && (
              <div>
                <dt>Base commit</dt>
                <dd>
                  <code>{agent.baseCommit.slice(0, 12)}</code>
                </dd>
              </div>
            )}
            <div>
              <dt>Files changed</dt>
              <dd>{agent.filesModified.length}</dd>
            </div>
          </dl>
          {agent.filesModified.length > 0 && (
            <ul className="evidence-files">
              {agent.filesModified.map((path) => (
                <li key={path}>
                  <button type="button" className="link-btn" onClick={() => onOpenFile?.(path)}>
                    <code>{path}</code>
                  </button>
                </li>
              ))}
            </ul>
          )}
        </article>
      ))}

      <article className="evidence-card">
        <div className="evidence-card-head">
          <strong>Integrated workspace</strong>
          <span className="evidence-meta">{changes?.source || "workspace"}</span>
        </div>
        {files.length === 0 ? (
          <p className="evidence-empty">No changed files recorded for this task.</p>
        ) : (
          <ul className="evidence-files">
            {files.map((path) => (
              <li key={path}>
                <button type="button" className="link-btn" onClick={() => onOpenFile?.(path)}>
                  <code>{path}</code>
                </button>
              </li>
            ))}
          </ul>
        )}
        {changes?.counts && (
          <p className="evidence-meta">
            {changes.counts.total} changed · {changes.counts.added} added ·{" "}
            {changes.counts.modified} modified · {changes.counts.deleted} deleted
          </p>
        )}
      </article>
    </section>
  );
}

/* --------------------------------------------------------------- reviews */

export function ReviewsView({ model }: { model: ExecutionModel }) {
  const findings = findingsOf(model.reviews);
  return (
    <section className="evidence" aria-label="Reviews">
      <header className="evidence-head">
        <h2>Reviews</h2>
        <span className="exec-count">
          {model.reviews.length} review{model.reviews.length === 1 ? "" : "s"}
        </span>
      </header>

      {model.reviews.length === 0 && (
        <p className="evidence-empty">
          No review has been recorded for this task. Reviews appear after the agents produce a
          patch.
        </p>
      )}

      {model.reviews.map((review) => (
        <article key={review.id} className="evidence-card">
          <div className="evidence-card-head">
            <strong>
              <ShieldCheck size={13} /> Round {review.round} · {review.decision.replace(/_/g, " ")}
            </strong>
            <span className="evidence-meta">
              {review.created_at ? new Date(review.created_at).toLocaleString() : ""}
            </span>
          </div>
          {review.notes && <p className="evidence-text">{review.notes}</p>}
          {review.findings.length > 0 && (
            <ul className="finding-list">
              {review.findings.map((finding, index) => (
                <li key={`${review.id}-${index}`} data-severity={finding.severity}>
                  <span className="finding-severity">{finding.severity}</span>
                  <span className="finding-body">
                    <span>{finding.message}</span>
                    {finding.paths.length > 0 && (
                      <code className="finding-path">{finding.paths.join(", ")}</code>
                    )}
                    {finding.suggestion && (
                      <span className="finding-suggestion">{finding.suggestion}</span>
                    )}
                  </span>
                </li>
              ))}
            </ul>
          )}
        </article>
      ))}

      {findings.length > 0 && (
        <p className="evidence-meta">
          {findings.filter(({ finding }) => ["blocker", "major"].includes(finding.severity)).length}{" "}
          blocking finding(s)
        </p>
      )}
    </section>
  );
}

/* ---------------------------------------------------------- verification */

export function VerificationView({
  model,
  verification,
  diff,
}: {
  model: ExecutionModel;
  verification: Verification | null;
  diff: FileDiffInfo | null;
}) {
  const summary = model.verification || {};
  const rawChecks = Array.isArray(summary.checks)
    ? (summary.checks as {
        name?: string;
        passed?: boolean;
        status?: string;
        exit_code?: number;
        command?: string;
        duration_ms?: number;
      }[])
    : [];
  const checks = rawChecks.map((check) => ({
    name: check.name || "check",
    status: check.status || (check.passed === true ? "PASSED" : "FAILED"),
    passed: check.passed === true || (check.status || "").toUpperCase() === "PASSED",
    exit_code:
      typeof check.exit_code === "number"
        ? check.exit_code
        : typeof check.duration_ms === "number" || check.command
          ? check.exit_code
          : undefined,
  }));
  const commands = rawChecks
    .filter((check) => check.command)
    .map((check) => ({
      command: String(check.command || ""),
      exit_code: typeof check.exit_code === "number" ? check.exit_code : undefined,
      duration_ms: typeof check.duration_ms === "number" ? check.duration_ms : undefined,
    }));
  const failuresFromSummary = Array.isArray(summary.failures)
    ? (summary.failures as unknown[])
    : [];
  const failedChecks = rawChecks.filter((check) => {
    const status = (check.status || "").toUpperCase();
    return status === "FAILED" || status === "ERROR" || check.passed === false;
  });
  const failures =
    failuresFromSummary.length > 0
      ? failuresFromSummary
      : failedChecks.map((check) => String(check.name || "check"));

  return (
    <section className="evidence" aria-label="Verification">
      <header className="evidence-head">
        <h2>Verification</h2>
        <span className="exec-count">
          {String(summary.status || verification?.status || "not recorded")}
        </span>
      </header>

      {checks.length === 0 && commands.length === 0 && !verification ? (
        <p className="evidence-empty">No verification has run for this task yet.</p>
      ) : (
        <>
          {verification && verification.checks.length > 0 && (
            <ul className="checks" aria-label="Verification checks">
              {verification.checks.map((check) => (
                <li key={check.name} className={check.passed ? "pass" : "fail"}>
                  {check.passed ? <CircleCheck size={13} /> : <CircleX size={13} />} {check.name}
                </li>
              ))}
            </ul>
          )}

          {commands.length > 0 && (
            <article className="evidence-card">
              <div className="evidence-card-head">
                <strong>
                  <GitCompare size={13} /> Commands executed
                </strong>
              </div>
              <ul className="command-list">
                {commands.map((command, index) => (
                  <li key={`${command.command}-${index}`}>
                    <code>{command.command}</code>
                    <span data-tone={command.exit_code === 0 ? "ok" : "failed"}>
                      exit {command.exit_code ?? "?"}
                    </span>
                    {typeof command.duration_ms === "number" && (
                      <span className="evidence-meta">{command.duration_ms} ms</span>
                    )}
                  </li>
                ))}
              </ul>
            </article>
          )}

          {failures.length > 0 && (
            <article className="evidence-card failed">
              <div className="evidence-card-head">
                <strong>Failures</strong>
              </div>
              <ul className="evidence-files">
                {failures.map((failure, index) => (
                  <li key={index}>
                    <code>{typeof failure === "string" ? failure : JSON.stringify(failure)}</code>
                  </li>
                ))}
              </ul>
            </article>
          )}

          {verification && verification.commands_run.length > 0 && (
            <article className="evidence-card">
              <div className="evidence-card-head">
                <strong>Task run commands</strong>
              </div>
              <ul className="command-list">
                {verification.commands_run.map((item, index) => (
                  <li key={`${item.command}-${index}`}>
                    <code>{item.command}</code>
                    <span className="evidence-meta">{item.at}</span>
                  </li>
                ))}
              </ul>
            </article>
          )}
        </>
      )}

      {diff?.available === false && <p className="evidence-meta">{diff.message}</p>}
      {model.verificationReport && (
        <p className="evidence-meta mono">report {model.verificationReport}</p>
      )}
    </section>
  );
}

/* ------------------------------------------------------------- delivery */

export function DeliveryView({
  task,
  model,
}: {
  task: TaskSummary;
  model: ExecutionModel;
}) {
  return (
    <section className="evidence" aria-label="GitHub delivery">
      <header className="evidence-head">
        <h2>GitHub delivery</h2>
        <span className="exec-count">{task.status}</span>
      </header>
      <article className="evidence-card">
        <dl className="evidence-fields">
          <div>
            <dt>Repository</dt>
            <dd>
              <code>{task.repository}</code>
            </dd>
          </div>
          <div>
            <dt>Branch</dt>
            <dd>
              <code>{task.branch || "not created"}</code>
            </dd>
          </div>
          <div>
            <dt>Commit</dt>
            <dd>
              <code>{task.commit_sha ? task.commit_sha.slice(0, 12) : "not created"}</code>
            </dd>
          </div>
          <div>
            <dt>Pull request</dt>
            <dd>
              {task.pr_url ? (
                <a href={task.pr_url} target="_blank" rel="noreferrer">
                  #{task.pr_number}
                </a>
              ) : (
                "not opened"
              )}
            </dd>
          </div>
          <div>
            <dt>CI</dt>
            <dd>{task.status === "AWAITING_CI" ? "monitoring" : task.status}</dd>
          </div>
          {model.orchestrator && (
            <div>
              <dt>Repair rounds</dt>
              <dd>{model.orchestrator.revision}</dd>
            </div>
          )}
          <div>
            <dt>Final outcome</dt>
            <dd>{task.status}</dd>
          </div>
          {task.error && (
            <div>
              <dt>Error</dt>
              <dd>{task.error}</dd>
            </div>
          )}
        </dl>
      </article>

      <h3 className="evidence-subhead">Agent outcomes</h3>
      {model.agents.length === 0 ? (
        <p className="evidence-empty">No specialist assignments for this task.</p>
      ) : (
        <ul className="outcome-list">
          {model.agents.map((agent) => (
            <li key={agent.key}>
              <strong>{agentName(agent.agentType)}</strong>
              <span data-tone={agent.state === "COMPLETED" ? "ok" : "neutral"}>
                {agent.state.toLowerCase().replace(/_/g, " ")}
              </span>
              <span className="evidence-meta">
                {agent.filesModified.length} file(s) changed
              </span>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
