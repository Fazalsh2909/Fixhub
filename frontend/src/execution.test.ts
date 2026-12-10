import { describe, expect, it } from "vitest";
import { queueWaitSeconds } from "./execution";
import { buildActivityFeed, type Activity } from "./activity";
import {
  activeAgent,
  agentKeyOf,
  buildExecutionModel,
  elapsed,
  filterActivities,
} from "./execution";
import type {
  AgentRunView,
  AssignmentView,
  OrchestrationView,
  TaskEvent,
  TaskSummary,
} from "./types";

describe("queueWaitSeconds", () => {
  it("runs the clock while the task is still queued", () => {
    const now = Date.parse("2026-12-09T10:05:00Z");
    expect(
      queueWaitSeconds({ status: "QUEUED", queued_at: "2026-12-09 10:00:00+00:00" }, now),
    ).toBe(300);
  });

  it("freezes the wait at claim time once a worker claimed the task", () => {
    expect(
      queueWaitSeconds(
        {
          status: "RUNNING",
          queued_at: "2026-12-09 10:00:00+00:00",
          claimed_at: "2026-12-09 10:01:30+00:00",
        },
        0,
      ),
    ).toBe(90);
  });

  it("uses the recorded wait and never invents one", () => {
    expect(queueWaitSeconds({ status: "COMPLETED", queue_wait_s: 42 }, 0)).toBe(42);
    expect(queueWaitSeconds({ status: "COMPLETED" }, 0)).toBeNull();
  });
});

let nextEventId = 1;

function ev(
  type: string,
  data: Record<string, unknown>,
  id?: number,
): TaskEvent {
  return {
    id: id ?? nextEventId++,
    type,
    data: JSON.stringify(data),
    at: "2026-11-04T10:00:00Z",
  };
}

function feed(events: TaskEvent[]): Activity[] {
  return buildActivityFeed(events);
}

const task: TaskSummary = {
  id: 42,
  repository: "acme/widgets",
  trigger_type: "workflow_run",
  issue_number: 7,
  issue_title: "Widget count is wrong",
  status: "RUNNING",
  execution_mode: "single",
  branch: "fixhub/widget-fix",
  commit_sha: "a1b2c3d4e5f6",
  pr_number: null,
  pr_url: "",
  error: "",
  created_at: "2026-11-04T09:00:00Z",
  updated_at: "2026-11-04T09:05:00Z",
};

function assignment(
  partial: Partial<AssignmentView> & { id: number; agent_type: string },
): AssignmentView {
  return {
    id: partial.id,
    agent_type: partial.agent_type,
    status: partial.status || "PENDING",
    objective: partial.objective || `Objective for ${partial.agent_type}`,
    scope: partial.scope || { allowed_paths: ["**"] },
    acceptance_criteria: partial.acceptance_criteria || [],
    dependencies: partial.dependencies || [],
    budget: partial.budget || {},
    revision: partial.revision || 0,
    base_commit: partial.base_commit || "base1234567890",
    error: partial.error || "",
    deadline_at: partial.deadline_at || "",
    created_at: partial.created_at || "2026-11-04T09:01:00Z",
  };
}

function run(
  partial: Partial<AgentRunView> & { id: number; assignment_id: number | null },
): AgentRunView {
  return {
    id: partial.id,
    assignment_id: partial.assignment_id,
    agent_type: partial.agent_type || "issue_fixer",
    role: partial.role || "",
    status: partial.status || "RUNNING",
    provider: partial.provider || "anthropic",
    model: partial.model || "claude-sonnet",
    attempt: partial.attempt || 1,
    started_at: partial.started_at || "2026-11-04T09:02:00Z",
    finished_at: partial.finished_at || "",
    latency_ms: partial.latency_ms || 0,
    model_calls: partial.model_calls || 0,
    tool_calls: partial.tool_calls || 0,
    commands_run: partial.commands_run || 0,
    input_tokens: partial.input_tokens ?? null,
    output_tokens: partial.output_tokens ?? null,
    total_tokens: partial.total_tokens ?? null,
    stop_reason: partial.stop_reason || "",
    summary: partial.summary || "",
    error: partial.error || "",
    patch_sha256: partial.patch_sha256 || "",
  };
}

