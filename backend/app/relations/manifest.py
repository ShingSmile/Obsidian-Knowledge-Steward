"""Run-manifest tooling: git provenance, file hashing, and run IDs.

Every relation-module CLI run writes a :class:`RunManifest` so that any
number reported later (N_pairs, agree, miss_rate, ...) can be traced back to
the exact code version, inputs and config that produced it.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
from pathlib import Path
import subprocess
from typing import Any

from app.relations.contracts import RunManifest

# backend/app/relations/manifest.py -> parents[3] is the repo root. Resolved
# as a module global (not inlined into callers) so tests can redirect it
# with unittest.mock.patch("app.relations.manifest.PROJECT_ROOT", ...).
PROJECT_ROOT = Path(__file__).resolve().parents[3]


def _run_git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


def git_state(repo: Path) -> tuple[str, bool, str | None]:
    """Return ``(head_commit, is_dirty, git_diff_sha256)`` for ``repo``.

    ``is_dirty`` is ``True`` whenever ``git status --porcelain`` is
    non-empty (tracked edits and untracked-but-not-ignored files both
    count). ``git_diff_sha256`` is the sha256 of the ``git diff HEAD``
    output, or ``None`` when the working tree is clean.
    """
    repo = Path(repo)
    commit = _run_git(repo, "rev-parse", "HEAD").strip()
    status_output = _run_git(repo, "status", "--porcelain")
    dirty = bool(status_output.strip())
    if not dirty:
        return commit, False, None
    diff_output = _run_git(repo, "diff", "HEAD")
    diff_sha256 = hashlib.sha256(diff_output.encode("utf-8")).hexdigest()
    return commit, True, diff_sha256


def sha256_file(path: Path) -> str:
    """Return the hex sha256 digest of a file's bytes."""
    hasher = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def new_run_id(system: str) -> str:
    """Build a run_id as ``f"{system}-{YYYYMMDD-HHMMSS}-{git_sha7}"``."""
    commit, _dirty, _diff = git_state(PROJECT_ROOT)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return f"{system}-{timestamp}-{commit[:7]}"


def start_manifest(
    run_id: str,
    argv: list[str],
    inputs: list[Path],
    config: dict[str, Any],
) -> RunManifest:
    """Open a manifest for a run: snapshot repo state and hash the inputs."""
    commit, dirty, diff_sha256 = git_state(PROJECT_ROOT)
    return RunManifest(
        run_id=run_id,
        argv=list(argv),
        started_at=datetime.now(timezone.utc),
        git_commit=commit,
        git_dirty=dirty,
        git_diff_sha256=diff_sha256,
        inputs={str(path): sha256_file(path) for path in inputs},
        config=dict(config),
    )


def finish_manifest(
    manifest: RunManifest,
    outputs: list[Path],
    write_to: Path,
) -> RunManifest:
    """Fill in ``finished_at``/``outputs`` and write the manifest as JSON.

    Returns the updated manifest (the caller's original ``manifest`` is left
    untouched, since pydantic models here are not mutated in place).
    """
    updated = manifest.model_copy(
        update={
            "finished_at": datetime.now(timezone.utc),
            "outputs": {str(path): sha256_file(path) for path in outputs},
        }
    )
    write_to = Path(write_to)
    write_to.parent.mkdir(parents=True, exist_ok=True)
    write_to.write_text(updated.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return updated
