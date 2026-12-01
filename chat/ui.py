# -*- coding: utf-8 -*-
"""KGStock-Pro 对话主窗口（kgstockpro-chat 入口，含 /win 单票价格档预测）：标准 Chat Agent 对话模式。

执行模型：普通指令提交后由后台 worker 线程消费 agent 事件流，页面立即返回；
fragment 以 run_every 轮询把实时步骤渲染出来、收尾归档。铁律：只有脚本线程碰
session_state，worker 只读 control、写队列与自写会话文件（单一写者）。
斜杠命令（chat/commands.py）在脚本线程即时执行，零 LLM 调用。
"""
from __future__ import annotations

import hashlib
import queue
import threading
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=True)

import streamlit as st  # noqa: E402

from chat import commands, input_box, store  # noqa: E402
from chat.config import (  # noqa: E402
    app_brand,
    render_llm_config,
    resolve_context_window,
    validate_chat_model,
)
from chat.control import ChatControl  # noqa: E402
from chat.export import (  # noqa: E402
    _DISCLAIMER,
    _options_table,
    chat_log_to_markdown,
    save_chat_log,
    save_markdown,
    save_pdf,
)
from chat.turns import consume_events, event_to_line  # noqa: E402
from chat.win_prompts import build_win_prompt  # noqa: E402

_CSS = """
    <style>
    @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;600;700;900&display=swap');
    #MainMenu,
    footer,
    div[data-testid="stDecoration"],
    div[data-testid="stStatusWidget"],
    div[data-testid="stToolbarActions"],
    div[data-testid="stAppDeployButton"],
    span[data-testid="stMainMenu"] { display: none !important; }
    header[data-testid="stHeader"] {
        background: transparent !important;
        box-shadow: none !important;
    }
    button[data-testid="stExpandSidebarButton"],
    button[data-testid="stSidebarCollapseButton"],
    button[data-testid="collapsedControl"],
    [data-testid="stSidebarCollapsedControl"] {
        display: flex !important;
        visibility: visible !important;
        opacity: 1 !important;
    }
    html, body, [class*="css"] {
        font-family: 'Inter', -apple-system, sans-serif;
    }
    .stApp {
        background: #0a0a0a;
    }
    section[data-testid="stSidebar"] {
        background: #0f0f0f;
        border-right: 1px solid #1a1a1a;
    }
    .stExpander {
        border: 1px solid #222 !important;
        border-radius: 8px !important;
    }
    div[data-testid="stDownloadButton"] button {
        background: #1a1a2e !important;
        border: 1px solid #ff5a1f !important;
        color: #ff5a1f !important;
    }
    input[data-testid="stTextInputRootElement"] input,
    .stTextInput input {
        background: #161616 !important;
        border-color: #2a2a2a !important;
        color: #f5f1eb !important;
    }
    .stTextInput input:focus {
        border-color: #ff5a1f !important;
        box-shadow: 0 0 0 1px #ff5a1f !important;
    }
    </style>
"""

def _welcome_text() -> str:
    return (
        f"## {app_brand()}\n\n"
        "A 股对话式选股 Agent。示例指令：\n\n"
        "- `在所有 A 股中找出民营企业`\n"
        "- `在刚才的结果里筛出下一次解禁日在 3 个月内的，按解禁市值从大到小排序`\n"
        "- `再筛出当前市盈率低于 30、总市值 100~500 亿的`\n\n"
        "首次全市场拉取约需几分钟（当日有缓存）；报告结尾可保存（缺省 .md，需要时可转 .pdf）。\n"
        "输入 `/help` 查看全部命令。"
    )


_now_iso = store.now_iso


def _model_info(cfg: dict) -> dict:
    return {"provider": cfg.get("llm_provider", ""), "chat_model": cfg.get("chat_model", "")}


def _sig(cfg: dict) -> tuple:
    return (cfg["llm_provider"], cfg["chat_model"], cfg.get("llm_base_url") or "")


