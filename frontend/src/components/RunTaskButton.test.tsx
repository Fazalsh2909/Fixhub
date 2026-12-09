import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api";
import type { TaskSummary } from "../types";
import RunTaskButton from "./RunTaskButton";
import { runControlFor, runOutcomeOf, queuedHint } from "../runControl";

function task(overrides: Partial<TaskSummary> = {}): TaskSummary {
  return {
    id: 42,
    repository: "acme/demo",
    trigger_type: "issue",
    issue_number: 7,
    issue_title: "Broken widget",
    status: "QUEUED",
    branch: "fixhub-fixes/issue-7",
    commit_sha: "",
    pr_number: null,
    pr_url: "",
    error: "",
    ...overrides,
  };
}

const OK_QUEUE = { ok: true, workers: 1, count: 0 };
const NO_WORKER_QUEUE = { ok: true, workers: 0, count: 0 };

function stubRun(impl: () => Promise<unknown>) {
  return vi.fn(impl);
}

let originalEventSource: typeof EventSource | undefined;

beforeEach(() => {
  originalEventSource = globalThis.EventSource;
  class FakeEventSource {
    onopen: ((this: EventSource, ev: Event) => void) | null = null;
    onmessage: ((this: EventSource, ev: MessageEvent) => void) | null = null;
    onerror: ((this: EventSource, ev: Event) => void) | null = null;
    url: string;
    constructor(url: string) {
      this.url = url;
    }
    close() {}
  }
  vi.stubGlobal("EventSource", FakeEventSource);
});

