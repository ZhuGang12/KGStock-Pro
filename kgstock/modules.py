"""模块分组选择的词汇表与规范化。

三组模块：分析组（7 个分析师，至少勾 1 个）、辩论决策组（多空辩论 + 风控评估，
风控依赖多空）、工具组（数据质量门控，永远执行、不出现在勾选界面里）。

本模块只做纯字典操作，**不得 import web.\\***——kgstock 包不许反向依赖 Web 层；
阶段 id 的顺序与 web/progress.PIPELINE_STAGES 保持一致，由测试锁定。
"""

import logging

logger = logging.getLogger(__name__)

DEPRECATED_MODULES: frozenset = frozenset({"hot_money"})

ANALYST_MODULES: tuple = (
    "market",
    "social",
    "news",
    "fundamentals",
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
    """全部模块开启——与未引入本功能之前的行为完全一致。"""
    return {name: True for name in ANALYST_MODULES + DEBATE_MODULES}


def has_deprecated_modules(modules) -> bool:
    """持久化的原始 modules 字典里是否带已下线模块的旧键（只看键，不看值）。

    断点续跑判定用：旧记录的拓扑必然与新版不同（hot_money 节点在新图里不存在），
    拿旧线程重放等于拿错拓扑。None/空/纯新键都返回 False。
    """
    if not modules:
        return False
    return bool(set(modules) & DEPRECATED_MODULES)


def resume_needs_invalidation(*, fresh, modules, has_deprecated, checkpoint_exists) -> bool:
    """续跑前判定「旧断点必须作废、走全新运行」。"""
    if fresh:
        return False
    if has_deprecated:
        return True
    return bool(not modules and checkpoint_exists)


def normalize_modules(modules) -> dict:
    """把任意部分勾选字典补全为 9 键完整选择（7 分析师 + debate + risk），并校验 risk⇒debate。

    None 表示「用户从未接触过勾选界面」（CLI / 旧调用方），取默认全开。
    未知键当场报错而不是静默忽略——写错 key 的人必须立刻知道配置没生效，
    口径与 trading_graph._build_role_llms 对 role_llms 未知名度的处理一致。
    """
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
    """把模块选择翻成 web 进度阶段 id 列表，顺序与 PIPELINE_STAGES 一致。

    quality_gate（工具组）恒含：它永远执行，且报告恒置末。
    """
    stages = []
    for name in ANALYST_MODULES:
        if modules[name]:
            stages.append(name)
    stages.append("quality_gate")
    for name in DEBATE_MODULES:
        if modules[name]:
            stages.extend(_DEBATE_STAGE_IDS[name])
    return stages