def _turn_active() -> bool:
    return bool(st.session_state.get("turn"))


def _build_llm(cfg: dict):
    """供应商 → LangChain LLM 的接缝（测试 monkeypatch 此函数即可绕开真实连接）。"""
    from kgstock.llm_clients.factory import create_llm_client

    return create_llm_client(
        provider=cfg["llm_provider"],
        model=cfg["chat_model"],
        base_url=cfg.get("llm_base_url") or None,
    ).get_llm()


def _ensure_state() -> None:
    ss = st.session_state
    ss.setdefault("messages", [])
    if not ss.get("chat_session_id"):
        ss["chat_session_id"] = store.new_session_id()
        ss["chat_created_at"] = _now_iso()


build_record = store.build_record


def _archive_current_session(interrupted: bool = False) -> None:
    """脚本线程存档（无 worker 活跃时）：/clear、换模型、载入前调用。失败静默。

    model 用 `_session_model`（本轮实际驱动模型），不用 `_last_cfg`——后者在换模型 rerun
    里已是新模型，会把旧会话标成别家的模型，污染 `/session` 的「该会话由 X 产生」提示。"""
    ss = st.session_state
    agent = ss.get("agent")
    messages = list(ss.get("messages") or [])
    if agent is None or not any(m.get("role") == "user" for m in messages):
        return
    try:
        store.save_session(build_record(
            agent, ss.get("chat_session_id") or store.new_session_id(),
            ss.get("chat_created_at"), messages,
            dict(ss.get("_session_model") or _model_info(ss.get("_last_cfg") or {})), interrupted,
            pending_ask=getattr(agent, "_pending_ask", None),
        ))
    except Exception:  # noqa: BLE001 存档失败不打断界面操作
        pass


def _tee_events(events, q: queue.Queue):
    """事件流旁路进队列：fragment 靠这个实时渲染推理/工具/数据/错误。

    83fdc38 后台化时漏了这层旁路——consume_events 在 worker 线程内把事件全部
    消化，队列里只剩最后的 done 哨兵，主窗口执行中不再显示任何实时步骤（回归）。"""
    for ev in events or []:
        q.put(ev)
        yield ev


def _run_worker(agent, events_factory, q: queue.Queue, messages_snapshot: list[dict],
                session_id: str, created_at: str | None, model_info: dict,
                report_kind: str = "", keep_pending_continue: bool | None = None) -> None:
    """worker 线程本体（独立函数便于单测）：消费事件 → **先落盘** → 再投 done 哨兵。

    顺序要紧：done 一旦可见，脚本线程的 _finalize_turn 就会动 agent.messages
    （finalize_interrupted），与这里 serialize_messages 并发会撕裂快照。先存后投，
    单一写者且无竞态；刚中止的文件可能带孤儿 tool_calls（ruling c），载入后
    run()/continue_run() 都会先修复，安全。异常收尾一律算 interrupted。"""
    try:
        reply = consume_events(_tee_events(events_factory(), q))
    except Exception as exc:  # noqa: BLE001 LLM/网络异常：转成回答文本，界面永不崩
        reply = {
            "role": "assistant",
            "content": f"[错误] {exc}\n\n请检查侧栏模型连接与 .env 的 API Key。",
            "steps": [],
            "interrupted": True,
        }
    if report_kind:
        reply["report_kind"] = report_kind
    if keep_pending_continue is not None:
        carry = bool(reply.get("interrupted") or keep_pending_continue)
        reply["pending_continue"] = carry
    else:
        carry = bool(reply.get("interrupted"))
    try:
        store.save_session(build_record(
            agent, session_id, created_at,
            [*messages_snapshot, reply],
            model_info, carry,
            pending_ask=getattr(agent, "_pending_ask", None),
        ))
    except Exception:  # noqa: BLE001
        pass
    q.put({"type": "__done__", "reply": reply})


