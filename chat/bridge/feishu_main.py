# -*- coding: utf-8 -*-
from __future__ import annotations

import argparse
import inspect
import json
import logging
import os
import queue
import sys
import threading
import time
from collections import OrderedDict, deque
from pathlib import Path

from dotenv import load_dotenv

from chat import export
from chat.bridge.feishu_channel import FeishuChannel
from chat.bridge.journal import EventJournal
from chat.headless import HeadlessRunner
from chat.turns import event_to_line

logger = logging.getLogger("kgstock.feishu_bridge")

_STOP_WORDS = {"/stop", "停止", "中止"}

_UNSUPPORTED_NOTICE = (
    "🤖 暂不支持该消息类型，请用文字发指令"
    "（也可点输入框旁麦克风用键盘语音输入，发出即文字）。"
)

_AUDIO_NEED_ASR_NOTICE = (
    "🎤 未启用语音识别（安装后重启桥即生效：pip install -e \".[feishu-voice]\"）。"
    "当前请用键盘语音输入或打字发指令。"
)


def _milestone_line(ev: dict) -> str | None:
    etype = ev.get("type")
    if etype == "tool_result" and ev.get("name") == "full_analysis":
        return str(ev.get("preview") or "").strip() or None
    if etype == "error":
        return f"⚠️ 工具 `{ev.get('name')}` 出错: {str(ev.get('text', ''))[:120]}"
    return None


class ProgressReporter:

    MAX_LINES = 8

    def __init__(self, sender: str, send, interval: float,
                 milestones_only: bool = False) -> None:
        self.sender = sender
        self.send = send
        self.interval = float(interval)
        self.milestones_only = milestones_only
        self.sent: list[str] = []
        self.dropped = False
        self._lines: list[str] = []
        self._n = 0
        self._context_used: int | None = None
        self._t0 = time.monotonic()
        self._last_flush = self._t0
        self._slow_limit = max(1.0, float(interval) / 2)
        self._lock = threading.Lock()

    def on_event(self, ev: dict) -> None:
        try:
            with self._lock:
                if ev.get("type") == "usage":
                    self._context_used = int(ev.get("context_used") or 0)
                    return
                line = _milestone_line(ev) if self.milestones_only else event_to_line(ev)
                if not line:
                    return
                self._lines.append(line)
                self._n += 1
                if self.milestones_only or time.monotonic() - self._last_flush >= self.interval:
                    self._flush_locked()
        except Exception:
            logger.debug("进展回调异常", exc_info=True)

    def flush(self, force: bool = False) -> None:
        try:
            with self._lock:
                if force or time.monotonic() - self._last_flush >= self.interval:
                    self._flush_locked()
        except Exception:
            logger.debug("进展 flush 异常", exc_info=True)

    def _flush_locked(self) -> None:
        if self.dropped or not self._lines:
            return
        minutes, seconds = divmod(int(time.monotonic() - self._t0), 60)
        shown = self._lines[-self.MAX_LINES:]
        head = "📌 重要进展" if self.milestones_only else "⏳ 进展"
        parts = [f"{head}（已运行 {minutes:02d}:{seconds:02d}）"]
        if not self.milestones_only and self._n > len(shown):
            parts.append(f"…前共 {self._n} 步")
        parts.extend(shown)
        if self._context_used is not None:
            parts.append(f"· 约 {self._context_used:,} tokens")
        text = "\n".join(parts)
        t_send = time.monotonic()
        try:
            self.send(self.sender, text)
        except Exception as exc:
            logger.warning("进展消息发送失败，本回合停止进展同步：%s", exc)
            self.dropped = True
            return
        took = time.monotonic() - t_send
        if took > self._slow_limit:
            logger.warning("进展消息发送耗时 %.1fs 超阈值，本回合停止进展同步", took)
            self.dropped = True
        self.sent.append(text)
        self._lines = []
        self._last_flush = time.monotonic()


