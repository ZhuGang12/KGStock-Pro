# -*- coding: utf-8 -*-
"""kgstockpro-feishu 图形监控界面（Streamlit，界面参照 chat/ui.py）。
"""
from __future__ import annotations

import html
import os
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path

from dotenv import load_dotenv

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
load_dotenv(_REPO_ROOT / ".env", override=True)

import streamlit as st  # noqa: E402

from chat.bridge.feishu_main import load_bridge_config  # noqa: E402
from chat.bridge.journal import tail_events  # noqa: E402
from chat.config import app_brand, render_llm_config, validate_chat_model  # noqa: E402

_JOURNAL_PATH = Path(os.environ.get("KGSTOCK_FS_JOURNAL") or (_REPO_ROOT / "data" / "feishu_journal.jsonl"))
_PID_FILE = _REPO_ROOT / "data" / "feishu_bridge.pid"
_CONSOLE_MAX = 500
_EVENTS_MAX = 2000
_PANEL_EVENTS = 120
_MAX_PANELS = 4


def _pump_output(proc, console: deque, box: dict) -> None:
    try:
        for line in proc.stdout:
            console.append(str(line).rstrip("\n"))
    except Exception:  # noqa: BLE001 管道断了只管收尾
        pass
    finally:
        try:
            box["exit"] = proc.wait()
        except Exception:  # noqa: BLE001
            box["exit"] = -1