def start_turn(agent, events_factory, model_info: dict | None = None,
               report_kind: str = "", keep_pending_continue: bool | None = None) -> None:
    """起后台 worker：events_factory(control=ChatControl) → 事件流 → consume_events。

    已有回合执行中一律拒绝——同一 agent 被两个循环并发驱动会撕裂 messages（400 毒档）。
    report_kind="win" 标记本轮为 /win 股价预测报告（落盘/重渲染时报告标题随之改）。
    keep_pending_continue=True（/full）：起 worker **前**捕获既有 pending_continue 原值
    下发（保留既有标记、不凭空造 True），成功的 /full 不得抹掉此前中断回合的 /continue 机会。"""
    ss = st.session_state
    if ss.get("turn"):
        return
    keep_value = bool(ss.get("pending_continue")) if keep_pending_continue else None
    control = ChatControl()
    q: queue.Queue = queue.Queue()
    messages_snapshot = list(ss.get("messages") or [])
    session_id = ss.get("chat_session_id") or store.new_session_id()
    created_at = ss.get("chat_created_at")
    info = dict(model_info or {})
    if info:
        ss["_session_model"] = info

    def _pump() -> None:
        _run_worker(agent, lambda: events_factory(control=control), q,
                    messages_snapshot, session_id, created_at, info, report_kind, keep_value)

    thread = threading.Thread(target=_pump, daemon=True)
    thread.start()
    ss["turn"] = {"thread": thread, "queue": q, "control": control}
    ss["_live_lines"] = []
    ss.pop("_live_usage", None)


def apply_input_value(value, control) -> bool:
    """组件回传的 ESC 动作 → ChatControl 置位；返回 True=该值是（或被当作）控制键。

    v2 trigger 单次消费、天然免重放。control=None（无执行中回合）忽略不抛；未知动作
    同样消费掉，绝不让畸形值把主循环带崩。"""
    if not isinstance(value, dict):
        return False
    action = value.get("action")
    if action is None:
        return False
    if control is not None:
        if action == "pause":
            control.request_pause()
        elif action == "resume":
            control.request_resume()
        elif action == "abort":
            control.request_abort()
    return True


def _event_to_line(ev: dict) -> str | None:
    return event_to_line(ev)


def _format_usage(ev: dict) -> str:
    mark = "≈" if ev.get("estimated") else ""
    return f"📊 Context 用量: {mark}{int(ev.get('context_used', 0)):,} tokens"


def _finalize_turn(reply: dict) -> None:
    """done 哨兵收尾（脚本线程）：中止回合先修复孤儿/待答，再入列、置续跑标记。"""
    ss = st.session_state
    agent = ss.get("agent")
    if reply.get("interrupted") and agent is not None:
        agent.finalize_interrupted()
    ss.setdefault("messages", []).append(reply)
    ss["pending_continue"] = bool(reply.get("pending_continue", reply.get("interrupted")))
    ss.pop("turn", None)
    ss.pop("_live_lines", None)
    ss.pop("_live_usage", None)


@st.fragment(run_every=0.4)
def _render_running_fragment() -> None:
    """轮询 worker 队列渲染实时步骤；done 哨兵到达即收尾重绘。"""
    ss = st.session_state
    turn = ss.get("turn")
    if not turn:
        return
    done_reply = None
    while True:
        try:
            ev = turn["queue"].get_nowait()
        except queue.Empty:
            break
        if ev.get("type") == "__done__":
            done_reply = ev.get("reply") or {}
            break
        line = _event_to_line(ev)
        if line:
            ss.setdefault("_live_lines", []).append(line)
        if ev.get("type") == "usage":
            ss["_live_usage"] = {k: v for k, v in ev.items() if k != "type"}
    with st.status("🤔 Agent 工作中…（ESC 暂停 / 再按 ESC 中止）", expanded=True):
        for line in ss.get("_live_lines") or []:
            st.caption(line)
        if ss.get("_live_usage"):
            st.caption(_format_usage(ss["_live_usage"]))
    if done_reply is not None:
        _finalize_turn(done_reply)
        st.rerun()


