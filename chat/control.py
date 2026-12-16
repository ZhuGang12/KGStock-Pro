# -*- coding: utf-8 -*-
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
        while self._pause.is_set() and not self._abort.is_set():
            self._resume.wait(0.2)
