import { humanize, isTestCommand, type Activity, type ActivityKind } from "./activity";
import type {
  AgentReviewView,
  AgentRunView,
  AssignmentView,
  OrchestrationView,
  PlanStepView,
  ReviewFindingView,
  TaskSummary,
} from "./types";

/** The states the agent panel shows. Derived from recorded statuses only. */
export type AgentState =
  | "PENDING"
  | "WORKING"
  | "COMPLETED"
  | "FAILED"
  | "BLOCKED"
  | "NEEDS_REVISION"
  | "CANCELLED";

export const AGENT_STATE_LABEL: Record<AgentState, string> = {
  PENDING: "Pending",
  WORKING: "Working",
  COMPLETED: "Completed",
  FAILED: "Failed",
  BLOCKED: "Blocked",
  NEEDS_REVISION: "Needs revision",
  CANCELLED: "Cancelled",
};

/** Display vocabulary for the registered agent types. This is static labeling
 *  of real assignments, never an assignment itself. */
const AGENT_ROLES: Record<string, { name: string; role: string }> = {
  orchestrator: {
    name: "Orchestrator",
    role: "Plan, delegate, review and approve; never edits code.",
  },
  issue_fixer: {
    name: "Issue Fixer",
    role: "Fix application bugs and implement scoped feature requests.",
  },
  cicd_fixer: {
    name: "CI/CD Fixer",
    role: "Repair build, workflow, dependency and pipeline failures.",
  },
  test_engineer: {
    name: "Test Engineer",
    role: "Add or repair regression coverage without weakening assertions.",
  },
  code_reviewer: {
    name: "Code Reviewer",
    role: "Independently review correctness, scope and regressions of the diff.",
  },
  security_reviewer: {
    name: "Security Reviewer",
    role: "Review auth, secrets, sandbox and permission changes.",
  },
  investigator: {
    name: "Investigation Agent",
    role: "Read-only root-cause investigation with evidence-backed hypotheses.",
  },
  single: {
    name: "Execution agent",
    role: "The single-agent run (EXECUTION_MODE=single) for this task.",
  },
};

export function agentName(agentType: string): string {
  return AGENT_ROLES[agentType]?.name || humanize(agentType) || "Agent";
}

export function agentRole(agentType: string): string {
  return AGENT_ROLES[agentType]?.role || "";
}

export interface AgentExecution {
  /** Stable identity of the card ("assignment:12" or "single"). */
  key: string;
  assignmentId: number | null;
  runId: number | null;
  agentType: string;
  name: string;
  role: string;
  state: AgentState;
  /** The raw recorded status, shown as metadata. */
  status: string;
  objective: string;
  baseCommit: string;
  acceptance: string[];
  allowedPaths: string[];
  forbiddenPaths: string[];
  dependencies: string[];
  /** Dependencies that did not finish successfully. */
  blockedBy: string[];
  revision: number;
  startedAt: string;
  finishedAt: string;
  toolCalls: number;
  commands: number;
  filesInspected: string[];
  filesModified: string[];
  patch: string;
  summary: string;
  error: string;
  provider: string;
  model: string;
  attempt: number;
  inputTokens: number | null;
  outputTokens: number | null;
  activity: Activity | null;
  events: Activity[];
  isOrchestrator: boolean;
  running: boolean;
  /** True when another agent is running at the same time. */
  parallel: boolean;
}

export interface ExecutionModel {
  mode: "single" | "multi";
  agents: AgentExecution[];
  orchestrator: AgentExecution | null;
  stage: string;
  waiting: string;
  reviews: AgentReviewView[];
  planSteps: PlanStepView[];
  skipped: { agent: string; reason: string }[];
  notes: string;
  totals: OrchestrationView["totals"];
  verification: Record<string, unknown>;
  verificationReport: string;
}

const ASSIGNMENT_STATE: Record<string, AgentState> = {
  PENDING: "PENDING",
  QUEUED: "PENDING",
  RUNNING: "WORKING",
  COMPLETED: "COMPLETED",
  PARTIAL: "NEEDS_REVISION",
  FAILED: "FAILED",
  BLOCKED: "BLOCKED",
  CANCELLED: "CANCELLED",
};