def agent_from_saved(cfg: dict, record: dict):
    """会话存档 → 可继续对话的 ChatAgent（含结果集恢复，载入后可直接 refine_current）。"""
    from chat.agent import ChatAgent
    from chat.session import ScreeningSession

    session = ScreeningSession()
    df = store.payload_to_df(record.get("session_df"))
    if df is not None:
        session.set_result(df, "载入历史会话")
    session.history = list(record.get("session_history") or [])
    agent = ChatAgent(_build_llm(cfg), session, context_limit=resolve_context_window(cfg))
    saved_messages = record.get("agent_messages") or []
    if saved_messages:
        agent.messages = store.deserialize_messages(saved_messages)
    totals = record.get("totals") or {}
    agent.total_elapsed_seconds = float(totals.get("total_elapsed_seconds") or 0.0)
    agent.total_tokens = int(totals.get("total_tokens") or 0)
    pending_ask = record.get("pending_ask")
    if isinstance(pending_ask, dict) and pending_ask.get("tool_call_id"):
        agent._pending_ask = {"tool_call_id": str(pending_ask["tool_call_id"]),
                              "question": str(pending_ask.get("question") or "")}
    return agent


def dispatch_command(cmd, cfg: dict) -> bool:
    """执行斜杠命令并渲染即时气泡；返回 True=已处理。零 LLM 调用、不抛异常。

    需要整页重绘的命令置 `_needs_rerun`，由 main() 统一 rerun（本函数内不得 st.rerun，
    否则单测无法断言收尾状态）。"""
    ss = st.session_state
    name, arg = cmd.name, cmd.arg

    if name == "":
        with st.chat_message("assistant"):
            st.error(f"未知命令 `{arg}`。输入 `/help` 查看全部命令。")
        return True

    running = _turn_active()
    if running and name in ("clear", "session", "continue", "win", "full"):
        st.info("已有回合执行中：请先按两次 ESC 中止，或等当前回合结束，再使用该命令。")
        return True

    if name == "help":
        with st.chat_message("assistant"):
            st.markdown(commands.HELP_TEXT)
        return True

    if name == "export":
        _render_export(arg, list(ss.get("messages") or []))
        return True

    if name == "clear":
        _archive_current_session()
        ss["messages"] = []
        ss["agent"] = None
        ss.pop("agent_sig", None)
        ss["chat_session_id"] = store.new_session_id()
        ss["chat_created_at"] = _now_iso()
        ss["pending_continue"] = False
        ss["_needs_rerun"] = True
        return True

    if name == "continue":
        agent = ss.get("agent")
        if agent is None or not ss.get("pending_continue"):
            with st.chat_message("assistant"):
                st.caption("`/continue`：没有可继续的中断任务。执行中按 ESC 暂停、再按 ESC 中止后即可续跑。")
            return True
        start_turn(agent, lambda control=None: agent.continue_run(control=control),
                   model_info=_model_info(ss.get("_last_cfg") or cfg))
        ss["pending_continue"] = False
        ss["_needs_rerun"] = True
        return True

    if name == "session":
        _dispatch_session(arg, cfg)
        return True

    if name == "win":
        cfg_err = validate_chat_model(cfg)
        agent = _get_agent(cfg, cfg_err)
        if agent is None:
            st.error(f"无法开始对话: {cfg_err}")
            return True
        raw = f"/{name} {arg}".strip()
        ss.setdefault("messages", []).append({"role": "user", "content": raw})
        prompt = build_win_prompt(arg)
        start_turn(agent, lambda control=None: agent.run(prompt, control=control),
                   model_info=_model_info(ss.get("_last_cfg") or cfg), report_kind="win")
        ss["_needs_rerun"] = True
        return True

    if name == "full":
        from chat import full_runner as fr

        code, ask = fr.parse_target(arg)
        if not code:
            with st.chat_message("assistant"):
                st.info(ask)
            return True
        raw = f"/{name} {arg}".strip()
        ss.setdefault("messages", []).append({"role": "user", "content": raw})
        ss["pending_full"] = {"code": code}
        with st.chat_message("assistant"):
            st.markdown(fr.FULL_WARNING)
        return True

    return True


