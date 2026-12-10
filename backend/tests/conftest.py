import os
import sys

# Ensure backend/ is importable and use an isolated test database file.
BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND not in sys.path:
    sys.path.insert(0, BACKEND)

os.environ.setdefault("LLM_API_KEY", "test-key")
os.environ.setdefault("GITHUB_WEBHOOK_SECRET", "test-secret")
os.environ.setdefault("WORKSPACE_ROOT", "./test-workspaces")

try:  # Phase 3: throwaway Fernet key for credential tests (never production).
    from cryptography.fernet import Fernet as _Fernet

    os.environ.setdefault(
        "FIXHUB_CREDENTIAL_ENCRYPTION_KEY", _Fernet.generate_key().decode()
    )
except Exception:
    pass

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

TEST_DB = os.path.join(BACKEND, "test-fixhub.db")
if os.path.exists(TEST_DB):
    os.remove(TEST_DB)

from app.db.database import Base  # noqa: E402
import app.db.database as _dbmod  # noqa: E402
import app.github.webhook as _webhook  # noqa: E402
import app.tasks.service as _service  # noqa: E402

_test_engine = create_engine(
    f"sqlite:///{TEST_DB}", connect_args={"check_same_thread": False}
)
_TestSession = sessionmaker(bind=_test_engine, autoflush=False, autocommit=False)
Base.metadata.create_all(bind=_test_engine)

# Point all SessionLocal users at the test DB.
_dbmod.SessionLocal = _TestSession
_webhook.SessionLocal = _TestSession
_service.SessionLocal = _TestSession


collect_ignore = ["fixtures"]  # deterministic target repos, not our suite

# Final hardening: the live GitHub recovery test is opt-in only (needs
# FIXHUB_LIVE_TEST=1 + FIXHUB_TEST_REPO + FIXHUB_TEST_TOKEN). The normal suite
# must never depend on GitHub credentials.
if os.environ.get("FIXHUB_LIVE_TEST") != "1":
    collect_ignore.append("test_github_recovery_live.py")


def make_user(
    db,
    email: str = "a@example.com",
    password: str = "test-password-123",
    display_name: str = "Test User",
):
    """Phase 2 helper: create a local user directly (bypasses HTTP)."""
    from argon2 import PasswordHasher

    from app.db.models import User

    u = User(
        email=email.strip().lower(),
        password_hash=PasswordHasher().hash(password),
        display_name=display_name,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def session_cookies(db, user) -> dict:
    """Phase 2 helper: mint an opaque session row for `user`, return cookie dict."""
    import hashlib
    import secrets
    from datetime import timedelta

    from app.config import settings
    from app.db.database import utcnow
    from app.db.models import UserSession

    raw = secrets.token_urlsafe(32)
    db.add(
        UserSession(
            user_id=user.id,
            token_hash=hashlib.sha256(raw.encode()).hexdigest(),
            expires_at=utcnow() + timedelta(days=settings.AUTH_SESSION_DAYS),
            revoked=0,
        )
    )
    db.commit()
    return {settings.AUTH_COOKIE_NAME: raw}


def make_github_identity(
    db,
    user,
    *,
    github_user_id: int | None = None,
    login: str = "acme",
    installations: tuple[str, ...] = ("inst-1",),
    token: str = "ghu-test-token",
    expires_in: int | None = None,
):
    """Install-ownership fix helper: seed a VERIFIED GitHub identity.

    Creates one GitHubAuthorization row (encrypted non-expiring/set-expiry
    user access token) plus VERIFIED GitHubConnection rows for
    `installations`. Callers still create their own Repository rows (they
    must set `github_user_id` themselves for verified semantics) and
    monkeypatch the GitHub client functions they need. github_user_id
    defaults to a stable per-user value so distinct users never share an
    identity by accident.
    """
    from datetime import timedelta

    from app.db.database import utcnow
    from app.db.models import GitHubAuthorization, GitHubConnection
    from app.llm import crypto as _crypto

    gh_id = github_user_id if github_user_id is not None else 1000 + user.id
    now = utcnow()
    db.add(
        GitHubAuthorization(
            user_id=user.id,
            github_user_id=gh_id,
            github_login=login,
            encrypted_user_token=_crypto.encrypt_secret(token),
            encrypted_refresh_token="",
            token_expires_at=(
                now + timedelta(seconds=expires_in) if expires_in else None
            ),
            refresh_token_expires_at=None,
            last_verified_at=now,
        )
    )
    for inst in installations:
        db.add(
            GitHubConnection(
                user_id=user.id,
                installation_id=inst,
                github_user_id=gh_id,
                github_account=login,
                github_account_type="User",
                verified_at=now,
            )
        )
    db.commit()
    return gh_id


@pytest.fixture()
def db():
    Base.metadata.drop_all(bind=_test_engine)
    Base.metadata.create_all(bind=_test_engine)
    s = _TestSession()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture(autouse=True)
def _isolated_dispatch_cutoff_cache():
    """The clean-start cutoff is cached per process, so it must not leak.

    A test that reads the policy must never hand it to the next test: the
    cached value would then exclude rows in a database that has no cutoff.
    """
    from app.tasks import cutoff as _cutoff

    def _clear() -> None:
        _cutoff._cache.update({"read_at": 0.0, "value": None, "target": ""})

    _clear()
    try:
        yield
    finally:
        _clear()


@pytest.fixture(autouse=True)
def _isolated_live_perm_cache():
    """The live-permission cache (app/github/install.py) is process-global.

    User ids repeat across tests (the DB is recreated per test), so leftover
    entries would leak one test's GitHub truth into the next: every test
    starts AND ends with the cache empty.
    """
    import app.github.install as _install

    _install._clear_user_perm_cache()
    try:
        yield
    finally:
        _install._clear_user_perm_cache()


@pytest.fixture()
def enc_key(monkeypatch):
    """Throwaway Fernet master key for credential tests (never production)."""
    from cryptography.fernet import Fernet

    from app.config import settings

    key = Fernet.generate_key().decode()
    monkeypatch.setattr(settings, "FIXHUB_CREDENTIAL_ENCRYPTION_KEY", key)
    return key
