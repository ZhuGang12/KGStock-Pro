# -*- coding: utf-8 -*-
"""/win 斜杠命令的提示词构造器。

纯函数、零 IO。build_win_prompt 把 /win 的参数拼成转发给主 Agent 的中文预测指令：
参数非空→直接对指定标的调 get_win_prediction；为空→指示模型先 ask_user 索要一只
A 股代码或名称，**绝不允许模型自己猜代码**。工具返回的 40 档表格必须完整呈现、
不得省略档位。
"""
from __future__ import annotations


def build_win_prompt(arg: str = "") -> str:
    """把 /win 的参数拼成转发给主 Agent 的单票价格档预测指令。

    返回文本以「【Win预测指令】」开头（agent._SYSTEM_TMPL 规则 11 据此要求模型先调工具再作答）。
    """
    target = str(arg or "").strip()
    if target:
        return (
            "【Win预测指令】用户通过斜杠命令 /win 要求对 "
            f"{target} 做单票价格档预测。必须先调用 get_win_prediction 工具"
            f"（参数 {target}，工具会自动识别中文股票名），并把工具返回的 40 档表格完整呈现给用户，"
            "不得省略档位、不得编造数字；转述时必须保留表格里 ★ 档位标记与方向概率前的 ↑/↓ 箭头。"
            "随后给 2-3 句要点解读。"
        )
    return (
        "【Win预测指令】用户通过斜杠命令 /win 要求做单票价格档预测，但用户未提供股票代码。"
        "必须先用 ask_user 工具请用户提供一只 A 股代码或名称，拿到后调用 get_win_prediction"
        "（参数为用户给出的代码或名称），并把工具返回的 40 档表格完整呈现给用户，"
        "不得省略档位、不得编造数字；转述时必须保留表格里 ★ 档位标记与方向概率前的 ↑/↓ 箭头。"
        "随后给 2-3 句要点解读。绝不允许自己猜代码。"
    )
