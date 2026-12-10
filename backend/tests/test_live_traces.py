"""Live trace observability (Claude Code-style execution feed).

Covers: secret redaction shapes, bounded previews (read_file header only,
git_diff stat only, stdout/stderr split), narration from visible assistant
content, event `seq` + ordering + replay, SSE resumability (frames carry
`id:`/`seq`, reconnect continues after the cursor) and authorization.
"""

import json

from fastapi.testclient import TestClient

from app.agent import observability as obs
from app.db.models import Task, TaskEvent
from app.main import app
from tests.conftest import make_user, session_cookies

GITHUB_TOKEN = "ghp_" + "A" * 36
OPENAI_KEY = "sk-" + "b" * 24
AWS_KEY = "AKIA" + "1" * 16
JWT = "eyJ" + "a" * 12 + "." + "b" * 12 + "." + "c" * 12
PRIVATE_KEY = "-----BEGIN RSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----"
URL_PASSWORD = "https://user:hunter2@example.com/repo.git"


def _task(db, owner):
    db.add(Task(repository="acme/traces", trigger_type="issue", issue_number=9,
                issue_title="trace me", issue_body="body", status="RUNNING",
                owner_id=owner.id))
    db.commit()
    return db.query(Task).order_by(Task.id.desc()).first()


def _events(db, task_id, payloads):
    for type_, data in payloads:
        db.add(TaskEvent(task_id=task_id, type=type_, data_json=json.dumps(data)))
    db.commit()
    return db.query(TaskEvent).filter(TaskEvent.task_id == task_id).order_by(TaskEvent.id).all()


# --------------------------------------------------------------- redaction

def test_redact_text_scrubs_token_shapes():
    text = (
        f"gh={GITHUB_TOKEN} openai={OPENAI_KEY} aws={AWS_KEY} jwt={JWT} "
        f"url={URL_PASSWORD} key={PRIVATE_KEY} bearer=Bearer ABCDEFGHIJKL1234 "
        "password=hunter2 api_key=ABCDEFGH123456"
    )
    out = obs.redact_text(text)
    assert "[REDACTED]" in out
    for secret in (GITHUB_TOKEN, OPENAI_KEY, AWS_KEY, JWT, "hunter2", PRIVATE_KEY):
        assert secret not in out
    assert obs.redact_text("") == ""
    assert obs.redact_text("ordinary output: 3 passed") == "ordinary output: 3 passed"


def test_sanitise_args_drops_bodies_and_bounds_values():
    args = obs.sanitise_args({
        "path": "backend/app/main.py",
        "old": "x" * 5000,
        "new": "y" * 5000,
        "content": "z" * 5000,
        "command": f"curl -H 'Authorization: Bearer {GITHUB_TOKEN}' https://x",
        "nested": {"a": 1},
        "items": [1, 2],
        "limit": 5,
    })
    assert set(args) == {"path", "command", "limit"}
    assert GITHUB_TOKEN not in args["command"]
    assert "[REDACTED]" in args["command"]
    for value in args.values():
        assert len(value) <= obs.MAX_ARG_CHARS + 3


# ---------------------------------------------------------------- previews

def test_bounded_preview_caps_and_keeps_head_and_tail():
    text = "\n".join(str(i) for i in range(2000))
    preview, truncated = obs.bounded_preview(text, limit=400)
    assert truncated is True
    assert len(preview) <= 400
    assert preview.startswith("0")
    assert preview.rstrip().endswith("1999")
    assert "more characters omitted" in preview

    short, not_trunc = obs.bounded_preview("hello", limit=400)
    assert (short, not_trunc) == ("hello", False)
    assert obs.bounded_preview("") == ("", False)


