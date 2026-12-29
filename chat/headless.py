# -*- coding: utf-8 -*-
from __future__ import annotations

import threading
from pathlib import Path

from chat import commands, export, report_journal, store
from chat.config import load_saved_config, resolve_context_window, validate_chat_model
from chat.control import ChatControl
from chat.session import ScreeningSession
from chat.turns import consume_events

_HELP_FOOTER = (
    "\n\n**遥控桥补充**：`/stop` 中止执行中的回合（等价主窗口的 ESC）；"
    "回合产出的报告文件会自动作为附件发回，无需下载按钮。"
    "审批模式开启时管理员另有 `/approve <码|open_id>`、`/revoke <open_id>`、`/users`。"
    "说「分析某股票」会先回列 7 个分析师方向（技术/新闻舆情与情绪/基本面/行业/政策/机构资金/解禁），"
    "回编号或名称即可，语音同口径。"
    "`/full <代码或名称>` 发全面评估，需回复『确认』开跑（可能超 1 小时）。"
)


def build_llm(cfg: dict):
    from kgstock.llm_clients.factory import create_llm_client

    return create_llm_client(
        provider=cfg["llm_provider"],
        model=cfg["chat_model"],
        base_url=cfg.get("llm_base_url") or None,
    ).get_llm()


class HeadlessRunner:

    def __init__(self, cfg: dict | None = None, build_llm=None, agent_factory=None,
                 event_sink=None) -> None:
        self.cfg = dict(cfg) if cfg is not None else dict(load_saved_config())
        self._build_llm = build_llm or globals()["build_llm"]
        self._agent_factory = agent_factory
        self.event_sink = event_sink
        self.agent = None
        self.messages_ui: list[dict] = []
        self.session_id = store.new_session_id()
        self.created_at = store.now_iso()
        self.pending_continue = False
        self._listing: dict[int, str] = {}
        self._pending_full: dict | None = None
        self._control: ChatControl | None = None
        self._lock = threading.Lock()


    def process(self, text: str, on_event=None) -> tuple[str, list[Path]]:
        with self._lock:
            try:
                if on_event is None:
                    return self._process_locked(text)
                return self._process_locked(text, on_event=on_event)
            except Exception as exc:
                return f"⚠️ 桥接内部错误：{str(exc)[:200]}", []

    def stop_current(self) -> bool:
        control = self._control
        if control is None:
            return False
        control.request_abort()
        return True

    @property
    def model_info(self) -> dict:
        return {
            "provider": str(self.cfg.get("llm_provider") or ""),
            "chat_model": str(self.cfg.get("chat_model") or ""),
        }


    def _process_locked(self, text: str, on_event=None) -> tuple[str, list[Path]]:
        raw = str(text or "").strip()
        if not raw:
            return "", []

        if raw in ("/stop", "停止", "中止"):
            if self.stop_current():
                return "⏹️ 已请求中止当前回合，剩余工具调用将被跳过。", []
            return "当前没有执行中的回合。", []

        if self._pending_full is not None:
            from chat import full_runner as fr

            kind = fr.classify_reply(raw)
            code = str(self._pending_full.get("code") or "")
            if kind == "confirm":
                if fr.full_run_busy():
                    return fr._BUSY_ANSWER, []
                err = validate_chat_model(self.cfg)
                if err:
                    return f"无法开始对话: {err}", []
                agent = self._ensure_agent()
                agent._pending_ask = None
                self._pending_full = None
                from kgstock.dataflows import a_stock

                today = str(a_stock._market_today())[:10]
                return self._turn(
                    lambda a, control: fr.stream_full_events(code, today, self.cfg, control),
                    user_text=raw, on_event=on_event, keep_pending_continue=True,
                )
            self._pending_full = None
            if kind == "cancel":
                return f"ℹ️ 已取消对 {code} 的全面评估，需要请重新 `/full <代码或名称>`。", []
            text, files = self._process_locked(raw, on_event=on_event)
            return f"ℹ️ 已取消待确认的全面评估（{code}），本条消息照常处理。\n\n{text}", files

        cmd = commands.parse(raw)
        if cmd is None:
            return self._turn(lambda agent, control: agent.run(raw, control=control),
                              user_text=raw, on_event=on_event)

        name, arg = cmd.name, cmd.arg
        if name == "":
            return f"未知命令 `{arg}`。输入 `/help` 查看全部命令。", []
        if name == "help":
            return commands.HELP_TEXT + _HELP_FOOTER, []
        if name == "clear":
            self._archive(interrupted=False)
            self.agent = None
            self.messages_ui = []
            self.session_id = store.new_session_id()
            self.created_at = store.now_iso()
            self.pending_continue = False
            self._listing = {}
            return "🆕 已开始新会话（旧会话已自动存档）。", []
        if name == "continue":
            if self.agent is None or not self.pending_continue:
                return ("`/continue`：没有可继续的中断任务。"
                        "回合执行中发 `/stop` 中止后即可续跑。"), []
            self.pending_continue = False
            return self._turn(lambda agent, control: agent.continue_run(control=control),
                              user_text="/continue", on_event=on_event)
        if name == "session":
            return self._session(arg)
        if name == "export":
            return self._export(arg)
        if name == "win":
            from chat.win_prompts import build_win_prompt

            prompt = build_win_prompt(arg)
            return self._turn(lambda a, control: a.run(prompt, control=control),
                              user_text=raw, on_event=on_event)
        if name == "full":
            from chat import full_runner as fr

            code, ask = fr.parse_target(arg)
            if not code:
                return ask, []
            self._pending_full = {"code": code}
            return fr.FULL_WARNING, []
        return f"命令 `/{name}` 暂不支持于遥控桥。输入 `/help` 查看可用命令。", []

    def _session(self, arg: str) -> tuple[str, list[Path]]:
        if not arg:
            sessions = store.list_sessions()[:10]
            if not sessions:
                return "暂无历史会话：每轮结束会自动存档。", []
            self._listing = {i: s["id"] for i, s in enumerate(sessions, start=1)}
            lines = [self._session_line(i, s) for i, s in enumerate(sessions, start=1)]
            return "最近会话：\n" + "\n".join(lines) + "\n\n`/session 编号` 载入。", []
        if arg.isdigit():
            sid = self._listing.get(int(arg))
            if not sid:
                return "请先用 `/session` 看清单，再按编号载入。", []
            return self._load_session(sid)
        sessions = [
            s for s in store.list_sessions()
            if arg in str(s.get("title") or "") or arg in str(s.get("id") or "")
        ][:10]
        if not sessions:
            return f"没有标题含「{arg}」的会话。", []
        self._listing = {i: s["id"] for i, s in enumerate(sessions, start=1)}
        lines = [self._session_line(i, s) for i, s in enumerate(sessions, start=1)]
        return "匹配会话：\n" + "\n".join(lines) + "\n\n`/session 编号` 载入。", []

    @staticmethod
    def _session_line(i: int, s: dict) -> str:
        return (
            f"{i}. {'[已中止] ' if s.get('interrupted') else ''}"
            f"{str(s.get('updated_at', ''))[:16].replace('T', ' ')} · "
            f"“{s.get('title') or '无标题'}” · {s.get('n_messages', 0)} 条"
        )

    def _load_session(self, sid: str) -> tuple[str, list[Path]]:
        self._archive(interrupted=False)
        record = store.load_session(sid)
        if record is None:
            return "该会话文件读取失败（可能已损坏），已跳过。", []
        try:
            agent = self._agent_from_saved(record)
        except Exception as exc:
            return f"载入失败：{str(exc)[:160]}", []
        self.agent = agent
        self.messages_ui = list(record.get("messages_ui") or [])
        self.session_id = sid
        self.created_at = record.get("created_at") or store.now_iso()
        self.pending_continue = bool(record.get("interrupted"))
        self._listing = {}
        return f"已载入会话：“{record.get('title', '')}”。", []

    def _export(self, arg: str) -> tuple[str, list[Path]]:
        if not any(m.get("role") == "user" for m in self.messages_ui):
            return "当前会话还没有内容可导出。", []
        if arg == "pdf":
            path = export.save_pdf(export.chat_log_to_markdown(self.messages_ui), title="chat-log")
        else:
            path = export.save_chat_log(self.messages_ui)
        return f"已导出聊天记录（{path.suffix}）。", [path]


    def _turn(self, events_factory, user_text: str | None, on_event=None, *,
              keep_pending_continue: bool | None = None) -> tuple[str, list[Path]]:
        err = validate_chat_model(self.cfg)
        if err:
            return f"无法开始对话: {err}", []
        agent = self._ensure_agent()
        if user_text is not None:
            self.messages_ui.append({"role": "user", "content": user_text})

        control = ChatControl()
        self._control = control
        fresh: set = set()
        events = events_factory(agent, control)
        if self.event_sink is not None:
            events = self._tee_events(events)
        if on_event is not None:
            events = self._tee_on_event(events, on_event)
        try:
            with report_journal.collecting() as fresh:
                reply = consume_events(events)
        except Exception as exc:
            reply = {
                "role": "assistant",
                "content": f"[错误] {exc}\n\n请检查侧栏模型连接与 .env 的 API Key。",
                "steps": [],
                "interrupted": True,
            }
        finally:
            self._control = None

        interrupted = bool(reply.get("interrupted"))
        if interrupted:
            try:
                agent.finalize_interrupted()
            except Exception:
                pass
        if keep_pending_continue:
            self.pending_continue = interrupted or self.pending_continue
        else:
            self.pending_continue = interrupted

        text = self._reply_to_text(reply)
        self.messages_ui.append({
            "role": "assistant", "content": text, "steps": reply.get("steps") or [],
        })
        self._archive(interrupted=self.pending_continue)

        files = sorted(fresh)
        if files:
            text += f"\n\n📎 本次新增报告文件 {len(files)} 个（见附件）。"
        return text, files

    def _tee_events(self, events):
        for ev in events or []:
            try:
                self.event_sink(ev)
            except Exception:
                pass
            yield ev

    def _tee_on_event(self, events, on_event):
        for ev in events or []:
            try:
                on_event(ev)
            except Exception:
                pass
            yield ev

    @staticmethod
    def _reply_to_text(reply: dict) -> str:
        text = str(reply.get("content") or "")
        ask = reply.get("ask") or {}
        if reply.get("asked"):
            lines = [f"❓ {ask.get('question', '')}"]
            for i, opt in enumerate(ask.get("options") or [], start=1):
                pros = f"（利：{opt.get('pros')}）" if opt.get("pros") else ""
                cons = f"（弊：{opt.get('cons')}）" if opt.get("cons") else ""
                lines.append(f"{i}. {opt.get('label', '')}{pros}{cons}")
            lines.append("\n直接回复选项文字或自定义答案即可。")
            text = (text + "\n\n" if text else "") + "\n".join(lines)
        return text or "（本轮没有文本输出）"


    def _ensure_agent(self):
        if self.agent is None:
            if self._agent_factory is not None:
                self.agent = self._agent_factory(self.cfg)
            else:
                from chat.agent import ChatAgent

                self.agent = ChatAgent(
                    self._build_llm(self.cfg),
                    ScreeningSession(),
                    context_limit=resolve_context_window(self.cfg),
                )
        return self.agent

    def _agent_from_saved(self, record: dict):
        session = ScreeningSession()
        df = store.payload_to_df(record.get("session_df"))
        if df is not None:
            session.set_result(df, "载入历史会话")
        session.history = list(record.get("session_history") or [])
        agent = self._agent_factory(self.cfg) if self._agent_factory is not None else None
        if agent is None:
            from chat.agent import ChatAgent

            agent = ChatAgent(
                self._build_llm(self.cfg), session,
                context_limit=resolve_context_window(self.cfg),
            )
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

    def _archive(self, interrupted: bool) -> None:
        if self.agent is None or not any(m.get("role") == "user" for m in self.messages_ui):
            return
        try:
            store.save_session(store.build_record(
                self.agent, self.session_id, self.created_at,
                list(self.messages_ui), self.model_info, interrupted,
                pending_ask=getattr(self.agent, "_pending_ask", None),
            ))
        except Exception:
            pass
