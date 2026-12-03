"""Shared model catalog for CLI selections and validation."""

from __future__ import annotations

from typing import Dict, List, Tuple

ModelOption = Tuple[str, str]
ProviderModeOptions = Dict[str, Dict[str, List[ModelOption]]]


MODEL_OPTIONS: ProviderModeOptions = {
    # 2026-12-03 refresh: current public lineups per vendor docs (see KGStock CHANGELOG).
    "openai": {
        "quick": [
            ("GPT-5.4 Mini - Fast, strong coding and tool use", "gpt-5.4-mini"),
            ("GPT-5.4 Nano - Cheapest, high-volume tasks", "gpt-5.4-nano"),
            ("Custom model ID", "custom"),
        ],
        "deep": [
            ("GPT-6 Astra - Latest frontier, agentic coding, 1M ctx", "gpt-6-astra"),
            ("GPT-5.6 Sol - Previous-gen flagship, 1M ctx", "gpt-5.6-sol"),
            ("GPT-5.4 Pro - Most capable 5.4, expensive ($30/$180 per 1M tokens)", "gpt-5.4-pro"),
            ("Custom model ID", "custom"),
        ],
    },
    "anthropic": {
        "quick": [
            ("Claude Sonnet 5.5 - Best speed and intelligence balance", "claude-sonnet-5-5"),
            ("Claude Haiku 4.5 - Fast, near-instant responses", "claude-haiku-4-5"),
            ("Custom model ID", "custom"),
        ],
        "deep": [
            ("Claude Opus 5.5 - Latest flagship ($4/$20 per 1M, 1M ctx)", "claude-opus-5-5"),
            ("Claude Opus 5 - Previous Opus flagship", "claude-opus-5"),
            ("Claude Sonnet 4.6 - Prior-gen sonnet, stable", "claude-sonnet-4-6"),
            ("Custom model ID", "custom"),
        ],
    },
    "google": {
        "quick": [
            ("Gemini 3.8 Flash - Latest fast tier, 1M ctx", "gemini-3.8-flash"),
            ("Gemini 4 Hydrogen - New-gen entry reasoning, lower cost", "gemini-4-hydrogen"),
            ("Custom model ID", "custom"),
        ],
        "deep": [
            ("Gemini 4 Neon - Newest flagship, top agentic scores (1M ctx)", "gemini-4-neon"),
            ("Gemini 4 Carbon - Flagship workhorse", "gemini-4-carbon"),
            ("Gemini 4 Argon - Flagship variant, long-context strength", "gemini-4-argon"),
            ("Custom model ID", "custom"),
        ],
    },
    "xai": {
        "quick": [
            ("Grok 4.5 - Current flagship, configurable reasoning (500K ctx)", "grok-4.5"),
            ("Custom model ID", "custom"),
        ],
        "deep": [
            ("Grok 4.5 - Current flagship, agentic tool calling", "grok-4.5"),
            ("Custom model ID", "custom"),
        ],
    },
    "deepseek": {
        # Official lineup is now deepseek-flash (V4.1-Flash-1017) + deepseek-v4-pro;
        # legacy names below are still accepted but served by the new models.
        "quick": [
            ("DeepSeek Flash - Current canonical model (V4.1-Flash), 1M ctx", "deepseek-flash"),
            ("Custom model ID", "custom"),
        ],
        "deep": [
            ("DeepSeek V4 Pro - Flagship reasoning (V4-Pro)", "deepseek-v4-pro"),
            ("DeepSeek Flash - Thinking default, up to 384K output", "deepseek-flash"),
            ("DeepSeek V4 Flash - Legacy alias (retired, served by Flash 1017)", "deepseek-v4-flash"),
            ("Custom model ID", "custom"),
        ],
    },
    "qwen": {
        "quick": [
            ("Qwen 3.8 Flash - Latest fast tier", "qwen3.8-flash"),
            ("Qwen 3.7 Plus - Speed/cost balanced", "qwen3.7-plus"),
            ("Custom model ID", "custom"),
        ],
        "deep": [
            ("Qwen4 Max - New-gen flagship for complex reasoning & coding", "qwen4-max"),
            ("Qwen 3.7 Plus - Balanced pro tier", "qwen3.7-plus"),
            ("Custom model ID", "custom"),
        ],
    },
    "glm": {
        "quick": [
            ("GLM-5.3-Flash - Latest fast model", "glm-5.3-flash"),
            ("GLM-5.3 - Latest flagship", "glm-5.3"),
            ("GLM-5", "glm-5"),
            ("GLM-4.7", "glm-4.7"),
            ("Custom model ID", "custom"),
        ],
        "deep": [
            ("GLM-5.3 - Latest flagship model", "glm-5.3"),
            ("GLM-5.2", "glm-5.2"),
            ("GLM-5.1", "glm-5.1"),
            ("GLM-5", "glm-5"),
            ("Custom model ID", "custom"),
        ],
    },
    "kimi": {
        # K2 series retires end of Dec 2026; K3.1 Pro (always-thinking) is current.
        "quick": [
            ("Kimi K3.1 Pro Highspeed - Same intelligence, 2-3x faster", "kimi-k3.1-pro-highspeed"),
            ("Kimi K3 - Previous flagship, 1M ctx", "kimi-k3"),
            ("Custom model ID", "custom"),
        ],
        "deep": [
            ("Kimi K3.1 Pro - Flagship 3T MoE, always-thinking, 1M ctx", "kimi-k3.1-pro"),
            ("Kimi K3 - Previous flagship, 1M ctx", "kimi-k3"),
            ("Custom model ID", "custom"),
        ],
    },
    "minimax": {
        "quick": [
            ("MiniMax-M3.1-Flash - Fast agentic multimodal, 1M ctx", "MiniMax-M3.1-Flash"),
            ("MiniMax-M2.7-highspeed - Prior-gen fast model", "MiniMax-M2.7-highspeed"),
            ("Custom model ID", "custom"),
        ],
        "deep": [
            ("MiniMax-M3 - Flagship agentic/coding, 1M ctx, multimodal", "MiniMax-M3"),
            ("MiniMax-M2.7 - Prior-gen flagship model", "MiniMax-M2.7"),
            ("Custom model ID", "custom"),
        ],
    },
    "ollama": {
        "quick": [
            ("Qwen3:latest (8B, local)", "qwen3:latest"),
            ("GPT-OSS:latest (20B, local)", "gpt-oss:latest"),
            ("GLM-4.7-Flash:latest (30B, local)", "glm-4.7-flash:latest"),
        ],
        "deep": [
            ("GLM-4.7-Flash:latest (30B, local)", "glm-4.7-flash:latest"),
            ("GPT-OSS:latest (20B, local)", "gpt-oss:latest"),
            ("Qwen3:latest (8B, local)", "qwen3:latest"),
        ],
    },
}


def get_model_options(provider: str, mode: str) -> List[ModelOption]:
    """Return shared model options for a provider and selection mode."""
    return MODEL_OPTIONS[provider.lower()][mode]


def get_known_models() -> Dict[str, List[str]]:
    """Build known model names from the shared CLI catalog."""
    return {
        provider: sorted(
            {
                value
                for options in mode_options.values()
                for _, value in options
            }
        )
        for provider, mode_options in MODEL_OPTIONS.items()
    }
