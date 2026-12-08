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


def shared_dir() -> Path:
    """Return the replay root's shared-resource directory (``<root>/shared``).

    Holds the one vault clone, snapshot index and vector cache every
    dataset version (``v1``, ``v2``, ...) reads -- those three are too
    large and too slow to rebuild to fork per version, so they live once
    here instead of under any one ``replay_dir(version)``. Same root
    resolution as :func:`replay_dir` (``KS_REPLAY_DIR`` override, else
    ``<repo>/data/private/replay``), just the ``shared`` leaf instead of a
    version segment.
    """
    root = Path(os.getenv("KS_REPLAY_DIR") or _DEFAULT_REPLAY_ROOT)
    return root / "shared"


_DEFAULT_REVISION_ROOT = PROJECT_ROOT / "data" / "private" / "revision"


def revision_dir(version: str = "v1") -> Path:
    """Return the revision-set directory for ``version`` (T19, ``revision-v1``).

    Same shape as :func:`replay_dir`: ``KS_REVISION_DIR``, if set, overrides
    the root; otherwise ``<repo>/data/private/revision``. The returned path
    is ``<root>/<version>``. The revision set reads the replay's shared
    clone, snapshot index and vector cache (:func:`shared_dir`); only its
    own output lives here.
    """
    root = Path(os.getenv("KS_REVISION_DIR") or _DEFAULT_REVISION_ROOT)
    return root / version
