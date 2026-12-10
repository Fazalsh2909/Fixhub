import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api";
import type { TaskSummary } from "../types";
import StopTaskButton from "./StopTaskButton";
import { STOP_CONFIRM_TEXT, stopControlFor, stopOutcomeOf } from "../stopControl";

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

describe("stopControlFor status mapping", () => {
  it("enables Stop only for active work (QUEUED, RUNNING)", () => {
    expect(stopControlFor("QUEUED")).toMatchObject({ kind: "stop", enabled: true });
    expect(stopControlFor("RUNNING")).toMatchObject({ kind: "stop", enabled: true });
    for (const s of ["COMPLETED", "FAILED", "BLOCKED", "CANCELLED", "AWAITING_CI", "NEEDS_REVIEW", "", undefined]) {
      expect(stopControlFor(s as string)).toMatchObject({ kind: "none", enabled: false });
    }
  });

  it("confirmation text explains interruption and cancellation", () => {
    expect(STOP_CONFIRM_TEXT).toMatch(/interrupted/i);
    expect(STOP_CONFIRM_TEXT).toMatch(/cancelled/i);
    expect(STOP_CONFIRM_TEXT).toMatch(/Run now/i);
  });
});

describe("stopOutcomeOf", () => {
  it("accepts only stopped:true (or already_terminal) as confirmed", () => {
    expect(stopOutcomeOf({ stopped: true, status: "CANCELLED" }).stopped).toBe(true);
    expect(stopOutcomeOf({ stopped: true, status: "CANCELLED" }).tone).toBe("success");
    expect(stopOutcomeOf({ stopped: false, already_terminal: true, status: "COMPLETED" }).stopped).toBe(false);
    expect(stopOutcomeOf({ stopped: false, already_terminal: true, status: "COMPLETED" }).tone).toBe("info");
    expect(stopOutcomeOf({}).stopped).toBe(false);
    expect(stopOutcomeOf({ stopped: false, message: "task not found" }).tone).toBe("warning");
  });

  it("reports a forced stop honestly", () => {
    const o = stopOutcomeOf({ stopped: true, forced: true, status: "CANCELLED" });
    expect(o.stopped).toBe(true);
    expect(o.tone).toBe("warning");
    expect(o.text).toMatch(/force-stopped/i);
  });

  it("maps 401, 403, 404, network and 5xx errors", () => {
    expect(stopOutcomeOf(undefined, new ApiError("no", 401)).text).toMatch(/session expired/i);
    expect(stopOutcomeOf(undefined, new ApiError("no", 403)).text).toMatch(/rejected/i);
    expect(stopOutcomeOf(undefined, new ApiError("no", 404)).text).toMatch(/no longer exists/i);
    expect(stopOutcomeOf(undefined, new ApiError("offline", 0)).text).toMatch(/could not reach/i);
    expect(stopOutcomeOf(undefined, new ApiError("boom", 503)).text).toMatch(/could not stop/i);
  });
});

