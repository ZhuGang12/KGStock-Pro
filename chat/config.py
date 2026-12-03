# -*- coding: utf-8 -*-
"""KGStock-Pro 对话模块侧栏：只保留大模型连接设置（planning.md 界面第 2 条）。"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

import streamlit as st

from kgstock.llm_clients.model_catalog import MODEL_OPTIONS
from web.components.sidebar import (
    _CUSTOM_MODEL_SENTINEL,
    _PROVIDERS,
    _resolve_model_value,
)

logger = logging.getLogger(__name__)

_PROVIDER_DISPLAY = [name for name, _ in _PROVIDERS]
_PROVIDER_KEYS = [key for _, key in _PROVIDERS]
DEFAULT_PROVIDER = "minimax"
DEFAULT_CONTEXT_WINDOW = 128_000


def app_brand() -> str:
    """当前模式的品牌名：统一返回 KGStock-Pro（合并版对外项目名）。"""
    return "KGStock-Pro"


def resolve_context_window(cfg: dict) -> int:
    """取上下文窗口（tokens）：非法/缺失一律回默认，别让存档里的脏值毁掉用量显示。"""
    try:
        value = int(cfg.get("llm_context_window") or 0)
    except (TypeError, ValueError):
        return DEFAULT_CONTEXT_WINDOW
    return value if value > 0 else DEFAULT_CONTEXT_WINDOW

_API_KEY_HELP = (
    "API Key 通过项目根目录 .env 配置（不经过界面）: OPENAI_API_KEY / DEEPSEEK_API_KEY / "
    "DASHSCOPE_API_KEY / ZHIPU_API_KEY / MOONSHOT_API_KEY / MINIMAX_API_KEY / ANTHROPIC_API_KEY / "
    "OPENROUTER_API_KEY / XAI_API_KEY / OPENAI_COMPATIBLE_API_KEY；"
    "也可用 BACKEND_URL 环境变量设默认 Base URL。"
)


def _config_path() -> Path:
    base = os.environ.get("KGSTOCK_CHAT_CONFIG_FILE") or os.path.join(
        os.path.expanduser("~"), ".kgstock-chat", "llm_config.json"
    )
    return Path(base).expanduser()


def load_saved_config() -> dict:
    try:
        cfg = json.loads(_config_path().read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}
    if not isinstance(cfg, dict):
        return {}
    if cfg.get("llm_provider") not in _PROVIDER_KEYS:
        cfg["llm_provider"] = DEFAULT_PROVIDER
    return cfg


def save_config(cfg: dict) -> None:
    path = _config_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as exc:
        logger.warning("chat LLM 配置持久化失败: %s", exc)


def validate_chat_model(cfg: dict) -> str | None:
    """拦住「模型 ID 没填」，别让它变成服务端的一句 400。"""
    model = str(cfg.get("chat_model") or "").strip()
    if not model or model == _CUSTOM_MODEL_SENTINEL:
        return "模型 ID 没填。请在侧栏填上该供应商实际支持的模型 ID。"
    return None


def _seed_model_index(saved_provider: str, saved_model: str, provider: str, values: list[str]) -> int:
    """把存档模型 ID 翻回下拉索引：同供应商命中候选选该项，未命中但有 Custom 选 Custom，否则首项。"""
    if saved_provider == provider and saved_model:
        if saved_model in values:
            return values.index(saved_model)
        if _CUSTOM_MODEL_SENTINEL in values:
            return values.index(_CUSTOM_MODEL_SENTINEL)
    return 0


def _sync_model_with_provider() -> None:
    """换供应商时把模型下拉重置到第一项（该供应商默认型号）。"""
    st.session_state["chat_model_idx"] = 0


def render_llm_config() -> dict:
    """渲染侧栏大模型连接设置，返回 {llm_provider, chat_model, llm_base_url}。"""
    saved = load_saved_config()

    st.markdown("#### 🤖 大模型连接")
    try:
        provider_idx = _PROVIDER_KEYS.index(saved.get("llm_provider", DEFAULT_PROVIDER))
    except ValueError:
        provider_idx = _PROVIDER_KEYS.index(DEFAULT_PROVIDER)
    provider_label = st.selectbox(
        "模型供应商", _PROVIDER_DISPLAY, index=provider_idx, key="chat_provider_idx",
        on_change=_sync_model_with_provider,
    )
    provider = _PROVIDER_KEYS[_PROVIDER_DISPLAY.index(provider_label)]

    # 渲染前用上次存档的 ID 播种 widget 键：命中当前供应商候选 → 选中该项；
    # 未命中的存档 ID（用户手填过）→ 落到「Custom model ID」并预填。
    saved_model = str(saved.get("chat_model") or "").strip()
    if saved_model and "custom_chat_model" not in st.session_state:
        st.session_state["custom_chat_model"] = saved_model
    options = MODEL_OPTIONS.get(provider)
    if options:
        quick_options = options["quick"]
        labels = [label for label, _ in quick_options]
        values = [value for _, value in quick_options]
        if "chat_model_idx" not in st.session_state:
            st.session_state["chat_model_idx"] = _seed_model_index(
                str(saved.get("llm_provider") or ""), saved_model, provider, values
            )
        selected = st.selectbox(
            "模型",
            range(len(quick_options)),
            format_func=lambda i: labels[i],
            key="chat_model_idx",
            help="所选供应商的候选模型；没有合适的选「Custom model ID」再手动填写",
        )
        model = _resolve_model_value(values[selected], "custom_chat_model", "模型 ID")
    else:
        model = st.text_input(
            "自定义模型 ID",
            key="custom_chat_model",
            placeholder="填该供应商实际支持的模型 ID，例: deepseek-v4-pro",
        ).strip()

    base_url = st.text_input(
        "API Base URL（可选）",
        key="llm_base_url",
        value=saved.get("llm_base_url", ""),
        placeholder="留空用供应商默认端点，或填 OPENAI_COMPATIBLE 自建代理地址",
    )
    st.caption(_API_KEY_HELP)

    cfg = {
        "llm_provider": provider,
        "chat_model": model,
        "llm_base_url": (base_url or "").strip(),
    }
    save_config(cfg)
    return cfg
