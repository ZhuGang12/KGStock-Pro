
import logging

logger = logging.getLogger(__name__)

DEPRECATED_MODULES: frozenset = frozenset({"hot_money"})

ANALYST_MODULES: tuple = (
    "market",
    "social",
    "news",
    "fundamentals",
    "industry",
    "policy",
    "institutional",
    "lockup",
)

DEBATE_MODULES: tuple = ("debate", "risk")

_DEBATE_STAGE_IDS = {
    "debate": ("debate", "trader"),
    "risk": ("risk", "pm"),
}


def default_modules() -> dict:
    return {name: True for name in ANALYST_MODULES + DEBATE_MODULES}


def has_deprecated_modules(modules) -> bool:
    if not modules:
        return False
    return bool(set(modules) & DEPRECATED_MODULES)


def resume_needs_invalidation(*, fresh, modules, has_deprecated, checkpoint_exists) -> bool:
    if fresh:
        return False
    if has_deprecated:
        return True
    return bool(not modules and checkpoint_exists)


def normalize_modules(modules) -> dict:
    if modules is None:
        return default_modules()

    deprecated = sorted(set(modules) & DEPRECATED_MODULES)
    if deprecated:
        logger.info(
            "modules: 忽略已下线模块的旧键 %s（丢弃即全丢，不回传布尔）",
            ", ".join(deprecated),
        )
        modules = {k: v for k, v in modules.items() if k not in DEPRECATED_MODULES}

    known = set(ANALYST_MODULES + DEBATE_MODULES)
    unknown = sorted(set(modules) - known)
    if unknown:
        raise ValueError(
            f"modules 里有无法识别的模块名：{unknown}。"
            f"合法模块：{', '.join(sorted(known))}。"
        )

    normalized = {name: bool(modules.get(name, True)) for name in ANALYST_MODULES + DEBATE_MODULES}
    if normalized["risk"] and not normalized["debate"]:
        raise ValueError(
            "风控评估依赖多空辩论：风控三方辩手辩论的是交易员计划，"
            "而交易员出自多空辩论组，单独开风控会产出没有输入的空辩论。"
            "请同时勾选多空辩论，或取消勾选风控评估。"
        )
    return normalized


def selected_stage_ids(modules: dict) -> list:
    stages = []
    for name in ANALYST_MODULES:
        if modules[name]:
            stages.append(name)
    stages.append("quality_gate")
    for name in DEBATE_MODULES:
        if modules[name]:
            stages.extend(_DEBATE_STAGE_IDS[name])
    return stages