def test_output_preview_never_carries_file_bodies():
    body = "--- backend/app/main.py lines 1-3 of 3 ---\ndef x():\n    return 1\n"
    preview, truncated = obs.output_preview(body, name="read_file")
    assert preview.startswith("--- backend/app/main.py lines 1-3 of 3 ---")
    assert "return 1" not in preview
    assert truncated is False

    diff = " a.py | 2 +-\n 1 file changed\n@@ -1 +1 @@\n-old\n+new\n"
    preview, _ = obs.output_preview(diff, name="git_diff")
    assert "1 file changed" in preview
    assert "@@ -1 +1 @@" not in preview

    preview, _ = obs.output_preview("ERROR: no such tool", name="search_code")
    assert preview.startswith("ERROR:")


def test_stdout_stderr_preview_splits_and_redacts():
    result = (
        "exit_code: 1\n--- stdout ---\n" + GITHUB_TOKEN + "\n\n--- stderr ---\n"
        "boom\n--- duration_ms: 12 ---"
    )
    out, err, truncated = obs.stdout_stderr_preview(result)
    assert GITHUB_TOKEN not in out
    assert "[REDACTED]" in out
    assert "boom" in err
    assert truncated is False
    assert obs.stdout_stderr_preview("no markers here") == ("", "", False)


def test_narration_preview_redacts_and_bounds():
    note = obs.narration_preview(f"  Checking   the   webhook\nwith token {OPENAI_KEY} now.  ")
    assert note.startswith("Checking the webhook")
    assert OPENAI_KEY not in note
    long_note = obs.narration_preview("word " * 400)
    assert len(long_note) <= obs.MAX_NARRATION_CHARS
    assert obs.narration_preview("") == ""


def test_batch_note_uses_visible_content_only():
    from app.agent.loop import _batch_note

    assert _batch_note("Inspecting the handler now.") == "Inspecting the handler now."
    assert _batch_note(None) == ""
    assert _batch_note("") == ""
    assert _batch_note(123) == ""
    leaky = _batch_note(f"Found it, token is {GITHUB_TOKEN}")
    assert GITHUB_TOKEN not in leaky


# ------------------------------------------------- events API: seq/order/auth

def test_events_api_returns_seq_in_order_and_after_cursor(db):
    owner = make_user(db, email="trace-owner@example.com")
    task = _task(db, owner)
    _events(db, task.id, [
        ("TASK_CREATED", {"trigger": "manual"}),
        ("TOOL_CALL", {"tool": "read_file", "args": {"path": "a.py"}, "ok": True}),
        ("COMMAND_RUN", {"tool": "run_command", "args": {"command": "pytest -q"},
                         "exit_code": 0, "output_preview": "3 passed"}),
    ])
    c = TestClient(app)
    cookies = session_cookies(db, owner)

    r = c.get(f"/api/tasks/{task.id}/events", cookies=cookies)
    assert r.status_code == 200, r.text
    rows = r.json()["events"]
    assert [row["id"] for row in rows] == [row["seq"] for row in rows]
    assert [row["id"] for row in rows] == sorted(row["id"] for row in rows)
    assert [row["type"] for row in rows] == ["TASK_CREATED", "TOOL_CALL", "COMMAND_RUN"]

    r = c.get(f"/api/tasks/{task.id}/events", params={"after": rows[0]["id"]},
              cookies=cookies)
    assert r.status_code == 200, r.text
    assert [row["id"] for row in r.json()["events"]] == [rows[1]["id"], rows[2]["id"]]


def test_events_and_stream_are_scoped_to_the_owner(db):
    owner = make_user(db, email="trace-owner2@example.com")
    stranger = make_user(db, email="trace-stranger@example.com")
    task = _task(db, owner)
    _events(db, task.id, [("TOOL_CALL", {"tool": "read_file", "args": {"path": "a.py"}})])
    c = TestClient(app)
    cookies = session_cookies(db, stranger)

    assert c.get(f"/api/tasks/{task.id}/events", cookies=cookies).status_code == 404
    assert c.get(f"/api/tasks/{task.id}/chat/stream", cookies=cookies).status_code == 404
    assert c.get(f"/api/tasks/{task.id}/chat/stream").status_code in (401, 403)


# --------------------------------------------------------- SSE stream replay

