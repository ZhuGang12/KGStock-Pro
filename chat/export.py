# -*- coding: utf-8 -*-
"""KGStock-Pro 报告导出：对话报告落盘 .md / 转 .pdf。

PDF 渲染复用 web/pdf_export.markdown_to_pdf（fpdf2 + CJK 字体发现）；缺库/缺字体时
原样抛出 RuntimeError/PDFExportError，由 UI 降级为禁用 PDF 按钮。
"""
from __future__ import annotations

import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path

from chat import report_journal

_remote_subdir: ContextVar[str | None] = ContextVar("kgstock_report_remote_subdir", default=None)


@contextmanager
def remote_turn(user_label: str):
    """把当前线程（回合）标记为远程消费方发起，并指定报告子目录名。"""
    token = _remote_subdir.set(str(user_label or "").strip() or "remote")
    try:
        yield
    finally:
        _remote_subdir.reset(token)


def is_remote_turn() -> bool:
    """当前是否处于远程回合（飞书桥等）：True＝回复文本不得出现本地路径。"""
    return _remote_subdir.get() is not None

_DISCLAIMER = (
    "\n\n---\n\n免责声明: 本报告由 KGStock-Pro (作者 ZhuGang12) 的 AI 对话 Agent 自动生成, "
    "仅供学习研究与技术演示, 不构成任何投资建议。投资决策请咨询持牌专业机构。"
    "使用本报告所产生的任何损失由使用者自行承担。\n"
)


def _report_dir() -> Path:
    base = os.environ.get("KGSTOCK_CHAT_REPORT_DIR") or str(
        Path(__file__).resolve().parent.parent / "report"
    )
    path = Path(base).expanduser()
    sub = _remote_subdir.get()
    if sub:
        path = path / _safe_filename_label(sub)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _safe_filename_label(label: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\s\x00-\x1f\x7f]+', "_", str(label or "").strip())
    return cleaned[:60] or "report"


_ISO_DATE_IN_LABEL = re.compile(r"[-_ ]?\d{4}-\d{2}-\d{2}[-_ ]?")


def _strip_iso_dates(label: str) -> str:
    cleaned = _ISO_DATE_IN_LABEL.sub("_", label)
    cleaned = re.sub(r"_{2,}", "_", cleaned).strip("_")
    return cleaned or "report"


def _report_path(title: str, ext: str) -> Path:
    """report\ 下带时间戳的报告文件路径：<安全标题>_<YYYYmmdd-HHMMSS>.<ext>。"""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    label = _strip_iso_dates(_safe_filename_label(title))
    return _report_dir() / f"{label}_{stamp}.{ext}"


def save_markdown(text: str, title: str) -> Path:
    """把对话报告写为 .md（含免责尾注），返回文件路径。"""
    path = _report_path(title, "md")
    body = text if "不构成任何投资建议" in text else text + _DISCLAIMER
    path.write_text(body, encoding="utf-8")
    report_journal.record(path)
    return path


def _table_cell(text) -> str:
    """单元格消毒：转义 `|`（反斜杠转竖线是 GFM 表格唯一合法写法）、压平换行，
    防止模型生成的 label/pros/cons 撕裂表格（ui 与 export 共用）。"""
    flat = re.sub(r"\s*[\r\n]+\s*", " ", str(text or ""))
    return flat.replace("|", "\\|")


def _options_table(options: list[dict]) -> str:
    """ask_user 方案选项 → markdown 表格（方案/优点/缺点）。纯函数，ui 与 export 共用。"""
    rows = "\n".join(
        f"| {_table_cell(o.get('label', ''))} | {_table_cell(o.get('pros', ''))} | {_table_cell(o.get('cons', ''))} |"
        for o in (options or [])
    )
    return f"| 方案 | 优点 | 缺点 |\n| --- | --- | --- |\n{rows}"


def _step_to_markdown(step: dict) -> str:
    kind = step.get("kind")
    if kind == "reasoning":
        return f"**🧠 推理**\n\n{step.get('text', '')}"
    if kind == "tool_call":
        args = ", ".join(f"{k}={v}" for k, v in (step.get("args") or {}).items())
        return f"🔧 调用工具 `{step.get('name', '')}({args})`"
    if kind == "tool_result":
        quoted = "\n".join(f"> {line}" for line in str(step.get("preview", "")).splitlines())
        return f"✅ `{step.get('name', '')}` 结果:\n{quoted}"
    if kind == "error":
        return f"⚠️ 工具 `{step.get('name', '')}` 出错: {step.get('text', '')}"
    if kind == "ask_user":
        body = f"❓ {step.get('question', '')}"
        options = step.get("options") or []
        if options:
            body += f"\n\n{_options_table(options)}"
        return body
    return ""


def chat_log_to_markdown(messages: list[dict]) -> str:
    """把整个聊天记录渲染为 .md 文本：按轮输出用户/助手标题 + steps 逐条渲染 + 免责尾注。"""
    blocks: list[str] = []
    for msg in messages or []:
        role = msg.get("role")
        if role == "user":
            blocks.append(f"## 👤 用户\n\n{msg.get('content', '')}")
        elif role == "assistant":
            parts = ["## 🤖 助手"]
            for step in msg.get("steps") or []:
                rendered = _step_to_markdown(step)
                if rendered:
                    parts.append(rendered)
            content = str(msg.get("content", "")).strip()
            if content:
                parts.append(content)
            blocks.append("\n\n".join(parts))
    body = "\n\n".join(blocks) if blocks else "（暂无消息）"
    return body + _DISCLAIMER


def save_chat_log(messages: list[dict], title: str = "chat-log") -> Path:
    """把整个聊天记录写为 .md（含免责尾注），返回文件路径。

    UI 侧「保存聊天记录」按钮与 /export 命令均调用本函数落盘到 report\（见 chat/ui.py）。
    """
    path = _report_path(title, "md")
    path.write_text(chat_log_to_markdown(messages), encoding="utf-8")
    report_journal.record(path)
    return path


def save_pdf(markdown_text: str, title: str = "report") -> Path:
    """markdown → PDF 落盘到 report\，返回文件路径。

    fpdf2/CJK 字体缺失时由 markdown_to_pdf 抛 RuntimeError/PDFExportError，调用方负责降级提示。
    """
    data = markdown_to_pdf(markdown_text, title=title)
    path = _report_path(title, "pdf")
    path.write_bytes(data)
    report_journal.record(path)
    return path


def markdown_to_pdf(markdown_text: str, title: str = "") -> bytes:
    """markdown → PDF bytes。fpdf2/CJK 字体缺失时抛异常，调用方负责降级提示。"""
    from web.pdf_export import markdown_to_pdf as _md_to_pdf

    return _md_to_pdf(markdown_text, title=title)
