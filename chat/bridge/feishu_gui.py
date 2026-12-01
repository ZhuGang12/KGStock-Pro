# -*- coding: utf-8 -*-
"""`kgstockpro-feishu` 入口：默认拉起图形监控界面（Streamlit）。

图形界面（chat/bridge/feishu_ui.py）以**子进程**方式启停桥——lark-oapi 的 ws Client
只有 start() 没有 stop()，「停止机器人」= terminate 子进程才是真断长连接；
详细通信内容经 KGSTOCK_FS_JOURNAL 指向的 JSONL 事件日志单向喂给界面。

`--no-gui` 保留原无头 CLI（前台跑 feishu_main.main，服务器/低内存场景用）。
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="kgstockpro-feishu",
        description="KGStock-Pro 飞书遥控桥：默认打开图形监控界面（侧栏配 LLM、开始/停止机器人）。",
    )
    parser.add_argument("--no-gui", action="store_true",
                        help="不打开图形界面，按原无头 CLI 方式在前台运行遥控桥")
    args, rest = parser.parse_known_args(argv)

    if args.no_gui:
        from chat.bridge.feishu_main import main as cli_main

        return cli_main(rest)

    app_path = Path(__file__).parent / "feishu_ui.py"
    return subprocess.run([sys.executable, "-m", "streamlit", "run", str(app_path)]).returncode


if __name__ == "__main__":
    raise SystemExit(main())
