"""Process-wide coordination for object-summary writers.

Startup S1, scheduled recoil and manual jobs all write the same artifact
directories and Neo4j fields.  This tiny ownership registry serializes those
writers without tying the lock to a particular worker thread.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager
from typing import Iterator, Optional


_guard = threading.Lock()
_owner: Optional[str] = None


def try_acquire(owner: str) -> bool:
    global _owner
    with _guard:
        if _owner is not None:
            return False
        _owner = owner
        return True


def release(owner: str) -> None:
    global _owner
    with _guard:
        if _owner == owner:
            _owner = None


def current_owner() -> Optional[str]:
    with _guard:
        return _owner


def is_busy() -> bool:
    return current_owner() is not None


@contextmanager
def acquire(owner: str) -> Iterator[bool]:
    acquired = try_acquire(owner)
    try:
        yield acquired
    finally:
        if acquired:
            release(owner)
