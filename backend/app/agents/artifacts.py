"""Artifact storage: patches and reports live on disk, not in a row.

The database keeps a relative reference, a SHA-256 and a size. That keeps a
400 KB patch out of `agent_runs` while still making the artifact tamper-evident:
the checksum stored with the run must match the file before it is applied or
shown.
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile

from app.config import settings

_SAFE_PART = re.compile(r"^[A-Za-z0-9._-]+$")


def root() -> str:
    return os.path.abspath(settings.ARTIFACT_ROOT)


def _safe(part: str) -> str:
    value = str(part or "")
    if not value or not _SAFE_PART.match(value) or value in (".", ".."):
        raise ValueError(f"unsafe artifact path component: {part!r}")
    return value


def write_text(
    *,
    task_id: int,
    run_id: int | None,
    artifact_type: str,
    text: str,
    ext: str = ".patch",
) -> dict:
    """Write one artifact atomically. Returns {ref, checksum, size, type}.

    `ref` is relative to ARTIFACT_ROOT so moving the root does not invalidate
    stored rows.
    """
    body = str(text or "")
    limit = int(getattr(settings, "ARTIFACT_MAX_BYTES", 2_000_000))
    if len(body.encode("utf-8")) > limit:
        raise ValueError(
            f"artifact exceeds ARTIFACT_MAX_BYTES ({limit} bytes); refusing to store"
        )
    rel_dir = os.path.join(f"task-{int(task_id)}", f"run-{int(run_id or 0)}")
    name = f"{_safe(artifact_type)}{ext}"
    rel = os.path.join(rel_dir, name)
    target = os.path.join(root(), rel)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    handle, tmp = tempfile.mkstemp(dir=os.path.dirname(target), suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(body)
        os.replace(tmp, target)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    return {
        "ref": rel.replace("\\", "/"),
        "checksum": digest,
        "size": len(body.encode("utf-8")),
        "type": artifact_type,
    }


def read_text(ref: str, *, expected_checksum: str = "") -> str:
    """Read an artifact, refusing traversal and checksum mismatches."""
    rel = str(ref or "").replace("\\", "/").lstrip("/")
    if not rel or ".." in rel.split("/"):
        raise ValueError("unsafe artifact reference")
    base = root()
    target = os.path.abspath(os.path.join(base, rel))
    if os.path.commonpath([base, target]) != base:
        raise ValueError("artifact reference escapes ARTIFACT_ROOT")
    with open(target, "r", encoding="utf-8", errors="replace") as fh:
        body = fh.read()
    if expected_checksum:
        actual = hashlib.sha256(body.encode("utf-8")).hexdigest()
        if actual != expected_checksum:
            raise ValueError(
                "artifact checksum mismatch: the stored patch was modified after "
                "it was produced"
            )
    return body
