# -*- coding: utf-8 -*-
"""KGStock-Pro 对话模块本地文件工具集（LangChain @tool）：列目录/全文检索/读取/写入/精确编辑。

设计约束：
- 写入/编辑仅限项目根内；读取/检索允许任意路径（用户确认口径，不得互换）；
- 项目根锚点与 chat/export.py::_report_dir 同法，KGSTOCK_CHAT_ROOT 环境变量覆盖；
- 工具异常一律 catch 成 `[工具错误] ...` / 告警字符串返回，不抛栈（沿用 tools.py 惯例）；
- 截断类告警行首 `[提示] ...`，让模型知道还能翻页或收窄；
- 已知接受限制：resolve() 不拍平硬链接——指向根外文件的既有硬链接可把覆写引到根外
  。
"""
from __future__ import annotations

import fnmatch
import os
import re
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Annotated

from langchain_core.tools import tool

READ_MAX_LINES = 2000
READ_MAX_CHARS = 200_000
SEARCH_MAX_MATCHES = 200
SEARCH_MAX_FILES = 5000
LIST_MAX_ENTRIES = 300
SEARCH_MAX_FILE_BYTES = 5_000_000
READ_MAX_FILE_BYTES = 5_000_000

_PRUNE_DIR_NAMES: frozenset[str] = frozenset(
    {".git", "__pycache__", ".venv", "venv", "node_modules", ".pytest_cache", "dist", "build"}
)

_DECODE_ENCODINGS = ("utf-8-sig", "utf-8", "gbk", "latin-1")

_UTF8_BOM = b"\xef\xbb\xbf"


def _project_root() -> Path:
    """项目根锚点：KGSTOCK_CHAT_ROOT 覆盖（测试据此注入 tmp_path），否则 chat/ 的上一级。"""
    override = os.environ.get("KGSTOCK_CHAT_ROOT")
    if override:
        return Path(override).expanduser().resolve()
    return Path(__file__).resolve().parent.parent


def _resolve_in_project(path: str) -> Path | str:
    """写边界：相对路径按项目根展开，resolve 后仍在根下才放行；越界返回错误字符串。

    成功返回 resolve 后的 Path；`..`/绝对路径逃逸出根时返回 `[工具错误]` 开头字符串
    （调用方直接把返回值当结果回给用户，不抛栈）。
    """
    root = _project_root()
    p = Path(str(path or "").strip()).expanduser()
    if not p.is_absolute():
        p = root / p
    p = p.resolve()
    if p != root and root not in p.parents:
        return "[工具错误] 不允许写入项目目录之外"
    return p


def _resolve_dir(path: str) -> Path:
    """路径锚定（list/read/search 共用，目录或文件皆可）：空→项目根；expanduser → 非绝对则锚项目根 → resolve。"""
    raw = str(path or "").strip()
    base = Path(raw).expanduser() if raw else _project_root()
    if not base.is_absolute():
        base = _project_root() / base
    return base.resolve()


def _decode_bytes(data: bytes) -> tuple[str, str]:
    """按 utf-8-sig → utf-8 → gbk → latin-1 依次尝试，返回 (解码文本, 所用编码名)。

    编码名供 write_file/edit_file 保真写回（含 utf-8-sig 的 BOM）。注意 utf-8-sig
    codec 对无 BOM 的 UTF-8 也能解成功，故仅当字节流真的以 BOM 开头才用该名字——
    否则普通 UTF-8 文件会被判成 "utf-8-sig"、写回时无中生有加上 BOM，违背编码保真。
    """
    for enc in _DECODE_ENCODINGS:
        if enc == "utf-8-sig" and not data.startswith(_UTF8_BOM):
            continue
        try:
            return data.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1", errors="replace"), "latin-1"


def _is_binary(text: str) -> bool:
    """含 \\x00 即判二进制（调用方回「[工具错误] 疑似二进制文件」）。"""
    return "\x00" in text


def _pruned(name: str) -> bool:
    """目录名是否剪枝：精确名单 + 任意 *.egg-info 后缀。"""
    return name in _PRUNE_DIR_NAMES or name.endswith(".egg-info")


