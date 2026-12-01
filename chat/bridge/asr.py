# -*- coding: utf-8 -*-
"""本地语音识别（B 期）：faster-whisper 薄封装，延迟 import。

依赖口径对齐 lark_oapi：faster_whisper 只在本模块内延迟 import（可选 extra
[feishu-voice]），没装时 build_transcriber 返回 None、语音消息退回引导回执，
桥的文本链路零影响。引擎选型理由：飞书语音是 ogg 容器（opus/speex），
faster-whisper 经 PyAV **内存内解码，Windows 零系统 ffmpeg 依赖**。
"""
from __future__ import annotations

import io


class WhisperTranscriber:
    """模型实例**首次 transcribe 才构造**并缓存——启动探测不得触发模型下载。"""

    def __init__(self, model_name: str = "medium", model_factory=None):
        self.model_name = str(model_name or "medium")
        self._model_factory = model_factory
        self._model = None

    def _ensure_model(self):
        if self._model is None:
            if self._model_factory is not None:
                self._model = self._model_factory()
            else:
                from faster_whisper import WhisperModel  # noqa: PLC0415 延迟 import（可选 extra）

                self._model = WhisperModel(self.model_name, device="cpu", compute_type="int8")
        return self._model

    def transcribe(self, audio: bytes) -> str:
        """音频字节 → 识别文本（segments 顺序拼接后 strip）。

        仅 ASR 单线程调用，模型实例无需加锁。"""
        model = self._ensure_model()
        segments, _info = model.transcribe(io.BytesIO(audio), language="zh")
        return "".join(str(seg.text) for seg in segments).strip()


def build_transcriber(model_name: str | None = None) -> WhisperTranscriber | None:
    """faster_whisper 可 import 则返回实例，否则 None（语音降级为引导回执）。"""
    try:
        import faster_whisper  # noqa: F401 存在性探测，构造仍延迟
    except ImportError:
        return None
    return WhisperTranscriber(model_name or "medium")
