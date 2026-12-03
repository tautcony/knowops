"""POSIX file locking around .kb-cli.lock for workspace concurrency control."""

from __future__ import annotations

import fcntl
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


@contextmanager
def workspace_lock(root: Path, exclusive: bool = False) -> Iterator[None]:
    """Acquire shared (LOCK_SH) or exclusive (LOCK_EX) lock on <root>/.kb-cli.lock."""
    lock_path = root / ".kb-cli.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
    with open(lock_path, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), mode)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
