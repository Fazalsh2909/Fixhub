"""FixHub FastAPI entrypoint. Routers are mounted here; heavy logic lives in subpackages."""

from __future__ import annotations

from fastapi import Depends, FastAPI, Query, Request
from sqlalchemy.orm import Session

from app.api.agents import router as agents_router
from app.api.auth import router as auth_router
from app.api.auth_social import router as auth_social_router
from app.api.deps import (
    get_current_user,
    require_admin,
    require_csrf,
    require_owned_repository_by_name,
    require_owned_task,
)
from app.api.ide import router as ide_router
from app.api.llm_keys import router as llm_keys_router
from app.config import settings
from app.db.database import Base, engine
from app.db.models import GitHubAuthorization, GitHubConnection, Repository, Task, User  # noqa: F401  (register tables)
from app.github.install import router as github_install_router
from app.github.webhook import router as github_router

app = FastAPI(title=settings.APP_NAME)
app.include_router(auth_router)
app.include_router(auth_social_router)
app.include_router(llm_keys_router)
app.include_router(github_router)
app.include_router(github_install_router)
app.include_router(ide_router)
app.include_router(agents_router)


@app.on_event("startup")
def _validate_agent_config() -> None:
    """Fail fast on an unusable multi-agent configuration.

    A typo in EXECUTION_MODE must stop startup instead of silently running the
    single-agent path when an operator believes orchestration is enabled.
    """
    from app.config import validate_execution_mode

    validate_execution_mode()


_VALID_ENVS = {"dev", "staging", "prod"}


def _env_name() -> str:
    """Validated environment name. A typo must never silently disable guards.

    Before this check `ENV=production` (or any unrecognized value) skipped
    every production guard because each one compared against the literal
    "prod". Unknown values now refuse startup instead of running unprotected.
    """
    env = (settings.ENV or "").strip().lower()
    if env not in _VALID_ENVS:
        raise RuntimeError(
            f"refusing startup: unknown ENV={settings.ENV!r} "
            "(expected dev|staging|prod)"
        )
    return env


@app.on_event("startup")
def _create_tables() -> None:
    from app.db import migrate as _migrate
    from app.db.database import ensure_columns

    # Phase 4.5: production/staging fail-fast. Never silently run a deployed
    # environment on SQLite, insecure cookies, or without credential encryption.
    _enforce_production_guards()
    # Final hardening: timeout/usage coherence validated on every boot.
    _validate_startup_timeouts()
    from app.config import validate_usage_limits as _validate_usage

    try:
        _validate_usage(settings)
    except ValueError as exc:
        # Both deployed environments and dev refuse an incoherent usage config;
        # the message differs only in whether guards are environment-scoped.
        raise RuntimeError(f"refusing startup: {exc}") from exc
    # Gate 0: Alembic is the schema authority. In production/staging a failed
    # migration stops startup (MigrationFailed propagates — NO create_all
    # fallback, NO partial schema). Dev/test keep create_all bootstrapping
    # (explicit local convenience only, loudly).
    _migrate.upgrade_head()
    if _env_name() == "dev":
        Base.metadata.create_all(bind=engine)
        ensure_columns()
    # Production incident fix (#70/#71): a deployed boot whose workspace
    # root this process identity cannot use MUST fail here — the failure
    # mode if allowed to proceed is a publish-time `git add` Permission
    # denied half-way through staging a task's fix. Dev logs a warning.
    try:
        from app.repo import workspace_preflight as _preflight

        _ws_failures = _preflight.preflight_workspace_root()
    except Exception as exc:  # preflight must never crash the boot itself
        _ws_failures = [f"<preflight-error: {str(exc)[:120]}>"]
    if _ws_failures:
        if _env_name() in {"staging", "prod"}:
            raise RuntimeError(
                "refusing startup: workspace root unusable: "
                + "; ".join(_ws_failures[:3])
            )
        logging.getLogger("fixhub.workspace").warning(
            "workspace root unusable in dev: %s", "; ".join(_ws_failures[:3])
        )
    _promote_admins()
    _sweep_stale_running_tasks()
    _start_ci_watcher()
    _start_recovery_sweep()
    _start_queued_reconciler()


def _enforce_production_guards() -> None:
    """Phase 4.5 + final hardening: refuse to boot a deployed env unsafe.

    Applies to `staging` as well as `prod`: staging holds real repositories,
    real user rows, and (often) real credentials, so the same data/secret/
    sandbox invariants must hold. Dev stays permissive. ENV is validated
    first so a typo cannot bypass every guard.
    """
    from app.config import validate_timeout_ladder, validate_usage_limits

    env = _env_name()
    if env not in {"staging", "prod"}:
        return
    # Keep the historical "production startup" wording (existing runbooks and
    # tests match it); staging gets its own explicit label.
    label = "production" if env == "prod" else env
    url = (settings.DATABASE_URL or "").strip().lower()
    if url.startswith("sqlite"):
        raise RuntimeError(
            f"refusing {label} startup on SQLite (set a postgresql DATABASE_URL)"
        )
    if not url.startswith("postgres"):
        raise RuntimeError(
            f"refusing {label} startup on unsupported database: {url[:32]}"
        )
    if not bool(settings.AUTH_COOKIE_SECURE):
        raise RuntimeError(
            f"refusing {label} startup with insecure auth cookie "
            "(set AUTH_COOKIE_SECURE=1)"
        )
    if not (settings.FIXHUB_CREDENTIAL_ENCRYPTION_KEY or "").strip():
        raise RuntimeError(
            f"refusing {label} startup without FIXHUB_CREDENTIAL_ENCRYPTION_KEY"
        )
    # Final hardening: unbounded workers and incoherent ladders fail closed.
    try:
        validate_usage_limits(settings)
    except ValueError as exc:
        raise RuntimeError(f"refusing {label} startup: {exc}") from exc
    try:
        validate_timeout_ladder(settings)
    except ValueError as exc:
        raise RuntimeError(f"refusing {label} startup: {exc}") from exc
    # Phase 5: deployed environments require the real microVM backend. The
    # legacy host subprocess sandbox must never serve untrusted code.
    # Checked last so each earlier guard keeps its own error (and its tests).
    backend = str(getattr(settings, "SANDBOX_BACKEND", "host") or "host").strip().lower()
    if backend != "firecracker":
        raise RuntimeError(
            f"refusing {label} startup on SANDBOX_BACKEND={backend!r} "
            "(deployed environments require SANDBOX_BACKEND=firecracker)"
        )
    try:
        from app.sandbox import images as _images

        prereq = _images.verify_artifacts()
        if not prereq["ok"]:
            raise RuntimeError(
                f"refusing {label} startup: firecracker prerequisites missing: "
                + "; ".join(prereq["missing"])
            )
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(f"refusing {label} startup: sandbox check failed: {exc}")