const RUN_STATE: Record<string, AgentState> = {
  QUEUED: "PENDING",
  STARTED: "WORKING",
  RUNNING: "WORKING",
  COMPLETED: "COMPLETED",
  PARTIAL: "NEEDS_REVISION",
  FAILED: "FAILED",
  BLOCKED: "BLOCKED",
  CANCELLED: "CANCELLED",
};

const STAGE_LABELS: Record<string, string> = {
  RECEIVED: "Received",
  ORCHESTRATING: "Planning",
  PLANNED: "Plan ready",
  AGENTS_RUNNING: "Agents working",
  AGENT_REVIEW: "Reviewing the diff",
  REVISION_REQUIRED: "Revision required",
  APPROVED_FOR_VERIFICATION: "Approved for verification",
  VERIFYING: "Verifying",
  VERIFICATION_FAILED: "Verification failed",
  READY_FOR_PR: "Ready for pull request",
  PR_CREATING: "Creating the pull request",
  PR_OPENED: "Pull request opened",
  CI_MONITORING: "Monitoring CI",
  COMPLETED: "Completed",
  FAILED: "Failed",
  NEEDS_HUMAN: "Waiting for a human",
};

const TASK_STAGE: Record<string, string> = {
  QUEUED: "Queued",
  RUNNING: "Running",
  NEEDS_REVIEW: "Waiting for your review",
  AWAITING_CI: "Monitoring CI",
  COMPLETED: "Completed",
  FAILED: "Failed",
  BLOCKED: "Blocked",
  CANCELLED: "Cancelled",
};

function latestRun(runs: AgentRunView[], assignmentId: number | null): AgentRunView | null {
  const own = runs.filter((run) => run.assignment_id === assignmentId);
  return own.length ? own[own.length - 1] : null;
}

function stateOf(
  assignment: string,
  run: AgentRunView | null,
): AgentState {
  const fromRun = run ? RUN_STATE[(run.status || "").toUpperCase()] : undefined;
  const fromAssignment = ASSIGNMENT_STATE[(assignment || "").toUpperCase()];
  // The run is the finer record once it exists.
  return fromRun || fromAssignment || "PENDING";
}

function uniq(values: string[]): string[] {
  return Array.from(new Set(values.filter(Boolean)));
}

function filesOf(events: Activity[]): { inspected: string[]; modified: string[] } {
  const inspected: string[] = [];
  const modified: string[] = [];
  for (const event of events) {
    const path = event.details.path || "";
    if (!path) continue;
    if (event.kind === "edit") modified.push(path);
    else if (event.kind === "read" || event.kind === "search" || event.kind === "inspect") {
      inspected.push(path);
    }
  }
  return { inspected: uniq(inspected), modified: uniq(modified) };
}

function eventsFor(
  activities: Activity[],
  agentType: string,
  assignmentId: number | null,
  runId: number | null = null,
): Activity[] {
  return activities.filter((item) => {
    if (!item.agent) return false;
    if (assignmentId !== null) {
      return item.agent.assignmentId === assignmentId || (runId !== null && item.agent.runId === runId);
    }
    return item.agent.type === agentType;
  });
}

function cardFor(
  assignment: AssignmentView,
  runs: AgentRunView[],
  activities: Activity[],
  siblings: AssignmentView[],
): AgentExecution {
  const run = latestRun(runs, assignment.id);
  const state = stateOf(assignment.status, run);
  const own = eventsFor(activities, assignment.agent_type, assignment.id, run?.id ?? null);
  const files = filesOf(own);
  const blockedBy = (assignment.dependencies || []).filter((key) => {
    const dep = siblings.find((row) => `assignment:${row.id}` === key || row.agent_type === key);
    return dep ? !["COMPLETED", "PARTIAL"].includes((dep.status || "").toUpperCase()) : false;
  });
  return {
    key: `assignment:${assignment.id}`,
    assignmentId: assignment.id,
    runId: run?.id ?? null,
    agentType: assignment.agent_type,
    name: agentName(assignment.agent_type),
    role: run?.role || agentRole(assignment.agent_type),
    state,
    status: run?.status || assignment.status || "",
    objective: assignment.objective || "",
    baseCommit: assignment.base_commit || "",
    acceptance: assignment.acceptance_criteria || [],
    allowedPaths: assignment.scope?.allowed_paths || [],
    forbiddenPaths: assignment.scope?.forbidden_paths || [],
    dependencies: assignment.dependencies || [],
    blockedBy,
    revision: assignment.revision || 0,
    startedAt: run?.started_at || assignment.created_at || "",
    finishedAt: run?.finished_at || "",
    toolCalls: run?.tool_calls || own.filter((item) => item.details.tool).length,
    commands: run?.commands_run || own.filter((item) => item.kind === "command").length,
    filesInspected: files.inspected,
    filesModified: files.modified,
    patch: run?.patch_sha256 || "",
    summary: run?.summary || "",
    error: run?.error || assignment.error || "",
    provider: run?.provider || "",
    model: run?.model || "",
    attempt: run?.attempt || 0,
    inputTokens: run?.input_tokens ?? null,
    outputTokens: run?.output_tokens ?? null,
    activity: own.length ? own[own.length - 1] : null,
    events: own,
    isOrchestrator: false,
    running: state === "WORKING",
    parallel: false,
  };
}