def load_bridge_config(env: dict | None = None) -> dict | None:
    env = os.environ if env is None else env
    app_id = str(env.get("KGSTOCK_FS_APP_ID") or "").strip()
    app_secret = str(env.get("KGSTOCK_FS_APP_SECRET") or "").strip()
    if not app_id or not app_secret:
        return None
    allowed = {
        item.strip()
        for item in str(env.get("KGSTOCK_FS_ALLOWED_OPEN_ID") or "").replace("；", ",").split(",")
        if item.strip()
    }
    admins = {
        item.strip()
        for item in str(env.get("KGSTOCK_FS_ADMIN_OPEN_ID") or "").replace("；", ",").split(",")
        if item.strip()
    }
    ack = str(env.get("KGSTOCK_FS_POLL_ACK") or "1").strip().lower() not in ("0", "off", "false")
    try:
        workers = int(str(env.get("KGSTOCK_FS_WORKERS") or "2").strip())
    except ValueError:
        workers = 2
    workers = min(max(workers, 1), 4)
    progress = str(env.get("KGSTOCK_FS_PROGRESS") or "1").strip().lower() not in ("0", "off", "false")
    sync_reasoning = str(env.get("KGSTOCK_FS_SYNC_REASONING") or "0").strip().lower() not in ("0", "off", "false")
    try:
        progress_interval = int(str(env.get("KGSTOCK_FS_PROGRESS_INTERVAL") or "25").strip())
    except ValueError:
        progress_interval = 25
    progress_interval = min(max(progress_interval, 10), 120)
    return {"app_id": app_id, "app_secret": app_secret,
            "allowed_open_ids": allowed, "admin_open_ids": admins, "ack": ack,
            "workers": workers, "progress": progress, "sync_reasoning": sync_reasoning,
            "progress_interval": progress_interval,
            "asr_model": str(env.get("KGSTOCK_FS_ASR_MODEL") or "medium").strip()}