function multiView(partial: Partial<OrchestrationView> = {}): OrchestrationView {
  return {
    task_id: 42,
    enabled: true,
    run: partial.run || {
      id: 5,
      task_id: 42,
      mode: "multi",
      status: "AGENTS_RUNNING",
      plan_version: 1,
      revision_rounds: 0,
      repair_rounds: 0,
      error: "",
      started_at: "2026-11-04T09:01:00Z",
      finished_at: null,
      task_status: "RUNNING",
    },
    plan: partial.plan || {
      steps: [
        { key: "issue_fixer-1", agent_type: "issue_fixer", objective: "fix it", acceptance_criteria: [], allowed_paths: [], forbidden_actions: [], depends_on: [], reason: "fix the bug" },
        { key: "code_reviewer-1", agent_type: "code_reviewer", objective: "review it", acceptance_criteria: [], allowed_paths: [], forbidden_actions: [], depends_on: ["issue_fixer-1"], reason: "review it" },
      ],
      skipped: [{ agent: "security_reviewer", reason: "not security sensitive" }],
      notes: "Two-step plan",
    },
    plan_version: 1,
    assignments: partial.assignments || [
      assignment({ id: 11, agent_type: "issue_fixer" }),
      assignment({ id: 12, agent_type: "code_reviewer", dependencies: ["assignment:11"] }),
    ],
    runs: partial.runs || [],
    reviews: partial.reviews || [],
    verification: partial.verification,
    verification_report: partial.verification_report,
  };
}

