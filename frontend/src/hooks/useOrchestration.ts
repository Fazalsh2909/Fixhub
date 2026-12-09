import { useCallback, useEffect, useState } from "react";
import { api } from "../api";
import type { OrchestrationView } from "../types";

export interface OrchestrationState {
  view: OrchestrationView | null;
  loading: boolean;
  /** Last successful refresh, as a real timestamp. */
  updatedAt: string;
  /** True when the latest refresh failed (the shown view is the last good one). */
  stale: boolean;
  error: string;
  refresh: () => void;
}

const TERMINAL_TASK = new Set(["COMPLETED", "FAILED", "CANCELLED"]);

/** Poll the recorded orchestration view while a task is live.
 *
 * A failed refresh never clears the last good view: the workspace keeps the
 * recorded state and marks it stale instead of showing an empty run. */
export function useOrchestration(
  taskId: number | null,
  status: string | undefined,
  live: boolean,
): OrchestrationState {
  const [view, setView] = useState<OrchestrationView | null>(null);
  const [loading, setLoading] = useState(false);
  const [updatedAt, setUpdatedAt] = useState("");
  const [stale, setStale] = useState(false);
  const [error, setError] = useState("");
  const [tick, setTick] = useState(0);

  const refresh = useCallback(() => setTick((value) => value + 1), []);

  useEffect(() => {
    setView(null);
    setUpdatedAt("");
    setStale(false);
    setError("");
  }, [taskId]);

  useEffect(() => {
    if (!taskId) return;
    let cancelled = false;
    let timer: ReturnType<typeof setInterval> | null = null;

    const load = async () => {
      setLoading(true);
      try {
        const next = await api.orchestration(taskId);
        if (cancelled) return;
        setView(next);
        setUpdatedAt(new Date().toISOString());
        setStale(false);
        setError("");
      } catch (e) {
        if (cancelled) return;
        setStale(true);
        setError(e instanceof Error ? e.message : "Could not refresh the execution view");
      } finally {
        if (!cancelled) setLoading(false);
      }
    };

    void load();

    const terminal = !live || TERMINAL_TASK.has((status || "").toUpperCase());
    if (!terminal) {
      timer = setInterval(() => {
        void load();
      }, 4000);
    }

    return () => {
      cancelled = true;
      if (timer) clearInterval(timer);
    };
  }, [taskId, status, live, tick]);

  return { view, loading, updatedAt, stale, error, refresh };
}