def _validate_startup_timeouts() -> None:
    """Final hardening: dev validates too; slow-model dev needs explicit flag.

    Production always enforces the strict ladder. Non-prod with coherent
    defaults passes silently. Non-prod with an incoherent ladder (e.g. legacy
    1500/1800 overrides) raises unless DEV_SLOW_MODEL=1, which documents the
    relaxation as intentional instead of silently accepting it.
    """
    from app.config import validate_timeout_ladder

    try:
        validate_timeout_ladder(settings)
        return
    except ValueError as exc:
        is_deployed = _env_name() in {"staging", "prod"}
        if is_deployed:
            raise RuntimeError(f"refusing startup: {exc}") from exc
        if int(getattr(settings, "DEV_SLOW_MODEL", 0) or 0) == 1:
            return
        raise RuntimeError(
            f"incoherent timeout/lease configuration (set DEV_SLOW_MODEL=1 to "
            f"explicitly allow slow-model dev values): {exc}"
        ) from exc


def _promote_admins() -> None:
    """Phase 4.5: idempotent ADMIN_EMAILS promotion (never demotes)."""
    try:
        from app.db.database import SessionLocal
        from app.db.models import User

        emails = {
            e.strip().lower()
            for e in (settings.ADMIN_EMAILS or "").split(",")
            if e.strip()
        }
        if not emails:
            return
        db = SessionLocal()
        try:
            for user in db.query(User).filter(User.email.in_(sorted(emails))).all():
                if not user.is_admin:
                    user.is_admin = 1
            db.commit()
        finally:
            db.close()
    except Exception:
        pass


_recovery_started = False


_watcher_started = False

# Phase 6: retries orphaned QUEUED tasks (Redis restart, crash, webhook timeout).
_queued_reconciler_started = False


# Phase 4: set on shutdown so daemon ticks stop scheduling new passes.
_shutdown = None


@app.on_event("shutdown")
def _on_shutdown() -> None:
    global _shutdown
    try:
        import threading as _threading

        if _shutdown is None:
            _shutdown = _threading.Event()
        _shutdown.set()
    except Exception:
        pass


def _start_ci_watcher() -> None:
    """In-process CI watcher tick (single backend instance).

    Every 60s it checks AWAITING_CI tasks and enqueues repair jobs for fresh
    failures. Daemon thread; never raises; safe to call twice.
    """
    global _watcher_started
    if _watcher_started:
        return
    _watcher_started = True

    import threading
    import time as _time

    def _tick() -> None:
        while True:
            _time.sleep(60)
            if _shutdown is not None and _shutdown.is_set():
                return
            try:
                from app.tasks import ciwatch as _ciwatch

                _ciwatch.check_awaiting_ci()
            except Exception:
                pass

    threading.Thread(target=_tick, daemon=True, name="ci-watcher").start()


def _sweep_stale_running_tasks() -> None:
    """Phase 4 crash recovery (periodic, lease-based).

    - RUNNING with an expired lease -> QUEUED for safe re-claim (same branch
      reused by the next worker; never a second branch).
    - RUNNING with no lease older than JOB_TIMEOUT_S+600 (pre-Phase-4 rows) ->
      FAILED as before.
    Never raises. Safe to run from multiple API replicas (lease expiry is the
    single arbiter; re-queue is idempotent by status).
    """
    try:
        from datetime import timedelta

        from app.db.database import SessionLocal, utcnow
        from app.db.models import TaskEvent

        db = SessionLocal()
        try:
            now = utcnow()
            expired = (
                db.query(Task)
                .filter(
                    Task.status == "RUNNING",
                    Task.lease_expires_at.isnot(None),
                    Task.lease_expires_at < now,
                )
                .all()
            )
            rescued: list[int] = []
            from app.tasks import lifecycle as _lifecycle

            for t in expired:
                t.status = "QUEUED"
                t.claimed_by = ""
                t.claimed_at = None
                t.lease_expires_at = None
                t.error = "lease expired (worker lost); re-queued for reclaim"[:1000]
                # A crash must not inherit the old backoff: the queue clock and
                # the attempt budget restart with this re-queue.
                _lifecycle.mark_entered_queue(t, at=now)
                t.queue_attempts = 0
                db.add(
                    TaskEvent(
                        task_id=t.id,
                        type="QUEUED",
                        data_json='{"reason": "lease_expired"}',
                    )
                )
                rescued.append(t.id)
            cutoff = now - timedelta(seconds=settings.JOB_TIMEOUT_S + 600)
            legacy = (
                db.query(Task)
                .filter(
                    Task.status == "RUNNING",
                    Task.lease_expires_at.is_(None),
                    Task.updated_at < cutoff,
                )
                .all()
            )
            for t in legacy:
                t.status = "FAILED"
                t.error = (
                    "stale: worker never finished (restart/crash); re-run to retry"[
                        :1000
                    ]
                )
                # Terminal transition frees the active dedupe identity.
                t.dedupe_key = None
                t.active_issue_key = None
                db.add(
                    TaskEvent(
                        task_id=t.id,
                        type="FAILED",
                        data_json='{"reason": "stale_sweep"}',
                    )
                )
            db.commit()
        finally:
            db.close()
        # Autonomy: put reclaimed rows back on the queue immediately. The
        # reconciler would do it on its next tick, but a crash recovery that
        # waits minutes is the difference between "automatic" and "eventually".
        if rescued:
            from app.tasks import queue as _queue

            for _task_id in rescued:
                try:
                    _queue.enqueue_for_task(_task_id)
                except Exception:
                    pass
    except Exception:
        pass
    # Durable webhook inbox: re-apply deliveries stuck in `received` (a crash
    # between the durable commit and its effects). Handlers are idempotent, so
    # replay can never duplicate a task.
    try:
        import logging as _logging

        from app.github.webhook import reprocess_pending_deliveries

        out = reprocess_pending_deliveries()
        if out.get("failed"):
            _logging.getLogger("fixhub.webhook").warning(
                "pending webhook replay: checked=%s failed=%s",
                out.get("checked"),
                out.get("failed"),
            )
    except Exception:
        pass
    # Gate 0 (P0-2): the API tier MUST NOT reap microVMs. destroy_orphans()
    # used to run here, but this process cannot see worker-owned registry
    # entries, so a live VM looked orphaned. Reaping runs only in the
    # sandbox host's worker/manager process (see tasks/worker.py), keyed
    # on durable owner records + DB leases. The DB lease sweep above stays
    # the source of truth for task state.


def _start_recovery_sweep() -> None:
    """Run the lease sweep every 5 minutes (not only at startup)."""
    global _recovery_started
    if _recovery_started:
        return
    _recovery_started = True

    import threading
    import time as _time

    def _tick() -> None:
        while True:
            _time.sleep(300)
            if _shutdown is not None and _shutdown.is_set():
                return
            try:
                _sweep_stale_running_tasks()
            except Exception:
                pass

    threading.Thread(target=_tick, daemon=True, name="recovery-sweep").start()