def _handle_pending_full(prompt: str, cfg: dict) -> bool:
    ss = st.session_state
    pending = ss.get("pending_full")
    if not pending or _turn_active():
        return False
    from chat import full_runner as fr

    kind = fr.classify_reply(prompt)
    code = str(pending.get("code") or "")
    if kind == "confirm":
        if fr.full_run_busy():
            with st.chat_message("assistant"):
                st.info(fr._BUSY_ANSWER)
            return True
        cfg_err = validate_chat_model(cfg)
        agent = _get_agent(cfg, cfg_err)
        if agent is None:
            with st.chat_message("assistant"):
                st.error(f"无法开始对话: {cfg_err}")
            return True
        agent._pending_ask = None
        ss.pop("pending_full", None)
        from kgstock.dataflows import a_stock

        today = str(a_stock._market_today())[:10]
        ss.setdefault("messages", []).append({"role": "user", "content": prompt})
        start_turn(agent, lambda control=None: fr.stream_full_events(code, today, cfg, control),
                   model_info=_model_info(cfg), report_kind="full", keep_pending_continue=True)
        st.rerun()
        return True
    if kind == "cancel":
        ss.pop("pending_full", None)
        with st.chat_message("assistant"):
            st.info(f"ℹ️ 已取消对 {code} 的全面评估，需要请重新 `/full <代码或名称>`。")
        return True
    ss.pop("pending_full", None)
    with st.chat_message("assistant"):
        st.info(f"ℹ️ 已取消待确认的全面评估（{code}），本条消息照常处理。")
    return False


def _session_line(i: int, s: dict) -> str:
    return (
        f"{i}. {'[已中止] ' if s.get('interrupted') else ''}"
        f"{str(s.get('updated_at', ''))[:16].replace('T', ' ')} · "
        f"“{s.get('title') or '无标题'}” · {s.get('n_messages', 0)} 条"
    )


def _load_session_record(sid: str, cfg: dict) -> tuple[bool, str]:
    """载入指定会话存档：先存档当前会话，再切状态。返回 (是否成功, 给人看的一行提示)。"""
    ss = st.session_state
    _archive_current_session()
    record = store.load_session(sid)
    if record is None:
        return False, "该会话文件读取失败（可能已损坏），已跳过。"
    try:
        agent = agent_from_saved(cfg, record)
    except Exception as exc:  # noqa: BLE001 存档坏/依赖异常 → 不载入、不动状态
        return False, f"载入失败：{str(exc)[:160]}"
    notice = ""
    saved_model = record.get("model") or {}
    if saved_model and saved_model.get("chat_model") and _model_info(cfg) != {
        "provider": saved_model.get("provider", ""), "chat_model": saved_model.get("chat_model", "")
    }:
        notice = (f"⚠️ 该会话由 {saved_model.get('provider')}/{saved_model.get('chat_model')} 产生，"
                  "将以侧栏当前模型继续。")
    ss["agent"] = agent
    ss["_session_model"] = _model_info(cfg)
    ss["agent_sig"] = _sig(cfg)
    ss["messages"] = list(record.get("messages_ui") or [])
    ss["chat_session_id"] = sid
    ss["chat_created_at"] = record.get("created_at") or _now_iso()
    ss["pending_continue"] = bool(record.get("interrupted"))
    notice += (f"已载入会话：“{record.get('title', '')}”。"
               + ("该回合曾被中止，可用 `/continue` 续跑。" if record.get("interrupted") else ""))
    return True, notice


