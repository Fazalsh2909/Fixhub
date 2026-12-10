"""Core tables: repositories, tasks, task_events, pull_requests.

Plus webhook_deliveries for GitHub duplicate-delivery prevention.
Designed for SQLite dev and PostgreSQL prod (no PG-only DDL here).
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.database import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Repository(Base):
    __tablename__ = "repositories"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    github_full_name: Mapped[str] = mapped_column(
        String(255), unique=True, index=True
    )  # owner/repo
    installation_id: Mapped[str] = mapped_column(String(64), default="")
    default_branch: Mapped[str] = mapped_column(String(128), default="main")
    # Install-ownership fix: the installation_id here is only usable by
    # user-facing endpoints when it was VERIFIED against the owner's GitHub
    # user access token (see app/github/install.py). NULL = legacy/unverified
    # row: workers may still use it, browsers may not (re-verify required).
    github_user_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Phase 2: owning FixHub user. Nullable so pre-auth rows stay readable by
    # nobody (fail-safe 404) instead of breaking existing databases.
    owner_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id"), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow
    )


class Task(Base):
    __tablename__ = "tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    repository: Mapped[str] = mapped_column(
        String(255), index=True
    )  # denormalised owner/repo
    repository_id: Mapped[int | None] = mapped_column(
        ForeignKey("repositories.id"), nullable=True, index=True
    )
    trigger_type: Mapped[str] = mapped_column(String(16), default="issue")  # issue | ci
    issue_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    issue_title: Mapped[str] = mapped_column(Text, default="")
    issue_body: Mapped[str] = mapped_column(Text, default="")
    issue_url: Mapped[str] = mapped_column(String(512), default="")
    ci_run_id: Mapped[str] = mapped_column(String(128), default="")
    ci_sha: Mapped[str] = mapped_column(String(128), default="")
    ci_workflow: Mapped[str] = mapped_column(String(255), default="")
    ci_job: Mapped[str] = mapped_column(String(255), default="")
    ci_url: Mapped[str] = mapped_column(String(512), default="")
    ci_excerpt: Mapped[str] = mapped_column(Text, default="")
    # CI source context: which revision/branch/PR the failure came from, so a
    # fix PR targets the right base and never silently lands against `main`
    # for a feature-branch failure. NULL/"" = legacy rows (default-branch
    # behavior). ci_is_fork marks forked-PR failures (never pushed to the fork).
    ci_head_branch: Mapped[str] = mapped_column(String(255), default="")
    ci_base_branch: Mapped[str] = mapped_column(String(255), default="")
    ci_pr_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ci_is_fork: Mapped[int] = mapped_column(Integer, default=0)
    # Bounded patience for a published commit whose check conclusion stays
    # unknown (permissions/outage): FAILED(ci_unobservable) instead of forever.
    ci_unobservable_ticks: Mapped[int] = mapped_column(Integer, default=0)
    # Phase 6: one task per external event. CI uses `ci:<owner/repo>:<sha>`;
    # issue tasks stay NULL (deduped by the active-task check instead). The
    # unique index is the arbiter against concurrent webhook deliveries.
    dedupe_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # Issue dedupe: `issue:<owner/repo>:<number>` while the task is active;
    # cleared on every terminal transition so a reopened/re-triggered issue can
    # create a new task. The unique index serializes concurrent deliveries.
    active_issue_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # Phase 4: QUEUED birth + atomic worker claim (QUEUED -> RUNNING).
    # Lifecycle: QUEUED -> RUNNING -> COMPLETED|FAILED|BLOCKED|NEEDS_REVIEW|CANCELLED|AWAITING_CI;
    # AWAITING_CI -> COMPLETED | RUNNING (repair) | FAILED.
    status: Mapped[str] = mapped_column(String(16), default="QUEUED", index=True)
    workspace: Mapped[str] = mapped_column(String(512), default="")
    branch: Mapped[str] = mapped_column(String(255), default="")
    commit_sha: Mapped[str] = mapped_column(String(128), default="")
    pr_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pr_url: Mapped[str] = mapped_column(String(512), default="")
    error: Mapped[str] = mapped_column(Text, default="")
    # CI repair lifecycle (req 12): attempts so far, latest failure tail,
    # user cancellation flag polled by the agent loop.
    ci_attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    last_ci_failure: Mapped[str] = mapped_column(Text, default="")
    cancel_requested: Mapped[int] = mapped_column(Integer, default=0)
    # Phase 2: owning FixHub user (set at creation from trusted server context).
    owner_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id"), nullable=True, index=True
    )
    # Task 1.8: persisted execution provenance — never inferred from title,
    # branch, or request payload.
    #   automation = created/triggered only by signature-validated GitHub
    #                webhooks, their CI/issue processing, and CI repair
    #                scheduling (App installation identity, no user token).
    #   user       = a browser initiated the current run/approval; the worker
    #                MUST revalidate run_actor_id's CURRENT GitHub grants
    #                before minting an installation token or publishing.
    run_origin: Mapped[str] = mapped_column(
        String(16), default="automation", server_default="automation"
    )
    run_actor_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id"), nullable=True
    )
    # Multi-agent: chosen once (at creation/claim) and never switched mid-run,
    # so a rollback of EXECUTION_MODE cannot move a running task between
    # architectures. Legacy rows default to the single-agent path.
    # "" = not decided yet: the mode is chosen once, at first claim, from
    # EXECUTION_MODE and then persisted so it can never switch mid-run.
    execution_mode: Mapped[str] = mapped_column(
        String(16), default="", server_default="single"
    )
    # Phase 4: worker claim/lease. claimed_by identifies the worker (or "sync");
    # lease_expires_at bounds crash recovery; queue_job_id tracks the RQ job.
    claimed_by: Mapped[str] = mapped_column(String(64), default="")
    claimed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    queue_job_id: Mapped[str] = mapped_column(String(128), default="")
    # Worker-crash recovery fence (0017): a random token written at every
    # claim and checked by every lease guard. A worker that lost its lease
    # keeps an old token, so the new owner's claim fences it even though the
    # row is RUNNING again and the old expiry is in the future. Empty = legacy
    # row claimed before 0017 (lease checks fall back to expiry only).
    claim_token: Mapped[str] = mapped_column(
        String(64), default="", server_default=""
    )
    # Queue lifecycle: when the row entered QUEUED (reset on every re-queue),
    # the last enqueue attempt, failed attempts since the last accepted
    # enqueue, and when automatic recovery last reported no progress.
    queued_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    queue_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    queue_attempts: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0"
    )
    queue_stuck_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )

    __table_args__ = (
        Index("ix_tasks_status_updated", "status", "updated_at"),
        Index("ix_tasks_owner_status", "owner_id", "status"),
        Index("ix_tasks_repo_status", "repository", "status"),
        Index("ix_tasks_dedupe_key", "dedupe_key", unique=True),
        Index("ix_tasks_active_issue_key", "active_issue_key", unique=True),
    )


class DispatchCutoff(Base):
    """Clean-start cutoff: one persisted timestamp (never a code default).

    Tasks created before this value whose queue clock also predates it stay in
    the database and the UI but are never dispatched automatically. The row is
    an audit record: who set it, when, why, and the value it replaced.
    """

    __tablename__ = "dispatch_cutoff"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    cutoff_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    previous_cutoff_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    reason: Mapped[str] = mapped_column(String(255), default="")
    set_by: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


class TaskEvent(Base):
    __tablename__ = "task_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), index=True)
    type: Mapped[str] = mapped_column(String(32), index=True)
    # JSON-encoded metadata (tool name, args summary, result bytes, no chain-of-thought)
    data_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow
    )

    __table_args__ = (Index("ix_task_events_task_poll", "task_id", "id"),)


class PullRequest(Base):
    __tablename__ = "pull_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), index=True)
    pr_number: Mapped[int] = mapped_column(Integer, default=0)
    pr_url: Mapped[str] = mapped_column(String(512), default="")
    branch: Mapped[str] = mapped_column(String(255), default="")
    commit_sha: Mapped[str] = mapped_column(String(128), default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow
    )


class WebhookDelivery(Base):
    """Durable webhook inbox: a delivery is ack'd only after this row commits.

    `state` moves received -> processed|rejected. A row stuck in `received`
    (process crash between commit and effects) is re-processed by the
    recovery sweep; task creation is idempotent (dedupe keys + CAS), so
    replay never duplicates work. Existing rows default to `processed`.
    """

    __tablename__ = "webhook_deliveries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    delivery_id: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    state: Mapped[str] = mapped_column(String(16), default="processed", index=True)
    event_type: Mapped[str] = mapped_column(String(64), default="")
    payload: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str] = mapped_column(Text, default="")
    # Per-delivery diagnostics (0013). They answer "what happened to this
    # delivery?" without reading application logs: which GitHub object it was
    # about, what the pipeline decided, and whether the task reached the queue.
    event_action: Mapped[str] = mapped_column(String(64), default="")
    repository: Mapped[str] = mapped_column(String(255), default="")
    run_id: Mapped[str] = mapped_column(String(128), default="")
    commit_sha: Mapped[str] = mapped_column(String(128), default="")
    branch: Mapped[str] = mapped_column(String(255), default="")
    conclusion: Mapped[str] = mapped_column(String(64), default="")
    # task_created | duplicate_task | duplicate_delivery | ignored | rejected
    # | enqueue_failed | failed
    outcome: Mapped[str] = mapped_column(String(32), default="")
    reason: Mapped[str] = mapped_column(String(255), default="")
    task_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    deduplicated: Mapped[int] = mapped_column(Integer, default=0)
    enqueued: Mapped[int] = mapped_column(Integer, default=0)
    queue_error: Mapped[str] = mapped_column(String(512), default="")
    received_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    processed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow
    )


class User(Base):
    """Phase 2: FixHub local user (email/password auth; no GitHub OAuth).

    Never selected into API responses wholesale — auth endpoints project only
    safe fields (id/email/display_name/avatar_url).
    """

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255), default="")
    display_name: Mapped[str] = mapped_column(String(128), default="")
    avatar_url: Mapped[str] = mapped_column(String(512), default="")
    is_active: Mapped[int] = mapped_column(Integer, default=1)
    # Phase 4.5: minimal admin flag (USER/ADMIN only, no RBAC framework).
    is_admin: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


class UserSession(Base):
    """Phase 2: opaque browser session. Only the SHA-256 hash is stored; the
    raw token travels solely as an HttpOnly cookie value."""

    __tablename__ = "user_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow
    )


class LoginAttempt(Base):
    """Phase 4.5: durable login rate-limit buckets (per-account + per-IP).

    Privacy-conscious: IPs are stored as truncated SHA-256 hashes only, and
    rows are pruned to the active window (no indefinite retention).
    """

    __tablename__ = "login_attempts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # Exactly one of these is set per row ("email:<addr>" or "ip:<hash>").
    bucket: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    first_seen: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow
    )
    last_seen: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow
    )
    locked_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )




class AuthIdentity(Base):
    """Social login identity linking provider accounts to FixHub users."""

    __tablename__ = "auth_identities"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    provider_subject: Mapped[str] = mapped_column(String(255), nullable=False)
    provider_email: Mapped[str] = mapped_column(String(255), default="")
    provider_display_name: Mapped[str] = mapped_column(String(128), default="")
    provider_avatar_url: Mapped[str] = mapped_column(String(512), default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )

    __table_args__ = (
        UniqueConstraint("provider", "provider_subject", name="uq_auth_identity_provider_subject"),
    )

class GitHubConnection(Base):
    """Phase 2: mapping of FixHub user -> GitHub App installation.

    Minimum metadata to associate user/install/repositories. Raw user access
    tokens live ONLY in github_authorizations (Fernet-encrypted at rest);
    installation tokens stay in-memory only.

    Install-ownership fix: rows here are created/verified ONLY through the
    GitHub App user authorization flow (github_authorizations). A row whose
    github_user_id is NULL is unverfied legacy data: user-facing endpoints
    refuse it (no silent assignment), webhook resolution keeps working.
    """

    __tablename__ = "github_connections"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    installation_id: Mapped[str] = mapped_column(String(64), index=True)
    github_account: Mapped[str] = mapped_column(String(255), default="")
    github_account_type: Mapped[str] = mapped_column(String(32), default="")
    # The verified GitHub account this connection was confirmed for. NULL on
    # legacy rows (pre-ownership-fix) = treated as unverified for user APIs.
    github_user_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow
    )

    __table_args__ = (
        UniqueConstraint(
            "user_id", "installation_id", name="uq_gh_connection_user_install"
        ),
    )


class GitHubAuthorization(Base):
    """Install-ownership fix: a FixHub user's VERIFIED GitHub identity.

    Created exclusively by the GitHub App user authorization (web application
    flow) after verifying GET /user + GET /user/installations with the
    exchanged user access token. One row per FixHub user (github_user_id is
    the immutable numeric GitHub ID; logins change).

    The user access token (+ refresh token when the app issues expiring
    tokens) is stored Fernet-encrypted at rest, same master key as BYOK
    credentials, and is used ONLY to re-verify this user's own installations
    — never to enumerate the App-wide installation list.
    """

    __tablename__ = "github_authorizations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    github_user_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    github_login: Mapped[str] = mapped_column(String(255), default="")
    encrypted_user_token: Mapped[str] = mapped_column(Text, default="")
    encrypted_refresh_token: Mapped[str] = mapped_column(Text, default="")
    token_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    refresh_token_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )

    __table_args__ = (
        UniqueConstraint("user_id", name="uq_github_authorization_user"),
    )


class LLMCredential(Base):
    """Phase 3 BYOK: one encrypted LLM credential per user + provider.

    The raw API key is NEVER stored: only the Fernet-encrypted blob plus a
    display-only key_hint (last 4 chars). Decryption happens exclusively in
    the key-management service for runtime use; deleting the row removes all
    secret-derived material for that credential.
    """

    __tablename__ = "llm_credentials"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    provider: Mapped[str] = mapped_column(String(32), default="")
    base_url: Mapped[str] = mapped_column(
        String(512), default=""
    )  # custom endpoints only
    encrypted_secret: Mapped[str] = mapped_column(Text, default="")
    key_hint: Mapped[str] = mapped_column(String(16), default="")
    model: Mapped[str] = mapped_column(String(128), default="")
    status: Mapped[str] = mapped_column(String(16), default="configured")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )
    last_tested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    __table_args__ = (
        UniqueConstraint("user_id", "provider", name="uq_llm_credential_user_provider"),
    )


class LLMUsage(Base):
    """Phase 3: safe per-run LLM usage metadata. Token counts are nullable
    (providers may not report them). Never stores prompts or API keys."""

    __tablename__ = "llm_usage"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id"), nullable=True, index=True
    )
    task_id: Mapped[int | None] = mapped_column(
        ForeignKey("tasks.id"), nullable=True, index=True
    )
    provider: Mapped[str] = mapped_column(String(32), default="")
    model: Mapped[str] = mapped_column(String(128), default="")
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    request_count: Mapped[int] = mapped_column(Integer, default=0)
    tool_calls: Mapped[int] = mapped_column(Integer, default=0)
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    success: Mapped[int] = mapped_column(Integer, default=0)
    error_category: Mapped[str] = mapped_column(String(64), default="")


# --- Multi-agent execution ---------------------------------------------------
# These tables are additive. Nothing in the single-agent path reads them; a
# task created with execution_mode="single" never grows a row here.


class OrchestrationRun(Base):
    """One orchestrated execution of a task (inner state machine).

    `status` uses the orchestration vocabulary (orchestration/state_machine.py)
    while `Task.status` stays the outer, user-visible machine, so the existing
    frontend, CI watcher and approval flow keep working unchanged.
    """

    __tablename__ = "orchestration_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = mapped_column(
        ForeignKey("tasks.id"), unique=True, index=True
    )
    mode: Mapped[str] = mapped_column(String(16), default="multi")
    status: Mapped[str] = mapped_column(String(24), default="RECEIVED", index=True)
    plan_version: Mapped[int] = mapped_column(Integer, default=0)
    revision_rounds: Mapped[int] = mapped_column(Integer, default=0)
    repair_rounds: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str] = mapped_column(Text, default="")
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


class ExecutionPlan(Base):
    """Immutable, versioned plan for a task. Re-planning writes version+1."""

    __tablename__ = "execution_plans"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), index=True)
    orchestration_id: Mapped[int | None] = mapped_column(
        ForeignKey("orchestration_runs.id"), nullable=True, index=True
    )
    version: Mapped[int] = mapped_column(Integer, default=1)
    plan_json: Mapped[str] = mapped_column(Text, default="{}")
    status: Mapped[str] = mapped_column(String(16), default="ACTIVE")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow
    )

    __table_args__ = (
        UniqueConstraint("task_id", "version", name="uq_execution_plan_task_version"),
    )


class AgentAssignment(Base):
    """A bounded, structured unit of work given to one specialist.

    `dedupe_key` is unique: a replayed webhook, a retried queue job or a twin
    scheduler tick collapses to the assignment that already exists instead of
    creating duplicate work.
    """

    __tablename__ = "agent_assignments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), index=True)
    orchestration_id: Mapped[int | None] = mapped_column(
        ForeignKey("orchestration_runs.id"), nullable=True, index=True
    )
    # Plain integer, no FK: agent_runs.assignment_id already points here, and a
    # second constraint would create a table-level cycle that SQLite cannot
    # order for DDL. The value is still set and indexed by query.
    parent_run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    agent_type: Mapped[str] = mapped_column(String(32), index=True)
    objective: Mapped[str] = mapped_column(Text, default="")
    scope_json: Mapped[str] = mapped_column(Text, default="{}")
    acceptance_json: Mapped[str] = mapped_column(Text, default="[]")
    dependencies_json: Mapped[str] = mapped_column(Text, default="[]")
    budget_json: Mapped[str] = mapped_column(Text, default="{}")
    status: Mapped[str] = mapped_column(String(16), default="PENDING", index=True)
    revision: Mapped[int] = mapped_column(Integer, default=0)
    base_commit: Mapped[str] = mapped_column(String(64), default="")
    dedupe_key: Mapped[str | None] = mapped_column(String(256), nullable=True)
    deadline_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )

    __table_args__ = (
        Index("ix_agent_assignments_dedupe_key", "dedupe_key", unique=True),
        Index("ix_agent_assignments_task_status", "task_id", "status"),
    )


class AgentRun(Base):
    """One execution of one agent (including review runs).

    Token fields are nullable on purpose: a provider that omits usage is
    recorded as unknown, never fabricated as zero.
    """

    __tablename__ = "agent_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), index=True)
    orchestration_id: Mapped[int | None] = mapped_column(
        ForeignKey("orchestration_runs.id"), nullable=True, index=True
    )
    assignment_id: Mapped[int | None] = mapped_column(
        ForeignKey("agent_assignments.id"), nullable=True, index=True
    )
    parent_run_id: Mapped[int | None] = mapped_column(
        ForeignKey("agent_runs.id"), nullable=True
    )
    agent_type: Mapped[str] = mapped_column(String(32), index=True)
    role: Mapped[str] = mapped_column(String(64), default="")
    status: Mapped[str] = mapped_column(String(16), default="QUEUED", index=True)
    provider: Mapped[str] = mapped_column(String(32), default="")
    model: Mapped[str] = mapped_column(String(128), default="")
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    model_calls: Mapped[int] = mapped_column(Integer, default=0)
    tool_calls: Mapped[int] = mapped_column(Integer, default=0)
    commands_run: Mapped[int] = mapped_column(Integer, default=0)
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    stop_reason: Mapped[str] = mapped_column(String(64), default="")
    error: Mapped[str] = mapped_column(Text, default="")
    summary: Mapped[str] = mapped_column(Text, default="")
    workspace: Mapped[str] = mapped_column(String(512), default="")
    patch_sha256: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow
    )

    __table_args__ = (Index("ix_agent_runs_task_id_id", "task_id", "id"),)


class AgentArtifact(Base):
    """A produced artifact (patch, verification report) stored on disk.

    Only a relative reference, checksum and size live in the database; content
    stays under ARTIFACT_ROOT so a large log never inflates a row.
    """

    __tablename__ = "agent_artifacts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), index=True)
    agent_run_id: Mapped[int | None] = mapped_column(
        ForeignKey("agent_runs.id"), nullable=True, index=True
    )
    artifact_type: Mapped[str] = mapped_column(String(32), default="patch")
    storage_ref: Mapped[str] = mapped_column(String(512), default="")
    checksum: Mapped[str] = mapped_column(String(64), default="")
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    metadata_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow
    )


class AgentReview(Base):
    """A review decision over a specialist run (independent reviewer run)."""

    __tablename__ = "agent_reviews"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), index=True)
    agent_run_id: Mapped[int | None] = mapped_column(
        ForeignKey("agent_runs.id"), nullable=True, index=True
    )
    reviewer_run_id: Mapped[int | None] = mapped_column(
        ForeignKey("agent_runs.id"), nullable=True
    )
    assignment_id: Mapped[int | None] = mapped_column(
        ForeignKey("agent_assignments.id"), nullable=True
    )
    round: Mapped[int] = mapped_column(Integer, default=1)
    decision: Mapped[str] = mapped_column(String(24), default="")
    findings_json: Mapped[str] = mapped_column(Text, default="[]")
    notes: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow
    )


class VerificationRun(Base):
    """One deterministic verification attempt over the integrated workspace."""

    __tablename__ = "verification_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), index=True)
    orchestration_id: Mapped[int | None] = mapped_column(
        ForeignKey("orchestration_runs.id"), nullable=True
    )
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(16), default="RUNNING", index=True)
    summary_json: Mapped[str] = mapped_column(Text, default="{}")
    report_ref: Mapped[str] = mapped_column(String(512), default="")
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow
    )


class AgentEvent(Base):
    """Agent-scoped audit trail (tool calls, decisions, budget stops).

    Important transitions are also mirrored into `task_events` so the existing
    activity feed and SSE stream keep showing progress without a second model.
    """

    __tablename__ = "agent_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), index=True)
    agent_run_id: Mapped[int | None] = mapped_column(
        ForeignKey("agent_runs.id"), nullable=True, index=True
    )
    assignment_id: Mapped[int | None] = mapped_column(
        ForeignKey("agent_assignments.id"), nullable=True
    )
    type: Mapped[str] = mapped_column(String(48), index=True)
    data_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow
    )

    __table_args__ = (Index("ix_agent_events_task_poll", "task_id", "id"),)