def _reconcile_queued_tasks() -> None:
    """One reconciler tick. Never raises."""
    try:
        import logging

        from app.tasks import reconciler as _reconciler

        out = _reconciler.requeue_orphaned()
        if not out.get("ok", True):
            logging.getLogger("fixhub.reconciler").warning(
                "queued reconciler unavailable: %s", out.get("error", "unknown")
            )
        elif out.get("requeued") or out.get("failed"):
            logging.getLogger("fixhub.reconciler").info(
                "queued reconciler requeued=%s skipped=%s failed=%s",
                out.get("requeued"),
                out.get("skipped"),
                out.get("failed"),
            )
    except Exception:
        pass


def _start_queued_reconciler() -> None:
    """Re-enqueue orphaned QUEUED tasks every 60s (startup tick included)."""
    global _queued_reconciler_started
    if _queued_reconciler_started:
        return
    _queued_reconciler_started = True

    import threading
    import time as _time

    _reconcile_queued_tasks()

    def _tick() -> None:
        while True:
            _time.sleep(60)
            if _shutdown is not None and _shutdown.is_set():
                return
            _reconcile_queued_tasks()

    threading.Thread(target=_tick, daemon=True, name="queued-reconciler").start()


@app.get("/health")
def health() -> dict:
    """Process aliveness only (no dependency checks)."""
    return {"status": "ok", "env": settings.ENV}


@app.get("/readiness")
def readiness() -> dict:
    """Phase 4: dependency readiness for orchestrators.

    Open (probes cannot authenticate) but leak-free: booleans only, no URLs,
    counts, or secrets. /health stays pure aliveness.
    """
    from fastapi.responses import JSONResponse

    pg_ok, redis_ok = False, False
    try:
        from sqlalchemy import text as _text

        from app.db.database import engine

        with engine.connect() as conn:
            conn.execute(_text("SELECT 1"))
        pg_ok = True
    except Exception:
        pg_ok = False
    try:
        import redis as _redis

        r = _redis.Redis.from_url(settings.REDIS_URL, socket_timeout=3)
        r.ping()
        redis_ok = True
    except Exception:
        redis_ok = False
    # Phase 5: sandbox readiness (booleans only — no paths, versions, or secrets).
    try:
        from app.sandbox import images as _images

        prereq = _images.verify_artifacts()
        sandbox_ok = bool(prereq["ok"])
    except Exception:
        sandbox_ok = False
    try:
        from app.sandbox.backend import active_backend_name as _active_backend

        sandbox_backend = _active_backend()
    except Exception:
        sandbox_backend = "unknown"
    ready = pg_ok and redis_ok
    body = {
        "ready": ready,
        "postgres": pg_ok,
        "redis": redis_ok,
        "sandbox_backend": sandbox_backend,
        "sandbox_ready": sandbox_ok,
    }
    if ready:
        return body
    return JSONResponse(status_code=503, content=body)


def _db():
    from app.db.database import SessionLocal

    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _repo_verification_guard(row: Repository, repo: str, user: User, db: Session):
    """400 when a row's installation is NOT verified for the CURRENT user.

    Install-ownership fix: installation tokens are minted only when
    app/github/install.py's gate confirms GitHub STILL lists this user's
    installation and the exact repository (live revalidation, fail-closed)
    in addition to the persisted binding. Legacy rows (github_user_id NULL
    — set before the fix) and rows poisoned by the pre-fix first-claim
    connect bug are refused here; the response tells the owner to complete
    the OAuth flow once, which re-verifies GitHub-confirmed rows
    server-side. Returns None when all checks pass.
    """
    from fastapi.responses import JSONResponse

    from app.github import install as _install

    if not row.installation_id:
        return JSONResponse(
            status_code=400,
            content={
                "error": f"{repo} is not connected (set installation_id via POST /api/repositories/connect)"
            },
        )
    if not _install.installation_verified_for_user(row, db, user):
        return JSONResponse(
            status_code=400,
            content={
                "error": (
                    f"{repo} needs GitHub re-verification: connect your FixHub "
                    f"account via {_install.INSTALL_START_URL} (or reconnect the repository)"
                ),
                **_install.oauth_required_payload(),
            },
        )
    return None


@app.get("/api/repositories")
def list_repositories(
    user: User = Depends(get_current_user), db: Session = Depends(_db)
) -> list[dict]:
    auth = (
        db.query(GitHubAuthorization)
        .filter(
            GitHubAuthorization.user_id == user.id,
            GitHubAuthorization.github_user_id.isnot(None),
        )
        .first()
    )
    query = db.query(Repository)
    if auth is not None:
        query = query.filter(
            (Repository.owner_id == user.id)
            | (Repository.github_user_id == auth.github_user_id)
        )
    else:
        query = query.filter(Repository.owner_id == user.id)
    rows = query.order_by(Repository.id.desc()).limit(200).all()
    return [
        {
            "id": r.id,
            "github_full_name": r.github_full_name,
            "default_branch": r.default_branch,
            "connected": bool(r.installation_id),
        }
        for r in rows
    ]


