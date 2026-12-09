import { useEffect, useState } from "react";
import { api } from "../api";
import type { TaskSummary, Verification } from "../types";
import { Check, Circle } from "lucide-react";
import { TaskStatus } from "./ui";
import RunTaskButton from "./RunTaskButton";

interface Props {
  task: TaskSummary | null;
  onChanged: () => void;
  onDiffRefresh: () => void;
  reconnectHref?: string;
  queue?: {
    ok?: boolean;
    workers?: number | null;
    count?: number | null;
    db_queued_stale?: number | null;
    error?: string;
  } | null;
}

export default function ReviewPanel({ task, onChanged, onDiffRefresh, reconnectHref, queue }: Props) {
  const [ver, setVer] = useState<Verification | null>(null);
  const [title, setTitle] = useState("");
  const [body, setBody] = useState("");
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState("");

  useEffect(() => {
    setVer(null);
    setMsg("");
    if (!task) return;
    api
      .verification(task.id)
      .then(setVer)
      .catch(() => {});
  }, [task?.id]);

  if (!task) return <div className="pane-hint">Select a task to review.</div>;

  const approve = async () => {
    setBusy(true);
    setMsg("");
    try {
      const r = await api.approve(task.id, title, body);
      setMsg(`Published ${r.branch || ""} ${r.pr || ""}`.trim());
      onChanged();
      onDiffRefresh();
    } catch (e) {
      setMsg(e instanceof Error ? e.message : "approve failed");
    }
    setBusy(false);
  };

  return (
    <div className="review">
      <div className="review-status">
        <TaskStatus status={task.status} />
        {task.pr_url && (
          <a href={task.pr_url} target="_blank" rel="noreferrer">
            Open PR #{task.pr_number}
          </a>
        )}
      </div>
      {ver && ver.checks.length > 0 && (
        <ul className="checks" aria-label="Verification checks">
          {ver.checks.map((c) => (
            <li key={c.name} className={c.passed ? "pass" : "fail"}>
              {c.passed ? <Check size={14} /> : <Circle size={14} />} {c.name}
            </li>
          ))}
        </ul>
      )}
      {task.error && <div className="err">{task.error.slice(0, 400)}</div>}
      <div className="review-run">
        <RunTaskButton task={task} onChanged={onChanged} reconnectHref={reconnectHref} queue={queue} />
      </div>
      <input value={title} onChange={(e) => setTitle(e.target.value)} placeholder="PR title (optional override)" />
      <textarea value={body} onChange={(e) => setBody(e.target.value)} placeholder="PR body (optional override)" rows={3} />
      <div className="review-btns">
        <button onClick={approve} disabled={busy || !["NEEDS_REVIEW", "FAILED", "RUNNING"].includes(task.status)} title="Approve & Commit — publish pending changes">
          Approve & Commit
        </button>
        {(task.status === "RUNNING" || task.status === "AWAITING_CI") && (
          <button
            onClick={async () => {
              setBusy(true);
              try {
                await api.cancelTask(task.id);
                setMsg("Cancel requested — the run stops promptly.");
                onChanged();
              } catch (e) {
                setMsg(e instanceof Error ? e.message : "cancel failed");
              }
              setBusy(false);
            }}
            disabled={busy}
            title="Stop this run (agent loop checks every step)"
          >
            Cancel run
          </button>
        )}
      </div>
      {msg && <div className="foot-msg">{msg}</div>}
    </div>
  );
}