class BridgeApp:

    _ONLINE_WINDOW = 900

    def __init__(self, channel, runner_factory=None, cfg: dict | None = None,
                 transcriber=None):
        self.channel = channel
        if runner_factory is None:
            from chat.config import load_saved_config

            cfg = cfg if cfg is not None else load_saved_config()
            runner_factory = lambda: HeadlessRunner(cfg=cfg)
        self.runner_factory = runner_factory
        self.transcriber = transcriber
        self.allowed_open_ids: set[str] = set()
        self.admin_open_ids: set[str] = set()
        self.users = None
        self.ack_enabled = True
        self.progress_enabled = True
        self.progress_interval = 25
        self.sync_reasoning = False
        self.journal: EventJournal | None = None
        self.max_runners = 16
        self._runners: OrderedDict[str, object] = OrderedDict()
        self._queues: dict[str, deque] = {}
        self._ready: deque = deque()
        self._qlock = threading.Lock()
        self._qcond = threading.Condition(self._qlock)
        self._asr_inbox: queue.Queue = queue.Queue()
        self._busy_senders: set[str] = set()
        self._started_at = time.time()
        self._last_seen: dict[str, float] = {}
        self._turn_info: dict[str, tuple[float, str]] = {}
        self._seen: deque = deque(maxlen=512)
        self._seen_set: set = set()
        self._workers: list[threading.Thread] = []
        self._asr_worker: threading.Thread | None = None
        self._names: dict[str, str] = {}
        self._name_pending: set[str] = set()
        self._names_inbox: queue.Queue = queue.Queue()
        self._nlock = threading.Lock()
        self._names_worker: threading.Thread | None = None

    def _trace(self, sender: str, dir_: str, kind: str, text: str = "", name: str = "") -> None:
        if self.journal is not None:
            try:
                self.journal.trace(sender, dir_, kind, text, name)
                if kind != "identity" and sender:
                    self._request_name(str(sender))
            except Exception:
                pass


    def _request_name(self, sender: str) -> None:
        if self.journal is None or not getattr(self.journal, "enabled", False):
            return
        with self._nlock:
            if sender in self._names or sender in self._name_pending:
                return
            self._name_pending.add(sender)
        self._names_inbox.put(sender)

    def resolve_name_once(self, timeout: float | None = 0.2) -> bool:
        try:
            if timeout and timeout > 0:
                sender = self._names_inbox.get(timeout=timeout)
            else:
                sender = self._names_inbox.get_nowait()
        except queue.Empty:
            return False
        try:
            getter = getattr(self.channel, "get_user_info", None)
            info = getter(sender) if getter is not None else {}
            name = str((info or {}).get("name") or "").strip()
            avatar = str((info or {}).get("avatar") or "").strip()
            self._names[sender] = name
            if name:
                self._trace(sender, "sys", "identity", name, avatar)
        except Exception as exc:
            logger.warning("用户姓名解析失败 %s：%s（监控面板回退短码；本次运行不再重试）", sender, exc)
            self._names[sender] = ""
        finally:
            with self._nlock:
                self._name_pending.discard(sender)
        return True

    def start_names_worker(self) -> None:
        if self._names_worker is not None:
            return
        self._names_worker = threading.Thread(target=self._names_loop, daemon=True,
                                              name="feishu-names")
        self._names_worker.start()

    def _names_loop(self) -> None:
        while True:
            try:
                self.resolve_name_once(timeout=1.0)
            except Exception:
                logger.exception("姓名解析循环异常")


    def _enqueue(self, sender: str, text: str) -> None:
        with self._qcond:
            q = self._queues.get(sender)
            if q is None:
                q = self._queues[sender] = deque()
                self._ready.append(sender)
            q.append(text)
            self._qcond.notify()

    def _take(self, timeout: float | None):
        deadline = None if not timeout or timeout <= 0 else time.monotonic() + timeout
        with self._qcond:
            while True:
                while self._ready:
                    sender = self._ready.popleft()
                    q = self._queues.get(sender)
                    if not q:
                        continue
                    text = q.popleft()
                    if q:
                        self._ready.append(sender)
                    else:
                        self._queues.pop(sender, None)
                    return sender, text
                if deadline is None:
                    return None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._qcond.wait(remaining)

    def _pending_total(self) -> int:
        with self._qlock:
            return sum(len(q) for q in self._queues.values())


    def runner_for(self, sender: str):
        runner = self._runners.get(sender)
        if runner is None:
            self._evict_runners()
            runner = self.runner_factory()
            self._runners[sender] = runner
        else:
            self._runners.move_to_end(sender)
        return runner

    def _evict_runners(self) -> None:
        while len(self._runners) >= self.max_runners:
            idle = [s for s in self._runners if s not in self._busy_senders]
            if not idle:
                return
            self._runners.pop(idle[0])


    def _admit(self, sender_open_id: str, chat_type: str,
               message_id: str | None) -> tuple[bool, str | None]:
        if message_id:
            if message_id in self._seen_set:
                return False, None
            if len(self._seen) == self._seen.maxlen and message_id not in self._seen_set:
                evicted = self._seen[0]
                self._seen_set.discard(evicted)
            self._seen.append(message_id)
            self._seen_set.add(message_id)

        if chat_type != "p2p":
            self._trace(sender_open_id, "sys", "rejected", f"群聊消息不受理（chat_type={chat_type}）")
            return False, None
        if not self.allowed_open_ids and not self.admin_open_ids:
            notice = (f"🔑 已记录你的 open_id：{sender_open_id}\n"
                      "把它写入项目 .env 的 KGSTOCK_FS_ALLOWED_OPEN_ID 并重启桥即可遥控。")
            print(f"[配对请求] {notice}", flush=True)
            self._trace(sender_open_id, "sys", "rejected", f"配对模式（未执行指令）：{notice}")
            return False, notice
        if sender_open_id in self.allowed_open_ids:
            return True, None
        if self.users is not None and self.users.is_admitted(sender_open_id):
            return True, None
        if self.admin_open_ids:
            self._trace(sender_open_id, "sys", "rejected", "审批模式：未准入，已引导申请")
            return False, self._request_flow(sender_open_id)
        logger.info("忽略白名单外消息: %s", sender_open_id)
        self._trace(sender_open_id, "sys", "rejected", "白名单外消息已忽略")
        return False, None


    def _request_flow(self, sender: str) -> str | None:
        if self.users.recently_requested(sender):
            return None
        code = self.users.request(sender)
        if not code:
            return None
        self._send_text(sender, f"🔑 已向管理员提交你的遥控申请（码 {code}）；"
                                "获批后直接重发刚才的指令即可。")
        for admin in sorted(self.admin_open_ids):
            self._send_text(admin, f"🔑 用户 {sender} 申请使用 KGStock-Pro 遥控。"
                                    f"同意请回复：/approve {code}")
        logger.info("新用户申请准入: %s (码 %s)", sender, code)
        return None

    def _admin_command(self, sender: str, name: str, arg: str) -> str | None:
        name = name.lstrip("/")
        if not self.admin_open_ids or self.users is None:
            return "🚫 审批模式未启用（在 .env 配 KGSTOCK_FS_ADMIN_OPEN_ID 开启）。"
        if sender not in self.admin_open_ids:
            return "🚫 该命令仅管理员可用。"
        if name == "users":
            admitted = [u["open_id"] for u in self.users.admitted_snapshot()]
            lines = [f"👥 已准入 {len(admitted)} 人（另有白名单 {len(self.allowed_open_ids)} 人）"]
            lines += [f"- {oid}" for oid in admitted]
            pending = self.users.pending_snapshot()
            if pending:
                lines.append(f"⏳ 待批 {len(pending)} 个：")
                lines += [f"- /approve {p['code']}（{p['open_id']}，已等 {p['age_minutes']} 分钟）"
                          for p in pending]
            return "\n".join(lines)
        if name == "approve":
            arg = arg.strip()
            if not arg:
                return "用法：`/approve <申请码|open_id>`，先用 /users 看待批清单。"
            if arg.startswith("ou_"):
                oid = arg if self.users.admit(arg) else arg
                self._send_text(oid, "✅ 管理员已对你放行，直接发指令即可。")
                return f"✅ 已准入 {oid}。"
            oid = self.users.approve(arg)
            if oid is None:
                return "❌ 准入失败：申请码无效或已过期，请用 /users 查看待批清单。"
            self._send_text(oid, "✅ 管理员已通过你的遥控申请，直接发指令即可。")
            logger.info("管理员 %s 准入 %s", sender, oid)
            return f"✅ 已准入 {oid}（并已向本人发放行通知）。"
        if name == "revoke":
            arg = arg.strip()
            if self.users.revoke(arg):
                logger.info("管理员 %s 吊销 %s", sender, arg)
                return f"✅ 已吊销 {arg} 的准入（进行中的回合不受影响）。"
            return f"❌ 未吊销：{arg} 不在准入名单。"
        if name == "status":
            return self._status_report()
        return None

    def _status_report(self) -> str:
        now = time.time()
        up = int(now - self._started_at)
        h, rem = divmod(up, 3600)
        m, s = divmod(rem, 60)
        admitted = {u["open_id"] for u in self.users.admitted_snapshot()} if self.users else set()
        known = set(self.allowed_open_ids) | set(self.admin_open_ids) | admitted
        senders = (known | set(self._busy_senders) | set(self._queues)
                   | {o for o, t in self._last_seen.items() if now - t < self._ONLINE_WINDOW})
        lines = [f"📊 桥在线时长 {h:d}:{m:02d}:{s:02d} · 排队 {self._pending_total()} 项 · "
                 f"名单 {len(known)} 人（管理员 {len(self.admin_open_ids)}）"]
        def _act(o: str) -> float:
            turn = self._turn_info.get(o)
            return (turn[0] if turn else 0.0) or self._last_seen.get(o, 0.0)

        online = sorted(senders, key=_act, reverse=True)
        shown = online[:15]
        busy_n = sum(1 for o in senders if o in self._busy_senders)
        lines.append(f"🟢 在线 {len(senders)} 人（执行中 {busy_n}）：")
        for oid in shown:
            who = self._names.get(oid) or f"`…{str(oid)[-6:]}`"
            if oid in self._busy_senders:
                started, snippet = self._turn_info.get(oid, (now, ""))
                run = int(now - started)
                lines.append(f"🔴 {who} 连大模型中（已 {run // 60:02d}:{run % 60:02d}）{snippet}")
            elif oid in self._queues:
                lines.append(f"🟡 {who} 排队中（第 {len(self._queues[oid])} 条待执行）")
            else:
                seen = self._last_seen.get(oid)
                if seen is None:
                    lines.append(f"⚪ {who} 空闲（本次上线后还没来过）")
                else:
                    idle = int(now - seen)
                    lines.append(f"⚪ {who} 空闲（上次活动 {idle // 60:02d}:{idle % 60:02d} 前）")
        if len(online) > len(shown):
            lines.append(f"…另有 {len(online) - len(shown)} 人从略")
        return "\n".join(lines)

    def handle_message(self, sender_open_id: str, chat_type: str, text: str,
                       message_id: str | None = None) -> str | None:
        ok, notice = self._admit(sender_open_id, chat_type, message_id)
        if not ok:
            return notice
        self._last_seen[sender_open_id] = time.time()

        raw = str(text or "").strip()
        if raw in _STOP_WORDS:
            runner = self._runners.get(sender_open_id)
            if runner is not None and runner.stop_current():
                reply = "⏹️ 已请求中止当前回合，剩余工具调用将被跳过。"
            else:
                reply = "当前没有执行中的回合。"
            self._trace(sender_open_id, "in", "stop", raw)
            self._trace(sender_open_id, "out", "ack", reply)
            return reply
        name, _, arg = raw.partition(" ")
        if name in ("/approve", "/revoke", "/users", "/status"):
            self._trace(sender_open_id, "in", "admin_command", raw)
            reply = self._admin_command(sender_open_id, name, arg)
            self._trace(sender_open_id, "out", "admin_reply", reply or "")
            return reply
        if not raw:
            return None

        self._enqueue(sender_open_id, raw)
        self._trace(sender_open_id, "in", "message", raw)
        if self.ack_enabled:
            depth = self._pending_total()
            ack = f"✅ 已收到，{'排队中（全桥还有 ' + str(depth - 1) + ' 项，含他人）' if depth > 1 else '开始执行'}…"
            self._trace(sender_open_id, "out", "ack", ack)
            return ack
        return None

    def handle_non_text(self, sender_open_id: str, chat_type: str, msg_type: str,
                        content: dict, message_id: str | None = None) -> str | None:
        ok, notice = self._admit(sender_open_id, chat_type, message_id)
        if not ok:
            return notice
        logger.info("非文本消息已忽略: type=%s id=%s", msg_type, message_id)
        logger.debug("非文本消息内容: %.500r", content)
        self._trace(sender_open_id, "in", "non_text",
                    f"type={msg_type} id={message_id} content={content!r:.500}")
        self._trace(sender_open_id, "out", "notice", _UNSUPPORTED_NOTICE)
        return _UNSUPPORTED_NOTICE

    def handle_event(self, sender_open_id: str, chat_type: str, msg_type: str,
                     content: dict, message_id: str | None = None) -> str | None:
        if msg_type == "audio":
            return self.handle_audio(sender_open_id, chat_type,
                                     str(content.get("file_key") or ""), message_id)
        text = str(content.get("text") or "").strip() if msg_type == "text" else ""
        if text:
            return self.handle_message(sender_open_id, chat_type, text, message_id=message_id)
        return self.handle_non_text(sender_open_id, chat_type, msg_type, content, message_id)


    def handle_audio(self, sender_open_id: str, chat_type: str, resource_key: str,
                     message_id: str | None = None) -> str | None:
        ok, notice = self._admit(sender_open_id, chat_type, message_id)
        if not ok:
            return notice
        self._trace(sender_open_id, "in", "audio", f"file_key={resource_key} id={message_id}")
        if self.transcriber is None:
            logger.info("语音消息已忽略（未装 ASR）: id=%s", message_id)
            self._trace(sender_open_id, "out", "notice", _AUDIO_NEED_ASR_NOTICE)
            return _AUDIO_NEED_ASR_NOTICE
        self._asr_inbox.put((sender_open_id, resource_key, message_id))
        if self.ack_enabled:
            ack = "🎧 已收到语音，转写中…"
            self._trace(sender_open_id, "out", "ack", ack)
            return ack
        return None

    def run_asr_once(self, timeout: float = 0.2) -> bool:
        try:
            if timeout and timeout > 0:
                sender, resource_key, message_id = self._asr_inbox.get(timeout=timeout)
            else:
                sender, resource_key, message_id = self._asr_inbox.get_nowait()
        except queue.Empty:
            return False
        try:
            audio = self.channel.download_media(message_id, resource_key)
            text = self.transcriber.transcribe(audio).strip()
        except Exception as exc:
            logger.exception("语音转写失败")
            self._trace(sender, "out", "asr_error", str(exc)[:200])
            self._send_text(sender, f"⚠️ 语音转写失败：{str(exc)[:120]}。请改用文字。")
            return True
        if not text:
            self._trace(sender, "out", "asr_empty", "识别结果为空")
            self._send_text(sender, "没听清（识别结果为空），请再说一次或改用文字。")
            return True
        self._trace(sender, "out", "asr_echo", f"📝 语音识别为「{text}」")
        self._send_text(sender, f"📝 语音识别为「{text}」")
        ack = self.handle_message(sender, "p2p", text)
        if ack:
            self._send_text(sender, ack)
        return True

    def start_asr_worker(self) -> None:
        if self._asr_worker is not None:
            return
        self._asr_worker = threading.Thread(target=self._asr_loop, daemon=True,
                                            name="feishu-asr")
        self._asr_worker.start()

    def _asr_loop(self) -> None:
        while True:
            try:
                self.run_asr_once(timeout=1.0)
            except Exception:
                logger.exception("ASR 循环异常")

    def _send_text(self, sender: str, text: str) -> None:
        try:
            self.channel.send_text(sender, text)
        except Exception as exc:
            logger.error("回发失败: %s", exc)


    def _report_label_for(self, sender: str) -> str:
        name = self._names.get(sender)
        if name is None:
            try:
                getter = getattr(self.channel, "get_user_info", None)
                info = getter(sender) if getter is not None else {}
                name = str((info or {}).get("name") or "").strip()
            except Exception:
                name = ""
            self._names[sender] = name
        return name or f"feishu-{str(sender)[-6:]}"


    def _make_progress_reporter(self, sender: str, runner):
        try:
            if not getattr(self, "progress_enabled", True):
                return None
            params = inspect.signature(runner.process).parameters
            if "on_event" not in params:
                return None
            return ProgressReporter(sender, self._progress_send,
                                    getattr(self, "progress_interval", 25),
                                    milestones_only=not getattr(self, "sync_reasoning", False))
        except Exception as exc:
            logger.warning("进展攒行器构建失败，本回合不发进展：%s", exc)
            return None

    def _progress_send(self, open_id: str, text: str) -> None:
        self.channel.send_text(open_id, text)
        self._trace(open_id, "out", "progress", text)


    def run_worker_once(self, timeout: float | None = 0.2) -> bool:
        taken = self._take(timeout)
        if taken is None:
            return False
        sender, text = taken
        runner = self.runner_for(sender)
        if self.journal is not None and hasattr(runner, "event_sink"):
            runner.event_sink = lambda ev: self.journal.agent_event(sender, ev)
        reporter = self._make_progress_reporter(sender, runner)
        self._trace(sender, "sys", "turn_start", text)
        self._busy_senders.add(sender)
        _snip = " ".join(str(text or "").split())
        self._turn_info[sender] = (time.time(), f"：{_snip[:40]}…" if len(_snip) > 40 else f"：{_snip}")
        try:
            with export.remote_turn(self._report_label_for(sender)):
                if reporter is not None:
                    reply, files = runner.process(text, on_event=reporter.on_event)
                else:
                    reply, files = runner.process(text)
        except Exception as exc:
            reply, files = f"⚠️ 桥接异常：{str(exc)[:200]}", []
        finally:
            self._busy_senders.discard(sender)
            self._turn_info.pop(sender, None)
        self._deliver(sender, reply, files)
        return True

    def start_worker(self, workers: int = 1) -> None:
        while len(self._workers) < max(1, workers):
            idx = len(self._workers) + 1
            thread = threading.Thread(target=self._loop, daemon=True,
                                      name=f"feishu-worker-{idx}")
            thread.start()
            self._workers.append(thread)

    def _loop(self) -> None:
        while True:
            try:
                self.run_worker_once(timeout=1.0)
            except Exception:
                logger.exception("worker 循环异常")

    def _deliver(self, sender: str, reply: str, files: list) -> None:
        self._trace(sender, "out", "reply", str(reply or ""))
        notes = []
        try:
            self.channel.send_text(sender, reply)
        except Exception as exc:
            logger.error("回发文本失败: %s", exc)
            notes.append(f"⚠️ 回复发送失败：{exc}")
        for path in files:
            self._trace(sender, "out", "file", getattr(path, "name", str(path)))
            try:
                self.channel.send_file(sender, path)
            except Exception as exc:
                name = getattr(path, "name", str(path))
                logger.error("附件发送失败 %s: %s", name, exc)
                notes.append(f"⚠️ 附件 {name} 发送失败：{str(exc)[:120]}")
        if notes:
            try:
                self.channel.send_text(sender, "\n".join(notes))
            except Exception:
                logger.exception("告警回发也失败")

    @property
    def busy(self) -> bool:
        return bool(self._busy_senders) or self._pending_total() > 0