@app.post("/api/repositories/connect")
def connect_repository(
    payload: dict,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(_db),
) -> dict:
    """Connect a repository under an installation GitHub VERIFIED for the user.

    Install-ownership fix: the client-supplied installation_id is untrusted
    input (GitHub documents setup-URL installation_id as spoofable). It is
    accepted only when all three hold, verified server-side:
      1. the FixHub user completed the GitHub App user authorization flow,
      2. GitHub GET /user/installations (with THAT user's encrypted token)
         includes the installation,
      3. GitHub GET /user/installations/{id}/repositories includes the repo.
    A spoofed/foreign installation returns 404 with no rows created.
    """
    from datetime import datetime, timezone

    from fastapi import HTTPException
    from fastapi.responses import JSONResponse

    from app.github import client as _gh
    from app.github import install as _install

    require_csrf(request)
    full_name = str(payload.get("github_full_name", "")).strip()
    installation_id = str(payload.get("installation_id", "")).strip()
    if not full_name or "/" not in full_name:
        raise HTTPException(
            status_code=400, detail="github_full_name must be owner/repo"
        )
    if not installation_id:
        raise HTTPException(status_code=400, detail="installation_id is required")
    # Step 1: verified GitHub identity for THIS FixHub user, or an explicit
    # 400 pointing at the OAuth start URL (no silent identity assignment).
    ident = _install.get_user_token(db, user)
    if ident is None:
        return JSONResponse(
            status_code=400,
            content={
                "error": (
                    "connect your GitHub account first "
                    "(GitHub App user authorization required)"
                ),
                **_install.oauth_required_payload(),
            },
        )
    try:
        installations = _gh.list_user_installations(token=ident["token"])
    except Exception as exc:
        return JSONResponse(
            status_code=502, content={"error": f"github api failed: {exc}"[:300]}
        )
    verified = {str(i.get("id", "")) for i in installations}
    # Step 2: the claimed installation must belong to GitHub's verified set
    # for this user. Reconnaissance or first-claim theft returns 404.
    if installation_id not in verified:
        raise HTTPException(status_code=404, detail="repository not found")
    # Step 3: the repository must actually live in that installation
    # (GitHub's own per-user repository listing — not the browser's name).
    try:
        repos = _gh.list_user_installation_repos(
            token=ident["token"], installation_id=installation_id
        )
    except Exception as exc:
        return JSONResponse(
            status_code=502, content={"error": f"github api failed: {exc}"[:300]}
        )
    if not any(r.get("full_name") == full_name for r in repos):
        raise HTTPException(status_code=404, detail="repository not found")
    inst_meta = next(
        (i for i in installations if str(i.get("id", "")) == installation_id), {}
    )
    # Repo row: Repository rows are globally unique (unique full_name) and
    # another owner's row cannot be stolen — unchanged Phase 2 posture.
    repo = db.query(Repository).filter(Repository.github_full_name == full_name).first()
    if (
        repo
        and repo.owner_id is not None
        and repo.owner_id != user.id
        and (
            repo.github_user_id is None
            or int(repo.github_user_id) != int(ident["github_user_id"])
        )
    ):
        # A repository may be shared across FixHub accounts only when GitHub
        # independently verifies the same immutable user identity for both.
        raise HTTPException(status_code=404, detail="repository not found")
    now = datetime.now(timezone.utc)
    if not repo:
        repo = Repository(github_full_name=full_name, owner_id=user.id)
        db.add(repo)
    if repo.owner_id is None:
        repo.owner_id = user.id
    repo.installation_id = installation_id
    repo.github_user_id = ident["github_user_id"]
    repo.verified_at = now
    conn = (
        db.query(GitHubConnection)
        .filter(
            GitHubConnection.user_id == user.id,
            GitHubConnection.installation_id == installation_id,
        )
        .first()
    )
    if not conn:
        conn = GitHubConnection(user_id=user.id, installation_id=installation_id)
        db.add(conn)
    conn.github_user_id = ident["github_user_id"]
    conn.verified_at = now
    conn.github_account = str(inst_meta.get("account") or ident.get("github_login", ""))[:255]
    conn.github_account_type = str(inst_meta.get("type") or "")[:32]
    db.commit()
    db.refresh(repo)
    return {"id": repo.id, "github_full_name": repo.github_full_name, "connected": True}


@app.get("/api/github/config")
def github_public_config(user: User = Depends(get_current_user)) -> dict:
    """Safe-to-expose GitHub App settings for the connection UI.

    Contains only the public install URL, OAuth availability, and the
    app-relative start URL. Never client secrets, private keys, or tokens.
    """
    from app.github import install as _install

    return _install.public_config()


@app.get("/api/github/installations")
def list_installations(
    user: User = Depends(get_current_user), db: Session = Depends(_db)
) -> list[dict]:
    """Installations VERIFIED for the current FixHub user (id + account).

    Install-ownership fix: the App-wide `/app/installations` JWT listing is
    NEVER served to a browser — it would enumerate every installation of the
    GitHub App across all users. Only connections created or confirmed by
    the GitHub App user authorization flow (GitHub's own GET
    /user/installations for THIS user) are returned.
    """
    rows = (
        db.query(GitHubConnection)
        .filter(
            GitHubConnection.user_id == user.id,
            GitHubConnection.github_user_id.isnot(None),
        )
        .order_by(GitHubConnection.id.asc())
        .all()
    )
    return [
        {
            "id": r.installation_id,
            "account": r.github_account,
            "type": r.github_account_type or "",
        }
        for r in rows
    ]


@app.get("/api/github/repos")
def list_installed_repos(
    user: User = Depends(get_current_user), db: Session = Depends(_db)
) -> list[dict] | dict:
    """Repos grouped by installation, from installations GitHub VERIFIED for
    the current FixHub user (their user access token — never the App-wide
    /app/installations list).

    Each group: GET /user/installations; each repo listing:
    GET /user/installations/{id}/repositories — GitHub's authoritative
    user-scoped data (other users' private repos simply never appear for
    this user). Requires a completed GitHub authorization: unverified /
    absent identities get a 400 with the OAuth start URL. Never raises:
    per-installation failures degrade to []."""
    from fastapi.responses import JSONResponse

    from app.github import client as _gh
    from app.github import install as _install

    ident = _install.get_user_token(db, user)
    if ident is None:
        return JSONResponse(
            status_code=400,
            content={
                "error": (
                    "connect your GitHub account first "
                    "(GitHub App user authorization required)"
                ),
                **_install.oauth_required_payload(),
            },
        )
    try:
        installations = _gh.list_user_installations(token=ident["token"])
    except Exception as exc:
        return JSONResponse(
            status_code=502, content={"error": f"github api failed: {exc}"[:300]}
        )
    rows = {
        r.github_full_name: r
        for r in db.query(Repository)
        .filter(
            (Repository.owner_id == user.id)
            | (Repository.github_user_id == ident["github_user_id"])
        )
        .all()
    }
    out = []
    for inst in installations:
        entry: dict = {
            "installation_id": inst.get("id", ""),
            "account": inst.get("account", ""),
            "type": inst.get("type", ""),
            "repos": [],
        }
        try:
            repos = _gh.list_user_installation_repos(
                token=ident["token"], installation_id=inst.get("id", "")
            )
        except Exception:
            repos = []
        for repo in repos:
            row = rows.get(repo["full_name"])
            connected = bool(
                row
                and row.installation_id
                and row.github_user_id is not None
                and int(row.github_user_id) == int(ident["github_user_id"])
            )
            entry["repos"].append(
                {
                    "github_full_name": repo["full_name"],
                    "private": repo["private"],
                    "default_branch": repo["default_branch"],
                    "connected": connected,
                    "installation_id": (
                        row.installation_id if connected else inst.get("id", "")
                    ),
                }
            )
        out.append(entry)
    return out


@app.get("/api/github/issues")
def list_github_issues(
    repo: str, user: User = Depends(get_current_user), db: Session = Depends(_db)
) -> list[dict] | dict:
    """Live open issues for a connected repo (installation token, PRs excluded)."""
    from fastapi.responses import JSONResponse

    from app.github import app_auth as _app_auth
    from app.github import client as _gh

    row = require_owned_repository_by_name(repo, user, db)
    guard = _repo_verification_guard(row, repo, user, db)
    if guard:
        return guard
    try:
        token = _app_auth.installation_token(row.installation_id)
        return _gh.list_issues(token=token, full_name=repo)
    except Exception as exc:
        return JSONResponse(
            status_code=502, content={"error": f"github api failed: {exc}"[:300]}
        )