/** The orchestrator is a real run-level actor: its state comes from the
 *  orchestration row and its activity from unattributed lifecycle events. */
function orchestratorCard(view: OrchestrationView, activities: Activity[]): AgentExecution {
  const run = view.run;
  const status = (run?.status || "RECEIVED").toUpperCase();
  const state: AgentState =
    status === "ORCHESTRATING" || status === "PR_CREATING"
      ? "WORKING"
      : status === "FAILED"
        ? "FAILED"
        : status === "NEEDS_HUMAN"
          ? "BLOCKED"
          : "COMPLETED";
  const owned = activities.filter((item) => item.agent === null);
  const decisions = owned.filter((item) => item.details.eventTypes.some((t) => t.includes("DECISION")));
  return {
    key: "orchestrator",
    assignmentId: null,
    runId: run?.id ?? null,
    agentType: "orchestrator",
    name: AGENT_ROLES.orchestrator.name,
    role: AGENT_ROLES.orchestrator.role,
    state,
    status,
    objective: typeof view.plan?.notes === "string" ? view.plan.notes : "",
    baseCommit: "",
    acceptance: [],
    allowedPaths: [],
    forbiddenPaths: [],
    dependencies: [],
    blockedBy: [],
    revision: run?.revision_rounds ?? 0,
    startedAt: run?.started_at || "",
    finishedAt: run?.finished_at || "",
    toolCalls: 0,
    commands: 0,
    filesInspected: [],
    filesModified: [],
    patch: "",
    summary: decisions.length ? decisions[decisions.length - 1].title : "",
    error: run?.error || "",
    provider: "",
    model: "",
    attempt: 0,
    inputTokens: null,
    outputTokens: null,
    activity: owned.length ? owned[owned.length - 1] : null,
    events: owned,
    isOrchestrator: true,
    running: state === "WORKING",
    parallel: false,
  };
}

/** A real single-agent task has no assignments. Show the one execution agent
 *  instead of pretending specialists were assigned. */
function singleCard(activities: Activity[], task: TaskSummary | null): AgentExecution {
  const files = filesOf(activities);
  const latest = activities.length ? activities[activities.length - 1] : null;
  const running = (task?.status || "").toUpperCase() === "RUNNING";
  return {
    key: "single",
    assignmentId: null,
    runId: null,
    agentType: "single",
    name: AGENT_ROLES.single.name,
    role: AGENT_ROLES.single.role,
    state: running ? "WORKING" : ASSIGNMENT_STATE[(task?.status || "").toUpperCase()] || "PENDING",
    status: task?.status || "",
    objective: task?.issue_title || task?.trigger_type || "",
    baseCommit: task?.commit_sha || "",
    acceptance: [],
    allowedPaths: [],
    forbiddenPaths: [],
    dependencies: [],
    blockedBy: [],
    revision: 0,
    startedAt: task?.created_at || "",
    finishedAt: task?.status === "RUNNING" ? "" : task?.updated_at || "",
    toolCalls: activities.filter((item) => item.details.tool).length,
    commands: activities.filter((item) => item.kind === "command").length,
    filesInspected: files.inspected,
    filesModified: files.modified,
    patch: "",
    summary: latest?.title || "",
    error: task?.error || "",
    provider: "",
    model: "",
    attempt: 0,
    inputTokens: null,
    outputTokens: null,
    activity: latest,
    events: activities,
    isOrchestrator: false,
    running,
    parallel: false,
  };
}