def _dispatch_session(arg: str, cfg: dict) -> None:
    ss = st.session_state
    ss.pop("session_picker", None)
    with st.chat_message("assistant"):
        if not arg:
            sessions = store.list_sessions()[:10]
            if not sessions:
                ss.pop("session_listing", None)
                ss["_session_notice"] = "暂无历史会话：每轮结束会自动存档到 ~/.kgstock-chat/sessions/。"
                ss["_needs_rerun"] = True
                return
            ss["session_listing"] = {i: s["id"] for i, s in enumerate(sessions, start=1)}
            ss["session_picker"] = {"arg": "", "sessions": sessions}
            ss["_needs_rerun"] = True
            return
        if arg.isdigit():
            sid = (ss.get("session_listing") or {}).get(int(arg))
            if not sid:
                st.caption(f"编号 {arg} 不在最近一次清单里（越界不会被载入）。先 `/session` 看清单。")
                return
            ok, notice = _load_session_record(sid, cfg)
            st.caption(notice)
            if ok:
                ss["_needs_rerun"] = True
            return
        sessions = [s for s in store.list_sessions() if arg in str(s.get("title", ""))][:10]
        if not sessions:
            ss.pop("session_listing", None)
            ss["_session_notice"] = f"没有标题含“{arg}”的历史会话。"
            ss["_needs_rerun"] = True
            return
        ss["session_listing"] = {i: s["id"] for i, s in enumerate(sessions, start=1)}
        ss["session_picker"] = {"arg": arg, "sessions": sessions}
        ss["_needs_rerun"] = True


def _render_session_picker(cfg: dict) -> None:
    ss = st.session_state
    picker = ss.get("session_picker")
    if not picker or not picker.get("sessions"):
        return
    sessions = picker["sessions"]
    arg = str(picker.get("arg") or "")
    head = f"**匹配 {len(sessions)} 个** · 关键词“{arg}”" if arg else "**最近会话**"
    with st.chat_message("assistant"):
        st.markdown(f"{head}（点「载入」即切换，当前会话自动存档）")
        for i, s in enumerate(sessions, start=1):
            cols = st.columns([9, 2])
            cols[0].markdown(_session_line(i, s))
            if not cols[1].button("载入", key=f"sess_load_{s['id']}"):
                continue
            if _turn_active():
                st.info("已有回合执行中：请先中止或等待当前回合结束。")
                return
            ok, notice = _load_session_record(str(s["id"]), cfg)
            if ok:
                ss["_session_notice"] = notice
                ss.pop("session_picker", None)
                st.rerun()
            st.caption(notice)
            return
        if st.button("✕ 关闭", key="sess_picker_close"):
            ss.pop("session_picker", None)
            st.rerun()


def _render_export(arg: str, messages: list[dict]) -> None:
    with st.chat_message("assistant"):
        if arg not in ("md", "pdf"):
            st.caption("`/export` 参数只支持 md / pdf，例：`/export pdf`。")
            return
        title = "聊天记录"
        try:
            if arg == "md":
                path = save_chat_log(messages, title=title)
            else:
                path = save_pdf(chat_log_to_markdown(messages), title=title)
        except Exception as exc:  # noqa: BLE001 导出失败/fpdf2·CJK 字体缺失 → 只提示不崩对话
            st.caption(f"{'PDF' if arg == 'pdf' else '聊天记录'}导出不可用: {str(exc)[:120]}")
            return
        st.caption(f"✅ 已保存到 `{path}`")


def _get_agent(cfg: dict, err: str | None):
    if err:
        return None
    ss = st.session_state
    sig = _sig(cfg)
    window = resolve_context_window(cfg)
    if _turn_active():
        return ss.get("agent")
    if ss.get("agent_sig") == sig and ss.get("agent"):
        ss["agent"].context_limit = window
        return ss["agent"]
    _archive_current_session()
    from chat.agent import ChatAgent
    from chat.session import ScreeningSession

    agent = ChatAgent(_build_llm(cfg), ScreeningSession(), context_limit=window)
    ss["agent"] = agent
    ss["agent_sig"] = sig
    ss["messages"] = []
    ss["chat_session_id"] = store.new_session_id()
    ss["chat_created_at"] = _now_iso()
    ss["pending_continue"] = False
    return agent