describe("buildExecutionModel", () => {
  it("derives the single execution agent for a single-mode task", () => {
    const activities = feed([
      ev("TOOL_CALL", {
        tool: "read_file",
        args: { path: "src/app.ts" },
        ok: true,
        step: 1,
        summary: "Read src/app.ts",
      }),
    ]);
    const model = buildExecutionModel(null, activities, task);
    expect(model.mode).toBe("single");
    expect(model.agents).toHaveLength(1);
    expect(model.agents[0].agentType).toBe("single");
    expect(model.agents[0].name).toBe("Execution agent");
    expect(model.agents[0].filesInspected).toContain("src/app.ts");
    expect(model.orchestrator).toBeNull();
  });

  it("falls back to single when the orchestration view is disabled", () => {
    const model = buildExecutionModel({ task_id: 42, enabled: false }, [], task);
    expect(model.mode).toBe("single");
    expect(model.agents.map((a) => a.agentType)).toEqual(["single"]);
  });

  it("shows only real assignments in multi mode, with an orchestrator card", () => {
    const view = multiView();
    const model = buildExecutionModel(view, [], task);
    expect(model.mode).toBe("multi");
    expect(model.agents.map((a) => a.assignmentId)).toEqual([11, 12]);
    expect(model.orchestrator?.agentType).toBe("orchestrator");
    expect(model.planSteps).toHaveLength(2);
    expect(model.skipped).toEqual([
      { agent: "security_reviewer", reason: "not security sensitive" },
    ]);
    expect(model.stage).toBe("Agents working");
  });

  it("never shows a specialist that was never assigned", () => {
    const model = buildExecutionModel(multiView(), [], task);
    const types = model.agents.map((a) => a.agentType);
    expect(types).not.toContain("security_reviewer");
    expect(types).not.toContain("test_engineer");
    expect(types).not.toContain("cicd_fixer");
    expect(types).not.toContain("investigator");
  });

  it("marks the one running assignment working and the others pending", () => {
    const view = multiView({
      assignments: [
        assignment({ id: 11, agent_type: "issue_fixer", status: "RUNNING" }),
        assignment({ id: 12, agent_type: "code_reviewer", status: "PENDING" }),
      ],
      runs: [run({ id: 21, assignment_id: 11, status: "RUNNING" })],
    });
    const model = buildExecutionModel(view, [], task);
    expect(model.agents[0].state).toBe("WORKING");
    expect(model.agents[1].state).toBe("PENDING");
    expect(activeAgent(model)?.assignmentId).toBe(11);
  });

  it("reports concurrent agents as parallel and picks the newest event", () => {
    nextEventId = 100;
    const view = multiView({
      assignments: [
        assignment({ id: 11, agent_type: "issue_fixer", status: "RUNNING" }),
        assignment({ id: 12, agent_type: "code_reviewer", status: "RUNNING" }),
      ],
      runs: [
        run({ id: 21, assignment_id: 11, status: "RUNNING" }),
        run({ id: 22, assignment_id: 12, status: "RUNNING" }),
      ],
    });
    const activities = feed([
      ev("AGENT_TOOL_CALL", {
        agent_type: "issue_fixer",
        run_id: 21,
        assignment_id: 11,
        tool: "read_file",
        args: { path: "src/a.ts" },
        ok: true,
        step: 1,
        summary: "Read src/a.ts",
      }),
      ev("AGENT_TOOL_CALL", {
        agent_type: "code_reviewer",
        run_id: 22,
        assignment_id: 12,
        tool: "run_command",
        args: { command: "pytest -q" },
        ok: true,
        step: 1,
        summary: "Ran `pytest -q` — exit 0",
        exit_code: 0,
      }),
    ]);
    const model = buildExecutionModel(view, activities, task);
    expect(model.agents.every((a) => a.running && a.parallel)).toBe(true);
    expect(activeAgent(model)?.agentType).toBe("code_reviewer");
    expect(model.agents[0].events).toHaveLength(1);
    expect(model.agents[1].events).toHaveLength(1);
  });

  it("attributes a tool event by run id when the payload lacks assignment id", () => {
    const view = multiView({
      assignments: [assignment({ id: 11, agent_type: "issue_fixer", status: "RUNNING" })],
      runs: [run({ id: 21, assignment_id: 11, status: "RUNNING" })],
    });
    const activities = feed([
      ev("AGENT_TOOL_CALL", {
        agent_type: "issue_fixer",
        run_id: 21,
        tool: "read_file",
        args: { path: "src/only-by-run.ts" },
        ok: true,
        step: 1,
        summary: "Read src/only-by-run.ts",
      }),
    ]);
    const model = buildExecutionModel(view, activities, task);
    expect(model.agents[0].events).toHaveLength(1);
    expect(model.agents[0].filesInspected).toContain("src/only-by-run.ts");
  });

  it("marks completed and failed runs from the run record", () => {
    const view = multiView({
      assignments: [
        assignment({ id: 11, agent_type: "issue_fixer", status: "COMPLETED" }),
        assignment({ id: 12, agent_type: "code_reviewer", status: "FAILED" }),
      ],
      runs: [
        run({ id: 21, assignment_id: 11, status: "COMPLETED", tool_calls: 14, commands_run: 3, patch_sha256: "deadbeefcafe", input_tokens: 100, output_tokens: 20 }),
        run({ id: 22, assignment_id: 12, status: "FAILED", error: "budget exhausted" }),
      ],
    });
    const model = buildExecutionModel(view, [], task);
    expect(model.agents[0].state).toBe("COMPLETED");
    expect(model.agents[0].toolCalls).toBe(14);
    expect(model.agents[0].patch).toBe("deadbeefcafe");
    expect(model.agents[0].inputTokens).toBe(100);
    expect(model.agents[1].state).toBe("FAILED");
    expect(model.agents[1].error).toBe("budget exhausted");
    expect(activeAgent(model)).toBeNull();
  });

  it("derives blockedBy from unfinished dependencies", () => {
    const model = buildExecutionModel(multiView(), [], task);
    expect(model.agents[1].blockedBy).toEqual(["assignment:11"]);
  });

  it("carries verification off the view and runs off the assignments", () => {
    const view = multiView({
      verification: { status: "PASSED", checks: [{ name: "tests", status: "PASSED" }] },
      verification_report: "reports/v1.md",
    });
    const model = buildExecutionModel(view, [], task);
    expect(model.verification.status).toBe("PASSED");
    expect(model.verificationReport).toBe("reports/v1.md");
    expect(model.agents[0].baseCommit).toBe("base1234567890");
  });

  it("returns no agents for a multi task with no assignments yet", () => {
    const model = buildExecutionModel(multiView({ assignments: [], runs: [] }), [], task);
    expect(model.agents).toEqual([]);
    expect(model.mode).toBe("multi");
  });
});