/** Everything the workspace renders, derived only from recorded data. */
export function buildExecutionModel(
  view: OrchestrationView | null,
  activities: Activity[],
  task: TaskSummary | null,
): ExecutionModel {
  const multi = Boolean(view?.enabled);
  const assignments = multi ? view?.assignments || [] : [];
  const runs = multi ? view?.runs || [] : [];
  const agents = assignments.map((row) => cardFor(row, runs, activities, assignments));
  const running = agents.filter((agent) => agent.running).length;
  if (running > 1) {
    for (const agent of agents) agent.parallel = agent.running;
  }
  const orchestrator = multi ? orchestratorCard(view!, activities) : null;
  if (orchestrator) orchestrator.parallel = running > 1;
  const single = !multi && task ? singleCard(activities, task) : null;
  const stage = multi
    ? STAGE_LABELS[(view?.run?.status || "").toUpperCase()] || humanize(view?.run?.status || "")
    : TASK_STAGE[(task?.status || "").toUpperCase()] || humanize(task?.status || "");

  let waiting = "";
  if (multi) {
    const status = (view?.run?.status || "").toUpperCase();
    if (status === "NEEDS_HUMAN") waiting = "Waiting for a human decision";
    else if (status === "AGENT_REVIEW") waiting = "Waiting for the reviewers";
    else if (status === "REVISION_REQUIRED") waiting = "Waiting for a revision";
    else if (status === "VERIFYING") waiting = "Waiting for verification";
    else if (status === "CI_MONITORING") waiting = "Waiting for CI";
  } else if ((task?.status || "").toUpperCase() === "NEEDS_REVIEW") {
    waiting = "Waiting for your approval";
  } else if ((task?.status || "").toUpperCase() === "AWAITING_CI") {
    waiting = "Waiting for CI";
  }

  return {
    mode: multi ? "multi" : "single",
    agents: single ? [single] : agents,
    orchestrator,
    stage,
    waiting,
    reviews: multi ? view?.reviews || [] : [],
    planSteps: multi ? view?.plan?.steps || [] : [],
    skipped: multi ? view?.plan?.skipped || [] : [],
    notes: multi ? view?.plan?.notes || "" : "",
    totals: view?.totals,
    verification: multi ? view?.verification || {} : {},
    verificationReport: multi ? view?.verification_report || "" : "",
  };
}

/** The agent whose latest event is the newest one, if it is still working. */
export function activeAgent(model: ExecutionModel): AgentExecution | null {
  const candidates = model.agents.filter((agent) => agent.running);
  if (!candidates.length) return null;
  let best = candidates[0];
  for (const agent of candidates) {
    const a = agent.activity?.id ?? 0;
    const b = best.activity?.id ?? 0;
    if (a > b) best = agent;
  }
  return best;
}

/** Filter key for one activity: the real agent type, or "unattributed". */
export function agentKeyOf(activity: Activity, mode: "single" | "multi"): string {
  if (activity.agent?.type) return activity.agent.type;
  return mode === "multi" ? "orchestrator" : "single";
}

export type StatusFilter = "all" | "ok" | "failed" | "running" | "warning" | "info";

export interface ActivityFilter {
  agent: string; // "all" or an agent type
  kind: string; // "all", an ActivityKind, or a group: agents/tools/files/commands/tests/errors
  status: StatusFilter;
  query?: string; // free-text search over title, detail, args, outputs and note
}

export const EMPTY_FILTER: ActivityFilter = {
  agent: "all",
  kind: "all",
  status: "all",
  query: "",
};

/** Kind groups for the filter dropdown. "tests" groups test commands and
 *  verification events; the rest map onto recorded kinds. */
export function kindGroupMatches(item: Activity, kind: string): boolean {
  switch (kind) {
    case "agents":
      return !!item.agent || item.kind === "review" || item.kind === "pull-request";
    case "tools":
      return !!item.details.tool;
    case "files":
      return item.kind === "read" || item.kind === "search" || item.kind === "inspect" || item.kind === "edit";
    case "commands":
      return item.kind === "command";
    case "model":
      return item.kind === "model";
    case "tests":
      return (
        isTestCommand(item.details.command || "") ||
        item.details.eventTypes.some((t) => t.includes("VERIFICATION"))
      );
    case "errors":
      return item.tone === "failed" || item.kind === "error";
    default:
      return item.kind === (kind as ActivityKind);
  }
}