@app.get("/api/github/contents")
def read_repo_dir(
    repo: str,
    path: str = ".",
    ref: str = "",
    user: User = Depends(get_current_user),
    db: Session = Depends(_db),
) -> list[dict] | dict:
    """Read-only directory listing of a connected repo at ref (branch/sha).

    Powers the in-IDE repo browser and the published-changes view for expired
    task workspaces. Never raises: unconnected repos 400, GitHub failures 502.
    """
    from fastapi.responses import JSONResponse

    from app.github import app_auth as _app_auth
    from app.github import client as _gh

    row = require_owned_repository_by_name(repo, user, db)
    guard = _repo_verification_guard(row, repo, user, db)
    if guard:
        return guard
    try:
        token = _app_auth.installation_token(row.installation_id)
        return _gh.repo_dir_contents(token=token, full_name=repo, path=path, ref=ref)
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"error": str(exc)[:300]})
    except Exception as exc:
        return JSONResponse(
            status_code=502, content={"error": f"github api failed: {exc}"[:300]}
        )


@app.get("/api/github/file")
def read_repo_file(
    repo: str,
    path: str,
    ref: str = "",
    user: User = Depends(get_current_user),
    db: Session = Depends(_db),
) -> dict:
    """Read-only file content of a connected repo at ref (branch/sha).

    Returns {content, truncated, binary, size}. Unconnected repos 400,
    GitHub failures 502.
    """
    from fastapi.responses import JSONResponse

    from app.github import app_auth as _app_auth
    from app.github import client as _gh

    row = require_owned_repository_by_name(repo, user, db)
    guard = _repo_verification_guard(row, repo, user, db)
    if guard:
        return guard
    try:
        token = _app_auth.installation_token(row.installation_id)
        return _gh.repo_file_content(token=token, full_name=repo, path=path, ref=ref)
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"error": str(exc)[:300]})
    except Exception as exc:
        return JSONResponse(
            status_code=502, content={"error": f"github api failed: {exc}"[:300]}
        )


def _published_pr_context(task, user, db):
    """Installation token + per-file PR metadata for an expired workspace.

    Raises HTTPException for the endpoint-level 404/400 cases; GitHub failures
    bubble up so callers can map them to a 502.
    """
    from fastapi import HTTPException

    from app.github import app_auth as _app_auth
    from app.github import client as _gh

    if not task.pr_number:
        raise HTTPException(status_code=404, detail="task has no pull request yet")
    row = (
        db.query(Repository).filter(Repository.github_full_name == task.repository).first()
    )
    if not row or not row.installation_id:
        raise HTTPException(status_code=400, detail=f"{task.repository} is not connected")
    from app.github import install as _install

    if not _install.installation_verified_for_user(row, db, user):
        raise HTTPException(
            status_code=400,
            detail=(
                f"{task.repository} needs GitHub re-verification "
                f"(connect your FixHub account via {_install.INSTALL_START_URL})"
            ),
        )
    token = _app_auth.installation_token(row.installation_id)
    files = _gh.pull_file_changes(
        token=token, full_name=task.repository, number=task.pr_number
    )
    diff = _gh.pull_diff(token=token, full_name=task.repository, number=task.pr_number)
    return files, diff


@app.get("/api/tasks/{task_id}/published-diff")
def task_published_diff(
    task_id: int, user: User = Depends(get_current_user), db: Session = Depends(_db)
) -> dict:
    """Unified diff of the task's pull request, for expired workspaces.

    Returns the DiffInfo shape {branch, status, files, stat, diff}. 404 when
    the task has no PR yet, 400 when its repo is not connected, 502 on
    GitHub failures.
    """
    from fastapi import HTTPException
    from fastapi.responses import JSONResponse

    from app.repo import changes as _changes

    t = require_owned_task(task_id, user, db)
    try:
        files, dd = _published_pr_context(t, user, db)
    except HTTPException:
        raise
    except Exception as exc:
        return JSONResponse(
            status_code=502, content={"error": f"github api failed: {exc}"[:300]}
        )
    info = _changes.from_github_files(files)
    return {
        "branch": t.branch or "",
        "status": "published",
        "files": [c["path"] for c in info["changes"]],
        "stat": "",
        "diff": dd["diff"],
        "truncated": dd["truncated"],
        "changes": info["changes"],
        "counts": info["counts"],
        "source": "published",
        "pr_number": t.pr_number,
        "pr_url": t.pr_url or "",
    }


@app.get("/api/tasks/{task_id}/published-diff/file")
def task_published_diff_file(
    task_id: int,
    path: str = Query(default=""),
    user: User = Depends(get_current_user),
    db: Session = Depends(_db),
) -> dict:
    """One file's patch from the task's published pull request."""
    from fastapi import HTTPException
    from fastapi.responses import JSONResponse

    from app.repo import changes as _changes

    if not path:
        raise HTTPException(status_code=400, detail="path is required")
    if _changes.is_excluded(path):
        raise HTTPException(status_code=403, detail="access to sensitive file is blocked")
    t = require_owned_task(task_id, user, db)
    try:
        files, _diff = _published_pr_context(t, user, db)
    except HTTPException:
        raise
    except Exception as exc:
        return JSONResponse(
            status_code=502, content={"error": f"github api failed: {exc}"[:300]}
        )
    entry = next((f for f in files if f.get("path") == path), None)
    if entry is None:
        raise HTTPException(
            status_code=404, detail=f"file is not part of the pull request: {path[:200]}"
        )
    text = _changes.patch_text(entry)
    return {
        "path": entry.get("path") or path,
        "status": _changes.normalize_github_status(str(entry.get("status") or "")),
        "previous_path": entry.get("previous_path"),
        "diff": text,
        "binary": False,
        "truncated": False,
        "available": bool(text),
        "message": "" if text else (
            "GitHub did not provide a text patch for this file (binary or too large)."
        ),
        "source": "published",
        "pr_number": t.pr_number,
    }