@tool
def list_files(
    dir_path: Annotated[str, "要列出的目录；空=项目根。读取不受项目根限制，路径可绝对"],
    pattern: Annotated[str, "按文件名匹配的 glob，如 *.md、*.py；默认 *=全部"] = "*",
) -> str:
    """递归列出目录与文件（目录在前），跳过 .git/__pycache__ 等噪音目录。

    每行 `[D] 相对路径/` 或 `[F] 相对路径 (大小, 修改日期)`。用户提到某个目录、
    或要找某类本地文件（report\\ 下的报告等）时先用它定位，再用 read_file 读取。
    """
    base = _resolve_dir(dir_path)
    if not base.exists():
        return f"[工具错误] 目录不存在: {base}"
    if not base.is_dir():
        return f"[工具错误] 不是目录: {base}"

    pat = str(pattern or "*").strip() or "*"
    dirs: list[Path] = []
    files: list[Path] = []
    stop = False

    def walk(d: Path) -> None:
        nonlocal stop
        if stop:
            return
        try:
            entries = sorted(d.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            return
        for entry in entries:
            if _pruned(entry.name) or entry.is_symlink():
                continue
            if entry.is_dir():
                dirs.append(entry)
                if len(dirs) + len(files) > LIST_MAX_ENTRIES:
                    stop = True
                    return
                walk(entry)
                if stop:
                    return
            elif entry.is_file() and fnmatch.fnmatch(entry.name, pat):
                files.append(entry)
                if len(dirs) + len(files) > LIST_MAX_ENTRIES:
                    stop = True
                    return

    try:
        walk(base)
        dir_lines = [f"[D] {p.relative_to(base).as_posix()}/" for p in dirs]
        dir_lines.sort(key=str.lower)
        file_items = sorted(files, key=lambda p: str(p.relative_to(base)).lower())
        room = max(0, LIST_MAX_ENTRIES - len(dir_lines))
        file_lines = []
        for p in file_items[:room]:
            st = p.stat()
            size_kb = f"{st.st_size / 1024:.1f} KB"
            mtime = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d")
            file_lines.append(f"[F] {p.relative_to(base).as_posix()} ({size_kb}, {mtime})")
        lines = dir_lines + file_lines
        shown = lines[:LIST_MAX_ENTRIES]
        if not shown:
            return f"目录 {base} 下没有匹配 pattern={pat!r} 的条目（噪音目录已跳过）。"
        out = "\n".join(shown)
        if stop or len(lines) > LIST_MAX_ENTRIES:
            out += f"\n[提示] 仅显示前 {LIST_MAX_ENTRIES} 项，请加 pattern 收窄。"
        return out
    except Exception as exc:  # noqa: BLE001 工具异常一律回 [工具错误] 字符串，让模型能向用户解释
        return f"[工具错误] 列出目录失败: {exc}"


def _format_lines(lines: list[str], start_no: int) -> str:
    """行号渲染统一入口：每行 `行号: 内容`，行号自 start_no 起递增，行间以 \\n 相连。"""
    return "\n".join(f"{start_no + i}: {line}" for i, line in enumerate(lines))


@tool
def read_file(
    file_path: Annotated[str, "文件路径，可绝对可相对（读取允许项目根之外的任意路径）"],
    start_line: Annotated[int, "起始行号（1 起），默认 1"] = 1,
    end_line: Annotated[int, "结束行号（含）；0=从 start_line 起最多 READ_MAX_LINES 行"] = 0,
) -> str:
    """按行读取文本文件（带 `行号: ` 前缀），大文件自动分页并提示续读行号。

    GBK/UTF-8/BOM 自动识别；疑似二进制回 [工具错误]。分析本地报告、按指令文档
    执行任务前先用它取全文。
    """
    p = _resolve_dir(file_path)
    if not p.exists():
        return f"[工具错误] 文件不存在: {p}"
    if p.is_dir():
        return f"[工具错误] 是目录不是文件: {p}"
    try:
        size = p.stat().st_size
        if size > READ_MAX_FILE_BYTES:
            return f"[工具错误] 文件超过 5 MB（{size} 字节），请用 search_files 定位后用 start_line/end_line 分段读取。"
        text, _enc = _decode_bytes(p.read_bytes())
        if _is_binary(text):
            return f"[工具错误] 疑似二进制文件，无法按文本读取: {p}"
        lines = text.splitlines()
        start = max(1, int(start_line))
        explicit_stop = int(end_line) > 0
        stop = int(end_line) if explicit_stop else start - 1 + READ_MAX_LINES
        window = lines[start - 1 : stop]
        kept: list[str] = []
        used = 0
        char_cut = False
        for offset, line in enumerate(window):
            cost = len(line) + len(str(start + offset)) + 2 + (1 if kept else 0)
            if kept and used + cost > READ_MAX_CHARS:
                char_cut = True
                break
            kept.append(line)
            used += cost
        next_line = start + len(kept)
        truncated = char_cut or (not explicit_stop and next_line <= len(lines))
        if not kept:
            if not lines:
                return "（空文件）"
            if start > len(lines):
                return f"[提示] 起始行 {start} 超出文件总行数 {len(lines)}。"
            if explicit_stop and stop < start:
                return f"[提示] end_line({end_line}) 小于 start_line({start})，窗口为空。"
            return "（空文件）"
        out = _format_lines(kept, start)
        if truncated:
            out += f"\n[提示] 已截断，续读传 start_line={next_line}。"
        return out
    except Exception as exc:  # noqa: BLE001 同 list_files：不抛栈，让模型能向用户解释
        return f"[工具错误] 读取失败: {exc}"


def _walk_files(base: Path, glob_pat: str) -> Iterator[Path]:
    """递归遍历：剪枝噪音目录/符号链接，按文件名 fnmatch(glob_pat)，跳过超大文件。

    顺序为逐层按名字小写升序的深度优先；单层无权限（OSError）跳过该层不拖垮整次检索。
    """
    try:
        entries = sorted(base.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return
    for entry in entries:
        if _pruned(entry.name) or entry.is_symlink():
            continue
        if entry.is_dir():
            yield from _walk_files(entry, glob_pat)
        elif entry.is_file() and fnmatch.fnmatch(entry.name, glob_pat):
            try:
                if entry.stat().st_size <= SEARCH_MAX_FILE_BYTES:
                    yield entry
            except OSError:
                continue


@tool
def search_files(
    pattern: Annotated[str, "搜索内容：默认 Python 正则（忽略大小写）；fixed_string=True 时按字面子串"],
    dir_path: Annotated[str, "搜索目录；空=项目根。可绝对路径（检索不受项目根限制）"] = "",
    glob: Annotated[str, "按文件名过滤的 glob，默认 *.md；搜代码传 *.py，全部传 *（无扩展名文件如 README 不匹配 *.*）"] = "*.md",
    fixed_string: Annotated[bool, "True=按字面子串匹配，不解释正则（仍忽略大小写）"] = False,
) -> str:
    """在本地文件内容里全文检索，返回 `相对路径:行号: 匹配行`（截 120 字符）。

    找「哪个报告提到某股票/某条件」用它；命中过多会截断并提示收窄。
    fixed_string=True 只关闭正则解释，匹配仍忽略大小写。
    """
    base = _resolve_dir(dir_path)
    if not base.exists():
        return f"[工具错误] 目录不存在: {base}"
    if not base.is_dir():
        return f"[工具错误] 不是目录: {base}"

    pat = str(pattern or "")
    if not pat:
        return "[工具错误] pattern 不能为空"
    try:
        regex = re.compile(re.escape(pat) if fixed_string else pat, re.IGNORECASE)
    except re.error as exc:
        return f"[工具错误] 正则无法解析: {exc}"

    glob_pat = str(glob or "*").strip() or "*"
    hit_lines: list[str] = []
    matched_files = 0
    total_matches = 0
    scanned = 0
    truncated = False
    scan_truncated = False
    try:
        for f in _walk_files(base, glob_pat):
            if scanned >= SEARCH_MAX_FILES:
                scan_truncated = True
                break
            scanned += 1
            try:
                text, _enc = _decode_bytes(f.read_bytes())
            except OSError:
                continue
            if _is_binary(text):
                continue
            rel = f.relative_to(base).as_posix()
            file_hits = 0
            for lineno, line in enumerate(text.splitlines(), start=1):
                if regex.search(line):
                    hit_lines.append(f"{rel}:{lineno}: {line.strip()[:120]}")
                    file_hits += 1
                    total_matches += 1
                    if total_matches >= SEARCH_MAX_MATCHES:
                        truncated = True
                        break
            if file_hits:
                matched_files += 1
            if truncated:
                break
        header = f"内容检索: {pattern}\n共 {total_matches} 处 / {matched_files} 个文件"
        scan_note = (
            f"\n[提示] 已扫描 {scanned} 个文件后停止（达上限 {SEARCH_MAX_FILES}），"
            "结果可能不完整，请收窄 glob 或指定更小的 dir_path。"
            if scan_truncated
            else ""
        )
        if not hit_lines:
            return (
                f"{header}\n[提示] 没有命中。可换更宽的 pattern（或开 fixed_string），"
                "放宽 glob（如 *），或用 list_files 确认目录里有什么文件。" + scan_note
            )
        out = header + "\n\n" + "\n".join(hit_lines)
        if truncated:
            out += f"\n[提示] 结果已截断（命中数达上限 {SEARCH_MAX_MATCHES}），请收窄 pattern/glob 或指定 dir_path。"
        return out + scan_note
    except Exception as exc:  # noqa: BLE001 同 list_files：不抛栈，让模型能向用户解释
        return f"[工具错误] 检索失败: {exc}"


def _read_raw(p: Path) -> tuple[str, str, bool]:
    """write_file/edit_file 共用：读字节 → _decode_bytes 探测 → (text, enc, crlf)。

    crlf=主体行尾是否为 \\r\\n（CRLF 行数过半即算），供写回时还原行尾；不进公共接口面。
    """
    text, enc = _decode_bytes(p.read_bytes())
    crlf = text.count("\r\n") > text.count("\n") // 2
    return text, enc, crlf


@tool
def write_file(
    file_path: Annotated[str, "目标路径（仅限项目目录内，相对路径按项目根展开）"],
    content: Annotated[str, "要写入的完整文本内容"],
) -> str:
    """新建或整体覆写项目内文件（自动建父目录）。

    用于修改既有文件或产出非报告类文件；保存「报告/对话记录」请改用 save_report。
    已有文件按其原编码写回（GBK/BOM 保真），新文件用 UTF-8；覆写时原文件以 CRLF
    行尾为主则写回转 CRLF（edit_file 同口径）。
    """
    try:
        resolved = _resolve_in_project(file_path)
        if isinstance(resolved, str):
            return resolved
        p: Path = resolved
        text = str(content or "")
        if p.is_dir():
            return f"[工具错误] 是目录不是文件: {p}"
        if p.exists():
            old_size = p.stat().st_size
            old_text, enc, crlf = _read_raw(p)
            if _is_binary(old_text):
                return f"[工具错误] 疑似二进制文件，拒绝按文本覆写: {p}"
            if crlf:
                text = text.replace("\r\n", "\n").replace("\n", "\r\n")
            data = text.encode(enc)
            note = f"\n已覆盖原文件(原 {old_size} 字节)，现 {len(data)} 字节，编码 {enc}"
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            data = text.encode("utf-8")
            note = ""
        p.write_bytes(data)
        return f"已写入 {p}（{len(data)} 字节）{note}"
    except Exception as exc:  # noqa: BLE001 同 list_files：不抛栈，让模型能向用户解释
        return f"[工具错误] 写入失败: {exc}"


@tool
def edit_file(
    file_path: Annotated[str, "目标文件（仅限项目目录内）"],
    old_text: Annotated[str, "要被替换的原文，必须在文件中唯一命中（可多行，从 read_file 输出去掉行号前缀抄写）"],
    new_text: Annotated[str, "替换成的新文本"],
) -> str:
    """在项目内文件里做唯一精确字符串替换（0 次或多次命中都会报错并说明）。

    行尾口径同 write_file：原文件以 CRLF 为主则写回转 CRLF。
    """
    try:
        resolved = _resolve_in_project(file_path)
        if isinstance(resolved, str):
            return resolved
        p: Path = resolved
        if not p.exists():
            return f"[工具错误] 文件不存在: {p}"
        if p.is_dir():
            return f"[工具错误] 是目录不是文件: {p}"
        text, enc, crlf = _read_raw(p)
        if _is_binary(text):
            return f"[工具错误] 疑似二进制文件，无法按文本编辑: {p}"
        norm = text.replace("\r\n", "\n")
        old_norm = str(old_text or "").replace("\r\n", "\n")
        new_norm = str(new_text or "").replace("\r\n", "\n")
        if not old_norm:
            return "[工具错误] old_text 不能为空"
        count = norm.count(old_norm)
        if count == 0:
            head = "\n".join(norm.splitlines()[:20])
            return f"[工具错误] 未找到 old_text。文件前 20 行：\n{head}"
        if count >= 2:
            return f"[工具错误] old_text 不唯一（{count} 处），请扩大上下文使其唯一命中。"
        result = norm.replace(old_norm, new_norm, 1)
        if crlf:
            result = result.replace("\n", "\r\n")
        data = result.encode(enc)
        p.write_bytes(data)
        return f"已替换 1 处: {p}（{len(data)} 字节，编码 {enc}）"
    except Exception as exc:  # noqa: BLE001 同 list_files：不抛栈，让模型能向用户解释
        return f"[工具错误] 编辑失败: {exc}"
