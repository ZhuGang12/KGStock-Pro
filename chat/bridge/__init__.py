# -*- coding: utf-8 -*-
"""飞书遥控桥（KGStock-Pro 手机通道）。

- feishu_channel：发送侧 + 资源下载（纯 requests，OpenAPI tenant_access_token/发消息/传文件/下语音）；
- feishu_main：BridgeApp（白名单/去重/串行队列/ASR 语音链路）+ lark-oapi 长连接收事件 + kgstockpro-feishu 入口；
- asr：本地语音识别（faster-whisper 薄封装，延迟 import，可选 extra [feishu-voice]）。

依赖口径：lark_oapi 仅 feishu_main 的 `_build_ws_client` 内延迟 import（可选 extra [feishu]）、
faster_whisper 仅 asr.py 内延迟 import（可选 extra [feishu-voice]）；
本包其余模块在干净安装下可 import、可单测（同 claude-agent-sdk 的可选依赖惯例）。
"""
