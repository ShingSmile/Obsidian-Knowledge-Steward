"""Filesystem conventions for the relation module's private data directory."""
from __future__ import annotations

import os
from pathlib import Path

# backend/app/relations/paths.py -> parents[3] is the repo root.
PROJECT_ROOT = Path(__file__).resolve().parents[3]

_DEFAULT_REPLAY_ROOT = PROJECT_ROOT / "data" / "private" / "replay"


def replay_dir(version: str = "v1") -> Path:
    """Return the private replay-dataset directory for ``version``.

    ``KS_REPLAY_DIR``, if set, overrides the replay *root* (so different
    dataset versions keep landing in separate sub-directories even when the
    root is redirected, e.g. for tests); otherwise the root defaults to
    ``<repo>/data/private/replay``. Either way the returned path is
    ``<root>/<version>``, e.g. ``<repo>/data/private/replay/v1``.
    """
    root = Path(os.getenv("KS_REPLAY_DIR") or _DEFAULT_REPLAY_ROOT)
    return root / version
