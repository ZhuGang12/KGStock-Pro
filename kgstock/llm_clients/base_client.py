from abc import ABC, abstractmethod
from typing import Any, Optional
import logging
import warnings

logger = logging.getLogger(__name__)

_TRUNCATION_MARKERS = {
    "stop_reason": {"max_tokens"},
    "finish_reason": {"length", "max_tokens"},
}
_RESPONSES_INCOMPLETE_REASONS = {"max_output_tokens", "max_tokens"}


def _truncation_field(metadata: dict):
    for field, truncated_values in _TRUNCATION_MARKERS.items():
        value = metadata.get(field)
        if isinstance(value, str) and value.strip().lower() in truncated_values:
            return field, value
    if str(metadata.get("status", "")).lower() == "incomplete":
        details = metadata.get("incomplete_details") or {}
        reason = details.get("reason") if isinstance(details, dict) else None
        if isinstance(reason, str) and reason.strip().lower() in _RESPONSES_INCOMPLETE_REASONS:
            return "incomplete_details.reason", reason
    return None


def warn_if_truncated(response, model: str):
    metadata = getattr(response, "response_metadata", None) or {}
    hit = _truncation_field(metadata)
    if hit:
        field, value = hit
        logger.warning(
            "模型 %s 的这次回复因为达到输出上限被截断（%s=%s），报告会缺一截。"
            "请在 config 里调大 `max_tokens`（或设环境变量 "
            "KGSTOCK_MAX_TOKENS），例如 max_tokens=16000。",
            model, field, value,
        )
    return response


def normalize_content(response):
    content = response.content
    if isinstance(content, list):
        texts = [
            item.get("text", "") if isinstance(item, dict) and item.get("type") == "text"
            else item if isinstance(item, str) else ""
            for item in content
        ]
        response.content = "\n".join(t for t in texts if t)
    return response


class BaseLLMClient(ABC):

    def __init__(self, model: str, base_url: Optional[str] = None, **kwargs):
        self.model = model
        self.base_url = base_url
        self.kwargs = kwargs

    def get_provider_name(self) -> str:
        provider = getattr(self, "provider", None)
        if provider:
            return str(provider)
        return self.__class__.__name__.removesuffix("Client").lower()

    def warn_if_unknown_model(self) -> None:
        if self.validate_model():
            return

        warnings.warn(
            (
                f"Model '{self.model}' is not in the known model list for "
                f"provider '{self.get_provider_name()}'. Continuing anyway."
            ),
            RuntimeWarning,
            stacklevel=2,
        )

    @abstractmethod
    def get_llm(self) -> Any:
        pass

    @abstractmethod
    def validate_model(self) -> bool:
        pass