describe("activity filtering and attribution", () => {
  it("attributes mirrored agent events to their agent type", () => {
    const activities = feed([
      ev("AGENT_TOOL_CALL", {
        agent_type: "issue_fixer",
        run_id: 21,
        assignment_id: 11,
        tool: "edit_file",
        args: { path: "src/fix.ts" },
        ok: true,
        step: 2,
        summary: "Updated src/fix.ts",
      }),
      ev("PLAN_CREATED", { kind: "bug", version: 1, steps: [] }),
    ]);
    const tool = activities[0];
    expect(tool.agent?.type).toBe("issue_fixer");
    expect(tool.agent?.runId).toBe(21);
    expect(agentKeyOf(tool, "multi")).toBe("issue_fixer");
    expect(agentKeyOf(activities[1], "multi")).toBe("orchestrator");
    expect(agentKeyOf(activities[1], "single")).toBe("single");
  });

  it("keeps identical parallel tool calls separate by run", () => {
    const activities = feed([
      ev("TOOL_CALL", {
        agent_type: "issue_fixer",
        run_id: 21,
        tool: "read_file",
        args: { path: "src/shared.ts" },
        ok: true,
        step: 1,
        summary: "Read src/shared.ts",
      }),
      ev("FILE_CHANGED", {
        agent_type: "issue_fixer",
        run_id: 21,
        tool: "read_file",
        args: { path: "src/shared.ts" },
        ok: true,
        step: 1,
        summary: "Read src/shared.ts",
      }),
      ev("TOOL_CALL", {
        agent_type: "code_reviewer",
        run_id: 22,
        tool: "read_file",
        args: { path: "src/shared.ts" },
        ok: true,
        step: 1,
        summary: "Read src/shared.ts",
      }),
    ]);
    expect(activities).toHaveLength(2);
    expect(activities.map((a) => a.agent?.runId)).toEqual([21, 22]);
  });

  it("filters by agent, kind and status", () => {
    const activities = feed([
      ev("AGENT_TOOL_CALL", {
        agent_type: "issue_fixer",
        run_id: 21,
        tool: "run_command",
        args: { command: "pytest -q" },
        ok: false,
        step: 1,
        summary: "Ran `pytest -q` — exit 1",
        exit_code: 1,
      }),
      ev("AGENT_TOOL_CALL", {
        agent_type: "code_reviewer",
        run_id: 22,
        tool: "read_file",
        args: { path: "src/a.ts" },
        ok: true,
        step: 1,
        summary: "Read src/a.ts",
      }),
    ]);
    expect(filterActivities(activities, { agent: "all", kind: "all", status: "all" }, "multi")).toHaveLength(2);
    expect(filterActivities(activities, { agent: "issue_fixer", kind: "all", status: "all" }, "multi")).toHaveLength(1);
    expect(filterActivities(activities, { agent: "all", kind: "command", status: "all" }, "multi")).toHaveLength(1);
    expect(filterActivities(activities, { agent: "all", kind: "all", status: "failed" }, "multi")).toHaveLength(1);
    expect(filterActivities(activities, { agent: "test_engineer", kind: "all", status: "all" }, "multi")).toHaveLength(0);
  });

  it("filters by search text over commands, paths and notes", () => {
    const activities = feed([
      ev("AGENT_TOOL_CALL", {
        agent_type: "issue_fixer",
        run_id: 21,
        tool: "run_command",
        args: { command: "pytest tests/test_ide.py" },
        ok: true,
        step: 1,
        summary: "Ran pytest",
        exit_code: 0,
        note: "Running the IDE tests now.",
        stdout_preview: "12 passed",
      }),
      ev("AGENT_TOOL_CALL", {
        agent_type: "code_reviewer",
        run_id: 22,
        tool: "read_file",
        args: { path: "src/a.ts" },
        ok: true,
        step: 1,
        summary: "Read src/a.ts",
      }),
    ]);
    const q = (query: string) =>
      filterActivities(activities, { agent: "all", kind: "all", status: "all", query }, "multi");
    expect(q("pytest")).toHaveLength(1);
    expect(q("12 passed")).toHaveLength(1);
    expect(q("IDE tests")).toHaveLength(1);
    expect(q("src/a.ts")).toHaveLength(1);
    expect(q("nope")).toHaveLength(0);
    expect(q("")).toHaveLength(2);

    // The Tests group picks up the pytest command.
    expect(
      filterActivities(activities, { agent: "all", kind: "tests", status: "all" }, "multi"),
    ).toHaveLength(1);
    expect(
      filterActivities(activities, { agent: "all", kind: "files", status: "all" }, "multi"),
    ).toHaveLength(1);
  });
});

describe("elapsed", () => {
  it("formats only real timestamps", () => {
    expect(elapsed("", null, Date.now())).toBe("");
    expect(elapsed("not-a-date", null, Date.now())).toBe("");
    expect(elapsed("2026-11-04T10:00:00Z", "2026-11-04T10:00:45Z", 0)).toBe("45s");
    expect(elapsed("2026-11-04T10:00:00Z", "2026-11-04T10:02:30Z", 0)).toBe("2m 30s");
  });
});