def test_sse_frames_carry_id_and_seq_and_resume_after_cursor(db):
    from app.api.ide import chat_stream

    owner = make_user(db, email="trace-sse@example.com")
    task = _task(db, owner)
    rows = _events(db, task.id, [
        ("TOOL_CALL", {"tool": "read_file", "args": {"path": "a.py"}, "ok": True}),
        ("TOOL_CALL", {"tool": "search_code", "args": {"pattern": "auth"}, "ok": True}),
        ("COMPLETED", {}),
    ])
    ids = [row.id for row in rows]

    class _FakeRequest:
        def __init__(self, headers=None):
            self.headers = headers or {}

    def frames(after=0, headers=None, want=1):
        resp = chat_stream(task.id, _FakeRequest(headers), after=after,
                           user=owner, db=db)
        got = []

        async def _collect():
            # The stream is open-ended: take the wanted frames, then stop.
            async for chunk in resp.body_iterator:
                text = chunk.decode() if isinstance(chunk, bytes) else str(chunk)
                for line in text.splitlines():
                    if line.startswith("data: ") and '"seq"' in line:
                        got.append(json.loads(line[6:]))
                        if len(got) >= want:
                            return

        import asyncio

        asyncio.run(_collect())
        return got

    # First connection: replay from the start, frames carry id + seq.
    got = frames(after=0, want=2)
    assert [f["seq"] for f in got] == ids[:2]
    assert [f["id"] for f in got] == ids[:2]

    # Reconnect (browser sends Last-Event-ID): only the missed event replays.
    got = frames(headers={"last-event-id": str(ids[1])})
    assert [f["seq"] for f in got] == [ids[2]]

    # Explicit `after` still works for a cold reconnect, and the larger
    # cursor wins when both are present.
    got = frames(after=ids[1])
    assert [f["seq"] for f in got] == [ids[2]]
    got = frames(after=0, headers={"last-event-id": str(ids[1])})
    assert [f["seq"] for f in got] == [ids[2]]

    # A reconnect cursor past the end replays nothing (first frames are
    # only the retry line and keepalive pings, no data frames).
    resp = chat_stream(task.id, _FakeRequest({"last-event-id": str(ids[2] + 5)}),
                       after=0, user=owner, db=db)

    async def _first_chunk():
        async for chunk in resp.body_iterator:
            return chunk.decode() if isinstance(chunk, bytes) else str(chunk)
        return ""

    import asyncio as _asyncio

    seen_first = _asyncio.run(_first_chunk())
    assert seen_first.startswith("retry:")


def test_loop_emits_model_and_tool_lifecycle_events(tmp_path, monkeypatch):
    """Real execution: model started/completed + tool started/completed."""
    from app.agent import loop as _loop
    from app.llm.client import AssistantMessage, ToolCall

    seen: list[dict] = []
    script = [
        AssistantMessage("Investigating the failure.",
                         [ToolCall("c1", "read_file", {"path": "a.py"})]),
        AssistantMessage("Read the target file and verified the behavior.", []),
    ]
    calls = {"i": 0}

    def fake_chat(messages, tools=None, **kw):
        msg = script[min(calls["i"], len(script) - 1)]
        calls["i"] += 1
        return msg

    monkeypatch.setattr(_loop._llm, "chat_completion", fake_chat)
    monkeypatch.setattr(_loop._llm, "_active", lambda: ("https://llm.example", "k", "test-model-1"))
    monkeypatch.setattr(_loop, "_execute", lambda ws, name, args: "--- a.py lines 1-1 of 1 ---\nx = 1\n")
    out = _loop.run_agent(
        workspace=str(tmp_path), trigger_type="issue", repository="r",
        issue_title="t", issue_body="b", on_tool=seen.append,
    )
    assert out.finished is True
    phases = [(e.get("tool"), e.get("phase")) for e in seen]
    assert ("model", "model_started") in phases
    assert ("model", "model_completed") in phases
    assert ("read_file", "started") in phases
    assert ("read_file", "completed") in phases
    # Started must precede its completion, and the model marker carries only
    # the safe model id (never a key or prompt text).
    tool_phases = [p for t, p in phases if t == "read_file"]
    assert tool_phases == ["started", "completed"]
    model_rows = [e for e in seen if e.get("tool") == "model"]
    assert all("test-model-1" in str(e.get("args")) or not e.get("args") for e in model_rows)
    assert all("content" not in e and "messages" not in e for e in seen)
    # Tool start carries the invocation id and sanitised args, no body.
    started = [e for e in seen if e.get("tool") == "read_file" and e.get("phase") == "started"][0]
    assert started.get("invocation_id") == "c1"
    assert started.get("args", {}).get("path") == "a.py"