describe("StopTaskButton", () => {
  it("QUEUED shows Stop beside the flow, asks first, then stops once and refreshes", async () => {
    const { api } = await import("../api");
    const stopSpy = vi.fn(async () => ({ task_id: 42, status: "CANCELLED", stopped: true, already_terminal: false, forced: false }));
    vi.spyOn(api, "stopTask").mockImplementation(stopSpy as never);
    const onChanged = vi.fn();

    render(<StopTaskButton task={task()} onChanged={onChanged} />);

    fireEvent.click(screen.getByRole("button", { name: "Stop" }));
    // Confirmation first: nothing is sent yet.
    expect(stopSpy).not.toHaveBeenCalled();
    expect(screen.getByText(/interrupted/i)).not.toBeNull();
    expect(screen.getByText(/cancelled/i)).not.toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Stop task" }));
    await waitFor(() => expect(stopSpy).toHaveBeenCalledTimes(1));
    expect(stopSpy).toHaveBeenCalledWith(42);
    expect(await screen.findByText(/stopped\. the task is cancelled/i)).not.toBeNull();
    expect(onChanged).toHaveBeenCalled();
  });

  it("RUNNING shows Stop and stops after confirmation", async () => {
    const { api } = await import("../api");
    const stopSpy = vi.fn(async () => ({ task_id: 42, status: "CANCELLED", stopped: true, already_terminal: false, forced: false }));
    vi.spyOn(api, "stopTask").mockImplementation(stopSpy as never);

    render(<StopTaskButton task={task({ status: "RUNNING" })} onChanged={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "Stop" }));
    fireEvent.click(screen.getByRole("button", { name: "Stop task" }));

    await waitFor(() => expect(stopSpy).toHaveBeenCalledTimes(1));
    expect(await screen.findByText(/stopped\. the task is cancelled/i)).not.toBeNull();
  });

  it("Keep running sends nothing", async () => {
    const { api } = await import("../api");
    const stopSpy = vi.fn(async () => ({ task_id: 42, status: "CANCELLED", stopped: true }));
    vi.spyOn(api, "stopTask").mockImplementation(stopSpy as never);

    render(<StopTaskButton task={task({ status: "RUNNING" })} onChanged={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "Stop" }));
    fireEvent.click(screen.getByRole("button", { name: "Keep running" }));

    expect(stopSpy).not.toHaveBeenCalled();
    expect(screen.queryByText(/interrupted/i)).toBeNull();
  });

  it("shows a forced-stop message when the backend had to force it", async () => {
    const { api } = await import("../api");
    vi.spyOn(api, "stopTask").mockResolvedValue({
      task_id: 42, status: "CANCELLED", stopped: true, already_terminal: false, forced: true,
    } as never);

    render(<StopTaskButton task={task({ status: "RUNNING" })} onChanged={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "Stop" }));
    fireEvent.click(screen.getByRole("button", { name: "Stop task" }));

    expect(await screen.findByText(/force-stopped/i)).not.toBeNull();
  });

  it("already-terminal response is shown as information, not success", async () => {
    const { api } = await import("../api");
    vi.spyOn(api, "stopTask").mockResolvedValue({
      task_id: 42, status: "COMPLETED", stopped: false, already_terminal: true, forced: false,
    } as never);

    render(<StopTaskButton task={task({ status: "RUNNING" })} onChanged={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "Stop" }));
    fireEvent.click(screen.getByRole("button", { name: "Stop task" }));

    expect(await screen.findByText(/already completed/i)).not.toBeNull();
    expect(screen.queryByText(/task is cancelled/i)).toBeNull();
  });

  it("network failure is shown as an error and never as stopped", async () => {
    const { api } = await import("../api");
    vi.spyOn(api, "stopTask").mockRejectedValue(new ApiError("offline", 0));
    const onChanged = vi.fn();

    render(<StopTaskButton task={task({ status: "RUNNING" })} onChanged={onChanged} />);
    fireEvent.click(screen.getByRole("button", { name: "Stop" }));
    fireEvent.click(screen.getByRole("button", { name: "Stop task" }));

    expect(await screen.findByText(/could not reach/i)).not.toBeNull();
    expect(screen.queryByText(/task is cancelled/i)).toBeNull();
    expect(onChanged).toHaveBeenCalled();
  });

  it("server error is shown visibly", async () => {
    const { api } = await import("../api");
    vi.spyOn(api, "stopTask").mockRejectedValue(new ApiError("boom", 503));

    render(<StopTaskButton task={task()} onChanged={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "Stop" }));
    fireEvent.click(screen.getByRole("button", { name: "Stop task" }));

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toMatch(/could not stop/i);
  });

  it("disables the button while the request is in flight (double click)", async () => {
    const { api } = await import("../api");
    let release!: (v: unknown) => void;
    const pending = new Promise((resolve) => {
      release = resolve;
    });
    const stopSpy = vi.fn(() => pending);
    vi.spyOn(api, "stopTask").mockImplementation(stopSpy as never);

    render(<StopTaskButton task={task({ status: "RUNNING" })} onChanged={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "Stop" }));
    const confirm = screen.getByRole("button", { name: "Stop task" }) as HTMLButtonElement;
    fireEvent.click(confirm);
    fireEvent.click(confirm);
    fireEvent.click(confirm);

    await waitFor(() => expect(stopSpy).toHaveBeenCalledTimes(1));

    release({ task_id: 42, status: "CANCELLED", stopped: true, already_terminal: false, forced: false });
    expect(await screen.findByText(/task is cancelled/i)).not.toBeNull();
    expect(stopSpy).toHaveBeenCalledTimes(1);
  });

  it("shows the stopping state while in flight", async () => {
    const { api } = await import("../api");
    let release!: (v: unknown) => void;
    const pending = new Promise((resolve) => {
      release = resolve;
    });
    vi.spyOn(api, "stopTask").mockImplementation((() => pending) as never);

    render(<StopTaskButton task={task({ status: "RUNNING" })} onChanged={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "Stop" }));
    fireEvent.click(screen.getByRole("button", { name: "Stop task" }));

    expect(await screen.findByText(/stopping/i)).not.toBeNull();
    release({ task_id: 42, status: "CANCELLED", stopped: true, already_terminal: false, forced: false });
    expect(await screen.findByText(/task is cancelled/i)).not.toBeNull();
  });

  it.each([["COMPLETED"], ["FAILED"], ["AWAITING_CI"], ["NEEDS_REVIEW"]])(
    "%s shows no Stop button (nothing to stop)",
    (status) => {
      render(<StopTaskButton task={task({ status })} onChanged={vi.fn()} />);
      expect(screen.queryByRole("button", { name: /stop/i })).toBeNull();
    },
  );

  it("compact mode keeps an accessible name without visible text", () => {
    render(<StopTaskButton task={task()} compact onChanged={vi.fn()} />);
    expect(screen.getByRole("button", { name: "Stop task 42" })).not.toBeNull();
  });

  it("clears its message when the task changes", async () => {
    const { api } = await import("../api");
    vi.spyOn(api, "stopTask").mockResolvedValue({
      task_id: 42, status: "CANCELLED", stopped: true, already_terminal: false, forced: false,
    } as never);

    const { rerender } = render(<StopTaskButton task={task()} onChanged={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "Stop" }));
    fireEvent.click(screen.getByRole("button", { name: "Stop task" }));
    expect(await screen.findByText(/task is cancelled/i)).not.toBeNull();

    rerender(<StopTaskButton task={task({ id: 43, status: "RUNNING" })} onChanged={vi.fn()} />);
    await waitFor(() => expect(screen.queryByText(/task is cancelled/i)).toBeNull());
    expect(screen.getByRole("button", { name: "Stop" })).not.toBeNull();
  });
});
