# -*- coding: utf-8 -*-
from __future__ import annotations

import io


class WhisperTranscriber:

    def __init__(self, model_name: str = "medium", model_factory=None):
        self.model_name = str(model_name or "medium")
        self._model_factory = model_factory
        self._model = None

    def _ensure_model(self):
        if self._model is None:
            if self._model_factory is not None:
                self._model = self._model_factory()
            else:
                from faster_whisper import WhisperModel

                self._model = WhisperModel(self.model_name, device="cpu", compute_type="int8")
        return self._model

    def transcribe(self, audio: bytes) -> str:
        model = self._ensure_model()
        segments, _info = model.transcribe(io.BytesIO(audio), language="zh")
        return "".join(str(seg.text) for seg in segments).strip()


def build_transcriber(model_name: str | None = None) -> WhisperTranscriber | None:
    try:
        import faster_whisper
    except ImportError:
        return None
    return WhisperTranscriber(model_name or "medium")
