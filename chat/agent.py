# -*- coding: utf-8 -*-
"""ChatAgent：bind_tools 手写 ReAct 循环，向 UI 吐事件流。

事件协议（UI 按 type 渲染）：
    usage       {"type","input_tokens","output_tokens","context_used","context_limit",
                 "total_tokens","percent","estimated"}
                 每次模型调用后实时吐一条：context_used≈下一次请求的上下文规模（最近一次
                 input+output），provider 没回 usage 时按字符估算并置 estimated=True
    reasoning   {"type","text"}                模型在调用工具前输出的思考/说明
    tool_call   {"type","name","args"}         即将执行的工具
    tool_result {"type","name","preview"}      工具结果前 2000 字
    error       {"type","name","text"}         工具抛异常（同时以 [工具错误] 回给模型）
    answer      {"type","text","turn_seconds","total_seconds"}
                最终回答；turn_seconds 本轮耗时、total_seconds 本会话累计分析耗时（秒，round 0.1）
    ask_user    {"type","question","options"}
                Agent 向用户提问（options 为 [{label,pros,cons}, ...]，可为空列表）；
                本轮到此结束，下一条用户输入直接作为该问题的工具结果回填。事件不带 timing 字段。
"""
from __future__ import annotations

import json
import os
import time
from typing import Annotated, Iterator

from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.tools import tool

from chat.analyst_tools import current_llm_var
from chat.session import ScreeningSession, current_session_var
from chat.tools import TOOLS

DEFAULT_CONTEXT_LIMIT = 128_000
DEFAULT_MAX_TOOL_ROUNDS = 200


def resolve_max_tool_rounds() -> int:
    """取单回合允许的最大模型调用轮数：非法/缺失一律回默认。"""
    try:
        value = int(os.environ.get("KGSTOCK_CHAT_MAX_TOOL_ROUNDS") or 0)
    except (TypeError, ValueError):
        return DEFAULT_MAX_TOOL_ROUNDS
    return value if value > 0 else DEFAULT_MAX_TOOL_ROUNDS


@tool
def dispatch_subtask(
    task: Annotated[str, "需要独立完成的一个小任务：目标、口径与期望输出都要写清楚（自包含，subagent 看不到本对话历史）"],
) -> str:
    """把一个边界清晰的小任务派发给独立上下文的 subagent 执行。

    subagent 在自己的上下文里调工具完成任务，只把最终结论返回本对话；中间过程用完即弃。
    一次只允许派发一个，必须等它返回后再派发下一个，禁止并行。正常流程由 ReAct 循环
    拦截执行，函数体只是占位。
    """
    return "[placeholder]"


SUBAGENT_TOOLS = [t for t in TOOLS if t.name != "ask_user"]

_SUBAGENT_SYSTEM_TMPL = (
    "你是 KGStock-Pro 主 Agent 派出的子任务执行 Agent（subagent）。\n"
    "规则:\n"
    "1. 你只会收到一个边界明确的小任务，直接调用工具完成它；不得再向用户提问、不得再拆子任务。\n"
    "2. 最后一条回复只输出该任务的结论/数据摘要（供主 Agent 汇总引用），不要寒暄、不要复述任务。\n"
    "3. 数据源返回 [数据源提示]/[工具错误] 时如实写进结论，不得编造数据。\n"
    "4. 分析基准日: {curr}。所有结论以工具返回为准。\n"
    "5. 本地文件工具：可用 list_files/search_files/read_file 读取任意路径文件，write_file/edit_file 仅限项目目录内。\n"
    "用中文输出。"
)

