import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import QueueStatusPanel from "./QueueStatusPanel";

describe("QueueStatusPanel", () => {
  it("shows workers, queue depth and stale count when available", () => {
    render(
      <QueueStatusPanel
        queue={{ ok: true, workers: 2, count: 3, db_queued: 4, db_queued_stale: 1 }}
        onRefresh={vi.fn()}
      />,
    );
    expect(screen.getByText("Worker available")).not.toBeNull();
    expect(screen.getByText("Reachable")).not.toBeNull();
    expect(screen.getByText("Jobs in Redis queue")).not.toBeNull();
    expect(screen.getByText("3")).not.toBeNull();
    expect(screen.getByText("Tasks waiting (QUEUED)")).not.toBeNull();
    expect(screen.getByText("4")).not.toBeNull();
    expect(screen.getByText("Stale queued tasks")).not.toBeNull();
    expect(screen.getByText("1")).not.toBeNull();
  });

  it("says no worker is consuming jobs when workers is zero", () => {
    render(<QueueStatusPanel queue={{ ok: true, workers: 0, count: 1 }} onRefresh={vi.fn()} />);
    expect(screen.getByText("No worker available")).not.toBeNull();
    expect(screen.getByText(/no worker is consuming jobs/i)).not.toBeNull();
  });

  it("keeps an unknown worker count unknown", () => {
    render(<QueueStatusPanel queue={{ ok: true, workers: -1 }} onRefresh={vi.fn()} />);
    expect(screen.getByText("Worker count unknown")).not.toBeNull();
    expect(screen.getByText("Unknown")).not.toBeNull();
    expect(screen.queryByText("0")).toBeNull();
  });

  it("reports an unreachable queue without inventing counts", () => {
    render(<QueueStatusPanel queue={{ ok: false, error: "redis unavailable" }} onRefresh={vi.fn()} />);
    expect(screen.getByText("Queue unavailable")).not.toBeNull();
    expect(screen.getByText("Unavailable")).not.toBeNull();
    expect(screen.getByText(/could not be reached/i)).not.toBeNull();
    expect(screen.queryByText("Jobs in Redis queue")).toBeNull();
  });

  it("trusts the heartbeat over a registered-but-dead worker", () => {
    render(
      <QueueStatusPanel
        queue={{ ok: true, workers: 2, workers_ready: 0, workers_registered: 2, workers_stale: 2, count: 1 }}
        onRefresh={vi.fn()}
      />,
    );
    expect(screen.getByText("No worker reporting ready")).not.toBeNull();
    expect(screen.getByText(/none reports a readiness heartbeat/i)).not.toBeNull();
    expect(screen.getByText("Registered but not ready")).not.toBeNull();
  });

  it("shows a ready worker even when the registry count is unreadable", () => {
    render(
      <QueueStatusPanel queue={{ ok: true, workers: -1, workers_ready: 1, count: 0 }} onRefresh={vi.fn()} />,
    );
    expect(screen.getByText("Worker available")).not.toBeNull();
    expect(screen.getByText("Workers ready")).not.toBeNull();
  });

  it("refreshes only on the explicit refresh action", () => {
    const onRefresh = vi.fn();
    render(<QueueStatusPanel queue={{ ok: true, workers: 1, count: 0 }} onRefresh={onRefresh} />);
    expect(onRefresh).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Refresh queue status" }));
    expect(onRefresh).toHaveBeenCalledTimes(1);
  });
});