function matchesQuery(item: Activity, raw: string): boolean {
  const q = raw.trim().toLowerCase();
  if (!q) return true;
  const d = item.details;
  const haystack = [
    item.title,
    item.detail,
    d.tool || "",
    d.error || "",
    d.path || "",
    d.command || "",
    d.cwd || "",
    JSON.stringify(d.args),
    d.output || "",
    d.outputPreview || "",
    d.stdoutPreview || "",
    d.stderrPreview || "",
    d.note || "",
  ]
    .join("\n")
    .toLowerCase();
  return q.split(/\s+/).every((word) => haystack.includes(word));
}

export function filterActivities(
  activities: Activity[],
  filter: ActivityFilter,
  mode: "single" | "multi",
): Activity[] {
  return activities.filter((item) => {
    if (filter.agent !== "all" && agentKeyOf(item, mode) !== filter.agent) return false;
    if (filter.kind !== "all" && !kindGroupMatches(item, filter.kind)) return false;
    if (filter.status !== "all" && item.tone !== filter.status) return false;
    if (filter.query && !matchesQuery(item, filter.query)) return false;
    return true;
  });
}

/** Agent types present in the feed, for the agent filter. */
export function agentOptions(model: ExecutionModel, activities: Activity[]): string[] {
  const known = new Set<string>();
  for (const agent of model.orchestrator ? [model.orchestrator, ...model.agents] : model.agents) {
    known.add(agent.agentType);
  }
  for (const item of activities) known.add(agentKeyOf(item, model.mode));
  return Array.from(known).sort();
}

export function findingsOf(reviews: AgentReviewView[]): {
  review: AgentReviewView;
  finding: ReviewFindingView;
}[] {
  return reviews.flatMap((review) => review.findings.map((finding) => ({ review, finding })));
}

/** Server timestamps arrive as `YYYY-MM-DD HH:MM:SS+00:00`; make them parseable. */
function ts(value: string | null | undefined): number {
  if (!value) return NaN;
  const iso = value.includes("T") ? value : value.replace(" ", "T");
  const parsed = Date.parse(iso);
  return Number.isFinite(parsed) ? parsed : NaN;
}

/** Seconds this task waited for a worker, separate from the task age.
 *
 *  While the task is QUEUED the clock keeps running; after a worker claimed it
 *  the value is frozen at claim time. Only recorded timestamps are used — no
 *  estimate is invented when the backend did not send them. */
export function queueWaitSeconds(
  task: {
    status?: string;
    queued_at?: string;
    claimed_at?: string;
    queue_wait_s?: number | null;
  },
  now: number = Date.now(),
): number | null {
  const status = (task.status || "").toUpperCase();
  const recorded = typeof task.queue_wait_s === "number" ? task.queue_wait_s : null;
  const entered = ts(task.queued_at);
  if (status === "QUEUED") {
    if (Number.isFinite(entered)) return Math.max(0, Math.round((now - entered) / 1000));
    return recorded;
  }
  if (recorded != null) return recorded;
  const claimed = ts(task.claimed_at);
  if (Number.isFinite(entered) && Number.isFinite(claimed)) {
    return Math.max(0, Math.round((claimed - entered) / 1000));
  }
  return null;
}

/** Elapsed time between two real timestamps; empty when either is unknown. */
export function elapsed(startedAt: string, finishedAt: string | null | undefined, now: number): string {
  if (!startedAt) return "";
  const start = new Date(startedAt).getTime();
  if (Number.isNaN(start)) return "";
  const end = finishedAt ? new Date(finishedAt).getTime() : now;
  if (Number.isNaN(end) || end < start) return "";
  const total = Math.floor((end - start) / 1000);
  if (total < 60) return `${total}s`;
  const minutes = Math.floor(total / 60);
  const seconds = total % 60;
  if (minutes < 60) return `${minutes}m ${seconds}s`;
  const hours = Math.floor(minutes / 60);
  return `${hours}h ${minutes % 60}m`;
}