def _render_message(msg: dict, last: bool) -> None:
    role = msg.get("role")
    if role == "user":
        with st.chat_message("user"):
            st.markdown(msg["content"])
        return
    with st.chat_message("assistant"):
        steps = msg.get("steps") or []
        if any(s.get("kind") != "ask_user" for s in steps):
            with st.expander("🧠 推理与工具调用过程", expanded=True):
                for step in steps:
                    _render_step(step)
        if msg.get("content"):
            st.markdown(msg["content"])
        if msg.get("usage"):
            st.caption(_format_usage(msg["usage"]))
        if msg.get("asked"):
            ask = msg.get("ask") or {}
            body = f"❓ {ask.get('question', '')}"
            options = ask.get("options") or []
            if options:
                body += f"\n\n{_options_table(options)}"
            st.info(body)
            return
        has_tool_steps = any(
            s.get("kind") in ("tool_call", "error") for s in steps
        )
        if last and (len(msg.get("content", "")) >= 800 or has_tool_steps):
            _render_save_buttons(msg["content"], msg.get("report_kind", ""), msg.get("steps"))


def _render_step(step: dict) -> None:
    kind = step.get("kind")
    if kind == "reasoning":
        st.markdown(step.get("text", ""))
    elif kind == "tool_call":
        args = ", ".join(
            f"{k}={str(v)[:160]}" for k, v in (step.get("args") or {}).items()
        )
        st.code(f"{step.get('name', '')}({args})", language="text")
    elif kind == "tool_result":
        preview = str(step.get("preview", "")).replace("\n", " ")[:2000]
        st.caption(f"✅ `{step.get('name', '')}` → {preview}")
    elif kind == "error":
        st.markdown(f"⚠️ 工具 `{step.get('name', '')}` 出错: {step.get('text', '')}")


def _report_code(report_kind: str, steps: list | None) -> str:  # noqa: ARG001
    raw = ""
    for step in steps or []:
        if step.get("kind") == "tool_call" and step.get("name") in ("get_win_prediction", "full_analysis"):
            raw = str((step.get("args") or {}).get("ticker", "")).strip()
            break
    if not raw:
        df = getattr(getattr(st.session_state.get("agent"), "session", None), "df", None)
        try:
            if df is not None and len(df) > 0 and "code" in df.columns:
                raw = str(df["code"].iloc[0]).strip()
        except Exception:  # noqa: BLE001 结果集形状异常不影响保存，只是文件名少个代码
            raw = ""
    if raw.lower() in ("", "none", "nan"):
        return ""
    try:
        from kgstock.dataflows.a_stock import resolve_ticker

        return resolve_ticker(raw)
    except Exception:  # noqa: BLE001 解析失败（通达信不可达/多义名）回退原始输入进文件名
        return raw


def _report_title(report_kind: str, steps: list | None = None) -> str:
    kind_label = {"win": "股价预测报告", "full": "全面评估报告"}.get(report_kind, "筛选报告")
    code = _report_code(report_kind, steps)
    return f"{kind_label} {code}".rstrip() if code else kind_label


