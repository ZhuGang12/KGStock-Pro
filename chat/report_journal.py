# -*- coding: utf-8 -*-
"""report_journal：回合内报告落盘的归属登记（飞书桥多 worker 并行时附件不串档）。
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

_current: ContextVar[set | None] = ContextVar("kgstock_report_journal", default=None)


@contextmanager
def collecting():
    """开一个登记桶：上下文内 record() 的路径都进这个 set（yield 它本身）。"""
    bucket: set = set()
    token = _current.set(bucket)
    try:
        yield bucket
    finally:
        _current.reset(token)


def record(path) -> None:
    """登记一份刚落盘的报告文件；不在 collecting() 上下文内时是 no-op，绝不抛。"""
    bucket = _current.get()
    if bucket is not None:
        try:
            bucket.add(Path(path))
        except (TypeError, ValueError):
            pass
