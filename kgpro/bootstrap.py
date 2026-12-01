"""把本项目根目录顶到 import 解析最前，绕开同名 editable 包的 finder 抢占。

本机全局 Python 同时 editable 安装了 KGStock / KGStock-Pro / KGStock-Win，
三者注册了同名顶层包 chat/kgstock/web/cli；site-packages 的 .pth 按字母序
处理，先注册者（旧 KGStock）的 meta_path finder 会抢走 `import chat`。
PathFinder 在 editable finder 之前执行，因此把项目根插到 sys.path[0] 即可
让 kgstockpro-* 命令确定性加载本项目；PYTHONPATH 同步前置供 Streamlit 子进程。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = str(Path(__file__).resolve().parents[1])


def bootstrap() -> None:
    if ROOT in sys.path:
        sys.path.remove(ROOT)
    sys.path.insert(0, ROOT)
    parts = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]
    if ROOT not in parts:
        os.environ["PYTHONPATH"] = os.pathsep.join([ROOT, *parts])
