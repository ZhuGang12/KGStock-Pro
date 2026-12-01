import logging
import os
from typing import Any, Optional

from langchain_anthropic import ChatAnthropic

from .base_client import BaseLLMClient, normalize_content, warn_if_truncated
from .validators import validate_model

logger = logging.getLogger(__name__)

_PASSTHROUGH_KWARGS = (
    "timeout", "max_retries", "api_key", "max_tokens",
    "callbacks", "http_client", "http_async_client", "effort",
)

_THIRD_PARTY_DEFAULT_MAX_TOKENS = 8192


class NormalizedChatAnthropic(ChatAnthropic):
    """ChatAnthropic with normalized content output.

    Claude models with extended thinking or tool use return content as a
    list of typed blocks. This normalizes to string for consistent
    downstream handling.
    """

    def invoke(self, input, config=None, **kwargs):
        response = super().invoke(input, config, **kwargs)
        warn_if_truncated(response, self.model)
        return normalize_content(response)


class AnthropicClient(BaseLLMClient):
    """Client for Anthropic Claude models."""

    def __init__(self, model: str, base_url: Optional[str] = None, **kwargs):
        super().__init__(model, base_url, **kwargs)

    def get_llm(self) -> Any:
        """Return configured ChatAnthropic instance."""
        self.warn_if_unknown_model()
        llm_kwargs = {"model": self.model}

        base_url = self.base_url or os.environ.get("ANTHROPIC_BASE_URL")
        if base_url:
            llm_kwargs["base_url"] = base_url

        if not base_url and not self.model.lower().startswith("claude"):
            raise RuntimeError(
                f"模型 `{self.model}` 不是 Claude 模型，但没有配置 API 端点，"
                f"请求会被发到 Anthropic 官方（api.anthropic.com）并以 "
                f"401 invalid x-api-key 失败。\n"
                f"用 Kimi 等 Anthropic 兼容服务时，请同时给出端点和 key：\n"
                f"  · config 里设 `backend_url`（Web 侧栏是「API Base URL」），"
                f"或设环境变量 ANTHROPIC_BASE_URL\n"
                f"    例：backend_url=\"https://api.kimi.com/coding/\"\n"
                f"  · 把该服务的 token 设成 ANTHROPIC_API_KEY\n"
                f"    （注意：ANTHROPIC_AUTH_TOKEN 是 Claude Code CLI 的写法，"
                f"本项目走 langchain，只认 ANTHROPIC_API_KEY）"
            )

        for key in _PASSTHROUGH_KWARGS:
            if key in self.kwargs:
                llm_kwargs[key] = self.kwargs[key]

        if llm_kwargs.get("max_tokens") is None and not self.model.lower().startswith("claude"):
            llm_kwargs["max_tokens"] = _THIRD_PARTY_DEFAULT_MAX_TOKENS
            logger.info(
                "模型 %s 不在已知 Claude 模型列表内，max_tokens 默认设为 %d "
                "（否则会被截断在更小的兜底值上）。需要更长的报告就在 config 里"
                "显式设置 `max_tokens`。",
                self.model, _THIRD_PARTY_DEFAULT_MAX_TOKENS,
            )

        return NormalizedChatAnthropic(**llm_kwargs)

    def validate_model(self) -> bool:
        """Validate model for Anthropic."""
        return validate_model("anthropic", self.model)