def _parse_event_message(data) -> tuple[str, str, str, dict, str] | None:
    try:
        message = data.event.message
        sender = data.event.sender
        open_id = str(sender.sender_id.open_id or "")
        chat_type = str(message.chat_type or "")
        msg_type = str(message.message_type or "")
        message_id = str(message.message_id or "")
        content = json.loads(str(message.content or "{}"))
    except (AttributeError, ValueError):
        logger.exception("事件结构不符预期")
        return None
    if not isinstance(content, dict):
        content = {"raw": content}
    return open_id, chat_type, msg_type, content, message_id


def _send_ack(app: BridgeApp, open_id: str, ack: str | None) -> None:
    if not ack:
        return
    if app.allowed_open_ids and open_id not in app.allowed_open_ids:
        users = getattr(app, "users", None)
        if not (users is not None and users.is_admitted(open_id)):
            return
    try:
        app.channel.send_text(open_id, ack)
    except Exception:
        logger.exception("即时回执发送失败")


def _build_ws_client(cfg: dict, app: BridgeApp):
    try:
        import lark_oapi as lark
        from lark_oapi.api.im.v1 import P2ImMessageReceiveV1
    except ImportError as exc:
        raise SystemExit(
            "缺少飞书 SDK。请先安装：pip install -e .[feishu]\n"
            "（或 pip install lark-oapi）"
        ) from exc

    def on_message(data) -> None:
        parsed = _parse_event_message(data)
        if parsed is None:
            return
        open_id, chat_type, msg_type, content, message_id = parsed
        ack = app.handle_event(open_id, chat_type, msg_type, content, message_id=message_id)
        _send_ack(app, open_id, ack)

    handler = (
        lark.EventDispatcherHandler.builder("", "")
        .register_p2_im_message_receive_v1(on_message)
        .build()
    )
    return lark.ws.Client(
        cfg["app_id"], cfg["app_secret"],
        event_handler=handler, log_level=lark.LogLevel.INFO,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="kgstockpro-feishu",
        description="KGStock-Pro 飞书遥控桥：手机发指令、收回复与报告文件。",
    )
    parser.add_argument("--dry-run", action="store_true",
                        help="只校验配置与 LLM 存档，不连飞书")
    args = parser.parse_args(argv)

    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    load_dotenv(Path(__file__).resolve().parent.parent.parent / ".env", override=True)

    cfg = load_bridge_config()
    if cfg is None:
        print("未配置飞书应用凭据。请在项目根 .env 填入：\n"
              "  KGSTOCK_FS_APP_ID=cli_xxx\n"
              "  KGSTOCK_FS_APP_SECRET=xxx\n"
              "  KGSTOCK_FS_ALLOWED_OPEN_ID=ou_xxx（留空则首次私聊机器人获取）\n"
              "  KGSTOCK_FS_ADMIN_OPEN_ID=ou_xxx（可选：开启审批模式，组织成员发码申请、"
              "管理员聊天里 /approve 准入）")
        return 1

    from chat.config import load_saved_config, validate_chat_model

    llm_err = validate_chat_model(load_saved_config())
    if llm_err:
        print(f"⚠️ LLM 配置未就绪：{llm_err}\n（先在主窗口侧栏配好模型再跑桥）")
        return 1

    from chat.bridge.asr import build_transcriber

    from chat.bridge.users import UserStore

    channel = FeishuChannel(cfg["app_id"], cfg["app_secret"])
    transcriber = build_transcriber(cfg["asr_model"])
    if transcriber is None:
        logger.info("语音识别未安装（pip install -e \".[feishu-voice]\"），语音消息将回复引导")
    app = BridgeApp(channel, transcriber=transcriber)
    app.allowed_open_ids = cfg["allowed_open_ids"] | cfg["admin_open_ids"]
    app.admin_open_ids = cfg["admin_open_ids"]
    app.users = UserStore(os.environ.get("KGSTOCK_FS_USERS_FILE") or None)
    app.ack_enabled = cfg["ack"]
    app.progress_enabled = cfg["progress"]
    app.progress_interval = cfg["progress_interval"]
    app.sync_reasoning = cfg["sync_reasoning"]
    app.journal = EventJournal(os.environ.get("KGSTOCK_FS_JOURNAL") or None)
    if app.journal.enabled:
        app.start_names_worker()

    if args.dry_run:
        print(f"✅ 配置就绪：app_id={cfg['app_id']} 白名单 {len(app.allowed_open_ids)} 人"
              f"（管理员 {len(app.admin_open_ids)} 人，审批模式{'开' if app.admin_open_ids else '关'}）"
              f"，worker {cfg['workers']} 个，进展同步{'全量推理过程' if cfg['sync_reasoning'] else '仅重要节点'}，"
              f"准入名单 {app.users.path}，LLM 存档可用。"
              "（--dry-run 未连飞书）")
        return 0

    placeholders = {o for o in app.allowed_open_ids if "xxx" in o.lower() or o in ("ou_", "ou")}
    if placeholders:
        print(f"⚠️ 白名单疑似占位符：{sorted(placeholders)}——填你的真实 open_id，"
              "或删掉该行改走配对模式。", flush=True)
        app.allowed_open_ids -= placeholders

    app.start_worker(cfg["workers"])
    if transcriber is not None:
        app.start_asr_worker()
    print("🟢 KGStock-Pro 遥控桥已上线（Ctrl+C 退出）", flush=True)
    app._trace("", "sys", "bridge_started",
               f"app_id={cfg['app_id']} workers={cfg['workers']} "
               f"白名单 {len(app.allowed_open_ids)} 人 / 管理员 {len(app.admin_open_ids)} 人 / "
               f"ASR {'已装' if transcriber is not None else '未装'}")
    notify = sorted(app.admin_open_ids or app.allowed_open_ids)[:20]
    for open_id in notify:
        try:
            channel.send_text(open_id, "🟢 KGStock-Pro 遥控桥已上线，直接发指令即可。")
        except Exception as exc:
            logger.warning("上线通知发送失败 %s: %s", open_id, exc)

    client = _build_ws_client(cfg, app)
    try:
        client.start()
    except KeyboardInterrupt:
        print("已退出遥控桥。", file=sys.stderr)
    except Exception as exc:
        msg = str(exc)
        print(f"长连接启动失败：{msg}\n请依次核查 .env 与开发者后台：\n"
              "1. KGSTOCK_FS_APP_ID 是否从「凭证与基础信息」页**完整**复制（cli_ 开头，勿漏尾字符）；\n"
              "2. KGSTOCK_FS_APP_SECRET 点「查看」取完整值（不是 Verification Token / Encrypt Key）；\n"
              "3. 「版本管理与发布」是否已创建版本并在 admin.feishu.cn 审批通过；\n"
              "4. 「事件与回调」订阅方式是否为「使用长连接接收事件」。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
