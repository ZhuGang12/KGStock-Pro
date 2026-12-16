# -*- coding: utf-8 -*-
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
