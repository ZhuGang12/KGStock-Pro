# -*- coding: utf-8 -*-
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

_current: ContextVar[set | None] = ContextVar("kgstock_report_journal", default=None)


@contextmanager
def collecting():
    bucket: set = set()
    token = _current.set(bucket)
    try:
        yield bucket
    finally:
        _current.reset(token)


def record(path) -> None:
    bucket = _current.get()
    if bucket is not None:
        try:
            bucket.add(Path(path))
        except (TypeError, ValueError):
            pass