def test_loop_emits_model_failure_and_redacts_error(tmp_path, monkeypatch):
    from app.agent import loop as _loop

    seen: list[dict] = []

    def boom(messages, tools=None, **kw):
        raise RuntimeError(f"gateway down token={GITHUB_TOKEN}")

    monkeypatch.setattr(_loop._llm, "chat_completion", boom)
    monkeypatch.setattr(_loop._llm, "_active", lambda: ("https://llm.example", "k", "m"))
    try:
        _loop.run_agent(
            workspace=str(tmp_path), trigger_type="issue", repository="r",
            issue_title="t", issue_body="b", on_tool=seen.append,
        )
    except RuntimeError:
        pass
    failed = [e for e in seen if e.get("phase") == "model_completed" and e.get("ok") is False]
    assert failed, seen
    assert GITHUB_TOKEN not in str(failed[0].get("error"))
    assert "[REDACTED]" in str(failed[0].get("error"))


def test_started_marker_is_not_a_tool_outcome(tmp_path, monkeypatch):
    """Started markers reach on_tool but never enter LoopResult.events."""
    from app.agent import loop as _loop
    from app.llm.client import AssistantMessage, ToolCall

    seen: list[dict] = []
    script = [
        AssistantMessage("", [ToolCall("c1", "read_file", {"path": "a.py"})]),
        AssistantMessage("Read the file and confirmed the reported behavior.", []),
    ]
    calls = {"i": 0}

    def fake_chat(messages, tools=None, **kw):
        msg = script[min(calls["i"], len(script) - 1)]
        calls["i"] += 1
        return msg

    monkeypatch.setattr(_loop._llm, "chat_completion", fake_chat)
    monkeypatch.setattr(_loop._llm, "_active", lambda: ("https://llm.example", "k", "m"))
    monkeypatch.setattr(_loop, "_execute", lambda ws, name, args: "content")
    out = _loop.run_agent(
        workspace=str(tmp_path), trigger_type="issue", repository="r",
        issue_title="t", issue_body="b", on_tool=seen.append,
    )
    assert out.finished is True
    assert [e.get("phase") for e in out.events] == ["model_completed", "completed", "model_completed"]
    assert all(e.get("phase") != "started" for e in out.events)
    assert any(e.get("phase") == "started" for e in seen)


def test_agent_events_carry_seq_and_attribution(db):
    from app.agents.events import emit, read_events

    owner = make_user(db, email="trace-agent@example.com")
    task = _task(db, owner)
    emit(db, task_id=task.id, type_="TOOL_CALL",
         data={"tool": "search_code", "args": {"pattern": "auth"},
               "output_preview": "a.py:1 hit", "output_truncated": True,
               "duration_ms": 42, "agent_type": "investigator"},
         agent_run_id=7, assignment_id=3)
    rows = read_events(db, task_id=task.id)
    tool_rows = [r for r in rows if r["type"] == "TOOL_CALL"]
    assert tool_rows, rows
    row = tool_rows[0]
    assert row["seq"] == row["id"]
    assert row["agent_run_id"] == 7
    assert row["assignment_id"] == 3
    assert row["data"]["output_preview"] == "a.py:1 hit"
    assert row["data"]["output_truncated"] is True
    assert row["data"]["duration_ms"] == 42
