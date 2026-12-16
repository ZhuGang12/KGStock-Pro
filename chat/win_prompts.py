# -*- coding: utf-8 -*-
from __future__ import annotations


def build_win_prompt(arg: str = "") -> str:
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