@app.post("/api/tasks/from-issue")
def create_task_from_issue(
    payload: dict,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(_db),
) -> dict:
    """Create a RUNNING task from a live GitHub issue (Fix button). Body: {repository, issue_number}."""
    from fastapi import HTTPException
    from fastapi.responses import JSONResponse

    from app.db.models import TaskEvent
    from app.github import app_auth as _app_auth
    from app.github import client as _gh

    require_csrf(request)
    full_name = str(payload.get("repository", "")).strip()
    try:
        number = int(payload.get("issue_number", 0))
    except (TypeError, ValueError):
        number = 0
    if not full_name or "/" not in full_name or number <= 0:
        raise HTTPException(
            status_code=400, detail="repository (owner/repo) and issue_number required"
        )
    row = require_owned_repository_by_name(full_name, user, db)
    if not row.installation_id:
        raise HTTPException(status_code=400, detail=f"{full_name} is not connected")
    from app.github import install as _install

    if not _install.installation_verified_for_user(row, db, user):
        raise HTTPException(
            status_code=400,
            detail=(
                f"{full_name} needs GitHub re-verification "
                f"(connect your FixHub account via {_install.INSTALL_START_URL})"
            ),
        )
    from app.github.webhook import _active_issue_task, _start_task

    dup = _active_issue_task(db, repo_name=full_name, number=number)
    if dup is not None:
        out = {
            "task_id": dup.id,
            "queued": dup.status in ("QUEUED", "RUNNING", "AWAITING_CI"),
            "duplicate": "active_task",
        }
        if dup.status == "QUEUED":
            # Task 1.8: this browser action re-drives the queued run, so the
            # worker must revalidate THIS user's current GitHub access when it
            # starts. Persist provenance before the enqueue (never inferred
            # from the existing task's trigger type).
            dup.run_origin = "user"
            dup.run_actor_id = user.id
            db.commit()
            # Make the Fix button immediate even when the original enqueue was
            # lost (Redis restart/crash); the reconciler also covers this.
            started = _start_task(db, dup.id)
            out["queued"] = bool(started.get("enqueued"))
            if not out["queued"]:
                out["error"] = str(started.get("error") or "queue unavailable")[:300]
        return out
    try:
        token = _app_auth.installation_token(row.installation_id)
        issue = _gh.get_issue(token=token, full_name=full_name, number=number)
    except Exception as exc:
        return JSONResponse(
            status_code=502, content={"error": f"github api failed: {exc}"[:300]}
        )
    import json as _json

    task = Task(
        repository=full_name,
        repository_id=row.id,
        owner_id=user.id,
        trigger_type="issue",
        issue_number=issue["number"],
        issue_title=issue["title"][:500],
        issue_body=issue["body"][:8000],
        issue_url=issue["url"],
        status="QUEUED",
        # Task 1.8: this run was initiated by a browser session. Persist the
        # authenticated actor so the worker revalidates their CURRENT GitHub
        # access before minting an installation token or publishing.
        run_origin="user",
        run_actor_id=user.id,
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    db.add(
        TaskEvent(
            task_id=task.id,
            type="TASK_CREATED",
            data_json=_json.dumps({"trigger": "ui-fix", "issue": number})[:4000],
        )
    )
    db.commit()
    queue = _start_task(db, task.id)
    out = {"task_id": task.id, "queued": bool(queue.get("enqueued"))}
    if not queue.get("enqueued"):
        out["error"] = str(queue.get("error") or "queue unavailable")[:300]
    return out


@app.get("/api/tasks")
def list_tasks(
    user: User = Depends(get_current_user), db: Session = Depends(_db)
) -> list[dict]:
    rows = (
        db.query(Task)
        .filter(Task.owner_id == user.id)
        .order_by(Task.id.desc())
        .limit(200)
        .all()
    )
    return [_task_summary(t) for t in rows]


@app.get("/api/tasks/{task_id}")
def task_detail(
    task_id: int, user: User = Depends(get_current_user), db: Session = Depends(_db)
) -> dict:
    from app.db.models import TaskEvent

    t = require_owned_task(task_id, user, db)
    events = (
        db.query(TaskEvent)
        .filter(TaskEvent.task_id == task_id)
        .order_by(TaskEvent.id.asc())
        .all()
    )
    out = _task_summary(t)
    out["events"] = [
        {"type": e.type, "data": e.data_json, "at": str(e.created_at)} for e in events
    ]
    return out


@app.get("/api/tasks/{task_id}/queue-diagnostics")
def task_queue_diagnostics(
    task_id: int, user: User = Depends(get_current_user), db: Session = Depends(_db)
) -> dict:
    """Read-only answer to "why is this task (not) running?".

    Correlates the task id with its deterministic RQ job id, that job's real
    state, the worker readiness count, its webhook delivery and its queue
    lifecycle events. Ownership is enforced first, and the payload never
    contains tokens, secrets, prompts, reasoning or source files.
    """
    require_owned_task(task_id, user, db)
    from app.tasks import diagnose as _diagnose

    return _diagnose.collect(task_id)


@app.post("/api/tasks/{task_id}/run")
def rerun_task(
    task_id: int,
    request: Request,
    sync: bool = False,
    user: User = Depends(get_current_user),
    db: Session = Depends(_db),
) -> dict:
    """Run entrypoint. Default enqueues to Redis (worker executes).

    Pass ?sync=true to run inline (explicit development/debug path only).
    When Redis is unavailable the task stays QUEUED and the failure is
    reported clearly — production never executes inline silently.

    A FAILED/BLOCKED/CANCELLED/NEEDS_REVIEW task is first moved back to QUEUED
    with an atomic CAS. Without that transition `claim_task` (correctly) never
    claims it and the endpoint looked successful while doing nothing. The CAS
    also serializes double-clicks: exactly one request re-queues.
    """
    require_csrf(request)
    row = require_owned_task(task_id, user, db)
    status = str(row.status or "").upper()

    from app.github import install as _install

    def _github_authorization_required(reason: str):
        """Task 1.8: reject a browser run before queue/execute with no token.

        Same error contract as the other user-facing GitHub endpoints: a clear
        400 carrying `github_authorization_required` + the re-verification URL.
        """
        from fastapi.responses import JSONResponse

        return JSONResponse(
            status_code=400,
            content={
                "task_id": task_id,
                "queued": False,
                "error": f"github_authorization_required: {reason}"[:1000],
                **_install.oauth_required_payload(),
            },
        )

    if status in {"FAILED", "BLOCKED", "CANCELLED", "NEEDS_REVIEW"}:
        from sqlalchemy.exc import IntegrityError

        from app.tasks.service import _active_keys_for, cas_status

        # Browser rerun: verify the authenticated owner's CURRENT GitHub
        # access BEFORE re-queueing. Provenance is persisted atomically with
        # the CAS, so the worker revalidates the same actor again.
        ok, reason = _install.task_github_authorization(db, row, user)
        if not ok:
            return _github_authorization_required(reason)
        from app.db.database import utcnow as _utcnow

        fields: dict = {
            "error": "",
            "cancel_requested": 0,
            "claimed_by": "",
            "claimed_at": None,
            "lease_expires_at": None,
            "run_origin": "user",
            "run_actor_id": user.id,
            # A browser run starts a fresh queue clock and a fresh automatic
            # recovery budget (the previous attempts were refused for a reason
            # the user may just have fixed).
            "queued_at": _utcnow(),
            "queue_attempt_at": None,
            "queue_attempts": 0,
            "queue_stuck_at": None,
        }
        # Re-take the active identity in the SAME update (a crash between two
        # commits would otherwise leave a terminal row holding the key).
        fields.update(_active_keys_for(row))
        try:
            moved = cas_status(db, task_id, {status}, "QUEUED", **fields)
        except IntegrityError:
            db.rollback()
            from fastapi.responses import JSONResponse

            return JSONResponse(
                status_code=409,
                content={
                    "task_id": task_id,
                    "queued": False,
                    "error": (
                        "another active task already covers this issue/revision"
                    ),
                },
            )
        if not moved:
            from fastapi.responses import JSONResponse

            return JSONResponse(
                status_code=409,
                content={
                    "task_id": task_id,
                    "queued": False,
                    "error": "task state changed; refresh and retry",
                },
            )
        db.expire_all()
    elif status not in {"QUEUED", "RUNNING"}:
        from fastapi.responses import JSONResponse

        return JSONResponse(
            status_code=409,
            content={
                "task_id": task_id,
                "queued": False,
                "error": (
                    f"task is {status}; it cannot be re-queued"
                    + (
                        " (it will be repaired automatically when CI finishes)"
                        if status == "AWAITING_CI"
                        else ""
                    )
                ),
            },
        )
    else:
        # Already QUEUED/RUNNING: still a browser action that can put a job on
        # the worker (or run inline), so gate it and persist the actor first.
        ok, reason = _install.task_github_authorization(db, row, user)
        if not ok:
            return _github_authorization_required(reason)
        row.run_origin = "user"
        row.run_actor_id = user.id
        # An explicit browser Run Now on a QUEUED row is the one deliberate
        # override of a stop: without clearing the flag the worker would
        # refuse the claim and the task could never run again.
        row.cancel_requested = 0
        if status == "QUEUED":
            from app.db.database import utcnow as _utcnow
            from app.tasks import lifecycle as _lifecycle

            # A browser run is an explicit, post-cutoff dispatch request: it
            # restarts the queue clock, which is also what lets a task created
            # before the clean-start cutoff run on demand while automatic
            # dispatch keeps ignoring it.
            _lifecycle.mark_entered_queue(row, at=_utcnow())
            _lifecycle.reset_attempts(row, at=_utcnow())
        db.commit()
    if sync:
        from app.tasks.service import run_task_inline

        result = run_task_inline(task_id)
        return {"task_id": task_id, "result": result, "sync": True}
    from app.tasks import queue as _queue

    out = _queue.enqueue_for_task(task_id)
    if out.get("enqueued"):
        return {"task_id": task_id, "queued": True, "job_id": out.get("job_id")}
    if out.get("limited"):
        from fastapi.responses import JSONResponse

        return JSONResponse(
            status_code=429,
            content={
                "task_id": task_id,
                "queued": False,
                "error": out.get("error", "concurrency limit reached"),
            },
        )
    return {
        "task_id": task_id,
        "queued": False,
        "error": out.get("error", "redis unavailable"),
    }


@app.get("/api/queue/health")
def queue_health(user: User = Depends(require_admin)) -> dict:
    """Phase 4.5: operational visibility requires ADMIN (not just login)."""
    from app.tasks import queue as _queue

    return _queue.queue_health()


@app.get("/api/queue/status")
def queue_status(user: User = Depends(get_current_user)) -> dict:
    """Non-secret queue state for the signed-in dashboard.

    `/api/queue/health` stays admin-only, but the header must not claim
    "worker offline" just because the viewer is not an admin: that hid a real
    "no worker is consuming jobs" condition from the task owner.
    """
    from app.tasks import queue as _queue

    health = _queue.queue_health()
    if not health.get("ok"):
        return {
            "ok": False,
            "workers": None,
            "count": None,
            "error": str(health.get("error") or "redis unavailable")[:200],
        }
    # Field names match what the dashboard already reads (`count`, not `queued`).
    return {
        "ok": True,
        "workers": health.get("workers"),
        "count": health.get("count"),
        "db_queued": health.get("db_queued"),
        "db_queued_stale": health.get("db_queued_stale"),
        # Truthful availability: a registered-but-dead worker is not ready.
        "workers_ready": health.get("workers_ready"),
        "workers_registered": health.get("workers_registered"),
        "workers_stale": health.get("workers_stale"),
        "workers_busy": health.get("workers_busy"),
        "workers_other_queue": health.get("workers_other_queue"),
        "worker_heartbeat": health.get("worker_heartbeat"),
        "queue_key": health.get("queue_key"),
        # Clean-start cutoff: persisted in the database, not in a process.
        "cutoff_at": health.get("cutoff_at"),
    }


@app.get("/api/admin/diagnostics")
def admin_diagnostics(
    user: User = Depends(require_admin), db: Session = Depends(_db)
) -> dict:
    """Admin-only pipeline diagnostics: the answer to "why is there no task?".

    Reports database, Redis, worker, queue depth, recent webhook delivery
    outcomes (with their exact reason), recent processing errors and tasks that
    were created but never started. It never returns webhook secrets, GitHub
    tokens, private keys or any other credential.
    """
    from datetime import datetime, timezone

    from app.github import webhook as _wh
    from app.tasks import queue as _queue

    db_ok, db_error = False, ""
    try:
        from sqlalchemy import text as _text

        db.execute(_text("SELECT 1"))
        db_ok = True
    except Exception as exc:
        db_error = type(exc).__name__

    health = _queue.queue_health()
    queue: dict = {
        "ok": bool(health.get("ok")),
        "name": health.get("queue") or settings.QUEUE_NAME,
    }
    if health.get("ok"):
        queue.update(
            {
                "workers": health.get("workers"),
                "workers_ready": health.get("workers_ready"),
                "workers_busy": health.get("workers_busy"),
                "workers_other_queue": health.get("workers_other_queue"),
                "depth": health.get("count"),
                "db_queued": health.get("db_queued"),
                "db_queued_stale": health.get("db_queued_stale"),
                "cutoff_at": health.get("cutoff_at"),
            }
        )
    else:
        queue["error"] = str(health.get("error") or "redis unavailable")[:200]

    recent = _wh.recent_deliveries(limit=20)
    recent_errors = _wh.recent_deliveries(limit=20, errors_only=True)
    enqueue_failures = [
        {
            "task_id": t.id,
            "repository": t.repository,
            "status": t.status,
            "error": (t.error or "")[:300],
            "created_at": str(t.created_at),
        }
        for t in (
            db.query(Task)
            .filter(Task.error.like("not started:%"))
            .order_by(Task.id.desc())
            .limit(20)
            .all()
        )
    ]
    queued = db.query(Task).filter(Task.status == "QUEUED").count()
    return {
        "ok": db_ok and bool(health.get("ok")),
        "env": settings.ENV,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "api": {"status": "ok"},
        "database": {"ok": db_ok, **({"error": db_error} if db_error else {})},
        "queue": queue,
        "webhook": {
            "secret_configured": bool((settings.GITHUB_WEBHOOK_SECRET or "").strip()),
            "endpoint": "/webhooks/github",
            "events": settings.CI_TRIGGER_EVENTS,
            "failure_conclusions": settings.CI_FAILURE_CONCLUSIONS,
            "branch_policy": settings.CI_BRANCH_POLICY,
            "branch_allowlist": settings.CI_BRANCH_ALLOWLIST,
            "ignore_branch_prefixes": settings.CI_IGNORE_BRANCH_PREFIXES,
            "workflow_allowlist": settings.CI_WORKFLOW_ALLOWLIST,
            "subscription_warning": (
                ""
                if recent
                else (
                    "no delivery has ever been recorded: check the GitHub "
                    "App webhook URL (/webhooks/github) and its Workflow run "
                    "event subscription"
                )
            ),
            "recent": recent,
            "recent_errors": recent_errors,
        },
        "tasks": {"queued": queued, "enqueue_failures": enqueue_failures},
    }


@app.post("/api/tasks/cancel-unconnected")
def cancel_unconnected_tasks(
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(_db),
) -> dict:
    """Cancel QUEUED tasks whose repository is not connected in FixHub.

    Cleanup for rows created before the connected-repo guard, when an
    account-wide GitHub App installation was mistaken for opt-in consent. Only
    QUEUED rows are touched; running work is never killed by this endpoint.
    """
    import json as _json

    from app.db.models import TaskEvent

    require_csrf(request)
    connected = {
        name
        for (name,) in (
            db.query(Repository.github_full_name)
            .filter(Repository.installation_id != "")
            .all()
        )
    }
    rows = (
        db.query(Task)
        .filter(Task.status == "QUEUED", Task.cancel_requested == 0)
        .order_by(Task.id.asc())
        .all()
    )
    ids: list[int] = []
    for t in rows:
        if t.repository in connected:
            continue
        t.status = "CANCELLED"
        t.cancel_requested = 1
        t.error = "repository not connected in FixHub; task cancelled"[:1000]
        # Terminal transition frees the active dedupe identity (a cancelled
        # issue task must not block a later trigger via the unique index).
        t.dedupe_key = None
        t.active_issue_key = None
        db.add(
            TaskEvent(
                task_id=t.id,
                type="CANCELLED",
                data_json=_json.dumps({"reason": "repository_not_connected"})[:4000],
            )
        )
        ids.append(t.id)
    db.commit()
    return {"cancelled": len(ids), "task_ids": ids}


@app.post("/api/tasks/{task_id}/cleanup")
def cleanup_task(
    task_id: int,
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(_db),
) -> dict:
    """Phase 4.5: destructive workspace wipe requires ADMIN + ownership."""
    from app.tasks.service import cleanup_task_workspace

    require_csrf(request)
    require_owned_task(task_id, user, db)
    removed = cleanup_task_workspace(task_id)
    return {"task_id": task_id, "removed": removed}


@app.post("/api/tasks/{task_id}/cancel")
def cancel_task(
    task_id: int,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(_db),
) -> dict:
    """Request cancellation of a running task.

    Sets a flag the agent loop polls every iteration and before every tool
    call; the run stops promptly with status CANCELLED. Never raises 5xx.
    """
    from app.db.models import TaskEvent

    require_csrf(request)
    t = require_owned_task(task_id, user, db)
    if t.status in ("COMPLETED", "FAILED", "BLOCKED", "CANCELLED"):
        return {"task_id": task_id, "status": t.status, "already_terminal": True}
    if t.status == "QUEUED":
        # Never claimed: cancel outright so no worker picks it up.
        from app.tasks.service import cas_status

        cas_status(db, task_id, {"QUEUED"}, "CANCELLED")
        db.add(TaskEvent(task_id=t.id, type="CANCELLED", data_json='{"at": "cancel"}'))
        db.commit()
        return {"task_id": task_id, "status": "CANCELLED", "cancel_requested": True}
    t.cancel_requested = 1
    db.add(TaskEvent(task_id=t.id, type="CANCEL_REQUESTED", data_json="{}"))
    db.commit()
    return {"task_id": task_id, "status": t.status, "cancel_requested": True}


@app.post("/api/tasks/{task_id}/stop")
def stop_task_endpoint(
    task_id: int,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(_db),
) -> dict:
    """Stop a task's active work (Stop button beside Run now).

    Authenticated + CSRF + ownership (404 for another user's task). Cancels
    this task's queued/deferred/scheduled RQ jobs, asks a running worker to
    stop gracefully through the durable cancel flag, then force-stops the
    started job after a bounded wait if needed. Idempotent: a repeated stop
    on a terminal task is a no-op that reports `already_terminal`. Never
    touches other tasks' jobs, history, logs or artifacts.
    """
    from app.tasks.service import stop_task as _stop_task

    require_csrf(request)
    require_owned_task(task_id, user, db)
    return _stop_task(task_id, user_id=int(user.id))


@app.post("/api/cron/ci-watch")
def cron_ci_watch(request: Request, user: User = Depends(require_admin)) -> dict:
    """Phase 4.5: manual CI-watch trigger requires ADMIN (plus CSRF)."""
    from app.tasks import ciwatch as _ciwatch

    require_csrf(request)
    return _ciwatch.check_awaiting_ci()


def _task_summary(t: Task) -> dict:
    from app.tasks import lifecycle as _lifecycle

    return {
        "id": t.id,
        "repository": t.repository,
        "trigger_type": t.trigger_type,
        "issue_number": t.issue_number,
        "issue_title": t.issue_title,
        "status": t.status,
        "execution_mode": str(getattr(t, "execution_mode", "") or ""),
        "branch": t.branch,
        "commit_sha": t.commit_sha,
        "pr_number": t.pr_number,
        "pr_url": t.pr_url,
        "error": t.error,
        # Queue lifecycle: wait time is separate from task age, and a stuck
        # queue is a recorded fact (queue_stuck) with its own attempt count.
        "queued_at": str(t.queued_at) if getattr(t, "queued_at", None) else "",
        "queue_wait_s": _lifecycle.wait_s(t),
        "queue_attempts": int(getattr(t, "queue_attempts", 0) or 0),
        "queue_stuck": _lifecycle.stuck(t),
        "claimed_at": str(t.claimed_at) if getattr(t, "claimed_at", None) else "",
        "queue_job_id": t.queue_job_id or "",
        "created_at": str(t.created_at),
        "updated_at": str(t.updated_at),
    }