def _start_bridge() -> None:
    ss = st.session_state
    load_dotenv(_REPO_ROOT / ".env", override=True)
    _JOURNAL_PATH.parent.mkdir(parents=True, exist_ok=True)
    try:
        _JOURNAL_PATH.write_text("", encoding="utf-8")
    except OSError:
        pass
    env = dict(os.environ)
    env["KGSTOCK_FS_JOURNAL"] = str(_JOURNAL_PATH)
    proc = subprocess.Popen(  # noqa: S603 固定命令，非用户输入
        [sys.executable, "-m", "chat.bridge.feishu_main"],
        cwd=str(_REPO_ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", env=env,
    )
    ss["fs_proc"] = proc
    ss["fs_box"]["exit"] = None
    ss["fs_stopped_by_user"] = False
    ss["fs_started_at"] = time.time()
    ss["fs_events"] = []
    ss["fs_offset"] = 0
    try:
        _PID_FILE.write_text(str(proc.pid), encoding="utf-8")
    except OSError:
        pass
    threading.Thread(target=_pump_output, args=(proc, ss["fs_console"], ss["fs_box"]),
                     daemon=True, name="feishu-gui-pump").start()


def _stop_bridge() -> None:
    ss = st.session_state
    proc = ss.get("fs_proc")
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(8)
        except subprocess.TimeoutExpired:
            proc.kill()
    ss["fs_stopped_by_user"] = True
    try:
        _PID_FILE.unlink(missing_ok=True)
    except OSError:
        pass


def _pid_alive(pid: int) -> bool:
    """Windows 存活探测：只查询不碰进程——绝不能用 os.kill(pid, 0)（那会杀掉目标）。"""
    if pid <= 0:
        return False
    try:
        import ctypes

        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return False
        ctypes.windll.kernel32.CloseHandle(handle)
        return True
    except Exception:  # noqa: BLE001 探测失败当「不在」，别拦用户
        return False


def _running() -> bool:
    proc = st.session_state.get("fs_proc")
    return proc is not None and proc.poll() is None


def _external_pid() -> int:
    """非本页启动却仍在跑的桥（上次关页遗留）：pid 文件存活即视为接管对象。"""
    if _running():
        return 0
    try:
        return int(_PID_FILE.read_text(encoding="utf-8").strip() or 0)
    except (OSError, ValueError):
        return 0


def _ensure_state() -> None:
    ss = st.session_state
    ss.setdefault("fs_proc", None)
    ss.setdefault("fs_console", deque(maxlen=_CONSOLE_MAX))
    ss.setdefault("fs_box", {"exit": None})
    ss.setdefault("fs_events", [])
    ss.setdefault("fs_offset", 0)
    ss.setdefault("fs_started_at", None)
    ss.setdefault("fs_stopped_by_user", False)


def _short_id(open_id: str) -> str:
    s = str(open_id or "")
    return f"{s[:6]}…{s[-4:]}" if len(s) > 14 else s


def _oneline(text: str, limit: int = 120) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[:limit] + "…"


def _quote(text: str) -> str:
    body = "\n".join(f"> {ln}" for ln in str(text or "").splitlines() if ln.strip())
    return body or "> （空）"


def _render_event(ev: dict, key: str) -> None:
    kind = str(ev.get("kind") or "")
    name = str(ev.get("name") or "")
    text = str(ev.get("text") or "")
    t = str(ev.get("ts") or "")[11:19]
    if kind == "message":
        st.markdown(f"⬅️ **用户** · `{t}`")
        st.markdown(_quote(text))
    elif kind in ("reply", "answer"):
        st.markdown(f"➡️ **机器人** · `{t}`")
        st.markdown(_quote(text))
    elif kind == "tool_call":
        st.caption(f"🔧 `{t}` 调用工具 `{name}`")
        with st.expander("工具参数", expanded=False, key=f"{key}-args"):
            st.code(text or "(无参数)", language="json")
    elif kind == "tool_result":
        st.caption(f"📥 `{t}` `{name}` 返回结果")
        with st.expander("结果全文", expanded=False, key=f"{key}-res"):
            st.text(text)
    elif kind == "reasoning":
        with st.expander(f"🧠 `{t}` 模型推理", expanded=False, key=f"{key}-rsn"):
            st.text(text)
    elif kind == "ask_user":
        st.markdown(f"❓ **向用户提问** · `{t}`")
        st.markdown(_quote(text))
    elif kind == "error":
        st.caption(f"⚠️ `{t}` 工具错误 `{name}`")
        with st.expander("错误详情", expanded=False, key=f"{key}-err"):
            st.text(text)
    elif kind == "usage":
        st.caption(f"📊 `{t}` {text}")
    elif kind == "file":
        st.caption(f"📎 `{t}` 附件已发送 → {name or text}")
    elif kind == "turn_start":
        st.divider()
        st.caption(f"▶️ `{t}` 回合开始：{_oneline(text)}")
    elif kind == "interrupted":
        st.caption(f"⏸️ `{t}` 回合已中止")
    elif kind in ("ack", "notice", "admin_reply"):
        st.caption(f"↩️ `{t}` 回执：{_oneline(text)}")
    elif kind == "asr_echo":
        st.caption(f"🎤 `{t}` {_oneline(text)}")
    elif kind == "asr_error":
        st.caption(f"🎤⚠️ `{t}` 语音转写失败：{_oneline(text)}")
    elif kind in ("audio", "non_text", "stop"):
        st.caption(f"📨 `{t}` {kind}：{_oneline(text)}")
    elif kind == "rejected":
        st.caption(f"🚫 `{t}` 准入拒绝：{_oneline(text)}")
    elif kind == "admin_command":
        st.caption(f"🛠️ `{t}` 管理员命令：{_oneline(text)}")
    elif kind == "identity":
        st.caption(f"🪪 `{t}` 用户姓名：{text}")
    else:
        st.caption(f"ℹ️ `{t}` {kind}{' ' + name if name else ''} {_oneline(text)}".rstrip())


def _is_busy(events: list[dict]) -> bool:
    """最近一次里程碑是 turn_start（还没等到 reply）＝ 该用户回合执行中。"""
    for ev in reversed(events):
        if str(ev.get("kind") or "") in ("turn_start", "reply"):
            return str(ev.get("kind")) == "turn_start"
    return False


def _render_panel(sender: str, events: list[dict], who: tuple[str, str] = ("", "")) -> None:
    busy = _is_busy(events)
    name, avatar = who
    img = (f'<img src="{avatar}" style="width:24px;height:24px;border-radius:50%;'
           f'vertical-align:-7px"> ' if avatar.startswith("https://") else "")
    safe = html.escape(name, quote=False)
    label = f"{img}**{safe} · `{_short_id(sender)}`**" if name else f"**🤖 `{_short_id(sender)}`**"
    st.markdown(f"{label} — {'🔴 执行中' if busy else '⚪ 空闲'} · {len(events)} 条往来",
                unsafe_allow_html=True)
    with st.container(height=430):
        recent = events[-_PANEL_EVENTS:]
        for i, ev in enumerate(recent):
            _render_event(ev, key=f"{sender}-{i}")


@st.fragment(run_every=0.5)
def _render_monitor() -> None:
    """tail 事件日志 → 按 open_id 分组 → 最近活跃的前 4 个各开一个子窗口面板。"""
    ss = st.session_state
    prev_offset = int(ss.get("fs_offset") or 0)
    events, offset = tail_events(_JOURNAL_PATH, prev_offset)
    if offset < prev_offset:
        ss["fs_events"] = []
    if events:
        ss["fs_offset"] = offset
        ss["fs_events"].extend(events)
        if len(ss["fs_events"]) > _EVENTS_MAX:
            ss["fs_events"] = ss["fs_events"][-_EVENTS_MAX:]
    groups: dict[str, list[dict]] = {}
    names: dict[str, tuple[str, str]] = {}
    for ev in ss["fs_events"]:
        sender = str(ev.get("sender") or "")
        if not sender:
            continue
        if str(ev.get("kind") or "") == "identity" and str(ev.get("text") or ""):
            names[sender] = (str(ev["text"]), str(ev.get("name") or ""))
        groups.setdefault(sender, []).append(ev)
    senders = sorted(groups, key=lambda s: str(groups[s][-1].get("ts") or ""),
                     reverse=True)[:_MAX_PANELS]
    if not senders:
        with st.container(border=True):
            st.info("⏳ 等待通信…飞书端有人私聊机器人后，这里会按人自动开出子窗口（最多 4 个）。")
        return
    rows = [senders[i:i + 2] for i in range(0, len(senders), 2)]
    for row in rows:
        cols = st.columns(2 if len(row) > 1 else 1)
        for i, sender in enumerate(row):
            with cols[i]:
                _render_panel(sender, groups[sender], who=names.get(sender, ("", "")))


@st.fragment(run_every=1.0)
def _render_console() -> None:
    lines = list(st.session_state["fs_console"])[-300:]
    label = f"🖥️ 桥控制台输出（{len(lines)} 行）"
    exit_code = st.session_state["fs_box"].get("exit")
    if exit_code is not None and not _running():
        who = "（你点了停止）" if st.session_state.get("fs_stopped_by_user") else f"❌ 进程已退出 exit={exit_code}"
        label = f"🖥️ 桥控制台输出 {who}（{len(lines)} 行）"
    with st.expander(label, expanded=exit_code not in (None, 0)):
        for line in lines:
            st.text(line)


def _render_sidebar(bcfg: dict | None) -> str | None:
    """渲染整个侧栏（LLM 控件只在这里画一次），返回 LLM 校验错误（None=就绪）。"""
    running = _running()
    with st.sidebar:
        st.markdown(f"### 🛰️ {app_brand()} 飞书遥控桥")
        st.caption("图形监控台：侧栏配模型、启停机器人；主窗口只监控通信")
        st.divider()
        cfg = render_llm_config()
        llm_err = validate_chat_model(cfg)
        if llm_err:
            st.warning(llm_err)
        st.caption("改模型后需**重新点开始**才对新回合生效。")
        st.divider()

        if bcfg is None:
            st.error("未配置飞书应用凭据。请在项目根 .env 填入：\n"
                     "```\nKGSTOCK_FS_APP_ID=cli_xxx\nKGSTOCK_FS_APP_SECRET=xxx\n"
                     "KGSTOCK_FS_ALLOWED_OPEN_ID=ou_xxx（留空则配对模式）\n"
                     "KGSTOCK_FS_ADMIN_OPEN_ID=ou_xxx（可选：审批模式）\n```")
        else:
            st.markdown(f"**桥配置** · app `{bcfg['app_id'][:10]}…`")
            st.caption(f"白名单 {len(bcfg['allowed_open_ids'])} 人 · 管理员 {len(bcfg['admin_open_ids'])} 人 · "
                       f"worker {bcfg['workers']} · ASR 模型 {bcfg['asr_model']}")

        start_err = None
        if bcfg is None:
            start_err = "先在 .env 配好飞书凭据"
        elif llm_err:
            start_err = llm_err
        c1, c2 = st.columns(2)
        if c1.button("🟢 开始机器人", key="fs_start", disabled=running or bool(start_err),
                     use_container_width=True):
            _start_bridge()
            st.rerun()
        if c2.button("⏹ 停止机器人", key="fs_stop", disabled=not running,
                     use_container_width=True):
            _stop_bridge()
            st.rerun()
        if start_err and not running:
            st.caption(f"▶️ 开始按钮不可用：{start_err}")

        _render_bridge_status()
    return llm_err


@st.fragment(run_every=1.0)
def _render_bridge_status() -> None:
    """侧栏桥状态行：fragment 每秒重画，计时器活走。"""
    ss = st.session_state
    proc = ss.get("fs_proc")
    if _running() and proc is not None:
        up = time.time() - (ss.get("fs_started_at") or time.time())
        h, rem = divmod(int(up), 3600)
        m, s = divmod(rem, 60)
        st.success(f"🟢 运行中 · pid {proc.pid} · 已跑 {h:d}:{m:02d}:{s:02d}")
    elif proc is not None and ss["fs_box"].get("exit") is not None and not ss.get("fs_stopped_by_user"):
        st.error(f"❌ 桥进程异常退出（exit={ss['fs_box']['exit']}），详见主窗口「桥控制台输出」。")
    else:
        st.caption("⚪ 已停止：点「开始机器人」上线。关闭本页**不会**停掉运行中的桥（手机遥控继续可用）。")


def main() -> None:
    st.set_page_config(
        page_title=f"{app_brand()} 飞书遥控桥",
        page_icon="🛰️",
        layout="wide",
        initial_sidebar_state="expanded",
    )
    _ensure_state()
    bcfg = load_bridge_config()
    llm_err = _render_sidebar(bcfg)

    ext = _external_pid()
    if ext and _pid_alive(ext):
        st.error(f"⚠️ 检测到另一个桥进程仍在运行（pid {ext}，多半是上次关页没点停止）。"
                 "同一飞书应用只允许一条长连接，双开互踢——请先停掉它再开始。")
        if st.button(f"🛑 结束遗留进程 {ext}", key="fs_kill_stale"):
            subprocess.run(["taskkill", "/PID", str(ext), "/T", "/F"], capture_output=True)
            try:
                _PID_FILE.unlink(missing_ok=True)
            except OSError:
                pass
            st.rerun()

    head = st.columns(4)
    head[0].markdown("### 🛰️ 通信监控台")
    running = _running()
    head[1].caption(f"状态：{'🟢 机器人运行中' if running else '⚪ 已停止'}")
    if bcfg is not None:
        head[2].caption(f"worker {bcfg['workers']} · 白名单 {len(bcfg['allowed_open_ids'])} · "
                        f"管理员 {len(bcfg['admin_open_ids'])}")
    else:
        head[2].caption("桥配置缺失（见侧栏指引）")
    head[3].caption(f"子窗口 ≤{_MAX_PANELS} 个 · 日志 `{_JOURNAL_PATH.name}`")

    _render_monitor()
    st.divider()
    _render_console()


if __name__ == "__main__":
    main()