def _render_save_buttons(content: str, report_kind: str = "", steps: list | None = None) -> None:
    tag = hashlib.md5(content.encode("utf-8")).hexdigest()[:10]
    title = _report_title(report_kind, steps)
    body = content if "不构成任何投资建议" in content else content + _DISCLAIMER
    saved = st.session_state.setdefault("_saved_reports", {})
    col1, col2 = st.columns(2)
    with col1:
        if st.button("📥 保存报告 .md → report\\", key=f"sv_md_{tag}"):
            try:
                saved[f"md:{tag}"] = str(save_markdown(body, title=title))
            except Exception as exc:  # noqa: BLE001 落盘失败只提示不崩对话
                st.caption(f"保存 .md 失败: {str(exc)[:120]}")
        if saved.get(f"md:{tag}"):
            st.caption(f"✅ 已保存 `{saved[f'md:{tag}']}`")
    with col2:
        if st.button("📄 保存报告 .pdf → report\\", key=f"sv_pdf_{tag}"):
            try:
                saved[f"pdf:{tag}"] = str(save_pdf(body, title=title))
            except Exception as exc:  # noqa: BLE001 fpdf2/CJK 字体缺失 → 就地提示不崩回答
                st.caption(f"PDF 导出不可用: {str(exc)[:120]}")
        if saved.get(f"pdf:{tag}"):
            st.caption(f"✅ 已保存 `{saved[f'pdf:{tag}']}`")


def _render_save_chat_log_button(messages: list[dict]) -> None:
    """侧栏底部「保存聊天记录 .md」：整段对话（含 steps 过程）落盘到 report\。"""
    if st.sidebar.button("💾 保存聊天记录 .md → report\\", key="sv_chat_log"):
        try:
            path = save_chat_log(messages, title="聊天记录")
        except Exception as exc:  # noqa: BLE001 导出失败只提示不崩对话
            st.sidebar.caption(f"聊天记录导出不可用: {str(exc)[:120]}")
            return
        st.session_state["_saved_chat_log"] = str(path)
    last = st.session_state.get("_saved_chat_log")
    if last:
        st.sidebar.caption(f"✅ 已保存 `{last}`")


def main() -> None:
    st.set_page_config(
        page_title=app_brand(),
        page_icon="💬",
        layout="wide",
        initial_sidebar_state="expanded",
    )
    st.markdown(_CSS, unsafe_allow_html=True)

    with st.sidebar:
        st.markdown(f"### 💬 {app_brand()}")
        st.caption("A 股对话式选股 Agent")
        st.divider()
        cfg = render_llm_config()
    err = validate_chat_model(cfg)
    if err:
        st.sidebar.warning(err)

    _ensure_state()
    notice = st.session_state.pop("_session_notice", None)
    if notice:
        st.caption(notice)
    st.session_state["_last_cfg"] = cfg

    messages = st.session_state["messages"]
    if messages:
        _render_save_chat_log_button(messages)

    if not messages:
        st.markdown(_welcome_text())
    else:
        last_idx = len(messages) - 1
        for i, msg in enumerate(messages):
            _render_message(msg, last=i == last_idx)

    _render_session_picker(cfg)

    turn = st.session_state.get("turn")
    if turn:
        _render_running_fragment()

    messages = st.session_state["messages"]
    if messages and messages[-1].get("asked") and not turn:
        st.caption("直接输入即为对上一个问题的回答…")

    value = input_box.render_chat_input(history=store.load_history(), running=bool(turn))
    if not value:
        return
    if "action" in value:
        apply_input_value(value, (turn or {}).get("control"))
        return
    prompt = str(value.get("text") or "")
    if _handle_pending_full(prompt, cfg):
        return
    cmd = commands.parse(prompt)
    if cmd is not None:
        store.append_history(prompt)
        if dispatch_command(cmd, cfg) and st.session_state.pop("_needs_rerun", False):
            st.rerun()
        return
    if turn or _turn_active():
        st.info("已有回合执行中：按 ESC 暂停（再按 ESC 中止 / Enter 恢复），或等待其完成后再输入。")
        return
    agent = _get_agent(cfg, err)
    if agent is None:
        st.error(f"无法开始对话: {err}")
        return
    store.append_history(prompt)
    st.session_state["messages"].append({"role": "user", "content": prompt})
    start_turn(agent, lambda control=None: agent.run(prompt, control=control),
               model_info=_model_info(cfg))
    st.rerun()


if __name__ == "__main__":
    main()
