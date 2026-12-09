export interface Repo {
  id: number;
  github_full_name: string;
  connected: boolean;
}

export interface InstalledRepo {
  github_full_name: string;
  private: boolean;
  default_branch: string;
  connected: boolean;
  installation_id: string;
}

export interface InstallationGroup {
  installation_id: string;
  account: string;
  type: string;
  repos: InstalledRepo[];
}

export interface Issue {
  number: number;
  title: string;
  url: string;
  body?: string;
  labels?: string[];
}

export interface TaskSummary {
  id: number;
  repository: string;
  trigger_type: string;
  issue_number: number | null;
  issue_title: string;
  status: string;
  /** Recorded execution mode ("single" default, "multi" when enabled). */
  execution_mode?: string;
  branch: string;
  commit_sha: string;
  pr_number: number | null;
  pr_url: string;
  error: string;
  /** When the task entered QUEUED (reset on every re-queue). */
  queued_at?: string;
  /** Seconds this task waited for a worker, separate from the task age. */
  queue_wait_s?: number | null;
  /** Failed automatic enqueue attempts since the last accepted enqueue. */
  queue_attempts?: number;
  /** FixHub recorded that automatic recovery cannot make progress right now. */
  queue_stuck?: boolean;
  /** When a worker claimed the task (empty until then). */
  claimed_at?: string;
  queue_job_id?: string;
  created_at?: string;
  updated_at?: string;
}

export interface FileEntry {
  name: string;
  is_dir: boolean;
  size: number;
}

export interface TaskEvent {
  id: number;
  type: string;
  data: string;
  at: string;
}

export type ChangeStatus = "modified" | "added" | "deleted" | "renamed";

export interface ChangeEntry {
  path: string;
  status: ChangeStatus;
  previous_path: string | null;
}

export interface ChangeCounts {
  modified: number;
  added: number;
  deleted: number;
  renamed: number;
  total: number;
}

export interface ChangesInfo {
  changes: ChangeEntry[];
  counts: ChangeCounts;
  branch?: string;
  status?: string;
  source?: "workspace" | "published";
  pr_number?: number | null;
  pr_url?: string;
}

export interface FileDiffInfo {
  path: string;
  status: ChangeStatus;
  previous_path: string | null;
  diff: string;
  binary: boolean;
  truncated: boolean;
  available?: boolean;
  message?: string;
  branch?: string;
  source?: "workspace" | "published";
  pr_number?: number | null;
}

export interface DiffInfo {
  branch: string;
  status: string;
  files: string[];
  stat: string;
  diff: string;
  truncated?: boolean;
  pr_number?: number | null;
  pr_url?: string;
  changes?: ChangeEntry[];
  counts?: ChangeCounts;
  source?: "workspace" | "published";
}

export interface Verification {
  status: string;
  branch: string;
  pr_url: string;
  commit_sha: string;
  error: string;
  files_changed: string[];
  commands_run: { command: string; at: string }[];
  checks: { name: string; passed: boolean }[];
}

/* ---------------------------------------------------------- orchestration */

/** One step of the recorded execution plan (GET /api/tasks/{id}/agents). */
export interface PlanStepView {
  agent_type: string;
  objective: string;
  acceptance_criteria: string[];
  allowed_paths: string[];
  forbidden_actions: string[];
  depends_on: string[];
  reason: string;
  key: string;
}

export interface ExecutionPlanView {
  task_profile?: Record<string, unknown>;
  steps?: PlanStepView[];
  skipped?: { agent: string; reason: string }[];
  notes?: string;
}

export interface OrchestrationRunView {
  id: number;
  task_id: number;
  mode: string;
  status: string;
  plan_version: number;
  revision_rounds: number;
  repair_rounds: number;
  error: string;
  started_at: string;
  finished_at: string | null;
  task_status: string | null;
}

export interface AssignmentView {
  id: number;
  agent_type: string;
  status: string;
  objective: string;
  scope: { allowed_paths?: string[]; forbidden_paths?: string[]; forbidden_actions?: string[] };
  acceptance_criteria: string[];
  dependencies: string[];
  budget: Record<string, unknown>;
  revision: number;
  base_commit: string;
  error: string;
  deadline_at: string;
  created_at?: string;
}

export interface AgentRunView {
  id: number;
  assignment_id: number | null;
  agent_type: string;
  role: string;
  status: string;
  provider: string;
  model: string;
  attempt: number;
  started_at: string;
  finished_at: string;
  latency_ms: number;
  model_calls: number;
  tool_calls: number;
  commands_run: number;
  input_tokens: number | null;
  output_tokens: number | null;
  total_tokens: number | null;
  stop_reason: string;
  summary: string;
  error: string;
  patch_sha256: string;
}

export interface ReviewFindingView {
  severity: string;
  category: string;
  message: string;
  paths: string[];
  evidence: string;
  suggestion: string;
}

export interface AgentReviewView {
  id: number;
  round: number;
  assignment_id: number | null;
  reviewer_run_id: number | null;
  decision: string;
  notes: string;
  findings: ReviewFindingView[];
  created_at: string;
}

export interface OrchestrationView {
  task_id: number;
  /** False when the task ran on the single-agent path. */
  enabled: boolean;
  run?: OrchestrationRunView;
  plan?: ExecutionPlanView;
  plan_version?: number;
  assignments?: AssignmentView[];
  runs?: AgentRunView[];
  reviews?: AgentReviewView[];
  verification?: Record<string, unknown>;
  verification_report?: string;
  totals?: {
    runs: number;
    model_calls: number;
    tool_calls: number;
    input_tokens: number;
    output_tokens: number;
    latency_ms: number;
  };
}

/** One row of GET /api/tasks/{id}/agents/events (agent-scoped audit trail). */
export interface AgentEvent {
  id: number;
  task_id: number;
  agent_run_id: number | null;
  assignment_id: number | null;
  type: string;
  data: Record<string, unknown>;
  at: string;
}
