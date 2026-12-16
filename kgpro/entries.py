
from __future__ import annotations

from kgpro.bootstrap import bootstrap


def analy_main() -> None:
    bootstrap()
    from web.launch import main

    main()


def chat_main() -> None:
    bootstrap()
    from chat.launch import main

    main()


def feishu_main() -> int:
    bootstrap()
    from chat.bridge.feishu_gui import main

    return main()


def cli_main() -> None:
    bootstrap()
    from cli.main import app

    app()