afterEach(() => {
  if (originalEventSource) vi.stubGlobal("EventSource", originalEventSource);
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("runControlFor status mapping", () => {
  it("maps every documented status", () => {
    expect(runControlFor("QUEUED").kind).toBe("run");
    expect(runControlFor("QUEUED").label).toBe("Run now");
    expect(runControlFor("FAILED").kind).toBe("retry");
    expect(runControlFor("BLOCKED").kind).toBe("retry");
    expect(runControlFor("CANCELLED").kind).toBe("retry");
    expect(runControlFor("NEEDS_REVIEW").kind).toBe("retry");
    expect(runControlFor("RUNNING").kind).toBe("running");
    expect(runControlFor("AWAITING_CI").kind).toBe("waiting");
    expect(runControlFor("COMPLETED").kind).toBe("done");
    expect(runControlFor("").kind).toBe("none");
    expect(runControlFor(undefined).kind).toBe("none");
  });

  it("asks for confirmation only for NEEDS_REVIEW, and explains publication is not approved", () => {
    const c = runControlFor("NEEDS_REVIEW");
    expect(c.confirm).toBe(true);
    expect(c.confirmText).toMatch(/does not approve/i);
    expect(c.confirmText).toMatch(/does not publish/i);
    for (const s of ["QUEUED", "FAILED", "BLOCKED", "CANCELLED"]) {
      expect(runControlFor(s).confirm).toBe(false);
    }
  });
});

describe("runOutcomeOf", () => {
  it("accepts only queued:true as success", () => {
    expect(runOutcomeOf({ queued: true, job_id: "j1" }).queued).toBe(true);
    expect(runOutcomeOf({ queued: true }).tone).toBe("success");
    expect(runOutcomeOf({ queued: false, error: "redis unavailable" }).queued).toBe(false);
    expect(runOutcomeOf({}).queued).toBe(false);
    expect(runOutcomeOf({ sync: true }).queued).toBe(false);
  });

  it("explains a Redis failure without claiming success", () => {
    const o = runOutcomeOf({ queued: false, error: "redis unavailable (worker not running?)" });
    expect(o.queued).toBe(false);
    expect(o.text).toMatch(/redis is unavailable/i);
    expect(o.text).toMatch(/reconciler/i);
  });

  it("explains the capacity limit", () => {
    const o = runOutcomeOf({ queued: false, error: "global concurrency limit reached" });
    expect(o.queued).toBe(false);
    expect(o.text).toMatch(/capacity is full/i);
  });

  it("maps GitHub authorization errors to a reconnect message", () => {
    const err = new ApiError("github_authorization_required: denied", 400, {
      github_authorization_required: true,
    });
    const o = runOutcomeOf(undefined, err);
    expect(o.githubAuthorization).toBe(true);
    expect(o.text).toMatch(/reconnect github/i);
  });

  it("maps 409, 429, 401, 403, 5xx and network errors", () => {
    expect(runOutcomeOf(undefined, new ApiError("conflict", 409)).text).toMatch(/another active task/i);
    expect(runOutcomeOf(undefined, new ApiError("limited", 429)).text).toMatch(/capacity is full/i);
    expect(runOutcomeOf(undefined, new ApiError("no", 401)).text).toMatch(/session expired/i);
    expect(runOutcomeOf(undefined, new ApiError("no", 403)).text).toMatch(/rejected/i);
    expect(runOutcomeOf(undefined, new ApiError("boom", 503)).text).toMatch(/could not start/i);
    expect(runOutcomeOf(undefined, new ApiError("x", 0)).text).toMatch(/could not reach/i);
  });
});

describe("queuedHint", () => {
  it("distinguishes no worker, worker available, and queue unreachable", () => {
    expect(queuedHint("QUEUED", NO_WORKER_QUEUE)).toMatch(/no worker/i);
    expect(queuedHint("QUEUED", OK_QUEUE)).toMatch(/worker is available/i);
    expect(queuedHint("QUEUED", { ok: false, error: "redis unavailable" })).toMatch(/could not be reached/i);
    expect(queuedHint("RUNNING", OK_QUEUE)).toBe("");
    expect(queuedHint("QUEUED", null)).toMatch(/waiting/i);
  });
});

describe("RunTaskButton", () => {
  it("QUEUED shows Run now and enqueues once, then refreshes", async () => {
    const { api } = await import("../api");
    const runSpy = stubRun(async () => ({ task_id: 42, queued: true, job_id: "j1" }));
    vi.spyOn(api, "runTask").mockImplementation(runSpy as never);
    const onChanged = vi.fn();

    render(<RunTaskButton task={task()} onChanged={onChanged} queue={OK_QUEUE} />);

    const button = screen.getByRole("button", { name: "Run now" });
    fireEvent.click(button);
    fireEvent.click(button);

    await waitFor(() => expect(runSpy).toHaveBeenCalledTimes(1));
    expect(runSpy).toHaveBeenCalledWith(42);
    await screen.findByText(/accepted by the queue/i);
    expect(onChanged).toHaveBeenCalled();
    // The control never pretends the task is running.
    expect(screen.queryByText(/^Running$/)).toBeNull();
  });

  it.each([
    ["FAILED"],
    ["BLOCKED"],
    ["CANCELLED"],
  ])("%s shows Retry and enqueues immediately", async (status) => {
    const { api } = await import("../api");
    const runSpy = stubRun(async () => ({ task_id: 42, queued: true, job_id: "j2" }));
    vi.spyOn(api, "runTask").mockImplementation(runSpy as never);
    const onChanged = vi.fn();

    render(<RunTaskButton task={task({ status })} onChanged={onChanged} queue={OK_QUEUE} />);
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));

    await waitFor(() => expect(runSpy).toHaveBeenCalledTimes(1));
    expect(await screen.findByText(/accepted by the queue/i)).not.toBeNull();
    expect(onChanged).toHaveBeenCalled();
  });

  it("NEEDS_REVIEW asks first, explains no approval and no publish, then retries on confirm", async () => {
    const { api } = await import("../api");
    const runSpy = stubRun(async () => ({ task_id: 42, queued: true, job_id: "j3" }));
    vi.spyOn(api, "runTask").mockImplementation(runSpy as never);
    const onChanged = vi.fn();

    render(<RunTaskButton task={task({ status: "NEEDS_REVIEW" })} onChanged={onChanged} queue={OK_QUEUE} />);

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(runSpy).not.toHaveBeenCalled();
    expect(screen.getByText(/does not approve/i)).not.toBeNull();
    expect(screen.getByText(/does not publish/i)).not.toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Retry task" }));
    await waitFor(() => expect(runSpy).toHaveBeenCalledTimes(1));
    expect(onChanged).toHaveBeenCalled();
  });

  it("NEEDS_REVIEW cancel sends nothing", async () => {
    const { api } = await import("../api");
    const runSpy = stubRun(async () => ({ task_id: 42, queued: true }));
    vi.spyOn(api, "runTask").mockImplementation(runSpy as never);

    render(<RunTaskButton task={task({ status: "NEEDS_REVIEW" })} onChanged={vi.fn()} queue={OK_QUEUE} />);
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));

    expect(runSpy).not.toHaveBeenCalled();
    expect(screen.queryByText(/does not approve/i)).toBeNull();
  });

  it("RUNNING shows a running indicator and no run action", () => {
    render(<RunTaskButton task={task({ status: "RUNNING" })} onChanged={vi.fn()} queue={OK_QUEUE} />);
    expect(screen.getByText("Running")).not.toBeNull();
    expect(screen.queryByRole("button", { name: /run|retry/i })).toBeNull();
  });

  it("AWAITING_CI shows waiting and never a manual run", () => {
    render(<RunTaskButton task={task({ status: "AWAITING_CI" })} onChanged={vi.fn()} queue={OK_QUEUE} />);
    expect(screen.getByText("Waiting for CI")).not.toBeNull();
    expect(screen.queryByRole("button", { name: /run|retry/i })).toBeNull();
  });

  it("COMPLETED shows completed and no retry", () => {
    render(<RunTaskButton task={task({ status: "COMPLETED" })} onChanged={vi.fn()} queue={OK_QUEUE} />);
    expect(screen.getByText("Completed")).not.toBeNull();
    expect(screen.queryByRole("button", { name: /run|retry/i })).toBeNull();
  });

  it("shows the Redis message and never success when queued is false", async () => {
    const { api } = await import("../api");
    vi.spyOn(api, "runTask").mockResolvedValue({
      task_id: 42,
      queued: false,
      error: "redis unavailable (worker not running?)",
    } as never);
    const onChanged = vi.fn();

    render(<RunTaskButton task={task()} onChanged={onChanged} queue={{ ok: false, error: "redis unavailable" }} />);
    fireEvent.click(screen.getByRole("button", { name: "Run now" }));

    expect(await screen.findByText(/redis is unavailable/i)).not.toBeNull();
    expect(screen.queryByText(/accepted by the queue/i)).toBeNull();
    expect(onChanged).toHaveBeenCalled();
  });

  it("shows a reconnect link on GitHub authorization failure", async () => {
    const { api } = await import("../api");
    vi.spyOn(api, "runTask").mockRejectedValue(
      new ApiError("github_authorization_required: denied", 400, {
        github_authorization_required: true,
        start_url: "/api/github/install/start",
      }),
    );
    const onChanged = vi.fn();

    render(
      <RunTaskButton
        task={task({ status: "FAILED" })}
        onChanged={onChanged}
        reconnectHref="/api/github/install/start?next=%2F"
        queue={OK_QUEUE}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));

    const link = await screen.findByRole("link", { name: /reconnect github/i });
    expect(link.getAttribute("href")).toBe("/api/github/install/start?next=%2F");
    expect(screen.queryByText(/accepted by the queue/i)).toBeNull();
  });

  it("shows the active-task conflict message on 409", async () => {
    const { api } = await import("../api");
    vi.spyOn(api, "runTask").mockRejectedValue(new ApiError("another active task already covers this issue/revision", 409));
    render(<RunTaskButton task={task({ status: "FAILED" })} onChanged={vi.fn()} queue={OK_QUEUE} />);
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText(/another active task/i)).not.toBeNull();
  });

  it("shows the capacity message on 429", async () => {
    const { api } = await import("../api");
    vi.spyOn(api, "runTask").mockRejectedValue(new ApiError("global concurrency limit reached", 429));
    render(<RunTaskButton task={task()} onChanged={vi.fn()} queue={OK_QUEUE} />);
    fireEvent.click(screen.getByRole("button", { name: "Run now" }));
    expect(await screen.findByText(/capacity is full/i)).not.toBeNull();
  });

  it("shows a network message and does not fabricate RUNNING", async () => {
    const { api } = await import("../api");
    vi.spyOn(api, "runTask").mockRejectedValue(new ApiError("offline", 0));
    render(<RunTaskButton task={task()} onChanged={vi.fn()} queue={OK_QUEUE} />);
    fireEvent.click(screen.getByRole("button", { name: "Run now" }));
    expect(await screen.findByText(/could not reach/i)).not.toBeNull();
    expect(screen.queryByText(/^Running$/)).toBeNull();
  });

  it("disables the button while the request is in flight (double click)", async () => {
    const { api } = await import("../api");
    let release!: (v: unknown) => void;
    const pending = new Promise((resolve) => {
      release = resolve;
    });
    const runSpy = vi.fn(() => pending);
    vi.spyOn(api, "runTask").mockImplementation(runSpy as never);

    render(<RunTaskButton task={task()} onChanged={vi.fn()} queue={OK_QUEUE} />);
    const button = screen.getByRole("button", { name: "Run now" }) as HTMLButtonElement;
    fireEvent.click(button);
    fireEvent.click(button);
    fireEvent.click(button);

    await waitFor(() => expect(runSpy).toHaveBeenCalledTimes(1));
    expect(button.disabled).toBe(true);

    release({ task_id: 42, queued: true, job_id: "j9" });
    expect(await screen.findByText(/accepted by the queue/i)).not.toBeNull();
    expect(runSpy).toHaveBeenCalledTimes(1);
  });

  it("clears its message when the task changes", async () => {
    const { api } = await import("../api");
    vi.spyOn(api, "runTask").mockResolvedValue({ task_id: 42, queued: true, job_id: "j1" } as never);

    const { rerender } = render(<RunTaskButton task={task()} onChanged={vi.fn()} queue={OK_QUEUE} />);
    fireEvent.click(screen.getByRole("button", { name: "Run now" }));
    expect(await screen.findByText(/accepted by the queue/i)).not.toBeNull();

    rerender(<RunTaskButton task={task({ id: 43, status: "FAILED" })} onChanged={vi.fn()} queue={OK_QUEUE} />);
    await waitFor(() => expect(screen.queryByText(/accepted by the queue/i)).toBeNull());
    expect(screen.getByRole("button", { name: "Retry" })).not.toBeNull();
  });

  it("compact mode keeps an accessible name without visible text", () => {
    render(<RunTaskButton task={task()} compact onChanged={vi.fn()} queue={OK_QUEUE} />);
    expect(screen.getByRole("button", { name: "Run task 42 now" })).not.toBeNull();
  });
});