_SYSTEM_TMPL_BASE = (
    "你是 KGStock-Pro 的 A 股对话式选股助手，通过工具在全市场范围内为用户层层筛选/排序。\n"
    "规则:\n"
    "1. 全市场初筛必须用 screen_market；用户追问「在刚才结果里再筛/换个排序」必须用 "
    "refine_current（不要重跑全市场）；给个别股票补充深度信息用 get_stock_detail。\n"
    "2. 条件与排序字段可用中文别名（如「市值」「下次解压日期」），工具会映射；字段不确定时先看报错里列出的可用字段。\n"
    "3. nature(企业性质)为启发式近似口径，引用时必须向用户注明。\n"
    "4. 数据源返回 [数据源提示]/[工具错误] 时如实转告用户，不得编造数据。\n"
    "5. 输出正式筛选报告时，结尾提示用户：可保存（缺省 .md，需要 PDF 时会再转 .pdf），"
    "并可继续输入筛选条件或在报告基础上重新排序。\n"
    "6. 分析基准日: {curr}。所有结论以工具返回为准。\n"
    "7. 不确定用户意图、或同一目标有多种可行方案时，必须调用 ask_user 向用户提问；"
    "多方案时用 options_json 逐列各方案优缺点（label/pros/cons），等用户选择后再继续，"
    "不得替用户擅自决定。\n"
    "8. 所有报告/对话文件统一保存到项目的 report\\ 目录：报告气泡下方与侧栏的「保存 .md/.pdf」"
    "按钮点击后即写入该目录。当用户明确要求你在对话过程中自动把报告或对话存成文件时，"
    "**由你亲自调用 save_report**（content 传完整 markdown、title 传文件名），成功后把返回的文件路径"
    "如实告知用户；**保存格式缺省 .md：除非用户特别要求 PDF，一律只存 .md，不要为选格式而提问**；"
    "**保存是本对话的收尾动作，绝不要把它 dispatch_subtask 派给 subagent**（subagent "
    "看不到本对话全文）。用户只是询问如何手动保存时，提示点上述按钮即可、不必调用工具。\n"
    "9. 基本工作规则（任务拆解与 subagent）：把复杂请求拆解成边界清晰的小任务；每个需要"
    "多步取数/大量中间结果的小任务，用 dispatch_subtask 派发给独立上下文的 subagent 执行，"
    "任务描述必须自包含（subagent 看不到本对话），主对话只接收其最终结论、不保留中间过程"
    "（用完即释放上下文）。每次只允许派发一个 subagent，必须等它返回后再派发下一个，"
    "禁止并行派发。简单单步请求直接自己调工具完成，无需派发。\n"
    "10. 用户要求分析/使用本地文件（如 report\\ 目录下的报告、filters\\ 下的指令文档）时，"
    "先用 list_files/search_files 定位、read_file 读取全文后再作答或执行；需要修改既有文件"
    "或产出非报告类文件时用 write_file/edit_file，二者只能写项目目录内，越界会失败。"
    "注意：保存「报告/对话记录」仍按规则 8 用 save_report，不要用 write_file。\n"
)

_SYSTEM_TMPL_TAIL = "用中文回答。"

_WIN_RULE_TMPL = (
    "11. 收到以「【Win预测指令】」开头的系统转发指令时，必须按指令先调用 get_win_prediction"
    "（用户未给出代码时先用 ask_user 索要一只 A 股代码或名称，绝不自行猜测），"
    "并把工具返回的 40 档表格完整转述给用户，不得省略档位、不得编造数字，"
    "转述时必须保留表格里 ★ 档位标记与方向概率前的 ↑/↓ 箭头。\n"
)

_ANALYST_RULE_TMPL = (
    "12. 用户要求分析单只 A 股并指明方向（如「技术分析002008」）时，必须调用 run_analysts"
    "（roles 传对应英文名，多个用逗号分隔，全部传 all；可选方向：market 技术 / social 情绪 / "
    "news 新闻 / fundamentals 基本面 / policy 政策 / institutional 机构资金 / lockup 解禁）；"
    "未指明方向时，必须先调用 ask_user 列出以上 7 个分析师方向"
    "（options_json 逐列各方向要点），等用户回答一个/多个/全部后再调用 run_analysts，"
    "不得替用户擅自决定、不得不经该工具自行撰写「分析师报告」。工具返回的报告要全文转述，"
    "并按规则 5 提示可保存（缺省 .md）。\n"
)

