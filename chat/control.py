# -*- coding: utf-8 -*-
"""回合中断控制：UI（脚本线程）按 ESC/Enter 置位，agent 生成器在安全点读取。

三个 threading.Event 的语义：pause 可反复进出；abort 是终态——
中止后 request_pause 无效，gate 立即放行让消费方走到 aborted() 分支收尾。
"""
from __future__ import annotations

import threading


class ChatControl:
    def __init__(self) -> None:
        self._pause = threading.Event()
        self._resume = threading.Event()
        self._abort = threading.Event()

    def request_pause(self) -> None:
        if self._abort.is_set():
            return
        self._resume.clear()
        self._pause.set()

    def request_resume(self) -> None:
        self._pause.clear()
        self._resume.set()

    def request_abort(self) -> None:
        self._abort.set()
        self._pause.clear()
        self._resume.set()

    def aborted(self) -> bool:
        return self._abort.is_set()

    def paused(self) -> bool:
        return self._pause.is_set()

    def gate(self) -> None:
        """安全点闸口：暂停中阻塞（0.2s tick 轮询），resume 或 abort 立即放行。
        调用方放行后必须自己再查 aborted()。"""
        while self._pause.is_set() and not self._abort.is_set():
            self._resume.wait(0.2)
