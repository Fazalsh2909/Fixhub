import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import ExecutionWorkspace from "./ExecutionWorkspace";
import AgentInspector from "./AgentInspector";
import { buildActivityFeed } from "../activity";
import { buildExecutionModel } from "../execution";
import type {
  OrchestrationView,
  TaskEvent,
  TaskSummary,
} from "../types";

type EventData = [number, string, Record<string, unknown>];

function event([id, type, data]: EventData): TaskEvent {
  return { id, type, data: JSON.stringify(data), at: "2026-11-04T10:00:00Z" };
}

function json(body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

class FakeEventSource {
  static instances: FakeEventSource[] = [];
  url: string;
  onopen: (() => void) | null = null;
  onerror: (() => void) | null = null;
  onmessage: ((message: MessageEvent) => void) | null = null;
  closed = false;

  constructor(url: string) {
    this.url = url;
    FakeEventSource.instances.push(this);
  }

  close() {
    this.closed = true;
  }

  emit([id, type, data]: EventData) {
    this.onmessage?.({ data: JSON.stringify(event([id, type, data])) } as MessageEvent);
  }
}

const task: TaskSummary = {
  id: 42,
  repository: "acme/widgets",
  trigger_type: "workflow_run",
  issue_number: 7,
  issue_title: "Widget count is wrong",
  status: "RUNNING",
  execution_mode: "multi",
  branch: "fixhub/widget-fix",
  commit_sha: "a1b2c3d4e5f6",
  pr_number: null,
  pr_url: "",
  error: "",
  created_at: "2026-11-04T09:00:00Z",
  updated_at: "2026-11-04T09:05:00Z",
};

const multiView: OrchestrationView = {
  task_id: 42,
  enabled: true,
  run: {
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
  plan: {
    steps: [
      { key: "issue_fixer-1", agent_type: "issue_fixer", objective: "fix it", acceptance_criteria: [], allowed_paths: [], forbidden_actions: [], depends_on: [], reason: "fix the bug" },
      { key: "code_reviewer-1", agent_type: "code_reviewer", objective: "review it", acceptance_criteria: [], allowed_paths: [], forbidden_actions: [], depends_on: ["issue_fixer-1"], reason: "review it" },
    ],
    skipped: [{ agent: "security_reviewer", reason: "not security sensitive" }],
    notes: "Two-step plan",
  },
  plan_version: 1,
  assignments: [
    {
      id: 11,
      agent_type: "issue_fixer",
      status: "RUNNING",
      objective: "Fix the widget count",
      scope: { allowed_paths: ["src/**"] },
      acceptance_criteria: ["count matches"],
      dependencies: [],
      budget: {},
      revision: 0,
      base_commit: "base1234567890",
      error: "",
      deadline_at: "",
      created_at: "2026-11-04T09:01:00Z",
    },
    {
      id: 12,
      agent_type: "code_reviewer",
      status: "PENDING",
      objective: "Review the fix",
      scope: { allowed_paths: ["**"] },
      acceptance_criteria: [],
      dependencies: ["assignment:11"],
      budget: {},
      revision: 0,
      base_commit: "base1234567890",
      error: "",
      deadline_at: "",
      created_at: "2026-11-04T09:01:00Z",
    },
  ],
  runs: [
    {
      id: 21,
      assignment_id: 11,
      agent_type: "issue_fixer",
      role: "Fix application bugs",
      status: "RUNNING",
      provider: "anthropic",
      model: "claude-sonnet",
      attempt: 1,
      started_at: "2026-11-04T09:02:00Z",
      finished_at: "",
      latency_ms: 0,
      model_calls: 2,
      tool_calls: 4,
      commands_run: 1,
      input_tokens: 100,
      output_tokens: 20,
      total_tokens: 120,
      stop_reason: "",
      summary: "",
      error: "",
      patch_sha256: "",
    },
  ],
  reviews: [],
  verification: {
    status: "PASSED",
    checks: [{ name: "tests", status: "PASSED", passed: true }],
  },
  verification_report: "reports/v1.md",
};

const SINGLE_EVENTS: EventData[] = [
  [
    1,
    "TOOL_CALL",
    {
      tool: "read_file",
      args: { path: "src/app.ts" },
      ok: true,
      step: 1,
      summary: "Read src/app.ts",
    },
  ],
];

const MULTI_EVENTS: EventData[] = [
  [
    1,
    "AGENT_RUN_STARTED",
    {
      run_id: 21,
      agent_type: "issue_fixer",
      assignment_id: 11,
      objective: "Fix the widget count",
    },
  ],
  [
    2,
    "AGENT_TOOL_CALL",
    {
      agent_type: "issue_fixer",
      run_id: 21,
      assignment_id: 11,
      tool: "edit_file",
      args: { path: "src/fix.ts" },
      ok: true,
      step: 2,
      summary: "Updated src/fix.ts",
    },
  ],
  [
    3,
    "AGENT_TOOL_CALL",
    {
      agent_type: "issue_fixer",
      run_id: 21,
      tool: "run_command",
      args: { command: "pytest -q" },
      ok: true,
      step: 3,
      summary: "Ran `pytest -q` — exit 0",
      exit_code: 0,
    },
  ],
];

function harness({
  view,
  events,
  status = "RUNNING",
  selected = "assignment:11",
}: {
  view: OrchestrationView | null;
  events: EventData[];
  status?: string;
  selected?: string;
}) {
  const activities = buildActivityFeed(events.map(event));
  const model = buildExecutionModel(view, activities, { ...task, status });
  const onSelectKey = vi.fn();
  const onSelectType = vi.fn();
  return { activities, model, onSelectKey, onSelectType, selected };
}

function renderWorkspace(props: ReturnType<typeof harness>, overrides = {}) {
  return render(
    <ExecutionWorkspace
      task={{ ...task, status: "RUNNING" }}
      activities={props.activities}
      model={props.model}
      selectedAgentKey={props.selected}
      streaming
      updatedAt="2026-11-04T10:00:00Z"
      stale={false}
      error=""
      now={Date.parse("2026-11-04T10:00:00Z")}
      onSelectAgentKey={props.onSelectKey}
      onSelectAgentType={props.onSelectType}
      onRetry={() => {}}
      onOpenPath={() => {}}
      {...overrides}
    />,
  );
}

function timeline() {
  const element = document.querySelector(".timeline-scroll");
  if (!element) throw new Error("timeline did not render");
  return within(element as HTMLElement);
}

beforeEach(() => {
  FakeEventSource.instances = [];
  vi.stubGlobal("EventSource", FakeEventSource as unknown as typeof EventSource);
});

describe("Execution workspace", () => {
  it("identifies the active agent in single mode", () => {
    const props = harness({ view: null, events: SINGLE_EVENTS });
    renderWorkspace(props);
    expect(screen.getByTestId("execution-workspace")).not.toBeNull();
    expect(screen.getByTestId("active-agent").textContent).toContain("Execution agent");
    expect(screen.getByTestId("agent-card-single")).not.toBeNull();
    expect(screen.getByText("Single agent")).not.toBeNull();
  });

  it("shows the orchestrator and real assignments in multi mode", () => {
    const props = harness({ view: multiView, events: MULTI_EVENTS });
    renderWorkspace(props);
    expect(screen.getByTestId("agent-card-orchestrator")).not.toBeNull();
    expect(screen.getByTestId("agent-card-assignment:11")).not.toBeNull();
    expect(screen.getByTestId("agent-card-assignment:12")).not.toBeNull();
    expect(screen.getByTestId("active-agent").textContent).toContain("Issue Fixer");
    expect(screen.getByText("Multi-agent")).not.toBeNull();
    expect(screen.queryByTestId("agent-card-assignment:99")).toBeNull();
    expect(screen.getByText(/not assigned/)).not.toBeNull();
  });

  it("shows pending dependency and working states distinctly", () => {
    const props = harness({ view: multiView, events: MULTI_EVENTS });
    renderWorkspace(props);
    const working = screen.getByTestId("agent-card-assignment:11");
    const pending = screen.getByTestId("agent-card-assignment:12");
    expect(working.getAttribute("data-state")).toBe("WORKING");
    expect(pending.getAttribute("data-state")).toBe("PENDING");
    expect(pending.textContent).toContain("Blocked by: assignment:11");
  });

  it("attributes trace rows to agents and opens the inspector contract", async () => {
    const props = harness({ view: multiView, events: MULTI_EVENTS });
    renderWorkspace(props);
    const chip = (await timeline().findAllByRole("button", { name: /issue fixer/i }))[0];
    fireEvent.click(chip);
    expect(props.onSelectType).toHaveBeenCalledWith("issue_fixer");
    expect(props.onSelectKey).toHaveBeenCalledWith("assignment:11");
  });

  it("expands technical details for a trace row", async () => {
    const props = harness({ view: multiView, events: MULTI_EVENTS });
    renderWorkspace(props);
    const button = (await timeline().findAllByRole("button", { name: /technical details/i }))[1];
    fireEvent.click(button);
    expect(timeline().getByText("AGENT_TOOL_CALL")).not.toBeNull();
  });

  it("filters the trace by agent, event type and status", async () => {
    const props = harness({ view: multiView, events: MULTI_EVENTS });
    renderWorkspace(props);
    await timeline().findByText("Updated src/fix.ts");

    fireEvent.change(screen.getByLabelText("Filter by agent"), { target: { value: "security_reviewer" } });
    expect(timeline().getByText(/No events match this filter/)).not.toBeNull();

    fireEvent.change(screen.getByLabelText("Filter by agent"), { target: { value: "all" } });
    fireEvent.change(screen.getByLabelText("Filter by event type"), { target: { value: "ci" } });
    expect(timeline().getByText(/No events match this filter/)).not.toBeNull();
  });

  it("renders the inspector with only recorded run facts", () => {
    const props = harness({ view: multiView, events: MULTI_EVENTS });
    render(
      <AgentInspector
        agent={props.model.agents[0]}
        model={props.model}
        task={task}
        now={Date.parse("2026-11-04T10:00:00Z")}
        onClose={() => {}}
        onOpenPath={() => {}}
      />,
    );
    expect(screen.getByText("anthropic")).not.toBeNull();
    expect(screen.getByText("claude-sonnet")).not.toBeNull();
    expect(screen.getByText(/100/)).not.toBeNull();
    expect(screen.getByText(/base123456/)).not.toBeNull();
    expect(screen.queryByText(/invented/i)).toBeNull();
  });

  it("keeps the last recorded state instead of fabricating activity on failure", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const raw =
        typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      const url = new URL(raw, "http://localhost:5173");
      if (url.pathname.endsWith("/agents")) {
        return new Response(JSON.stringify({ error: "boom" }), { status: 500 });
      }
      if (url.pathname.endsWith("/events")) return json({ events: [] });
      return json({});
    });
    vi.stubGlobal("fetch", fetchMock);
    const { api } = await import("../api");
    await expect(api.orchestration(42)).rejects.toThrow();
    const props = harness({ view: multiView, events: MULTI_EVENTS });
    renderWorkspace(props, { stale: true, error: "boom", streaming: false });
    expect(screen.getByText(/last recorded state/i)).not.toBeNull();
    expect(screen.getByTestId("agent-card-assignment:11")).not.toBeNull();
  });

  it("does not duplicate events delivered by the stream and polling", async () => {
    const props = harness({ view: multiView, events: MULTI_EVENTS });
    const deduped = buildActivityFeed([
      event(MULTI_EVENTS[1]),
      event(MULTI_EVENTS[1]),
      event(MULTI_EVENTS[2]),
    ]);
    props.activities = deduped;
    renderWorkspace(props);
    await timeline().findByText("Updated src/fix.ts");
    expect(timeline().getAllByText("Updated src/fix.ts")).toHaveLength(1);
  });

  it("handles missing optional fields without inventing values", () => {
    const sparse: OrchestrationView = {
      task_id: 42,
      enabled: true,
      assignments: [
        {
          id: 31,
          agent_type: "investigator",
          status: "PENDING",
          objective: "",
          scope: {},
          acceptance_criteria: [],
          dependencies: [],
          budget: {},
          revision: 0,
          base_commit: "",
          error: "",
          deadline_at: "",
        },
      ],
      runs: [],
      reviews: [],
    };
    const props = harness({ view: sparse, events: [] });
    renderWorkspace(props);
    expect(screen.getByTestId("agent-card-assignment:31")).not.toBeNull();
    expect(screen.getByText(/No activity recorded yet/i)).not.toBeNull();
  });
});