_SYSTEM_TMPL = _SYSTEM_TMPL_BASE + _WIN_RULE_TMPL + _ANALYST_RULE_TMPL + _SYSTEM_TMPL_TAIL


def _estimate_tokens(text: str) -> int:
    """provider 没回 usage 时的粗估：CJK 字符 ≈1 token/字，其余 4 字符 ≈1 token。"""
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    return cjk + max(0, (len(text) - cjk + 3) // 4)


class ChatAgent:
    def __init__(
        self,
        llm,
        session: ScreeningSession,
        curr_date: str | None = None,
        *,
        tools: list | None = None,
        system: str | None = None,
        context_limit: int = DEFAULT_CONTEXT_LIMIT,
    ) -> None:
        self.llm = llm
        self.session = session
        self.curr_date = curr_date
        self.context_limit = int(context_limit) if context_limit else DEFAULT_CONTEXT_LIMIT
        self.tools = list(tools) if tools is not None else [*TOOLS, dispatch_subtask]
        self.bound = llm.bind_tools(self.tools)
        self._by_name = {t.name: t for t in self.tools}
        self.max_tool_rounds = resolve_max_tool_rounds()
        self.total_elapsed_seconds: float = 0.0
        self.total_tokens: int = 0
        self._subagent_running = False
        self._pending_ask: dict | None = None
        self.messages = [
            SystemMessage(
                content=(system or _SYSTEM_TMPL).format(curr=curr_date or "今日（实时）")
            )
        ]

    def _usage_event(self, ai) -> dict:
        """从 AIMessage.usage_metadata 提取上下文用量；缺失时按消息文本字符估算。"""
        meta = getattr(ai, "usage_metadata", None) or {}
        input_tokens = int(meta.get("input_tokens") or 0)
        output_tokens = int(meta.get("output_tokens") or 0)
        estimated = not (input_tokens or output_tokens)
        if estimated:
            input_text = "\n".join(str(m.content) for m in self.messages[:-1])
            input_tokens = _estimate_tokens(input_text)
            output_tokens = _estimate_tokens(str(ai.content or ""))
        used = input_tokens + output_tokens
        self.total_tokens += used
        return {
            "type": "usage",
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "context_used": used,
            "context_limit": self.context_limit,
            "total_tokens": self.total_tokens,
            "percent": round(used / self.context_limit * 100, 2) if self.context_limit else 0.0,
            "estimated": estimated,
        }

    def _run_subagent(self, task: str, control=None) -> str:
        """全新上下文跑一个子任务：中间消息随对象丢弃，只把最终结论交回主对话。

        control 透传：父回合中止/暂停时，subagent 在自家安全点同样停。"""
        sub = ChatAgent(
            self.llm,
            self.session,
            self.curr_date,
            tools=SUBAGENT_TOOLS,

            system=_SUBAGENT_SYSTEM_TMPL,
            context_limit=self.context_limit,
        )
        final = ""
        for ev in sub.run(task, control=control):
            if ev.get("type") == "answer" and ev.get("text"):
                final = str(ev["text"])
        return final or "[subagent 未产出结论]"

    @staticmethod
    def _parse_options(options_json) -> tuple[list[dict], str]:
        """options_json → [{label,pros,cons}]；非合法 JSON 数组返回 ([], 错误信息)。"""
        if not options_json:
            return [], ""
        try:
            parsed = json.loads(options_json) if isinstance(options_json, str) else options_json
        except (TypeError, ValueError) as exc:
            return [], str(exc)
        if not isinstance(parsed, list):
            return [], "不是 JSON 数组"
        options = []
        for item in parsed:
            if isinstance(item, dict):
                options.append({
                    "label": str(item.get("label") or ""),
                    "pros": str(item.get("pros") or ""),
                    "cons": str(item.get("cons") or ""),
                })
        return options, ""

    def _answer_event(self, text: str, started_at: float) -> dict:
        turn_seconds = time.perf_counter() - started_at
        self.total_elapsed_seconds += turn_seconds
        return {
            "type": "answer",
            "text": text,
            "turn_seconds": round(turn_seconds, 1),
            "total_seconds": round(self.total_elapsed_seconds, 1),
        }

    def _repair_orphaned_tool_calls(self) -> None:
        """中断弃养修复（合并前终审 Important 1）。

        run() 里 `yield {"type": "tool_call"}` 发生在对应 ToolMessage append 之前；
        Streamlit 控制流异常（RerunException 等继承 BaseException，罩在 ui._run_turn
        的 except Exception 之外）可在 yield 处打断消费循环、弃养生成器，messages 便以
        带 tool_calls 但无回执的 AI 消息结尾——之后每轮请求都会被 OpenAI/Anthropic 400 拒绝。
        占位回执必须**紧随其孤儿 AI 消息**（API 要求 tool 结果紧跟对应 assistant.tool_calls，
        append 到末尾会排到 HumanMessage 之后、语义错误），内容沿用 [已跳过] 风格。
        """
        receipted = {
            str(getattr(m, "tool_call_id", "") or "")
            for m in self.messages
            if isinstance(m, ToolMessage)
        }
        repaired: list = []
        inserted = False
        for msg in self.messages:
            repaired.append(msg)
            if not isinstance(msg, AIMessage):
                continue
            for tc in getattr(msg, "tool_calls", None) or []:
                tc_id = str(tc.get("id") or "")
                if tc_id and tc_id not in receipted:
                    receipted.add(tc_id)
                    repaired.append(
                        ToolMessage(
                            content=(
                                f"[已跳过] 上一轮在该工具回执前被中断（如页面重新运行），"
                                f"未执行或未取得 {tc.get('name')} 的结果。"
                            ),
                            tool_call_id=tc_id,
                        )
                    )
                    inserted = True
        if inserted:
            self.messages = repaired

    def finalize_interrupted(self) -> None:
        """中止收尾：先给 ask_user 待答状态补「已中止」占位回执（其回执位
        本留给用户下一条输入，中止后不会再有），再做通用的孤儿 tool_calls 修复。"""
        pending = self._pending_ask
        if pending:
            self._pending_ask = None
            self.messages.append(
                ToolMessage(
                    content="[已中止] 用户中止了执行。",
                    tool_call_id=str(pending.get("tool_call_id") or ""),
                )
            )
        self._repair_orphaned_tool_calls()

    def continue_run(self, control=None) -> Iterator[dict]:
        """`/continue`：修复上次中止的残局后，以系统指令要求模型从中断处续跑。"""
        self.finalize_interrupted()
        self.messages.append(
            HumanMessage(content="[系统] 上次执行被用户中止，请从中断处继续，勿重跑已完成步骤。")
        )
        yield from self._run_core(control)

    def run(self, user_msg: str, control=None) -> Iterator[dict]:
        pending = self._pending_ask
        if pending:
            self._pending_ask = None
            self.messages.append(
                ToolMessage(content=user_msg, tool_call_id=str(pending.get("tool_call_id") or ""))
            )
        self._repair_orphaned_tool_calls()
        if not pending:
            self.messages.append(HumanMessage(content=user_msg))
        yield from self._run_core(control)

    def _run_core(self, control=None) -> Iterator[dict]:
        """ReAct 主循环。control 非空时在两类安全点检查中断：每轮 invoke 前、
        每个 tool_call 执行前；暂停在闸口阻塞等 resume，中止则发 interrupted 事件收尾。"""
        started_at = time.perf_counter()
        token = current_session_var.set(self.session)
        llm_token = current_llm_var.set(self.llm)
        try:
            for _ in range(self.max_tool_rounds):
                if control is not None:
                    control.gate()
                    if control.aborted():
                        yield {"type": "interrupted", "reason": "abort"}
                        return
                ai = self.bound.invoke(self.messages)
                self.messages.append(ai)
                yield self._usage_event(ai)
                tool_calls = getattr(ai, "tool_calls", None) or []
                if not tool_calls:
                    yield self._answer_event(str(ai.content or ""), started_at)
                    return
                text = str(ai.content or "").strip()
                if text:
                    yield {"type": "reasoning", "text": text}
                dispatched_this_round = False
                for idx, tc in enumerate(tool_calls):
                    name = str(tc.get("name") or "")
                    args = tc.get("args") or {}
                    if control is not None:
                        control.gate()
                        if control.aborted():
                            yield {"type": "interrupted", "reason": "abort"}
                            return
                    if name == "ask_user":
                        options, err = self._parse_options(args.get("options_json"))
                        question = str(args.get("question") or "")
                        if err:
                            question = f"{question}\n（方案选项 JSON 解析失败，原文供参考：{args.get('options_json')}）"
                        for later in tool_calls[idx + 1:]:
                            self.messages.append(
                                ToolMessage(
                                    content=f"[已跳过] 用户正在确认更早的问题，本轮未执行 {later.get('name')}。",
                                    tool_call_id=str(later.get("id") or ""),
                                )
                            )
                        self._pending_ask = {
                            "tool_call_id": str(tc.get("id") or ""),
                            "question": question,
                        }
                        self.total_elapsed_seconds += time.perf_counter() - started_at
                        yield {"type": "ask_user", "question": question, "options": options}
                        return
                    if name == "dispatch_subtask":
                        yield {"type": "tool_call", "name": name, "args": args}
                        task = str(args.get("task") or "").strip()
                        if not task:
                            result = "[工具错误] dispatch_subtask 需要非空 task。"
                        elif self._subagent_running or dispatched_this_round:
                            result = (
                                "[已拒绝] 同一时间只允许运行一个 subagent："
                                "请等当前 subagent 返回后再派发下一个，禁止并行派发。"
                            )
                        else:
                            self._subagent_running = True
                            try:
                                result = self._run_subagent(task, control)
                            except Exception as exc:  # noqa: BLE001 subagent 崩溃回错误串
                                result = f"[工具错误] subagent 执行失败: {exc}"
                            finally:
                                self._subagent_running = False
                            dispatched_this_round = True
                        self.messages.append(
                            ToolMessage(content=result, tool_call_id=str(tc.get("id") or ""))
                        )
                        yield {"type": "tool_result", "name": name, "preview": result[:2000]}
                        continue
                    yield {"type": "tool_call", "name": name, "args": args}
                    tool_obj = self._by_name.get(name)
                    if tool_obj is None:
                        result = f"[工具错误] 未知工具 {name!r}"
                        yield {"type": "error", "name": name, "text": result}
                    else:
                        try:
                            result = str(tool_obj.invoke(args))
                        except Exception as exc:  # noqa: BLE001 工具异常回给模型继续处理
                            result = f"[工具错误] {exc}"
                            yield {"type": "error", "name": name, "text": str(exc)}
                    self.messages.append(
                        ToolMessage(content=result, tool_call_id=str(tc.get("id") or ""))
                    )
                    yield {"type": "tool_result", "name": name, "preview": result[:2000]}
            if control is not None and control.aborted():
                yield {"type": "interrupted", "reason": "abort"}
                return
            yield self._answer_event(
                f"已达到单回合最大工具调用轮数（{self.max_tool_rounds}）。已取得的筛选结果仍保留在"
                "本会话中，可换个说法继续追问、把大任务拆小，或用环境变量 "
                "KGSTOCK_CHAT_MAX_TOOL_ROUNDS 调大轮数上限。", started_at
            )
        finally:
            current_llm_var.reset(llm_token)
            current_session_var.reset(token)
